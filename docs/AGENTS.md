
## Document Index

- `task-system-design.md`: The components involved in task handling on the node (reconcile loop, worker manager, relay client, event watcher, worker process, perceptual hash extension), their responsibilities, the background and foreground model-download paths, and all non-protocol failure handling: worker process health and restarts, relay communication failures, and containment of unexpected exceptions.
- `task-lifecycle.md`: Business-level inference-task lifecycle: condition-to-action rules, convergence, Relay-owned timeout, and task flow to terminal statuses.
- `task_error_reporting.md`: Protocol failure classification, structured Worker error results, `report_task_error`, and protocol `error_message`.
- `result-scoring.md`: How `crynux_server` computes task scores from on-disk result files for Relay-compatible verification.
- `task_error_diagnostic.md`: Diagnostic reporting for task execution failures: local persistence, Relay upload, and Admin query.
- `state-tracking.md`: How the node stays consistent with the relay through two channels: the authoritative current-state query system, including task-scoped model requirements, and the event system for background base-model pre-download commands and display hints, including delivery guarantees, recovery after a node restart, and rules for adding new behavior on either channel.
- `node-slashed.md`: How the node handles a relay `NodeSlashed` event: the local `slashed` state, status synchronization, WebUI behavior, restart and manual start after slash, and task and worker behavior.
- `model_predownload.md`: How the node handles relay `DownloadModel` events as background base-model pre-download tasks: the download task lifecycle and state machine, retry and backoff policy, deadline behavior, re-trigger behavior, reporting, and persistence and recovery.
- `runner-dynamic-update.md`: How the runner version is determined and dynamically updated: the worker patch update loop, which files are patched, and how the updated version is reported to the WebUI.
- `multi-gpu.md`: How the node supports multiple GPUs: the layer-sharding execution model, the identical-model group selection rule, aggregated `<N>x <model>` reporting with summed VRAM, worker isolation via `CUDA_VISIBLE_DEVICES` UUID injection, tensor-parallel fallback modes (`device_map` and `reduce_gpus`), and the determinism constraints including the CPU/disk offload prohibition.

## Model Compatibility Authority

The Crynux AS OpenAI-compatible flow, canonical task ownership boundaries, public response normalization, and OpenAI-to-task tool-history adaptation, including `function.arguments` representation conversion, MUST use `crynux-as/docs/model-compatibility/` in the standalone AS repository as their authority. Bridge legacy endpoint behavior and raw-task transport boundaries MUST use `crynux-bridge/docs/model-compatibility/`.

Prompt rendering, chat templates, processor behavior, the model-input requirements for tools and tool history after task delivery, thinking template controls, AutoClass, remote `auto_map`, execution backends, tensor-parallel fallback, generation, and raw decoding MUST use `gpt-task/docs/model-compatibility/` in the standalone gpt-task repository as their authority.

Node documentation MUST retain Node-owned task transport, worker management, GPU selection, executor configuration, reporting, and lifecycle protocols. It MUST NOT duplicate or redefine Bridge API adaptation or gpt-task execution facts. Model pages MUST NOT be implemented as Node runtime model-ID allowlists.

## Doc Update Requirements

When updating documentation files:

1. Read the entire document first to understand its structure, sections, and flow
2. Find the most appropriate location to integrate new content based on:
   - Logical relationship with existing sections
   - Document flow and narrative
   - Where readers would naturally expect to find the information
3. Integrate new content into the dedicated normative section that owns the topic
4. Do NOT simply create a new top-level section and place all new content there
5. Only create a new section if the topic is truly distinct from all existing content
6. Do NOT introduce a new feature by appending it to an example list, an illustrative phrase, an index blurb, an overview paragraph, or any other summary-style text. Write the full contract in the dedicated document or section that owns the topic. Update a summary or index line only when that line's own wording must change to stay accurate, and keep it as a short pointer rather than a growing feature catalog
7. Overview paragraphs and document introductions MUST describe the document's own scope. They MUST NOT list every related specialty document or restate specialty-topic rules. Link to a dedicated document only when the reader needs that pointer to navigate, and keep the pointer short

Write documentation as a specification.

Documentation MUST state clear, final decisions and requirements.

Documentation MUST NOT include:
- Recommendations or advice.
- Options or alternatives.
- Speculation or uncertainty.
- Future-facing placeholders.

Documentation MUST use definitive language that can be implemented and tested:
- Requirement keywords: MUST, MUST NOT, SHALL, SHOULD. Use SHOULD only when a requirement level is intended.
- Exact behavior, constraints, and interfaces.

## Chat Content Isolation

Documentation MUST be generated from task requirements and authoritative project sources only.
User chat instructions about removing content are editing actions, not document content.
The final document MUST NOT restate removal instructions.
If a content type is removed, it must be absent from the final document.

Example chat cycle:
- AI draft includes setup commands.
- User says remove setup commands and keep only flow.
- Wrong final doc line: This document does not include setup commands.
- Right final doc line: Run the flow in order: prepare environment, start services, execute deposit and withdraw, then verify results.
