import time
from collections import Counter
from datetime import datetime
from types import SimpleNamespace
from typing import Dict, Optional

import httpx
import pytest
from anyio import create_task_group, sleep

from crynux_server import models
from crynux_server.relay.exceptions import RelayError
from crynux_server.task import MemoryInferenceTaskStateCache, TaskReconciler
from crynux_server.worker_manager import (TaskCancelled, TaskDownloadError,
                                          TaskExecutionError, TaskInvalid,
                                          TaskCancellation,
                                          TaskCancellationType, TaskPhase)
from crynux_server.task import reconciler as reconciler_module

TASK_ID_1 = bytes([1] * 32)
TASK_ID_2 = bytes([2] * 32)

VALID_SCORE = bytes([1] * 8)
RESULT_FILES = ["nonexistent_task_results_dir/0.png"]

TASK_NOT_FOUND_MSG = (
    '{"field_name": "task_id_commitment", "field_message": "Task not found"}'
)


def make_relay_task(
    task_id_commitment: bytes, status: models.InferenceTaskStatus
) -> models.RelayTask:
    return models.RelayTask(
        sequence=1,
        task_args="{}",
        task_id_commitment="0x" + bytes(task_id_commitment).hex(),
        creator="0x0000000000000000000000000000000000000001",
        sampling_seed="0x" + bytes(32).hex(),
        nonce="0x" + bytes(32).hex(),
        status=status,
        task_type=models.TaskType.SD,
        task_version="3.0.0",
        timeout=300,
        min_vram=0,
        required_gpu="",
        required_gpu_vram=0,
        task_fee="0",
        task_size=1,
        model_ids=["test/model"],
        score="0x",
        qos_score=0,
        selected_node="0x0000000000000000000000000000000000000002",
        create_time=datetime.now(),
        start_time=datetime.now(),
        score_ready_time=None,
        validated_time=None,
        result_uploaded_time=None,
    )


# Fake relay whose current-task pointer and per-task statuses are mutable
# test state. Any method can be told to fail on its next call.
class FakeRelay:
    def __init__(self):
        self.pointer: Optional[bytes] = None
        self.statuses: Dict[bytes, models.InferenceTaskStatus] = {}
        self.calls = Counter()
        self.submitted_execution_dtypes = []
        self.upload_attempts = []
        self._next_errors: Dict[str, Exception] = {}
        # When True, a state-changing request applies its effect before
        # raising the injected error (response lost after a successful write)
        self.apply_before_error = False

    def fail_next(self, method: str, exc: Exception):
        self._next_errors[method] = exc

    def _enter(self, method: str, applied=None):
        self.calls[method] += 1
        exc = self._next_errors.pop(method, None)
        if exc is not None:
            if self.apply_before_error and applied is not None:
                applied()
            raise exc

    async def node_get_task(self, task_id_commitment=None):
        if task_id_commitment is None:
            self._enter("node_get_current_task")
            if self.pointer is None:
                return None
            return self.pointer, self.statuses[self.pointer]
        self._enter("get_task_status")
        if task_id_commitment not in self.statuses:
            raise RelayError(400, "getNodeTask", TASK_NOT_FOUND_MSG)
        return task_id_commitment, self.statuses[task_id_commitment]

    async def get_task(self, task_id_commitment: bytes) -> models.RelayTask:
        self._enter("get_task")
        task_id = bytes(task_id_commitment)
        if task_id not in self.statuses:
            raise RelayError(400, "getTask", TASK_NOT_FOUND_MSG)
        return make_relay_task(task_id, self.statuses[task_id])

    async def report_task_error(
        self, task_id_commitment: bytes, task_error, error_message: str = ""
    ):
        task_id = bytes(task_id_commitment)
        self.last_error_message = error_message

        def apply():
            self.statuses[task_id] = models.InferenceTaskStatus.ErrorReported

        self._enter("report_task_error", apply)
        apply()

    async def submit_task_score(
        self, task_id_commitment: bytes, score: bytes, execution_dtype=None
    ):
        task_id = bytes(task_id_commitment)
        self.submitted_execution_dtypes.append(execution_dtype)

        def apply():
            self.statuses[task_id] = models.InferenceTaskStatus.ScoreReady

        self._enter("submit_task_score", apply)
        apply()

    async def upload_task_result(
        self, task_id_commitment: bytes, file_paths, checkpoint_dir=None
    ):
        task_id = bytes(task_id_commitment)

        def apply():
            if self.statuses[task_id] != models.InferenceTaskStatus.EndInvalidated:
                self.statuses[task_id] = models.InferenceTaskStatus.EndSuccess

        self.upload_attempts.append((task_id, file_paths, checkpoint_dir))
        self._enter("upload_task_result", apply)
        apply()

    async def get_checkpoint(self, task_id_commitment: bytes, checkpoint_dir: str):
        self._enter("get_checkpoint")


# Reconciler whose worker execution follows a scripted result: a
# (files, score, checkpoint, execution_dtype) tuple or an exception to raise
class ScriptedReconciler(TaskReconciler):
    def __init__(self, relay, state_cache, worker_result=None):
        super().__init__(relay=relay, state_cache=state_cache, config=object())
        self.execute_calls = 0
        self.worker_result = worker_result or (RESULT_FILES, VALID_SCORE, None, None)

    async def _run_task_on_worker(self, state, task, deadline):
        self.execute_calls += 1
        if isinstance(self.worker_result, Exception) or (
            isinstance(self.worker_result, type)
            and issubclass(self.worker_result, Exception)
        ):
            raise self.worker_result
        return self.worker_result


class FakeDownloadResult:
    def __init__(self, error=None):
        self.error = error

    async def get(self):
        if self.error is not None:
            raise self.error


class FakeDownloadManager:
    def __init__(self, error=None):
        self.error = error
        self.calls = []

    async def send_task(self, task_input, deadline=None):
        self.calls.append((task_input, deadline))
        return FakeDownloadResult(self.error)


class FakeErrorReporter:
    def __init__(self):
        self.reports = []

    async def capture(
        self, task_id, task_args, error_type, message, stack_trace, gpu_count=0
    ):
        self.reports.append(
            {
                "task_id": task_id,
                "task_args": task_args,
                "error_type": error_type,
                "message": message,
                "stack_trace": stack_trace,
                "gpu_count": gpu_count,
            }
        )
        return True


def make_reconciler(relay, worker_result=None, cache=None):
    if cache is None:
        cache = MemoryInferenceTaskStateCache()
    return ScriptedReconciler(
        relay=relay, state_cache=cache, worker_result=worker_result
    )


# One reconcile cycle with the same exception containment as the loop
async def cycle(reconciler: TaskReconciler):
    try:
        await reconciler._reconcile_once()
    except Exception:
        pass


async def test_happy_path():
    relay = FakeRelay()
    relay.pointer = TASK_ID_1
    relay.statuses[TASK_ID_1] = models.InferenceTaskStatus.Started
    reconciler = make_reconciler(relay)

    # Started + no score -> execute
    await cycle(reconciler)
    assert reconciler.execute_calls == 1
    state = await reconciler.cache.load(TASK_ID_1)
    assert state.score == VALID_SCORE
    assert state.files == RESULT_FILES
    assert state.execution_dtype is None

    # Started + valid score -> submit
    await cycle(reconciler)
    assert relay.calls["submit_task_score"] == 1
    assert relay.submitted_execution_dtypes == [None]
    assert relay.statuses[TASK_ID_1] == models.InferenceTaskStatus.ScoreReady

    # ScoreReady -> no action
    await cycle(reconciler)
    assert relay.calls["submit_task_score"] == 1
    assert relay.calls["upload_task_result"] == 0

    # Validated + no marker -> upload
    relay.statuses[TASK_ID_1] = models.InferenceTaskStatus.Validated
    await cycle(reconciler)
    assert relay.calls["upload_task_result"] == 1
    state = await reconciler.cache.load(TASK_ID_1)
    assert state.result_uploaded

    # EndSuccess -> close locally
    await cycle(reconciler)
    state = await reconciler.cache.load(TASK_ID_1)
    assert state.status == models.InferenceTaskStatus.EndSuccess

    assert relay.calls["get_task"] == 1
    # A closed task produces no further actions
    get_task_calls = relay.calls["get_task"]
    await cycle(reconciler)
    assert relay.calls["get_task"] == get_task_calls
    assert reconciler.execute_calls == 1
    assert relay.calls["report_task_error"] == 0


async def test_execution_dtype_is_persisted_and_submitted():
    relay = FakeRelay()
    relay.pointer = TASK_ID_1
    relay.statuses[TASK_ID_1] = models.InferenceTaskStatus.Started
    reconciler = make_reconciler(
        relay, worker_result=(RESULT_FILES, VALID_SCORE, None, "bfloat16")
    )

    await cycle(reconciler)
    state = await reconciler.cache.load(TASK_ID_1)
    assert state.execution_dtype == "bfloat16"

    await cycle(reconciler)
    assert relay.submitted_execution_dtypes == ["bfloat16"]


async def test_execution_error_closes_task_silently():
    relay = FakeRelay()
    relay.pointer = TASK_ID_1
    relay.statuses[TASK_ID_1] = models.InferenceTaskStatus.Started
    reconciler = make_reconciler(relay, worker_result=TaskExecutionError("boom"))

    await cycle(reconciler)
    assert reconciler.execute_calls == 1

    # Started + execution error -> close locally, no error report
    await cycle(reconciler)
    state = await reconciler.cache.load(TASK_ID_1)
    assert state.status == models.InferenceTaskStatus.EndAborted
    assert relay.calls["report_task_error"] == 0
    assert relay.calls["submit_task_score"] == 0

    # No further actions in later cycles, and no re-execution
    get_task_calls = relay.calls["get_task"]
    await cycle(reconciler)
    await cycle(reconciler)
    assert relay.calls["get_task"] == get_task_calls
    assert reconciler.execute_calls == 1


async def test_worker_traceback_is_preserved_in_diagnostic():
    relay = FakeRelay()
    relay.pointer = TASK_ID_1
    relay.statuses[TASK_ID_1] = models.InferenceTaskStatus.Started
    worker_traceback = "Traceback (most recent call last):\nworker.py:1\nCUDA error"
    reconciler = make_reconciler(
        relay, worker_result=TaskExecutionError(worker_traceback, gpu_count=2)
    )
    reporter = FakeErrorReporter()
    reconciler.error_reporter = reporter

    await cycle(reconciler)

    assert reporter.reports[0]["error_type"] == "TaskExecutionError"
    assert reporter.reports[0]["stack_trace"] == worker_traceback
    assert reporter.reports[0]["gpu_count"] == 2
    assert relay.calls["report_task_error"] == 0


async def test_download_worker_traceback_and_server_chain_are_preserved():
    relay = FakeRelay()
    relay.pointer = TASK_ID_1
    relay.statuses[TASK_ID_1] = models.InferenceTaskStatus.Started
    worker_traceback = (
        "Traceback (most recent call last):\n"
        '  File "download.py", line 7\n'
        "RuntimeError: download failed"
    )
    error = TaskExecutionError("Task auxiliary model download failed")
    error.__cause__ = TaskDownloadError(worker_traceback)
    reconciler = make_reconciler(relay, worker_result=error)
    reporter = FakeErrorReporter()
    reconciler.error_reporter = reporter

    await cycle(reconciler)

    report = reporter.reports[0]
    assert report["error_type"] == "TaskDownloadError"
    assert report["stack_trace"].startswith(worker_traceback)
    assert "Server exception chain:" in report["stack_trace"]
    assert "Task auxiliary model download failed" in report["stack_trace"]


async def test_reasoned_cancellation_reports_timeout_context():
    relay = FakeRelay()
    relay.pointer = TASK_ID_1
    relay.statuses[TASK_ID_1] = models.InferenceTaskStatus.Started
    cancellation = TaskCancellation(
        cancellation_type=TaskCancellationType.WORKER_TASK_TIMEOUT,
        initiated_by="worker_manager.watchdog",
        reason="deadline reached",
        worker_role="inference",
        worker_id=7,
        phase=TaskPhase.SENT,
        task_id=TASK_ID_1.hex(),
        deadline=time.time() - 1,
        cancelled_at=time.time(),
    )
    reconciler = make_reconciler(relay, worker_result=TaskCancelled(cancellation))
    reporter = FakeErrorReporter()
    reconciler.error_reporter = reporter

    await cycle(reconciler)

    report = reporter.reports[0]
    assert report["error_type"] == "WorkerTaskTimeout"
    assert report["gpu_count"] == 0
    assert "Task phase: sent" in report["stack_trace"]
    assert "No Worker result was received" in report["stack_trace"]


async def test_runner_sync_cancellation_is_not_reported():
    relay = FakeRelay()
    relay.pointer = TASK_ID_1
    relay.statuses[TASK_ID_1] = models.InferenceTaskStatus.Started
    cancellation = TaskCancellation(
        cancellation_type=TaskCancellationType.RUNNER_VERSION_SYNC,
        initiated_by="node_manager",
        reason="runner version synchronization",
        worker_role="download",
        worker_id=3,
        phase=TaskPhase.SENT,
        task_id=TASK_ID_1.hex(),
        deadline=time.time() + 30,
        cancelled_at=time.time(),
    )
    reconciler = make_reconciler(relay, worker_result=TaskCancelled(cancellation))
    reporter = FakeErrorReporter()
    reconciler.error_reporter = reporter

    await cycle(reconciler)

    assert reporter.reports == []


async def test_download_restart_cancellation_reports_worker_restarted():
    relay = FakeRelay()
    relay.pointer = TASK_ID_1
    relay.statuses[TASK_ID_1] = models.InferenceTaskStatus.Started
    cancellation = TaskCancellation(
        cancellation_type=TaskCancellationType.WORKER_RESTARTED,
        initiated_by="worker_manager.restart",
        reason="download worker health recovery",
        worker_role="download",
        worker_id=4,
        phase=TaskPhase.SENT,
        task_id=f"{TASK_ID_1.hex()}:aux:0",
        deadline=time.time() + 30,
        cancelled_at=time.time(),
    )
    error = TaskExecutionError("Task auxiliary model download failed")
    error.__cause__ = TaskCancelled(cancellation)
    reconciler = make_reconciler(relay, worker_result=error)
    reporter = FakeErrorReporter()
    reconciler.error_reporter = reporter

    await cycle(reconciler)

    report = reporter.reports[0]
    assert report["error_type"] == "WorkerRestarted"
    assert "Cancellation type: worker_restarted" in report["stack_trace"]
    assert "Worker role: download" in report["stack_trace"]


async def test_auxiliary_models_download_before_inference(monkeypatch):
    relay = FakeRelay()
    reconciler = make_reconciler(relay)
    manager = FakeDownloadManager()
    monkeypatch.setattr(
        reconciler_module, "get_worker_manager", lambda role: manager
    )
    task = make_relay_task(TASK_ID_1, models.InferenceTaskStatus.Started)
    task.model_ids = [
        "base:crynux-network/sdxl",
        "lora:crynux-network/style",
        "controlnet:lllyasviel/canny",
        "component:transformer:abenzerps/qwen-image-2.1-uncensored-quantized",
    ]
    deadline = task.start_time.timestamp() + task.timeout

    await reconciler._download_auxiliary_models(
        TASK_ID_1.hex(), task, deadline
    )

    assert len(manager.calls) == 2
    assert [
        call[0].task.model.type for call in manager.calls
    ] == ["lora", "controlnet"]
    assert all(call[1] == deadline for call in manager.calls)


async def test_component_model_ids_skip_auxiliary_download(monkeypatch):
    relay = FakeRelay()
    reconciler = make_reconciler(relay)
    manager = FakeDownloadManager()
    monkeypatch.setattr(
        reconciler_module, "get_worker_manager", lambda role: manager
    )
    task = make_relay_task(TASK_ID_1, models.InferenceTaskStatus.Started)
    task.model_ids = [
        "base:qwen/qwen-image-2.1",
        "component:transformer:abenzerps/qwen-image-2.1-uncensored-quantized",
    ]

    await reconciler._download_auxiliary_models(
        TASK_ID_1.hex(), task, time.time() + 60
    )

    assert manager.calls == []


async def test_auxiliary_download_failure_skips_inference(monkeypatch, tmp_path):
    relay = FakeRelay()
    reconciler = TaskReconciler(
        relay=relay,
        state_cache=MemoryInferenceTaskStateCache(),
        config=SimpleNamespace(
            task_config=SimpleNamespace(output_dir=str(tmp_path))
        ),
    )
    manager = FakeDownloadManager(TaskDownloadError("network error"))
    monkeypatch.setattr(
        reconciler_module, "get_worker_manager", lambda role: manager
    )
    inference_started = False

    async def fake_run_inference_task(**kwargs):
        nonlocal inference_started
        inference_started = True

    monkeypatch.setattr(
        reconciler_module, "run_inference_task", fake_run_inference_task
    )
    task = make_relay_task(TASK_ID_1, models.InferenceTaskStatus.Started)
    task.model_ids = ["base:crynux-network/sdxl", "lora:crynux-network/style"]
    state = models.InferenceTaskState(
        task_id_commitment=TASK_ID_1,
        timeout=0,
        status=models.InferenceTaskStatus.Started,
        task_type=models.TaskType.SD,
    )

    with pytest.raises(TaskExecutionError):
        await reconciler._run_task_on_worker(state, task, time.time() + 60)
    assert not inference_started


async def test_expired_auxiliary_download_deadline_skips_worker(monkeypatch):
    relay = FakeRelay()
    reconciler = make_reconciler(relay)
    manager = FakeDownloadManager()
    monkeypatch.setattr(
        reconciler_module, "get_worker_manager", lambda role: manager
    )
    task = make_relay_task(TASK_ID_1, models.InferenceTaskStatus.Started)
    task.model_ids = ["base:crynux-network/sdxl", "lora:crynux-network/style"]

    with pytest.raises(TaskExecutionError):
        await reconciler._download_auxiliary_models(
            TASK_ID_1.hex(), task, time.time() - 1
        )
    assert manager.calls == []


async def test_invalid_auxiliary_model_id_is_execution_error(monkeypatch):
    relay = FakeRelay()
    reconciler = make_reconciler(relay)
    manager = FakeDownloadManager()
    monkeypatch.setattr(
        reconciler_module, "get_worker_manager", lambda role: manager
    )
    task = make_relay_task(TASK_ID_1, models.InferenceTaskStatus.Started)
    task.model_ids = ["base:crynux-network/sdxl", "unsupported:model"]

    with pytest.raises(TaskExecutionError):
        await reconciler._download_auxiliary_models(
            TASK_ID_1.hex(), task, time.time() + 60
        )
    assert manager.calls == []


async def test_cancelled_execution_closes_task_silently():
    relay = FakeRelay()
    relay.pointer = TASK_ID_1
    relay.statuses[TASK_ID_1] = models.InferenceTaskStatus.Started
    reconciler = make_reconciler(relay, worker_result=TaskCancelled)

    await cycle(reconciler)
    await cycle(reconciler)

    state = await reconciler.cache.load(TASK_ID_1)
    assert state.status == models.InferenceTaskStatus.EndAborted
    assert reconciler.execute_calls == 1
    assert relay.calls["report_task_error"] == 0


async def test_invalid_task_reports_error():
    relay = FakeRelay()
    relay.pointer = TASK_ID_1
    relay.statuses[TASK_ID_1] = models.InferenceTaskStatus.Started
    reconciler = make_reconciler(
        relay,
        worker_result=TaskInvalid(
            "traceback",
            protocol_message="The selected pipeline does not support strength",
        ),
    )

    await cycle(reconciler)
    assert reconciler.execute_calls == 1

    # Started + TaskInvalid outcome -> report the task error
    await cycle(reconciler)
    assert relay.calls["report_task_error"] == 1
    assert relay.last_error_message == (
        "The selected pipeline does not support strength"
    )
    assert relay.calls["submit_task_score"] == 0
    assert relay.statuses[TASK_ID_1] == models.InferenceTaskStatus.ErrorReported

    # ErrorReported observed -> close locally
    await cycle(reconciler)
    state = await reconciler.cache.load(TASK_ID_1)
    assert state.status == models.InferenceTaskStatus.ErrorReported


async def test_submit_transport_failure_rederives_submit():
    relay = FakeRelay()
    relay.pointer = TASK_ID_1
    relay.statuses[TASK_ID_1] = models.InferenceTaskStatus.Started
    reconciler = make_reconciler(relay)

    await cycle(reconciler)

    # The submit request fails in transport without being applied
    relay.fail_next("submit_task_score", httpx.ConnectError("connection failed"))
    await cycle(reconciler)
    assert relay.calls["submit_task_score"] == 1
    assert relay.statuses[TASK_ID_1] == models.InferenceTaskStatus.Started

    # The next cycle re-derives the submit from fresh state
    await cycle(reconciler)
    assert relay.calls["submit_task_score"] == 2
    assert relay.statuses[TASK_ID_1] == models.InferenceTaskStatus.ScoreReady


async def test_submit_applied_but_response_lost_converges():
    relay = FakeRelay()
    relay.pointer = TASK_ID_1
    relay.statuses[TASK_ID_1] = models.InferenceTaskStatus.Started
    relay.apply_before_error = True
    reconciler = make_reconciler(relay)

    await cycle(reconciler)

    # The submit is applied on the relay but the response is lost
    relay.fail_next("submit_task_score", httpx.ReadError("response lost"))
    await cycle(reconciler)
    assert relay.calls["submit_task_score"] == 1
    assert relay.statuses[TASK_ID_1] == models.InferenceTaskStatus.ScoreReady

    # The next cycle observes ScoreReady and does not resubmit
    await cycle(reconciler)
    assert relay.calls["submit_task_score"] == 1


async def test_duplicate_write_rejection_converges():
    relay = FakeRelay()
    relay.pointer = TASK_ID_1
    relay.statuses[TASK_ID_1] = models.InferenceTaskStatus.Started
    relay.apply_before_error = True
    reconciler = make_reconciler(relay)

    await cycle(reconciler)

    # Submit applied, then the duplicate is rejected with 4xx: the fresh
    # status already shows ScoreReady, so the loop proceeds
    relay.fail_next(
        "submit_task_score", RelayError(400, "submitTaskScore", "Illegal task state")
    )
    await cycle(reconciler)
    assert relay.statuses[TASK_ID_1] == models.InferenceTaskStatus.ScoreReady
    await cycle(reconciler)
    assert relay.calls["submit_task_score"] == 1

    # Upload applied, then the duplicate is rejected with 4xx: the fresh
    # status already shows EndSuccess, so the task is closed
    relay.statuses[TASK_ID_1] = models.InferenceTaskStatus.Validated
    relay.fail_next(
        "upload_task_result", RelayError(400, "uploadTaskResult", "Illegal task state")
    )
    await cycle(reconciler)
    assert relay.statuses[TASK_ID_1] == models.InferenceTaskStatus.EndSuccess
    await cycle(reconciler)
    state = await reconciler.cache.load(TASK_ID_1)
    assert state.status == models.InferenceTaskStatus.EndSuccess
    assert relay.calls["upload_task_result"] == 1


async def test_pointer_moves_to_new_task():
    relay = FakeRelay()
    relay.pointer = TASK_ID_1
    relay.statuses[TASK_ID_1] = models.InferenceTaskStatus.Started
    reconciler = make_reconciler(relay)

    await cycle(reconciler)
    assert reconciler.execute_calls == 1

    # The old task ends on the relay and the pointer moves to a new task
    relay.statuses[TASK_ID_1] = models.InferenceTaskStatus.EndSuccess
    relay.statuses[TASK_ID_2] = models.InferenceTaskStatus.Started
    relay.pointer = TASK_ID_2
    get_task_calls = relay.calls["get_task"]

    await cycle(reconciler)
    assert relay.calls["get_task_status"] == 1
    assert relay.calls["get_task"] == get_task_calls + 1
    state1 = await reconciler.cache.load(TASK_ID_1)
    assert state1.status == models.InferenceTaskStatus.EndSuccess
    # The new task is picked up in the same cycle
    assert reconciler.execute_calls == 2


async def test_pointer_cleared_closes_old_task():
    relay = FakeRelay()
    relay.pointer = TASK_ID_1
    relay.statuses[TASK_ID_1] = models.InferenceTaskStatus.Started
    reconciler = make_reconciler(relay)

    await cycle(reconciler)

    relay.statuses[TASK_ID_1] = models.InferenceTaskStatus.EndAborted
    relay.pointer = None
    get_task_calls = relay.calls["get_task"]

    await cycle(reconciler)
    assert relay.calls["get_task"] == get_task_calls
    state = await reconciler.cache.load(TASK_ID_1)
    assert state.status == models.InferenceTaskStatus.EndAborted

    # Subsequent empty-pointer cycles derive no action
    await cycle(reconciler)
    await cycle(reconciler)
    assert relay.calls["get_task"] == get_task_calls


async def test_task_not_found_closes_task_as_aborted():
    relay = FakeRelay()
    relay.pointer = TASK_ID_1
    relay.statuses[TASK_ID_1] = models.InferenceTaskStatus.Started
    relay.fail_next("get_task", RelayError(400, "getTask", TASK_NOT_FOUND_MSG))
    reconciler = make_reconciler(relay)

    await cycle(reconciler)
    state = await reconciler.cache.load(TASK_ID_1)
    assert state.status == models.InferenceTaskStatus.EndAborted
    assert reconciler.execute_calls == 0


async def test_poll_failure_derives_no_action():
    relay = FakeRelay()
    relay.pointer = TASK_ID_1
    relay.statuses[TASK_ID_1] = models.InferenceTaskStatus.Started
    reconciler = make_reconciler(relay)

    relay.fail_next("node_get_current_task", httpx.ConnectError("connection failed"))
    await cycle(reconciler)
    assert relay.calls["get_task"] == 0
    assert reconciler.execute_calls == 0

    # The loop continues on the next cycle
    await cycle(reconciler)
    assert reconciler.execute_calls == 1


async def test_run_loop_contains_cycle_exceptions():
    relay = FakeRelay()
    relay.pointer = TASK_ID_1
    relay.statuses[TASK_ID_1] = models.InferenceTaskStatus.Started
    reconciler = make_reconciler(relay)
    reconciler.interval = 0.01

    relay.fail_next("node_get_current_task", RuntimeError("unexpected"))
    relay.fail_next("get_task", httpx.ConnectError("connection failed"))

    async with create_task_group() as tg:
        tg.start_soon(reconciler.run)
        while reconciler.execute_calls == 0:
            await sleep(0.01)
        tg.cancel_scope.cancel()

    assert relay.calls["node_get_current_task"] >= 3
    assert reconciler.execute_calls == 1


async def test_restart_recovery_with_persisted_score_skips_execution():
    relay = FakeRelay()
    relay.pointer = TASK_ID_1
    relay.statuses[TASK_ID_1] = models.InferenceTaskStatus.Started
    cache = MemoryInferenceTaskStateCache()
    await cache.dump(
        models.InferenceTaskState(
            task_id_commitment=TASK_ID_1,
            timeout=0,
            status=models.InferenceTaskStatus.Started,
            task_type=models.TaskType.SD,
            files=RESULT_FILES,
            score=VALID_SCORE,
        )
    )
    reconciler = make_reconciler(relay, cache=cache)

    await cycle(reconciler)
    assert reconciler.execute_calls == 0
    assert relay.calls["submit_task_score"] == 1
    assert relay.calls["get_task"] == 0


async def test_restart_recovery_without_score_reexecutes():
    relay = FakeRelay()
    relay.pointer = TASK_ID_1
    relay.statuses[TASK_ID_1] = models.InferenceTaskStatus.Started
    cache = MemoryInferenceTaskStateCache()
    await cache.dump(
        models.InferenceTaskState(
            task_id_commitment=TASK_ID_1,
            timeout=0,
            status=models.InferenceTaskStatus.Started,
            task_type=models.TaskType.SD,
        )
    )
    reconciler = make_reconciler(relay, cache=cache)

    await cycle(reconciler)
    assert reconciler.execute_calls == 1


async def test_startup_latest_open_closed_when_pointer_empty():
    relay = FakeRelay()
    relay.pointer = None
    relay.statuses[TASK_ID_1] = models.InferenceTaskStatus.EndSuccess
    cache = MemoryInferenceTaskStateCache()
    await cache.dump(
        models.InferenceTaskState(
            task_id_commitment=TASK_ID_1,
            timeout=0,
            status=models.InferenceTaskStatus.Started,
            task_type=models.TaskType.SD,
        )
    )
    reconciler = make_reconciler(relay, cache=cache)

    await cycle(reconciler)
    state = await cache.load(TASK_ID_1)
    assert state.status == models.InferenceTaskStatus.EndSuccess
    assert reconciler._startup_tracked_loaded
    assert reconciler._tracked_task_id is None
    assert relay.calls["get_task_status"] == 1
    assert relay.calls["get_task"] == 0
    assert reconciler.execute_calls == 0


async def test_startup_latest_open_closed_when_pointer_points_elsewhere():
    relay = FakeRelay()
    relay.pointer = TASK_ID_2
    relay.statuses[TASK_ID_1] = models.InferenceTaskStatus.EndAborted
    relay.statuses[TASK_ID_2] = models.InferenceTaskStatus.Started
    cache = MemoryInferenceTaskStateCache()
    await cache.dump(
        models.InferenceTaskState(
            task_id_commitment=TASK_ID_1,
            timeout=0,
            status=models.InferenceTaskStatus.Started,
            task_type=models.TaskType.SD,
        )
    )
    reconciler = make_reconciler(relay, cache=cache)

    await cycle(reconciler)
    previous = await cache.load(TASK_ID_1)
    assert previous.status == models.InferenceTaskStatus.EndAborted
    assert reconciler.execute_calls == 1
    assert relay.calls["get_task_status"] == 1
    assert relay.calls["get_task"] == 1
    current = await cache.load(TASK_ID_2)
    assert current.status == models.InferenceTaskStatus.Started
    assert current.score == VALID_SCORE
    assert reconciler._tracked_task_id == TASK_ID_2
    assert reconciler.current_task_id == TASK_ID_2


async def test_startup_seed_deferred_until_pointer_succeeds():
    relay = FakeRelay()
    relay.pointer = None
    relay.statuses[TASK_ID_1] = models.InferenceTaskStatus.EndAborted
    cache = MemoryInferenceTaskStateCache()
    await cache.dump(
        models.InferenceTaskState(
            task_id_commitment=TASK_ID_1,
            timeout=0,
            status=models.InferenceTaskStatus.Started,
            task_type=models.TaskType.SD,
        )
    )
    reconciler = make_reconciler(relay, cache=cache)
    relay.fail_next(
        "node_get_current_task",
        RelayError(500, "nodeGetCurrentTask", "temporary"),
    )

    await cycle(reconciler)
    assert not reconciler._startup_tracked_loaded
    assert not reconciler.current_task_synced
    state = await cache.load(TASK_ID_1)
    assert state.status == models.InferenceTaskStatus.Started

    await cycle(reconciler)
    assert reconciler._startup_tracked_loaded
    assert reconciler.current_task_synced
    assert reconciler.current_task_id is None
    assert reconciler._tracked_task_id is None
    assert relay.calls["get_task_status"] == 1
    assert relay.calls["get_task"] == 0
    state = await cache.load(TASK_ID_1)
    assert state.status == models.InferenceTaskStatus.EndAborted


async def test_startup_same_pointer_resumes_current_task():
    relay = FakeRelay()
    relay.pointer = TASK_ID_1
    relay.statuses[TASK_ID_1] = models.InferenceTaskStatus.Started
    cache = MemoryInferenceTaskStateCache()
    await cache.dump(
        models.InferenceTaskState(
            task_id_commitment=TASK_ID_1,
            timeout=0,
            status=models.InferenceTaskStatus.Started,
            task_type=models.TaskType.SD,
        )
    )
    reconciler = make_reconciler(relay, cache=cache)

    await cycle(reconciler)
    assert reconciler._startup_tracked_loaded
    assert reconciler.execute_calls == 1
    assert relay.calls["get_task"] == 1
    state = await cache.load(TASK_ID_1)
    assert state.status == models.InferenceTaskStatus.Started
    assert state.score == VALID_SCORE


async def test_startup_closed_latest_does_not_seed_tracked():
    relay = FakeRelay()
    relay.pointer = None
    cache = MemoryInferenceTaskStateCache()
    await cache.dump(
        models.InferenceTaskState(
            task_id_commitment=TASK_ID_1,
            timeout=0,
            status=models.InferenceTaskStatus.EndSuccess,
            task_type=models.TaskType.SD,
        )
    )
    reconciler = make_reconciler(relay, cache=cache)

    await cycle(reconciler)
    assert reconciler._startup_tracked_loaded
    assert reconciler._tracked_task_id is None
    assert relay.calls["get_task"] == 0
    state = await cache.load(TASK_ID_1)
    assert state.status == models.InferenceTaskStatus.EndSuccess


@pytest.mark.parametrize("pointer", [None, TASK_ID_1, TASK_ID_2])
async def test_invalidated_result_uploaded_once(pointer, tmp_path):
    relay = FakeRelay()
    relay.pointer = TASK_ID_1
    relay.statuses[TASK_ID_1] = models.InferenceTaskStatus.Started
    result = tmp_path / "output" / "0.png"
    result.parent.mkdir()
    result.write_bytes(b"result")
    checkpoint = str(tmp_path / "checkpoint")
    reconciler = make_reconciler(
        relay, worker_result=([str(result)], VALID_SCORE, checkpoint, None)
    )
    await reconciler._reconcile_once()
    await reconciler._reconcile_once()
    assert relay.statuses[TASK_ID_1] == models.InferenceTaskStatus.ScoreReady

    relay.statuses[TASK_ID_1] = models.InferenceTaskStatus.EndInvalidated
    relay.statuses[TASK_ID_2] = models.InferenceTaskStatus.Started
    relay.pointer = pointer
    await reconciler._reconcile_once()
    state = await reconciler.cache.load(TASK_ID_1)
    assert state.status == models.InferenceTaskStatus.EndInvalidated
    assert state.result_uploaded and reconciler._is_closed(state)
    assert result.read_bytes() == b"result"
    assert relay.calls["get_task"] == 1
    if pointer == TASK_ID_2:
        # The next assignment expired while the evidence was uploading.
        relay.pointer = None
    await reconciler._reconcile_once()
    assert not await reconciler.cache.has(TASK_ID_2)
    assert relay.upload_attempts == [(TASK_ID_1, [str(result)], checkpoint)]


@pytest.mark.parametrize(
    "error",
    [
        httpx.ConnectError("offline"),
        httpx.ReadError("response lost"),
        FileNotFoundError("missing output"),
        RelayError(400, "uploadTaskResult", "Wrong result files uploaded"),
    ],
)
async def test_invalidated_upload_failure_does_not_retry(error):
    relay = FakeRelay()
    relay.pointer = TASK_ID_1
    relay.statuses[TASK_ID_1] = models.InferenceTaskStatus.Started
    reconciler = make_reconciler(relay)
    for _ in range(3):
        await reconciler._reconcile_once()

    relay.pointer = TASK_ID_2
    relay.statuses[TASK_ID_1] = models.InferenceTaskStatus.EndInvalidated
    relay.statuses[TASK_ID_2] = models.InferenceTaskStatus.Started
    relay.fail_next("upload_task_result", error)
    await reconciler._reconcile_once()
    state = await reconciler.cache.load(TASK_ID_1)
    assert state.status == models.InferenceTaskStatus.EndInvalidated
    assert reconciler._is_closed(state) and not state.result_uploaded
    assert not await reconciler.cache.has(TASK_ID_2)

    restarted = make_reconciler(relay, cache=reconciler.cache)
    await restarted._reconcile_once()
    assert restarted._tracked_task_id == TASK_ID_2
    assert restarted.execute_calls == 1
    assert relay.upload_attempts == [(TASK_ID_1, RESULT_FILES, None)]


@pytest.mark.parametrize(
    "status",
    [models.InferenceTaskStatus.Validated, models.InferenceTaskStatus.GroupValidated],
)
async def test_required_upload_still_retries(status):
    relay = FakeRelay()
    relay.pointer = TASK_ID_1
    relay.statuses[TASK_ID_1] = models.InferenceTaskStatus.Started
    reconciler = make_reconciler(relay)
    await reconciler._reconcile_once()
    await reconciler._reconcile_once()
    relay.statuses[TASK_ID_1] = status
    relay.fail_next("upload_task_result", httpx.ConnectError("offline"))
    with pytest.raises(httpx.ConnectError):
        await reconciler._reconcile_once()
    await reconciler._reconcile_once()
    assert relay.calls["upload_task_result"] == 2
    assert (await reconciler.cache.load(TASK_ID_1)).result_uploaded


async def test_invalidated_upload_timeout_releases_next_task(monkeypatch):
    relay = FakeRelay()
    relay.pointer = TASK_ID_1
    relay.statuses[TASK_ID_1] = models.InferenceTaskStatus.Started
    reconciler = make_reconciler(relay)
    for _ in range(3):
        await reconciler._reconcile_once()

    async def stalled_upload(task_id, files, checkpoint):
        relay.upload_attempts.append((task_id, files, checkpoint))
        await sleep(1)
        pytest.fail("Optional upload was not cancelled")

    monkeypatch.setattr(reconciler_module, "INVALIDATED_UPLOAD_TIMEOUT", 0.02)
    monkeypatch.setattr(relay, "upload_task_result", stalled_upload)
    relay.statuses[TASK_ID_1] = models.InferenceTaskStatus.EndInvalidated
    relay.pointer = TASK_ID_2
    relay.statuses[TASK_ID_2] = models.InferenceTaskStatus.Started
    await reconciler._reconcile_once()
    state = await reconciler.cache.load(TASK_ID_1)
    assert reconciler._is_closed(state) and not state.result_uploaded
    await reconciler._reconcile_once()
    assert reconciler._tracked_task_id == TASK_ID_2
    assert reconciler.execute_calls == 2
    assert len(relay.upload_attempts) == 1


async def test_interruption_during_invalidated_upload_skips_diagnostic(monkeypatch):
    relay = FakeRelay()
    relay.pointer = TASK_ID_1
    relay.statuses[TASK_ID_1] = models.InferenceTaskStatus.Started
    reconciler = make_reconciler(relay)
    reporter = FakeErrorReporter()
    reconciler.error_reporter = reporter
    for _ in range(3):
        await reconciler._reconcile_once()

    async def interrupted_upload(task_id, files, checkpoint):
        relay.upload_attempts.append((task_id, files, checkpoint))
        group.cancel_scope.cancel()
        await sleep(0)

    monkeypatch.setattr(relay, "upload_task_result", interrupted_upload)
    relay.statuses[TASK_ID_1] = models.InferenceTaskStatus.EndInvalidated
    relay.pointer = None
    async with create_task_group() as group:
        group.start_soon(reconciler._reconcile_once)
    await reconciler.report_internal_interruption("TaskSystem failed")
    await reconciler._reconcile_once()
    assert len(relay.upload_attempts) == 1
    assert relay.calls["get_task"] == 1
    assert not reporter.reports


async def test_interruption_during_open_task_still_reports():
    relay = FakeRelay()
    relay.pointer = TASK_ID_1
    relay.statuses[TASK_ID_1] = models.InferenceTaskStatus.Started
    reconciler = make_reconciler(relay)
    reporter = FakeErrorReporter()
    reconciler.error_reporter = reporter
    relay.fail_next("get_task", httpx.ConnectError("offline"))
    with pytest.raises(httpx.ConnectError):
        await reconciler._reconcile_once()
    await reconciler.report_internal_interruption("TaskSystem failed")
    assert len(reporter.reports) == 1
    assert reporter.reports[0]["error_type"] == "NodeTaskExecutionInterrupted"


async def test_invalidated_error_report_has_no_result_to_upload():
    relay = FakeRelay()
    relay.pointer = TASK_ID_1
    relay.statuses[TASK_ID_1] = models.InferenceTaskStatus.Started
    reconciler = make_reconciler(relay, worker_result=TaskInvalid("invalid"))
    await reconciler._reconcile_once()
    await reconciler._reconcile_once()
    assert relay.statuses[TASK_ID_1] == models.InferenceTaskStatus.ErrorReported
    relay.pointer = None
    relay.statuses[TASK_ID_1] = models.InferenceTaskStatus.EndInvalidated
    await reconciler._reconcile_once()
    state = await reconciler.cache.load(TASK_ID_1)
    assert not relay.upload_attempts and not state.result_uploaded
    assert reconciler._is_closed(state)


async def test_departed_close_failure_retries_before_current():
    relay = FakeRelay()
    relay.pointer = TASK_ID_2
    relay.statuses[TASK_ID_1] = models.InferenceTaskStatus.EndSuccess
    relay.statuses[TASK_ID_2] = models.InferenceTaskStatus.Started
    cache = MemoryInferenceTaskStateCache()
    await cache.dump(
        models.InferenceTaskState(
            task_id_commitment=TASK_ID_1,
            timeout=0,
            status=models.InferenceTaskStatus.Started,
            task_type=models.TaskType.SD,
        )
    )
    reconciler = make_reconciler(relay, cache=cache)
    relay.fail_next(
        "get_task_status",
        RelayError(500, "getTask", "temporary"),
    )

    await cycle(reconciler)
    assert reconciler.current_task_synced
    assert reconciler.current_task_id == TASK_ID_2
    assert reconciler._tracked_task_id == TASK_ID_1
    assert reconciler.execute_calls == 0
    state = await cache.load(TASK_ID_1)
    assert state.status == models.InferenceTaskStatus.Started

    await cycle(reconciler)
    previous = await cache.load(TASK_ID_1)
    assert previous.status == models.InferenceTaskStatus.EndSuccess
    assert reconciler._tracked_task_id == TASK_ID_2
    assert reconciler.execute_calls == 1
    current = await cache.load(TASK_ID_2)
    assert current.score == VALID_SCORE


async def test_current_task_view_synced_empty_pointer():
    relay = FakeRelay()
    relay.pointer = None
    reconciler = make_reconciler(relay)

    assert not reconciler.current_task_synced
    assert reconciler.current_task_id is None

    await cycle(reconciler)
    assert reconciler.current_task_synced
    assert reconciler.current_task_id is None


async def test_current_task_view_synced_non_empty_pointer():
    relay = FakeRelay()
    relay.pointer = TASK_ID_1
    relay.statuses[TASK_ID_1] = models.InferenceTaskStatus.Started
    reconciler = make_reconciler(relay)

    await cycle(reconciler)
    assert reconciler.current_task_synced
    assert reconciler.current_task_id == TASK_ID_1


async def test_current_task_view_unsynced_after_pointer_failure():
    relay = FakeRelay()
    relay.pointer = TASK_ID_1
    relay.statuses[TASK_ID_1] = models.InferenceTaskStatus.Started
    reconciler = make_reconciler(relay)

    await cycle(reconciler)
    assert reconciler.current_task_synced
    assert reconciler.current_task_id == TASK_ID_1

    relay.fail_next(
        "node_get_current_task",
        RelayError(500, "nodeGetCurrentTask", "temporary"),
    )
    await cycle(reconciler)
    assert not reconciler.current_task_synced
    assert reconciler.current_task_id == TASK_ID_1

    await cycle(reconciler)
    assert reconciler.current_task_synced
    assert reconciler.current_task_id == TASK_ID_1


def _write_test_h264_mp4(
    mp4_path,
    *,
    num_frames: int = 17,
    width: int = 96,
    height: int = 64,
    with_audio: bool = False,
) -> None:
    import fractions
    import math
    import struct
    import av
    from PIL import Image

    with av.open(str(mp4_path), mode="w", format="mp4") as container:
        v_stream = container.add_stream("libx264", rate=fractions.Fraction(24, 1))
        v_stream.width = width
        v_stream.height = height
        v_stream.pix_fmt = "yuv420p"
        v_stream.options = {"crf": "18", "preset": "medium", "threads": "1"}

        a_stream = None
        if with_audio:
            a_stream = container.add_stream("aac", rate=24000)
            a_stream.layout = "stereo"
            a_stream.bit_rate = 192000

        for idx in range(num_frames):
            img = Image.frombytes(
                "RGB",
                (width, height),
                bytes(
                    val
                    for y in range(height)
                    for x in range(width)
                    for val in (
                        (x * 2 + idx * 9) % 256,
                        (y * 3 + idx * 5) % 256,
                        ((x + y) + idx * 11) % 256,
                    )
                ),
            )
            vf = av.VideoFrame.from_image(img).reformat(format="yuv420p")
            for packet in v_stream.encode(vf):
                container.mux(packet)
        for packet in v_stream.encode(None):
            container.mux(packet)

        if a_stream is not None:
            samples = 24000
            af = av.AudioFrame(format="fltp", layout="stereo", samples=samples)
            af.sample_rate = 24000
            af.pts = 0
            left = bytes().join(
                struct.pack("<f", 0.5 * math.sin(2.0 * math.pi * 440.0 * (i / 24000.0)))
                for i in range(samples)
            )
            right = bytes().join(
                struct.pack("<f", 0.4 * math.cos(2.0 * math.pi * 880.0 * (i / 24000.0)))
                for i in range(samples)
            )
            af.planes[0].update(left)
            af.planes[1].update(right)
            for packet in a_stream.encode(af):
                container.mux(packet)
            for packet in a_stream.encode(None):
                container.mux(packet)


def test_imhash_video_golden_vectors_match_relay():
    import math
    import struct
    import imhash
    from crynux_server.task import utils as task_utils

    assert task_utils.sampled_video_frame_indices(1) == [0]
    assert task_utils.sampled_video_frame_indices(5) == [0, 1, 2, 3, 4]
    assert task_utils.sampled_video_frame_indices(81) == [0, 11, 22, 34, 45, 57, 68, 80]
    assert task_utils.sampled_video_frame_indices(121) == [
        0,
        17,
        34,
        51,
        68,
        85,
        102,
        120,
    ]

    height, width = 48, 64
    luma = bytes((x * 3 + y * 5) % 256 for y in range(height) for x in range(width))
    luma_hash = imhash.getVideoFramePHash(luma, width, height)
    assert luma_hash.hex() == "c097384b5a770de9"

    sample_count = 24000
    stereo_pcm = bytearray()
    for i in range(sample_count):
        tm = i / float(sample_count)
        val = 0.6 * math.sin(2.0 * math.pi * (220.0 * tm + 400.0 * tm * tm))
        stereo_pcm.extend(struct.pack("<dd", val + 0.125, val - 0.125))
    audio_hash = imhash.getVideoAudioPHash(bytes(stereo_pcm), 2)
    assert audio_hash.hex() == "703f073a97dd8087"


@pytest.mark.anyio
async def test_run_inference_task_video_hashes_mp4_locally(
    tmp_path, monkeypatch
):
    from crynux_server.task import utils as task_utils

    silent_dir = tmp_path / "silent"
    silent_dir.mkdir()
    silent_mp4 = silent_dir / "0.mp4"
    _write_test_h264_mp4(silent_mp4, with_audio=False)

    av_dir = tmp_path / "av"
    av_dir.mkdir()
    av_mp4 = av_dir / "0.mp4"
    _write_test_h264_mp4(av_mp4, with_audio=True)

    class DummyTaskResult:
        def done(self):
            return True

        async def get(self):
            return models.SuccessResult(
                status="success",
                execution_dtype="bfloat16",
                model_cache_hash="a" * 64,
            )

    class DummyWorkerManager:
        async def send_task(self, task_input, deadline=None):
            assert task_input.task.task_type == models.TaskType.VIDEO
            return DummyTaskResult()

    monkeypatch.setattr(
        task_utils, "get_worker_manager", lambda role: DummyWorkerManager()
    )

    files, hashes, checkpoint, dtype, cache_hash = await task_utils.run_inference_task(
        task_id_commitment=TASK_ID_1,
        task_type=models.TaskType.VIDEO,
        models=[],
        task_args="{}",
        task_dir=str(silent_dir),
    )

    assert files == [str(silent_mp4)]
    assert len(hashes) == 1
    assert len(hashes[0]) == 64
    assert task_utils.validate_score(b"".join(hashes))
    assert checkpoint is None
    assert dtype == "bfloat16"
    assert cache_hash == "a" * 64

    av_files, av_hashes, _, _, _ = await task_utils.run_inference_task(
        task_id_commitment=TASK_ID_1,
        task_type=models.TaskType.VIDEO,
        models=[],
        task_args="{}",
        task_dir=str(av_dir),
    )
    assert av_files == [str(av_mp4)]
    assert len(av_hashes) == 1
    assert len(av_hashes[0]) == 72
    assert av_hashes[0][:64] == hashes[0]
    assert task_utils.validate_score(b"".join(av_hashes))


async def test_departed_task_removed_from_relay():
    relay = FakeRelay()
    relay.pointer = TASK_ID_1
    relay.statuses[TASK_ID_1] = models.InferenceTaskStatus.Started
    reconciler = make_reconciler(relay)
    await reconciler._reconcile_once()
    relay.pointer = None
    del relay.statuses[TASK_ID_1]
    await reconciler._reconcile_once()
    state = await reconciler.cache.load(TASK_ID_1)
    assert state.status == models.InferenceTaskStatus.EndAborted
    assert relay.calls["get_task"] == 1


async def test_status_advances_before_details_arrive():
    relay = FakeRelay()
    relay.pointer = TASK_ID_1
    relay.statuses[TASK_ID_1] = models.InferenceTaskStatus.Started

    async def get_task(task_id):
        return make_relay_task(task_id, models.InferenceTaskStatus.EndAborted)

    relay.get_task = get_task
    reconciler = make_reconciler(relay)
    await reconciler._reconcile_once()
    assert reconciler.execute_calls == 0
    state = await reconciler.cache.load(TASK_ID_1)
    assert state.status == models.InferenceTaskStatus.EndAborted
