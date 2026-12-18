# State Tracking: Query System and Event System

The node tracks the state of itself and its tasks through two channels: the relay current-state query system and the relay event system. This document specifies how each channel works, what each channel is used for, and the rules that keep the two channels from being mixed incorrectly.

## 1) Design Principle

- The **query system** is the authoritative channel. Every decision the node makes MUST be derivable from the current state returned by relay query APIs plus locally persisted artifacts. Given any starting point, the node reaches the correct behavior by reading the current state and acting on it.
- The **event system** carries only flows that have no query equivalent (background base-model pre-download commands) and display hints. No correctness-critical inference task behavior depends on event delivery.
- When adding a new behavior, the default channel is the query system. The event system is used only when the relay offers no current-state query for the fact in question, and only for behaviors that remain acceptable when events are lost.

## 2) Query System Mechanics

The query system consists of relay APIs that return current state, polled or called on demand:

- **Node's current task**: `GET /v2/node/:address/task` returns the current task ID and status together, or two null fields when idle. The reconcile loop polls this every second; it is the single driver of all inference task behavior, including task discovery. The relay sets the pointer in the same transaction that dispatches a task, and clears it when the task ends on the relay.
- **Departed task status**: the same signed request with `task_id_commitment` queries the previously tracked task when the pointer changes. Both requests sign the node address, the fixed action `get_node_task`, and the task ID when supplied.
- **Execution details**: the reconcile loop fetches `GET /v1/inference_tasks/:task_id_commitment` only when execution is needed. The returned status supersedes the poll if the task advanced between requests. Status-only polls preserve the stored task type and deadline.
- **Task model identifiers**: the `model_ids` field of the authoritative task record returned by the inference-task query. Before inference, the reconciler MUST derive all non-base, non-component identifiers from this field and MUST dispatch them sequentially as task-scoped foreground downloads. Identifiers prefixed with `component:` MUST NOT use this path. This correctness-critical preparation MUST NOT depend on a `DownloadModel` event or the local downloaded-model reporting cache.
- **Task execution model files**: the `execution_model_files` field of the authoritative task record, a list of exact `ModelFileEntry` values with revisions. The reconciler MUST pass it unchanged to the inference worker as independent load constraints and MUST NOT rewrite the revisions in the task arguments. Component model files in this list are the load source for `component:` identifiers in `model_ids`. The task record also carries the relay-assigned `requested_model_cache_hash` and its canonical `requested_model_cache_config`; the reconciler MUST pass the hash to the worker.
- **Node status and scores**: `GET` node info. Polled every 5 seconds by the node state manager (`start_sync_node_status` in `src/crynux_server/node_manager/state_manager.py`) to synchronize the node status, QoS score, staking score, and selection probability weight into the local state cache.
- **Joined-node capability synchronization**: when startup reads a relay status showing that the node remains joined, the node MUST send one authenticated capability report containing the current GPU name, GPU VRAM, complete local model file inventory, and runner version. The join request and this report MUST build the inventory with the same function, and every entry MUST carry a non-empty revision. Startup MUST send the same report after resuming a paused node. This synchronization repairs relay scheduling state after the same node address moves to another machine or starts with a recreated local model cache without first quitting.

### In-memory model report

The node MUST keep one nullable in-memory model state for the inference worker. The state is either empty or an `InMemoryModel` with `model_cache_hash`, `model_cache_config`, `model_files`, and `execution_dtype`. The node MUST report the state to relay with the signed request `POST /v2/node/:address/in_memory_model`, whose `model` field is `null` when the state is empty. While the node status is Running, Paused, PendingPause, or PendingStop, the node MUST report the state each time it differs from the last reported value, one report at a time; otherwise it MUST discard the last reported value so the next joined cycle reports again.

The state transitions are:

- After an execution succeeds and the Worker returns the task's `requested_model_cache_hash` as the cache identity, the state MUST become the `InMemoryModel` built from the relay-assigned hash, the task's `execution_model_files`, the relay-provided `requested_model_cache_config`, and the Worker-reported `execution_dtype`. The node MUST NOT re-canonicalize the config or recompute the hash. The state MUST NOT become empty while the replacement model loads.
- After an execution fails, is cancelled, or does not return the requested hash, the state MUST become empty.
- When the inference worker connection is cleared by a restart or a disconnect, the state MUST become empty. A result produced by a previous worker lifetime MUST NOT replace the state.

A failed query ends the current poll cycle and the next cycle repeats it; query failures never terminate a polling loop and never drive an action from stale data.

## 3) Event System Mechanics

### Relay side

- The relay persists every event as a row in the `events` table with an auto-incrementing `id`, an `event_type`, a `node_address`, a `task_id_commitment`, and a JSON `args` payload.
- Events are exposed through `GET /v1/events` with cursor-based pagination: the caller passes a `start` event id and receives events with `id > start` in id order, optionally filtered by `node_address`, `event_type`, and `task_id_commitment`.

### Node side

The `EventWatcher` (`src/crynux_server/watcher/watcher.py`) implements the consumer:

- On startup, the cursor is initialized to the relay's current event id for the node's address. Events emitted before startup are never delivered.
- The watcher fetches events every second, filtered by the node's own address, and advances the in-memory cursor to the last delivered event id. The cursor is not persisted.
- Fetched events are dispatched to registered event filters. Each event is processed by all matching filters before the next event is processed. A callback exception is logged and swallowed; it does not stop the watcher.
- If the watcher loop fails, the node manager restarts it with the same watcher instance, preserving the cursor. Within one node process lifetime, no event in the cursor range is skipped.
- When parsing event payloads, fields that are not required for node runtime behavior MUST tolerate unrecognized enum values without failing the fetch or stalling the cursor. `TaskEndAborted.abort_reason` is such a field: an unrecognized value MUST be ignored by mapping it to `TaskAbortReason.NONE`. The node MUST NOT use `abort_reason` to drive inference task actions.

### Delivery guarantees

- While the node process runs: ordered, at-least-once delivery of all events for the node's address.
- Across node restarts: no delivery. All events emitted while the node was offline are silently skipped.

## 4) Division of Responsibilities

### Consumed events and their actions

- `DownloadModel`: create a persistent background download task for the base model file requirements in the event's `model_files`. This is the only channel for background base-model pre-download commands because the relay offers no query for pending pre-downloads. These downloads are a best-effort locality optimization, so commands lost while the node is offline are accepted losses. Download task creation and worker execution MUST be idempotent against duplicate delivery.
- `NodeKickedOut`, `NodeSlashed`: update the local node status display. Display-only; the authoritative node status comes from the node info poll.

No other event type is consumed. `TaskStarted` is not consumed: task discovery is the reconcile loop's current-task poll, which has the same one-second latency. Event types defined in `src/crynux_server/models/event.py` without a subscriber exist for schema completeness and MUST NOT be relied upon without applying the rules in this document.

### Decisions owned by the query system

- All inference task behavior: discovery, task-scoped download of non-base models, inference execution, error report, score submission, result upload, and local closure — every action of the reconcile loop.
- Node status, scores, and staking state.

### Decisions owned by neither channel

- Worker process health and restart. The worker manager decides restarts exclusively from worker results and registered execution deadlines. The download manager registers deadlines only for foreground task-scoped jobs; background event-driven jobs have no deadline. See `docs/task-system-design.md`.

## 5) Recovery Semantics

Recovery after a node process restart is the reconcile loop's normal operation, not a separate flow:

1. The local task record (local database) holds the persisted artifacts of every known task, written on every change: status, result files, score, checkpoint, optional Worker-reported execution dtype, and result-uploaded marker.
2. The Relay keeps at most one current task per node. It writes a task's terminal status and clears the node's current-task pointer in the same operation, and refuses to dispatch another task while the pointer is set. The node creates local inference records only from that pointer and processes them serially, so the local store has at most one open task and that open task is always the latest created record. Earlier local tasks MUST already be closed.
3. After a hard process stop, that latest open local record MAY remain even though the Relay current-task pointer no longer refers to it. On the first cycle whose current-task pointer query succeeds, the reconcile loop MUST read the latest created local task. If it is still open, the loop MUST seed the internal tracked task from that id and compare it with the fresh Relay pointer. When the ids match, the loop resumes the current task. When they differ, or the pointer is empty, the loop MUST fetch the tracked task's Relay status once by id and close it locally with that final status; Task not found closes it as `EndAborted`. The internal tracked task MUST advance to the current pointer only after that close succeeds. A failed pointer query or failed departed close MUST leave the previous tracked id unchanged and MUST retry on the next cycle. Manager task stats (`GET /manager/v1/tasks`) MUST consume the reconciler-synced current-task pointer view and MUST NOT issue its own Relay current-task query. The endpoint MUST expose the meta values `stopped`, `unavailable`, and `none`, or the current pointer's local `InferenceTaskStatus` name, as specified in `docs/task-system-design.md`.
4. Aside from seeding the tracked task from the latest local open record, the first reconcile cycle after startup is identical to every other cycle: it queries the node's current task and derives the action from the fresh status plus the persisted artifacts. A valid persisted score means the worker phase is complete and MUST NOT be re-run; score submission after recovery MUST use the persisted execution dtype when present. A non-terminal task without a score repeats its task-scoped non-base-model downloads and inference on the new worker processes, as permitted by the one-shot rule in `docs/task-lifecycle.md`. The server MUST dispatch the downloads without inspecting the Hugging Face cache and MUST rely on worker idempotence.
5. The event cursor restarts at the current event id. Recovery MUST NOT expect any event from before the restart.
6. If the node remains joined, startup MUST complete joined-node capability synchronization before entering normal status polling. A failed synchronization MUST keep retrying through the startup retry path and MUST NOT allow execution against stale relay capability state.

Persistent recovery of a background base-model download is independent of inference recovery and follows `docs/model_predownload.md`. Foreground task-scoped downloads MUST NOT be persisted or recovered as background download tasks; they are re-derived from the current authoritative `task.model_ids`.

## 6) Interaction Rules

- Both channels write to the local node state cache. The event callbacks for `NodeKickedOut` and `NodeSlashed` set display statuses that the 5-second node status poll would otherwise overwrite; the poll treats these two statuses as equivalent to `Stopped` when comparing against the remote status, so the display status persists until the remote status actually changes.
- An event and a poll may deliver the same fact twice in any order. Every consumer MUST be idempotent against duplicate delivery of the same state change.
- Event callbacks MUST be short and non-blocking with respect to the watcher loop; long-running work triggered by an event MUST be spawned into the owning component (background download task creation registers the task and returns).

## 7) Rules for New Behavior

- A new behavior reacting to relay-side changes MUST first be implemented against the query system: read the current state, act, and persist local progress so the action is resumable.
- An event subscription MAY be added only for facts the query system does not expose, and only when the triggered action is idempotent and the behavior remains acceptable with the event never delivered.
- A new behavior MUST NOT read the event stream as a source of history, because the stream is not replayed across restarts.
