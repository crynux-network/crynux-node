import json
import logging
import os.path
import shutil
import time
import traceback
from datetime import datetime, timezone
from dataclasses import dataclass
from typing import Dict, List, Literal, Optional

from anyio import fail_after, get_cancelled_exc_class, sleep, to_thread
from hexbytes import HexBytes
from pydantic import ValidationError

from crynux_server import models
from crynux_server.config import Config, get_config
from crynux_server.in_memory_model_tracker import (
    InMemoryModelTracker,
    build_in_memory_model,
    get_in_memory_model_tracker,
)
from crynux_server.relay import Relay, get_relay
from crynux_server.relay.exceptions import RelayError
from crynux_server.worker_manager import (TaskCancelled, TaskDownloadError,
                                          TaskExecutionError, TaskInvalid,
                                          TaskCancellationType,
                                          get_worker_manager)

from .error_report import TaskErrorReporter
from .state_cache import (InferenceTaskStateCache,
                          get_inference_task_state_cache)
from .utils import run_inference_task, validate_score

_logger = logging.getLogger(__name__)

# Extra seconds after the relay-side task timeout before the worker
# manager's watchdog restarts a hung worker
EXECUTION_DEADLINE_DELAY = 10
INVALIDATED_UPLOAD_TIMEOUT = 30


@dataclass(frozen=True)
class ExecutionOutcome:
    kind: Literal["success", "invalid", "failed", "cancelled"]
    error_message: str = ""

_CLOSED_STATUSES = frozenset(
    [
        models.InferenceTaskStatus.EndInvalidated,
        models.InferenceTaskStatus.EndSuccess,
        models.InferenceTaskStatus.EndGroupSuccess,
        models.InferenceTaskStatus.EndGroupRefund,
        models.InferenceTaskStatus.EndAborted,
        models.InferenceTaskStatus.ErrorReported,
    ]
)

_RUNNING_STATUSES = frozenset(
    [
        models.InferenceTaskStatus.Started,
        models.InferenceTaskStatus.ParametersUploaded,
    ]
)


def _is_task_not_found(e: RelayError) -> bool:
    return e.status_code == 400 and "Task not found" in e.message


# The single driver of all inference task behavior. Each cycle polls the
# node's current task pointer, fetches the fresh task status, derives at most
# one action from the status plus the local artifacts, and awaits it.
# There is no retry layer below the loop: every relay request is a single
# attempt and the loop cadence is the only retry mechanism.
class TaskReconciler(object):
    def __init__(
        self,
        relay: Optional[Relay] = None,
        state_cache: Optional[InferenceTaskStateCache] = None,
        config: Optional[Config] = None,
        interval: float = 1,
        error_reporter: Optional[TaskErrorReporter] = None,
        in_memory_model_tracker: Optional[InMemoryModelTracker] = None,
    ):
        if relay is None:
            relay = get_relay()
        self.relay = relay
        if in_memory_model_tracker is None:
            in_memory_model_tracker = get_in_memory_model_tracker()
        self.in_memory_model_tracker = in_memory_model_tracker
        if state_cache is None:
            state_cache = get_inference_task_state_cache()
        self.cache = state_cache
        if config is None:
            config = get_config()
        self.config = config
        self.interval = interval
        self.error_reporter = error_reporter

        # Last successfully synced Relay current-task pointer for /tasks.
        # Updated immediately after a successful pointer read.
        self._synced_task_id: Optional[bytes] = None
        # True after a successful current-task pointer read in this process;
        # False before the first success or after a pointer-read failure.
        self._current_task_synced = False
        # Internal tracked task used for departed-close retry. Updated only
        # after a departed close succeeds, so a failed close can retry.
        self._tracked_task_id: Optional[bytes] = None
        # Process-local execution outcome per task, valid for one worker lifetime
        self._execution_outcomes: Dict[bytes, ExecutionOutcome] = {}
        # Seed tracked from the latest local task once per process, after the
        # first successful Relay current-task pointer read.
        self._startup_tracked_loaded = False

    @property
    def current_task_id(self) -> Optional[bytes]:
        return self._synced_task_id

    @property
    def current_task_synced(self) -> bool:
        return self._current_task_synced

    async def run(self):
        _logger.info("Task reconciler started")
        while True:
            try:
                await self._reconcile_once()
            except get_cancelled_exc_class():
                raise
            except Exception as e:
                _logger.exception(e)
                _logger.error("Task reconcile cycle failed")
            await sleep(self.interval)

    async def _reconcile_once(self):
        try:
            pointer = await self.relay.node_get_task()
        except Exception:
            self._current_task_synced = False
            raise

        current = pointer[0] if pointer is not None else None
        self._synced_task_id = current
        self._current_task_synced = True

        if not self._startup_tracked_loaded:
            await self._load_startup_tracked_task()
            self._startup_tracked_loaded = True

        previous = self._tracked_task_id
        if previous is not None and previous != current:
            if await self._close_departed_task(previous):
                # An evidence upload may outlast the next assignment.
                self._tracked_task_id = None
                return
        self._tracked_task_id = current

        if pointer is None:
            return

        current, status = pointer
        state = await self._load_state(current)
        if self._is_closed(state):
            return

        task = None
        if (
            status in _RUNNING_STATUSES
            and not validate_score(state.score)
            and current not in self._execution_outcomes
        ):
            try:
                task = await self.relay.get_task(current)
            except RelayError as e:
                if not _is_task_not_found(e):
                    raise
                await self._close_task(state, models.InferenceTaskStatus.EndAborted)
                return
            # The task may have advanced between the poll and the detail request.
            status = task.status

        await self._sync_state(state, status, task)
        await self._apply_action(state, task)

    async def _load_startup_tracked_task(self) -> None:
        # Node creates tasks only from the Relay current-task pointer, so the
        # local store has at most one non-terminal task and it is always the
        # latest created record. Seed tracked from that record after restart.
        latest = await self.cache.get_latest_created()
        if latest is None or self._is_closed(latest):
            return
        self._tracked_task_id = bytes(latest.task_id_commitment)

    async def _close_departed_task(self, task_id: bytes) -> bool:
        """Close the previous task and report whether this cycle attempted an upload."""
        if not await self.cache.has(task_id):
            return False
        state = await self.cache.load(task_id)
        if self._is_closed(state):
            return False

        try:
            snapshot = await self.relay.node_get_task(task_id)
            if snapshot is None:
                raise ValueError("Missing departed task status")
            final_status = snapshot[1]
        except RelayError as e:
            if not _is_task_not_found(e):
                raise
            final_status = models.InferenceTaskStatus.EndAborted
        return await self._close_task(state, final_status)

    async def _load_state(self, task_id: bytes) -> models.InferenceTaskState:
        if await self.cache.has(task_id):
            return await self.cache.load(task_id)
        state = models.InferenceTaskState(
            task_id_commitment=task_id,
            timeout=0,
            status=models.InferenceTaskStatus.Queued,
            task_type=models.TaskType.SD,
        )
        await self.cache.dump(state)
        return state

    async def _sync_state(
        self,
        state: models.InferenceTaskState,
        status: models.InferenceTaskStatus,
        task: Optional[models.RelayTask],
    ):
        changed = state.status != status
        state.status = status
        if task is not None:
            timeout = self._task_deadline(task)
            if state.timeout != timeout or state.task_type != task.task_type:
                state.timeout = timeout
                state.task_type = task.task_type
                changed = True
        if changed:
            await self.cache.dump(state)

    def _task_deadline(self, task: models.RelayTask) -> int:
        start_timestamp = 0
        if task.start_time is not None:
            start_timestamp = int(task.start_time.timestamp())
        if start_timestamp == 0:
            start_timestamp = int(time.time())
        return start_timestamp + task.timeout

    def _is_closed(self, state: models.InferenceTaskState) -> bool:
        return state.status in _CLOSED_STATUSES

    # Derive at most one action from the fresh relay status and the local
    # task record, per the condition-to-action table in docs/task-lifecycle.md
    async def _apply_action(
        self, state: models.InferenceTaskState, task: Optional[models.RelayTask]
    ):
        status = state.status
        task_id = bytes(state.task_id_commitment)

        if status in _RUNNING_STATUSES:
            if validate_score(state.score):
                await self._submit_score(state)
                return
            outcome = self._execution_outcomes.get(task_id)
            if outcome is None:
                assert task is not None
                await self._execute(state, task)
            elif outcome.kind == "invalid":
                await self._report_error(state, outcome.error_message)
            elif outcome.kind in ("failed", "cancelled"):
                # Stay silent: the relay's timeout processor aborts the task
                await self._close_task(state, models.InferenceTaskStatus.EndAborted)
        elif status == models.InferenceTaskStatus.ScoreReady:
            # No action, wait for validation
            pass
        elif status in (
            models.InferenceTaskStatus.Validated,
            models.InferenceTaskStatus.GroupValidated,
        ):
            if not state.result_uploaded:
                await self._upload_result(state)
        elif status in _CLOSED_STATUSES:
            await self._close_task(state, status)

    async def _execute(
        self, state: models.InferenceTaskState, task: models.RelayTask
    ):
        task_id = bytes(state.task_id_commitment)
        task_id_hex = HexBytes(task_id).to_0x_hex()
        deadline = self._task_deadline(task) + EXECUTION_DEADLINE_DELAY
        original_task_args = task.task_args

        _logger.info(f"Start executing task {task_id_hex}")
        try:
            files, score, checkpoint, execution_dtype = await self._run_task_on_worker(
                state, task, deadline
            )
            if not validate_score(score):
                raise ValueError(f"Task {task_id_hex} score {score.hex()} is invalid")
            # Persist successful execution artifacts before score submission
            state.files = files
            state.score = score
            state.checkpoint = checkpoint
            state.execution_dtype = execution_dtype
            await self.cache.dump(state)
            self._execution_outcomes[task_id] = ExecutionOutcome(kind="success")
            _logger.info(f"Task {task_id_hex} execution success")
        except TaskInvalid as e:
            _logger.exception(e)
            _logger.error(f"Task {task_id_hex} is invalid, will report the task error")
            self._execution_outcomes[task_id] = ExecutionOutcome(
                kind="invalid",
                error_message=e.protocol_message,
            )
            await self._capture_diagnostic(
                task_id,
                original_task_args,
                "TaskInvalid",
                "Worker rejected invalid Task arguments",
                e.msg,
                gpu_count=e.gpu_count,
            )
        except TaskCancelled as e:
            _logger.error(f"Task {task_id_hex} execution is cancelled")
            self._execution_outcomes[task_id] = ExecutionOutcome(kind="cancelled")
            await self._capture_cancellation(task_id, original_task_args, e)
        except TaskExecutionError as e:
            _logger.exception(e)
            _logger.error(f"Task {task_id_hex} execution failed")
            self._execution_outcomes[task_id] = ExecutionOutcome(kind="failed")
            cause = e.__cause__
            if isinstance(cause, TaskCancelled):
                await self._capture_cancellation(task_id, original_task_args, cause)
            elif isinstance(e, TaskDownloadError) or isinstance(
                cause, TaskDownloadError
            ):
                download_error = e if isinstance(e, TaskDownloadError) else cause
                error_type = "TaskDownloadError"
                stack_trace = (
                    f"{download_error.msg}\n\nServer exception chain:\n"
                    + "".join(
                        traceback.format_exception(type(e), e, e.__traceback__)
                    )
                )
                message = "Foreground model download failed"
                await self._capture_diagnostic(
                    task_id,
                    original_task_args,
                    error_type,
                    message,
                    stack_trace,
                    gpu_count=download_error.gpu_count,
                )
            else:
                error_type = "TaskExecutionError"
                stack_trace = e.msg
                message = "Worker Task execution failed"
                await self._capture_diagnostic(
                    task_id,
                    original_task_args,
                    error_type,
                    message,
                    stack_trace,
                    gpu_count=e.gpu_count,
                )
        except Exception as e:
            _logger.exception(e)
            _logger.error(f"Node failed while executing task {task_id_hex}")
            self._execution_outcomes[task_id] = ExecutionOutcome(kind="failed")
            await self._capture_diagnostic(
                task_id,
                original_task_args,
                "NodeTaskExecutionError",
                str(e) or repr(e),
                "".join(traceback.format_exception(type(e), e, e.__traceback__)),
            )

    async def _capture_diagnostic(
        self,
        task_id: bytes,
        task_args: str,
        error_type: str,
        message: str,
        stack_trace: str,
        gpu_count: int = 0,
    ):
        if self.error_reporter is None:
            return
        try:
            await self.error_reporter.capture(
                task_id,
                task_args,
                error_type,
                message,
                stack_trace,
                gpu_count=gpu_count,
            )
        except Exception:
            _logger.exception(
                "Failed to persist Task diagnostic for %s", HexBytes(task_id).to_0x_hex()
            )

    async def _capture_cancellation(
        self, task_id: bytes, task_args: str, error: TaskCancelled
    ):
        cancellation_type = error.cancellation.cancellation_type
        if cancellation_type in (
            TaskCancellationType.RUNNER_VERSION_SYNC,
            TaskCancellationType.PROCESS_SHUTDOWN,
        ):
            return
        error_types = {
            TaskCancellationType.WORKER_TASK_TIMEOUT: "WorkerTaskTimeout",
            TaskCancellationType.WORKER_DISCONNECTED: "WorkerDisconnected",
            TaskCancellationType.WORKER_RESTARTED: "WorkerRestarted",
            TaskCancellationType.NODE_INTERNAL: "NodeTaskExecutionInterrupted",
            TaskCancellationType.CALLER_CANCELLED: "NodeTaskExecutionInterrupted",
        }
        await self._capture_diagnostic(
            task_id,
            task_args,
            error_types[cancellation_type],
            error.cancellation.reason,
            error.cancellation.explanation(),
        )

    async def report_internal_interruption(self, reason: str):
        task_id = self._tracked_task_id
        if task_id is None:
            return
        try:
            if await self.cache.has(task_id) and self._is_closed(await self.cache.load(task_id)):
                return
            task = await self.relay.get_task(task_id)
        except Exception:
            _logger.exception(
                "Cannot load Task context while reporting TaskSystem interruption"
            )
            return
        interrupted_at = time.time()
        deadline = self._task_deadline(task) + EXECUTION_DEADLINE_DELAY
        await self._capture_diagnostic(
            task_id,
            task.task_args,
            "NodeTaskExecutionInterrupted",
            reason,
            "\n".join(
                [
                    "No Worker traceback is available.",
                    "Cancellation type: node_internal.",
                    "Initiating component: task_system.",
                    f"Reason: {reason}.",
                    "Worker role: inference.",
                    "Worker ID: unknown.",
                    "Task phase: unknown.",
                    f"Interruption time: {datetime.fromtimestamp(interrupted_at, timezone.utc).isoformat()}.",
                    f"Task deadline: {datetime.fromtimestamp(deadline, timezone.utc).isoformat()}.",
                    f"Deadline reached: {'yes' if interrupted_at >= deadline else 'no'}.",
                    "No Worker result was received.",
                ]
            ),
        )

    # Run the task on the worker through the worker manager and return
    # (files, score, checkpoint, execution_dtype)
    async def _run_task_on_worker(
        self,
        state: models.InferenceTaskState,
        task: models.RelayTask,
        deadline: float,
    ):
        task_id = bytes(state.task_id_commitment)
        task_dir = os.path.join(
            self.config.task_config.output_dir, HexBytes(task_id).to_0x_hex()
        )
        task.task_args = models.normalize_task_args_model_names(
            task.task_args, state.task_type
        )
        await self._download_auxiliary_models(
            task_id_hex=HexBytes(task_id).to_0x_hex(),
            task=task,
            deadline=self._task_deadline(task),
        )

        if state.task_type == models.TaskType.SD_FT_LORA:
            args = json.loads(task.task_args)
            checkpoint = args.get("checkpoint", None)
            if checkpoint is not None:
                checkpoint_dir = os.path.join(task_dir, "input_checkpoint")
                await self.relay.get_checkpoint(task_id, checkpoint_dir)
                args["checkpoint"] = checkpoint_dir
                task.task_args = json.dumps(args)

        if not os.path.exists(task_dir):
            os.makedirs(task_dir, exist_ok=True)

        task_models = models.ModelConfig.from_legacy_model_ids(task.model_ids)
        # The Worker's memory is unknown after any failed or cancelled execution
        epoch = self.in_memory_model_tracker.epoch
        try:
            (
                files,
                hashes,
                checkpoint,
                execution_dtype,
                model_cache_hash,
            ) = await run_inference_task(
                task_id_commitment=task_id,
                task_type=state.task_type,
                models=task_models,
                task_args=task.task_args,
                task_dir=task_dir,
                deadline=deadline,
                execution_model_files=task.execution_model_files,
                requested_model_cache_hash=task.requested_model_cache_hash,
            )
        except Exception:
            self.in_memory_model_tracker.set(None, epoch)
            raise
        in_memory_model = build_in_memory_model(
            task, execution_dtype, model_cache_hash
        )
        if in_memory_model is None:
            _logger.warning(
                "Task %s did not confirm its requested model cache identity, "
                "the in-memory model is reported as empty",
                HexBytes(task_id).to_0x_hex(),
            )
        self.in_memory_model_tracker.set(in_memory_model, epoch)
        return files, b"".join(hashes), checkpoint, execution_dtype

    async def _download_auxiliary_models(
        self, task_id_hex: str, task: models.RelayTask, deadline: float
    ):
        worker_manager = get_worker_manager("download")
        try:
            auxiliary_models = models.ModelConfig.from_auxiliary_model_ids(
                task.model_ids
            )
        except (ValueError, ValidationError) as e:
            raise TaskDownloadError(
                f"Task {task_id_hex} has an invalid auxiliary model ID"
            ) from e
        for index, model in enumerate(auxiliary_models):
            if time.time() >= deadline:
                raise TaskDownloadError(
                    f"Task {task_id_hex} auxiliary model download deadline expired"
                )
            task_input = models.TaskInput(
                task=models.DownloadTaskInput(
                    task_name="download",
                    task_type=task.task_type,
                    task_id=f"{task_id_hex}:aux:{index}",
                    model=model,
                )
            )
            task_result = await worker_manager.send_task(task_input, deadline=deadline)
            try:
                await task_result.get()
            except (TaskCancelled, TaskDownloadError) as e:
                raise TaskExecutionError(
                    f"Task {task_id_hex} auxiliary model download failed"
                ) from e

    async def _report_error(
        self, state: models.InferenceTaskState, error_message: str = ""
    ):
        task_id = bytes(state.task_id_commitment)
        await self.relay.report_task_error(
            task_id_commitment=task_id,
            task_error=models.TaskError.ParametersValidationFailed,
            error_message=error_message,
        )
        _logger.info(f"Reported the error of task {HexBytes(task_id).to_0x_hex()}")

    async def _submit_score(self, state: models.InferenceTaskState):
        task_id = bytes(state.task_id_commitment)
        await self.relay.submit_task_score(
            task_id_commitment=task_id,
            score=state.score,
            execution_dtype=state.execution_dtype,
        )
        _logger.info(f"Submitted the score of task {HexBytes(task_id).to_0x_hex()}")

    async def _upload_result(self, state: models.InferenceTaskState):
        task_id = bytes(state.task_id_commitment)
        await self.relay.upload_task_result(task_id, state.files, state.checkpoint)
        state.result_uploaded = True
        await self.cache.dump(state)
        _logger.info(f"Uploaded the result of task {HexBytes(task_id).to_0x_hex()}")

    async def _close_task(
        self,
        state: models.InferenceTaskState,
        final_status: models.InferenceTaskStatus,
    ) -> bool:
        """Persist closure and return whether an optional upload was attempted."""
        task_id = bytes(state.task_id_commitment)

        if final_status != models.InferenceTaskStatus.EndInvalidated:
            def delete_result_files(files: List[str]) -> None:
                if len(files) > 0:
                    dirname = os.path.dirname(files[0])
                    if os.path.exists(dirname):
                        shutil.rmtree(dirname)

            with fail_after(10, shield=True):
                await to_thread.run_sync(delete_result_files, state.files)

        state.status = final_status
        await self.cache.dump(state)
        self._execution_outcomes.pop(task_id, None)
        _logger.info(
            f"Task {HexBytes(task_id).to_0x_hex()} is closed locally "
            f"with status {final_status.name}"
        )

        # Persist closure first so an interrupted upload is never retried on restart.
        if (
            final_status == models.InferenceTaskStatus.EndInvalidated
            and not state.result_uploaded
            and any(state.files)
        ):
            try:
                with fail_after(INVALIDATED_UPLOAD_TIMEOUT):
                    await self._upload_result(state)
            except Exception:
                _logger.warning(
                    "Invalidated task %s: result upload or confirmation failed, "
                    "skipping retry",
                    HexBytes(task_id).to_0x_hex(),
                    exc_info=True,
                )
            return True
        return False
