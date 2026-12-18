from inspect import signature
import json
import os
import shutil
import tempfile
from contextlib import ExitStack
from datetime import datetime
from typing import Any, Awaitable, BinaryIO, Callable, Dict, List, Optional, Protocol
from functools import wraps

import httpx
from anyio import open_file, to_thread, wrap_file
from hexbytes import HexBytes
from web3 import Web3

from crynux_server.models import (
    Event,
    EventType,
    InMemoryModel,
    ModelFileEntry,
    TaskError,
    load_event,
)
from crynux_server.models.node import ChainNodeStatus, NodeInfo
from crynux_server.models.task import InferenceTaskStatus, RelayTask
from crynux_server.utils import get_address_from_privkey

from .abc import Relay
from .exceptions import RelayError
from .sign import Signer


def _process_resp(resp: httpx.Response, method: str):
    try:
        resp.raise_for_status()
        return resp
    except httpx.HTTPStatusError as e:
        message = str(e)
        if resp.status_code == 400 or resp.status_code == 500:
            try:
                content = resp.json()
                if "data" in content:
                    data = content["data"]
                    message = json.dumps(data)
                elif "message" in content:
                    message = content["message"]
                else:
                    message = resp.text
            except Exception:
                pass
        raise RelayError(resp.status_code, method, message) from e


def _web_relay_restart_pool_error(func):
    @wraps(func)
    async def wrapper(self: 'WebRelay', *args: Any, **kwargs: Any) -> Any:
        try:
            return await func(self, *args, **kwargs)
        except httpx.PoolTimeout as e:
            await self.restart_client()
            raise e

    return wrapper


class WebRelay(Relay):
    def __init__(self, base_url: str, privkey: str) -> None:
        super().__init__()
        self.base_url = base_url
        self.client = httpx.AsyncClient(base_url=base_url, timeout=30)
        self.signer = Signer(privkey=privkey)
        self._node_address = get_address_from_privkey(privkey)

    async def restart_client(self):
        await self.client.aclose()
        self.client = httpx.AsyncClient(base_url=self.base_url, timeout=30)

    @property
    def node_address(self):
        return self._node_address

    """ task related """

    @_web_relay_restart_pool_error
    async def create_task(
        self,
        task_id_commitment: bytes,
        task_args: str,
        checkpoint_dir: Optional[str] = None,
    ) -> RelayTask:
        task_id_commitment_hex = HexBytes(task_id_commitment).to_0x_hex()
        input: Dict[str, Any] = {
            "task_id_commitment": task_id_commitment_hex,
            "task_args": task_args,
        }
        timestamp, signature = self.signer.sign(input)
        input.update({"timestamp": timestamp, "signature": signature})

        if checkpoint_dir is not None:
            with tempfile.TemporaryDirectory() as tmp_dir:
                checkpoint_file = os.path.join(tmp_dir, "checkpoint.zip")
                await to_thread.run_sync(
                    shutil.make_archive, checkpoint_file[:-4], "zip", checkpoint_dir
                )
            with ExitStack() as stack:
                filename = os.path.basename(checkpoint_file)
                file_obj = stack.enter_context(open(checkpoint_file, "rb"))
                files = [("checkpoint", (filename, file_obj))]

                resp = await self.client.post(
                    f"/v1/inference_tasks/{task_id_commitment_hex}",
                    data=input,
                    files=files,
                    timeout=None,
                )
        else:
            resp = await self.client.post(
                f"/v1/inference_tasks/{task_id_commitment_hex}", data=input
            )
        resp = _process_resp(resp, "createTask")
        content = resp.json()
        data = content["data"]
        return RelayTask.model_validate(data)

    @_web_relay_restart_pool_error
    async def get_checkpoint(
        self, task_id_commitment: bytes, result_checkpoint_dir: str
    ):
        task_id_commitment_hex = HexBytes(task_id_commitment).to_0x_hex()
        input = {"task_id_commitment": task_id_commitment_hex}
        timestamp, signature = self.signer.sign(input)

        with tempfile.TemporaryDirectory() as tmp_dir:
            checkpoint_file = os.path.join(tmp_dir, "checkpoint.zip")
            async with await open_file(checkpoint_file, mode="wb") as f:
                resp = await self.client.get(
                    f"/v1/inference_tasks/{task_id_commitment_hex}/checkpoint",
                    params={"timestamp": timestamp, "signature": signature},
                )
                resp = _process_resp(resp, "getCheckpoint")
                async for chunk in resp.aiter_bytes(4096):
                    await f.write(chunk)

            await to_thread.run_sync(
                shutil.unpack_archive, checkpoint_file, result_checkpoint_dir
            )

    @_web_relay_restart_pool_error
    async def get_task(self, task_id_commitment: bytes) -> RelayTask:
        task_id_commitment_hex = HexBytes(task_id_commitment).to_0x_hex()
        input = {"task_id_commitment": task_id_commitment_hex}
        timestamp, signature = self.signer.sign(input)

        resp = await self.client.get(
            f"/v1/inference_tasks/{task_id_commitment_hex}",
            params={"timestamp": timestamp, "signature": signature},
        )
        resp = _process_resp(resp, "getTask")
        content = resp.json()
        data = content["data"]
        return RelayTask.model_validate(data)

    @_web_relay_restart_pool_error
    async def report_task_error(
        self,
        task_id_commitment: bytes,
        task_error: TaskError,
        error_message: str = "",
    ):
        task_id_commitment_hex = HexBytes(task_id_commitment).to_0x_hex()
        input = {
            "task_id_commitment": task_id_commitment_hex,
            "task_error": task_error,
        }
        body = {
            "task_error": task_error,
            "timestamp": None,
            "signature": None,
        }
        # Omit empty error_message so signatures stay compatible with Relay
        # omitempty verification used by legacy Nodes.
        if error_message:
            input["error_message"] = error_message
            body["error_message"] = error_message
        timestamp, signature = self.signer.sign(input)
        body["timestamp"] = timestamp
        body["signature"] = signature

        resp = await self.client.post(
            f"/v1/inference_tasks/{task_id_commitment_hex}/task_error",
            json=body,
        )
        resp = _process_resp(resp, "reportTaskError")

    @_web_relay_restart_pool_error
    async def report_task_diagnostic(self, report):
        signed_input = {
            "node_address": report.node_address,
            "task_id_commitment": report.task_id_commitment,
            "task_args": report.task_args,
            "error_type": report.error_type,
            "message": report.message,
            "stack_trace": report.stack_trace,
            "gpu_count": report.gpu_count,
            "gpu_model": report.gpu_model,
            "gpu_vram_mb": report.gpu_vram_mb,
            "executor_mode": report.executor_mode,
        }
        timestamp, signature = self.signer.sign(signed_input)
        resp = await self.client.post(
            f"/v2/tasks/{report.task_id_commitment}/node_error",
            json={
                **signed_input,
                "captured_at": report.captured_at,
                "timestamp": timestamp,
                "signature": signature,
            },
        )
        _process_resp(resp, "reportTaskDiagnostic")

    @_web_relay_restart_pool_error
    async def submit_task_score(
        self,
        task_id_commitment: bytes,
        score: bytes,
        execution_dtype: Optional[str] = None,
    ):
        task_id_commitment_hex = HexBytes(task_id_commitment).to_0x_hex()
        score_hex = HexBytes(score).to_0x_hex()
        input: Dict[str, Any] = {
            "task_id_commitment": task_id_commitment_hex,
            "score": score_hex,
        }
        if execution_dtype is not None:
            input["execution_dtype"] = execution_dtype
        timestamp, signature = self.signer.sign(input)

        body: Dict[str, Any] = {
            "score": score_hex,
            "timestamp": timestamp,
            "signature": signature,
        }
        if execution_dtype is not None:
            body["execution_dtype"] = execution_dtype
        resp = await self.client.post(
            f"/v1/inference_tasks/{task_id_commitment_hex}/score",
            json=body,
        )
        resp = _process_resp(resp, "submitTaskScore")

    @_web_relay_restart_pool_error
    async def upload_task_result(
        self,
        task_id_commitment: bytes,
        file_paths: List[str],
        checkpoint_dir: Optional[str] = None,
    ):
        task_id_commitment_hex = HexBytes(task_id_commitment).to_0x_hex()
        input = {"task_id_commitment": task_id_commitment_hex}
        timestamp, signature = self.signer.sign(input)

        with ExitStack() as stack:
            files = []
            for file_path in file_paths:
                filename = os.path.basename(file_path)
                file_obj = stack.enter_context(open(file_path, "rb"))
                files.append(("files", (filename, file_obj)))

            if checkpoint_dir is not None:
                tmp_dir = stack.enter_context(tempfile.TemporaryDirectory())
                checkpoint_file = os.path.join(tmp_dir, "checkpoint.zip")
                await to_thread.run_sync(
                    shutil.make_archive, checkpoint_file[:-4], "zip", checkpoint_dir
                )
                filename = os.path.basename(checkpoint_file)
                file_obj = stack.enter_context(open(checkpoint_file, "rb"))
                files.append(("checkpoint", (filename, file_obj)))

            # disable timeout because there may be many images or image size may be very large
            resp = await self.client.post(
                f"/v1/inference_tasks/{task_id_commitment_hex}/results",
                data={"timestamp": timestamp, "signature": signature},
                files=files,
                timeout=None,
            )
            resp = _process_resp(resp, "uploadTaskResult")
            content = resp.json()
            message = content["message"]
            if message != "success":
                raise RelayError(resp.status_code, "uploadTaskResult", message)

    @_web_relay_restart_pool_error
    async def get_result(self, task_id_commitment: bytes, index: int, dst: BinaryIO):
        task_id_commitment_hex = HexBytes(task_id_commitment).to_0x_hex()
        input = {"task_id_commitment": task_id_commitment_hex, "index": str(index)}
        timestamp, signature = self.signer.sign(input)

        async_dst = wrap_file(dst)

        async with self.client.stream(
            "GET",
            f"/v1/inference_tasks/{task_id_commitment_hex}/results/{index}",
            params={"timestamp": timestamp, "signature": signature},
        ) as resp:
            resp = _process_resp(resp, "getTask")
            async for chunk in resp.aiter_bytes():
                await async_dst.write(chunk)

    @_web_relay_restart_pool_error
    async def get_result_checkpoint(
        self, task_id_commitment: bytes, result_checkpoint_dir: str
    ):
        task_id_commitment_hex = HexBytes(task_id_commitment).to_0x_hex()
        input = {"task_id_commitment": task_id_commitment_hex}
        timestamp, signature = self.signer.sign(input)

        with tempfile.TemporaryDirectory() as tmp_dir:
            checkpoint_file = os.path.join(tmp_dir, "checkpoint.zip")
            async with await open_file(checkpoint_file, mode="wb") as f:
                resp = await self.client.get(
                    f"/v1/inference_tasks/{task_id_commitment_hex}/results/checkpoint",
                    params={"timestamp": timestamp, "signature": signature},
                )
                resp = _process_resp(resp, "getResultCheckpoint")
                async for chunk in resp.aiter_bytes(4096):
                    await f.write(chunk)

            await to_thread.run_sync(
                shutil.unpack_archive, checkpoint_file, result_checkpoint_dir
            )

    """ auxiliary """

    @_web_relay_restart_pool_error
    async def now(self) -> int:
        resp = await self.client.get("/v1/now")
        resp = _process_resp(resp, "now")
        content = resp.json()
        data = content["data"]
        now = data["now"]
        return now

    @_web_relay_restart_pool_error
    async def close(self):
        await self.client.aclose()

    """ node related """

    @_web_relay_restart_pool_error
    async def node_get_node_info(self) -> NodeInfo:
        input = {"address": self.node_address}
        timestamp, signature = self.signer.sign(input=input)
        resp = await self.client.get(
            f"/v2/node/{self.node_address}",
            params={"timestamp": timestamp, "signature": signature}
        )
        resp = _process_resp(resp, "nodeGetNodeInfo")
        content = resp.json()
        data = content["data"]
        return NodeInfo.model_validate(data)

    @_web_relay_restart_pool_error
    async def node_join(
        self,
        network: str,
        gpu_name: str,
        gpu_vram: int,
        model_files: List[ModelFileEntry],
        version: str,
        staking_amount: int,
    ):
        model_files_data = [entry.model_dump() for entry in model_files]
        input = {
            "address": self.node_address,
            "network": network,
            "gpu_name": gpu_name,
            "gpu_vram": gpu_vram,
            "model_files": model_files_data,
            "version": version,
            "staking": str(staking_amount),
        }
        timestamp, signature = self.signer.sign(input)
        resp = await self.client.post(
            f"/v2/node/{self.node_address}/join",
            json={
                "network": network,
                "gpu_name": gpu_name,
                "gpu_vram": gpu_vram,
                "model_files": model_files_data,
                "version": version,
                "staking": str(staking_amount),
                "timestamp": timestamp,
                "signature": signature,
            },
        )
        resp = _process_resp(resp, "nodeJoin")

    @_web_relay_restart_pool_error
    async def node_sync_capabilities(
        self,
        gpu_name: str,
        gpu_vram: int,
        model_files: List[ModelFileEntry],
        version: str,
    ):
        model_files_data = [entry.model_dump() for entry in model_files]
        input = {
            "address": self.node_address,
            "gpu_name": gpu_name,
            "gpu_vram": gpu_vram,
            "model_files": model_files_data,
            "version": version,
        }
        timestamp, signature = self.signer.sign(input)
        resp = await self.client.post(
            f"/v2/node/{self.node_address}/capabilities",
            json={
                "gpu_name": gpu_name,
                "gpu_vram": gpu_vram,
                "model_files": model_files_data,
                "version": version,
                "timestamp": timestamp,
                "signature": signature,
            },
        )
        _process_resp(resp, "nodeSyncCapabilities")

    @_web_relay_restart_pool_error
    async def node_report_model_downloaded(self, model_file: ModelFileEntry):
        model_file_data = model_file.model_dump()
        input = {"address": self.node_address, "model_file": model_file_data}
        timestamp, signature = self.signer.sign(input)
        resp = await self.client.post(
            f"/v1/node/{self.node_address}/model",
            json={
                "model_file": model_file_data,
                "timestamp": timestamp,
                "signature": signature,
            },
        )
        resp = _process_resp(resp, "nodeReportModelDownload")

    @_web_relay_restart_pool_error
    async def node_report_in_memory_model(self, model: Optional[InMemoryModel]):
        model_data = None if model is None else model.model_dump()
        input = {"address": self.node_address, "model": model_data}
        timestamp, signature = self.signer.sign(input)
        resp = await self.client.post(
            f"/v2/node/{self.node_address}/in_memory_model",
            json={
                "model": model_data,
                "timestamp": timestamp,
                "signature": signature,
            },
        )
        resp = _process_resp(resp, "nodeReportInMemoryModel")

    @_web_relay_restart_pool_error
    async def node_pause(self):
        input = {"address": self.node_address}
        timestamp, signature = self.signer.sign(input)
        resp = await self.client.post(
            f"/v1/node/{self.node_address}/pause",
            json={"timestamp": timestamp, "signature": signature},
        )
        resp = _process_resp(resp, "nodePause")

    @_web_relay_restart_pool_error
    async def node_quit(self):
        input = {"address": self.node_address}
        timestamp, signature = self.signer.sign(input)
        resp = await self.client.post(
            f"/v1/node/{self.node_address}/quit",
            json={"timestamp": timestamp, "signature": signature},
        )
        resp = _process_resp(resp, "nodeQuit")

    @_web_relay_restart_pool_error
    async def node_resume(self):
        input = {"address": self.node_address}
        timestamp, signature = self.signer.sign(input)
        resp = await self.client.post(
            f"/v1/node/{self.node_address}/resume",
            json={"timestamp": timestamp, "signature": signature},
        )
        resp = _process_resp(resp, "nodeResume")

    @_web_relay_restart_pool_error
    async def node_get_task(
        self, task_id_commitment: Optional[bytes] = None
    ) -> Optional[tuple[bytes, InferenceTaskStatus]]:
        query: Dict[str, Any] = {}
        if task_id_commitment is not None:
            query["task_id_commitment"] = HexBytes(task_id_commitment).to_0x_hex()
        timestamp, signature = self.signer.sign(
            {"action": "get_node_task", "address": self.node_address, **query}
        )
        resp = await self.client.get(
            f"/v2/node/{self.node_address}/task",
            params={**query, "timestamp": timestamp, "signature": signature},
        )
        data = _process_resp(resp, "getNodeTask").json()["data"]
        raw_id, status = data["task_id_commitment"], data["status"]
        if raw_id is None and status is None and task_id_commitment is None:
            return None
        if not isinstance(raw_id, str) or not raw_id.startswith("0x") or len(raw_id) != 66:
            raise ValueError("Invalid task commitment")
        task_id = bytes.fromhex(raw_id[2:])
        if len(task_id) != 32 or (task_id_commitment is not None and task_id != task_id_commitment):
            raise ValueError("Unexpected task commitment")
        return task_id, InferenceTaskStatus(status)

    @_web_relay_restart_pool_error
    async def node_update_version(self, version: str):
        input = {"address": self.node_address, "version": version}
        timestamp, signature = self.signer.sign(input)
        resp = await self.client.post(
            f"/v1/node/{self.node_address}/version",
            json={"version": version, "timestamp": timestamp, "signature": signature},
        )
        resp = _process_resp(resp, "nodeUpdateNodeVersion")

    """ balance related """

    @_web_relay_restart_pool_error
    async def get_balance(self, address: Optional[str] = None) -> int:
        if address is None:
            address = self.node_address
        input = {"address": address}
        timestamp, signature = self.signer.sign(input)
        resp = await self.client.get(
            f"/v2/relay_account/{address}/balance",
            params={"timestamp": timestamp, "signature": signature},
        )
        resp = _process_resp(resp, "getBalance")
        content = resp.json()
        balance = content["data"]
        return Web3.to_wei(balance, "wei")

    @_web_relay_restart_pool_error
    async def get_locked_vesting(self, address: Optional[str] = None) -> int:
        if address is None:
            address = self.node_address
        input = {"address": address}
        timestamp, signature = self.signer.sign(input)
        resp = await self.client.get(
            f"/v2/relay_account/{address}/vesting/locked",
            params={"timestamp": timestamp, "signature": signature},
        )
        resp = _process_resp(resp, "getLockedVesting")
        content = resp.json()
        locked = content["data"]
        return Web3.to_wei(locked, "wei")

    @_web_relay_restart_pool_error
    async def get_vesting_records(
        self, page: int = 1, page_size: int = 20, address: Optional[str] = None
    ) -> Dict[str, Any]:
        if address is None:
            address = self.node_address
        input = {"address": address}
        timestamp, signature = self.signer.sign(input)
        resp = await self.client.get(
            f"/v2/relay_account/{address}/vesting/list",
            params={
                "timestamp": timestamp,
                "signature": signature,
                "page": page,
                "page_size": page_size,
            },
        )
        resp = _process_resp(resp, "getVestingRecords")
        content = resp.json()
        return content["data"]

    @_web_relay_restart_pool_error
    async def get_qos_tracing(self) -> Dict[str, Any]:
        address = self.node_address
        input = {"address": address}
        timestamp, signature = self.signer.sign(input)
        resp = await self.client.get(
            f"/v2/node/{address}/qos/tracing",
            params={"timestamp": timestamp, "signature": signature},
        )
        resp = _process_resp(resp, "getQosTracing")
        content = resp.json()
        return content["data"]

    @_web_relay_restart_pool_error
    async def get_staking_amount(self) -> int:
        resp = await self.client.get(
            f"/v1/staking/{self.node_address}",
        )
        resp = _process_resp(resp, "getStakingAmount")
        content = resp.json()
        staking_amount = content["data"]
        return Web3.to_wei(staking_amount, "wei")

    @_web_relay_restart_pool_error
    async def transfer(self, amount: int, to_addr: str):
        input = {"from": self.node_address, "value": str(amount), "to": to_addr}
        timestamp, signature = self.signer.sign(input)
        resp = await self.client.post(
            f"/v1/balance/{self.node_address}/transfer",
            json={
                "value": str(amount),
                "to": to_addr,
                "timestamp": timestamp,
                "signature": signature,
            },
        )
        resp = _process_resp(resp, "transfer")

    @_web_relay_restart_pool_error
    async def get_events(
        self,
        start_id: int,
        event_type: Optional[EventType] = None,
        node_address: Optional[str] = None,
        task_id_commitment: Optional[bytes] = None,
        limit: Optional[int] = None,
    ) -> List[Event]:
        input: Dict[str, Any] = {"start": start_id}
        if event_type is not None:
            input["event_type"] = event_type
        if node_address is not None:
            input["node_address"] = node_address
        if task_id_commitment is not None:
            input["task_id_commitment"] = "0x" + task_id_commitment.hex()
        if limit is not None:
            input["limit"] = limit

        resp = await self.client.get("/v1/events", params=input)
        resp = _process_resp(resp, "getEvents")
        content = resp.json()
        data = content["data"]

        events = []
        for e in data:
            id = e["id"]
            task_type = e["type"]
            args = e["args"]
            events.append(load_event(id, task_type, args))
        return events

    @_web_relay_restart_pool_error
    async def get_current_event_id(
        self,
        event_type: Optional[EventType] = None,
        node_address: Optional[str] = None,
        task_id_commitment: Optional[bytes] = None,
    ) -> int:
        input = {}
        if event_type is not None:
            input["event_type"] = event_type
        if node_address is not None:
            input["node_address"] = node_address
        if task_id_commitment is not None:
            input["task_id_commitment"] = "0x" + task_id_commitment.hex()

        resp = await self.client.get("/v1/events/current_id", params=input)
        resp = _process_resp(resp, "getCurrentEventID")
        content = resp.json()
        data = content["data"]

        return data
