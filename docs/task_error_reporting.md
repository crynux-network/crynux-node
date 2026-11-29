# Task Error Reporting

This document specifies how the Node classifies local Task execution failures for the Relay protocol, when it MUST call `report_task_error`, and which concrete `error_message` it MUST send.

Relay protocol status, creator-visible `error_message` persistence, fee contrast with timeout, and VSS treatment of `TaskErrorReported` are specified in the Relay `docs/task_error_reporting.md` document. Reconcile condition-to-action rules are specified in `docs/task-lifecycle.md`. Diagnostic traceback persistence is specified in `docs/task_error_diagnostic.md`. Worker restart policy is specified in `docs/task-system-design.md`.

## Two Local Outcomes

Task execution failures are classified into exactly two protocol-relevant categories:

- **`TaskInvalid`**: the Task itself is at fault. Every honest Node executing this Task fails the same way. This covers invalid Task arguments only.
- **`TaskExecutionError`**: every other failure, including a foreground model-download failure, foreground download cancellation, expired foreground download deadline, CUDA errors, out-of-memory errors, missing models, and any unclassified exception. Responsibility cannot be attributed to the Task, so it is treated as a Node-local failure of unknown cause.

`TaskCancelled` is a Node-local interruption signal. For protocol purposes it MUST follow the same silent path as `TaskExecutionError`.

## Why Classification Matters

A Task MAY be part of a hidden 3-Node validation group. The Node cannot detect group membership at execution time.

- If the Node reports a Task error while the other two Nodes in the group submit matching scores, the Node's Task ends `EndInvalidated` and the Node is slashed.
- If the Node stays silent and the Task times out, the Node only receives a QoS health penalty. Timeouts never cause slashing.

Therefore:

- The Node MUST call `report_task_error` on Relay if and only if the failure is classified as `TaskInvalid`.
- The Node MUST NOT report a Task error for any `TaskExecutionError` or `TaskCancelled`. The conservative path is to remain silent and let Relay abort the Task through execution timeout.
- Diagnostic persistence and `POST /v2/tasks/:task_id_commitment/node_error` MUST NOT count as a protocol Task error report. `TaskInvalid` MUST continue through the protocol `report_task_error` action in addition to diagnostic capture. Every other diagnostic type MUST retain the silent timeout behavior.

Settlement, refund, and abort-reason ledger effects are defined by Relay. The Node MUST NOT implement Relay Account fee logic. After a correct protocol report, Relay fee behavior for `TaskAbortErrorReported` is specified in the Relay fee and task-error-reporting documents.

## Worker Error Result Contract

Classification MUST be decided where the failure is known: in gpt-task, sd-task, and the Worker process that catches those exceptions. The Node MUST consume a structured Worker error result. The Node MUST NOT classify protocol outcomes by searching substrings inside a traceback.

A Worker inference or download error result MUST include:

| Field | Requirement |
|-------|-------------|
| `error_type` | A closed set of Worker error types that the Node maps to local outcomes and restart policy |
| `message` | A concrete, human-readable failure explanation for that outcome |
| `traceback` | The formatted exception chain when one exists; used for diagnostics only |
| `gpu_count` | GPUs actually used for the failed Task, as today |

Inference `error_type` values MUST include at least:

| `error_type` | Meaning | Node protocol outcome | Inference Worker restart |
|--------------|---------|----------------------|--------------------------|
| `task_invalid` | Deterministic TaskArgs failure reproducible on every honest Node | `TaskInvalid` → protocol `report_task_error` | MUST NOT restart |
| `model_not_downloaded` | Required model absent from the local cache under `local_files_only` | `TaskExecutionError` (silent timeout) | MUST NOT restart |
| `execution_error` | Every other inference failure, including CUDA, OOM, and unclassified exceptions | `TaskExecutionError` (silent timeout) | MUST restart |

Download Worker failures MUST use a download-scoped `error_type` that the Node maps to `TaskDownloadError` / `TaskExecutionError` for the owning inference Task. Download failures MUST NOT become protocol `TaskInvalid`.

### Runner and Worker duties

gpt-task and sd-task MUST raise typed exceptions for failures they can identify during argument validation or execution (for example LLM `TaskArgsInvalid`, SD/video `TaskInvalid`, model-not-downloaded, and generic execution failures).

The Worker MUST map those typed exceptions to `error_type` and `message` when building the error result:

- Schema validation failures and runner-raised deterministic argument rejections MUST map to `task_invalid`.
- `message` for `task_invalid` MUST be the runner's concrete reason (for example, that the selected pipeline does not support `negative_prompt` or `strength`), not a generic placeholder alone and not the full traceback.
- Cache-miss / local-files-only model absence MUST map to `model_not_downloaded`.
- All other caught inference exceptions MUST map to `execution_error`.

The Worker MAY still attach `traceback` for operator diagnostics. Traceback content MUST NOT be the authority for Node protocol classification or restart policy.

### Node duties

When the Worker returns an inference error result, the Node MUST:

- map `task_invalid` to local `TaskInvalid`;
- map `model_not_downloaded` and `execution_error` to local `TaskExecutionError`;
- use `message` from a `task_invalid` result as the protocol `error_message` on `report_task_error`;
- use `traceback` only for diagnostic persistence specified in `docs/task_error_diagnostic.md`.

Invalid model identifiers MUST NOT be reported as protocol `TaskInvalid`. Download failures and cache misses remain on the silent timeout path.

Before inference, `TaskReconciler` MUST derive every non-base, non-component model from the authoritative `task.model_ids` and download those models through task-scoped foreground jobs. Identifiers prefixed with `component:` MUST NOT use that path. The inference Worker MUST load models from the local cache only (`local_files_only`).

## Protocol `error_message`

When the Node calls `report_task_error` for a `TaskInvalid` outcome, it MUST include a concrete, human-readable `error_message`.

The message MUST:

- equal the Worker error result `message` for that `task_invalid` outcome;
- describe the deterministic TaskArgs failure in plain language;
- NOT be the full Worker traceback.

The Node MUST also send the Task error enum required by the Relay API (today: `ParametersValidationFailed`). The enum classifies the failure for protocol machinery. `error_message` is the creator-visible explanation and MUST NOT be omitted when the Worker supplied a concrete `message`.

Relay MUST persist and return that `error_message` on creator-visible status. Upper layers MUST forward it. Those Relay and upper-layer requirements are specified in the Relay `task_error_reporting.md` document.

Diagnostic reports MAY store a separate diagnostic message and the full traceback. Diagnostic content MUST NOT replace the protocol `error_message`.

## Relation to the Reconcile Loop

When local execution ends as `TaskInvalid` and the Relay status is still `Started` or `ParametersUploaded`, the reconcile loop MUST call `report_task_error` with the protocol enum and `error_message`. That call is one lifecycle step, symmetric with score submission. After Relay moves the Task to `TaskErrorReported`, the Node follows the condition-to-action table in `docs/task-lifecycle.md`. Closing the Task locally on the Node releases Node resources only; Relay creator validation and VSS continue as specified in the Relay `task_error_reporting.md` and `task_validation_and_slashing.md` documents.

When local execution ends as `TaskExecutionError` or `TaskCancelled`, the loop MUST close the Task locally without a protocol error report and MUST leave Relay execution timeout as the authoritative terminal transition.
