# Task Lifecycle

This document specifies the business-level lifecycle of an inference task on the node: the condition-to-action rules the reconcile loop applies at each relay task status, and all failure outcomes. The reconcile loop itself, the worker manager, and all non-protocol failure handling are specified in `docs/task-system-design.md`. How the node observes relay state and recovers after a restart is specified in `docs/state-tracking.md`.

## 1) Reconcile Conditions and Actions

Each reconcile cycle derives at most one action from the fresh relay task status and the local task record. The local task record consists of the persisted artifacts (result files, score, checkpoint, optional execution dtype, result-uploaded marker) and the process-local execution outcome of the current worker lifetime.

| Relay status | Local condition | Action |
|--------------|-----------------|--------|
| `Started` / `ParametersUploaded` | no valid score, not yet executed in this worker lifetime | Download the task's non-base, non-component models, then execute inference |
| `Started` / `ParametersUploaded` | execution outcome is `TaskInvalid`, error not yet reported | Report the task error to the relay |
| `Started` / `ParametersUploaded` | execution outcome is `TaskExecutionError` or `TaskCancelled` | Close the task locally (see section 2) |
| `Started` / `ParametersUploaded` | valid score persisted | Submit the score |
| `ScoreReady` | — | None; wait for validation |
| `Validated` / `GroupValidated` | result-uploaded marker not set | Upload the result; set the marker on success |
| `EndSuccess` / `EndGroupSuccess` / `EndGroupRefund` / `EndAborted` | — | Close the task locally |
| `EndInvalidated` | recorded result files and no upload marker | Close locally, retain files and attempt one optional upload of results and checkpoint |
| `EndInvalidated` | upload marker set or no recorded output | Close locally without uploading |
| `ErrorReported` | error report acknowledged | Close the task locally |

Closing a task locally persists its final status. The node retains invalidated result files and deletes result files for other tasks. Later cycles skip closed tasks.

The relay sets the node's current-task pointer in the same transaction that sets the task to `Started`, so the pointer never exposes a `Queued` task to the loop.

### Execution preparation

Before inference, `TaskReconciler` MUST derive every non-base, non-component model from the authoritative `task.model_ids` and download those models sequentially through task-scoped foreground jobs. Identifiers prefixed with `component:` MUST NOT use this path; components are distributed and loaded through `execution_model_files`. The inference worker MUST continue to load every model from the local cache only (`local_files_only`) and MUST NOT download models.

`TaskReconciler` MUST send the authoritative `execution_model_files` of the task record to the inference worker in `InferenceTaskInput.execution_model_files` as exact load constraints, together with `requested_model_cache_hash`. The task arguments MUST remain unchanged.

### Execution outcomes

- **Success**: all required foreground downloads and inference completed. The inference worker writes only the output artifacts (`0.png`, `0.json`, `0.mp4`, or `validation/*.png`) to `output_dir` and MUST NOT return a task score; `crynux_server` computes the score directly from the written on-disk files as specified in `docs/result-scoring.md`. The result files, score, and optional Worker-reported execution dtype MUST be persisted in the local task record before score submission is attempted. Score submission MUST include the execution dtype in both the signed input and request body when the Worker reported it. When an older Worker omits the field, the Node MUST omit it from both the signature and request body so the legacy score request remains unchanged. No code path is allowed to re-invoke the worker for a task whose local record already contains a valid score.
- **`TaskInvalid`**: the loop reports the task error to the relay as specified in `docs/task_error_reporting.md`. Score submission MUST NOT be attempted afterwards. When a later cycle observes `ErrorReported`, it closes the task locally.
- **`TaskExecutionError`**: the loop logs the failure and closes the task locally. This includes foreground download failure, cancellation, and deadline expiry. Inference MUST NOT start after a foreground download failure. The loop MUST NOT report a task error and MUST NOT re-execute. The task remains `Started` on the relay and is aborted by the relay's timeout processor; worker recovery is the worker manager's responsibility and happens independently. A base model absent from the local cache, or a non-base legacy model still absent after its foreground job succeeds, fails with Worker `error_type` `model_not_downloaded` and follows this path.
- **`TaskCancelled`** (the execution future was cancelled by a worker restart): handled exactly like `TaskExecutionError`: log and close locally, without reporting a task error. A cancelled execution MUST NOT trigger another worker restart.
- **Diagnostic capture**: before closing a failed local execution, the reconciler MUST persist diagnostics as specified in `docs/task_error_diagnostic.md`. Diagnostic capture failure MUST NOT change the execution outcome or protocol action.

How failures are classified into `TaskInvalid` and `TaskExecutionError` is specified in `docs/task_error_reporting.md`.

### Foreground download phase

- The reconciler MUST use `task.model_ids` from the current authoritative Relay task record. It MUST select every identifier that does not begin with `base:` or `component:` and MUST preserve their order. Identifiers that begin with `component:` MUST be omitted from foreground download and from the legacy `ModelConfig` list passed to inference.
- The reconciler MUST send one task-scoped `DownloadTaskInput` at a time to the serial download worker and MUST await success before sending the next job.
- Every foreground download job MUST carry the Relay task deadline, calculated as `start_time + timeout`. The inference execution grace period MUST NOT be added to this deadline.
- The server MUST NOT inspect the Hugging Face cache before dispatch. The download worker MUST make the operation idempotent for models already present.
- If the deadline is already expired, the reconciler MUST classify execution as `TaskExecutionError` without dispatching inference. If an enqueued or running foreground download reaches the deadline without a worker-reported result, the download worker manager MUST restart the download worker and cancel the wait. That cancellation MUST become `TaskExecutionError`.
- A foreground download MUST NOT create persistent background download state and MUST NOT report model completion to the Relay.

### One-shot execution

- The node MUST execute the complete foreground-download and inference sequence at most once per worker process lifetime. Local re-execution after a failure is forbidden within one worker lifetime: the failure is deterministic for this node, and the application-side redundancy (bridge repeat tasks) already covers cross-node retries.
- After a node restart the worker process is new, so a recovered non-terminal task without a persisted score is executed again. A recovered task with a persisted score skips execution entirely.

## 2) Convergence Rules

- A failed required request (report error, submit score, upload validated result) advances nothing: the cycle ends with a log entry and the next cycle re-derives the action from fresh state. If the first request was applied and only its response was lost, the next cycle observes the already-applied status (`ErrorReported`, `ScoreReady` or later, or a post-upload status) and proceeds; the rejected duplicate needs no resolution logic.
- `EndInvalidated` is terminal regardless of upload success. Whether observed on the current task or by ID after a pointer change, the node MUST persist closure before attempting the optional upload. The optional upload has a 30-second timeout. Only a confirmed success sets the upload marker. The node MUST log failures and MUST NOT retry after timeout, failure, interruption or restart. After an attempt, poll again before processing the next assignment. A parameter error produces no files and MUST NOT trigger an empty upload.
- A relay response that authoritatively states the task does not exist closes the task locally as `EndAborted`.
- A task closed locally as failed (`TaskExecutionError` / `TaskCancelled` path) stays closed. The relay's current-task pointer still refers to it until the relay-side timeout abort; the loop derives no action for a closed task.

## 3) Task Timeout

The relay is the sole authority for timing out tasks:

- The relay's timeout processor aborts every non-terminal task whose `start_time + timeout` has passed, setting it to `EndAborted` with reason `Timeout`, with retry and race protection on its side. The scan period is a few seconds, so the abort lands shortly after the deadline.
- The node MUST NOT call the relay abort endpoint. The node observes the timeout as a normal status transition to `EndAborted` and closes the task locally like any other terminal status.
- Foreground model downloads MUST use this same deadline. Missing it MUST stop local execution before inference, restart the download worker when the missed deadline belongs to a queued or running download job, and leave the node silent until the Relay timeout closes the task.

Node-issued timeout aborts are a legacy of the old blockchain-based protocol: task dispatching lived on chain, no on-chain timer could end a timed-out task, so the abort had to be triggered by the node. The current relay owns the timeout clock, which makes a node-issued abort redundant — by the time a node-side timeout could fire, the relay has already aborted the task.

If the relay is unreachable, the loop derives no actions (a failed poll ends the cycle), so an unreachable relay can never cause a protocol action based on stale state. The task converges when connectivity returns and a fresh poll observes the relay's authoritative status.

## 4) The `ParametersUploaded` Status

`ParametersUploaded` is a legacy relay status from the old blockchain-based protocol, where a task was first created on chain (becoming `Started`) and its parameters were uploaded to the relay in a separate later step. In the current protocol, the task creator uploads the task parameters in the task creation request itself, and the relay dispatcher moves the task directly from `Queued` to `Started`. The current relay never sets a task to `ParametersUploaded`; the status remains defined in the relay API schema only.

Consequently, `Started` guarantees that the task parameters are available on the relay, and execution MUST begin on `Started`. The node treats an observed `ParametersUploaded` status identically to `Started` for schema compatibility.

## 5) Task Flow

The diagram shows the path of one inference task through the reconcile loop. Every transition is driven by a fresh relay status observed in a cycle, combined with the local task record.

```mermaid
flowchart TD
    started["Relay status: Started"] --> exec{Local record}
    exec -->|no score, not executed| download[Sequentially download non-base non-component models]
    exec -->|valid score| submit[Submit score]

    download -->|success| run[Execute inference worker<br/>local files only]
    download -->|failure / cancellation / expired deadline| closed
    run -->|success: persist files + score| submit
    run -->|TaskInvalid| report[Report task error]
    run -->|TaskExecutionError / TaskCancelled| closed[Close task locally]

    report --> errReported["Relay status: ErrorReported"] --> closed
    submit --> scoreReady["Relay status: ScoreReady"] --> validated["Relay status: Validated / GroupValidated"]
    validated --> upload[Upload result, set uploaded marker]
    upload --> terminal["Relay status: EndSuccess / EndGroupSuccess / EndGroupRefund"]
    terminal --> closed
    scoreReady --> invalidated["EndInvalidated: persist closure, then attempt optional upload once"]
    aborted["Relay status: EndAborted (relay timeout)"] --> closed
```

Terminal relay statuses are `EndSuccess`, `EndGroupSuccess`, `EndGroupRefund`, `EndAborted`, `ErrorReported` (after the error report), and `EndInvalidated`.
