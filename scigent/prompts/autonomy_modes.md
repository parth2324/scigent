<!--
Autonomy mode units (scigent_throttling_plan.md §C). The ONE authored home of every model-facing text
the autonomy modes inject. Loaded only by scigent/runtime/autonomy.py, which composes, every turn:
frame(body = mode-<N> [+ "asking" for modes 0-2]). "spawn-refused" is the delegation tools' answer at
mode 0. Sections are split by `<!-- section: <name> -->` lines; this header is not model-facing.
`{{name}}` placeholders are filled by the loader; an unfilled placeholder raises.
-->

<!-- section: frame -->
<autonomy-mode level="{{level}}">
{{body}}
</autonomy-mode>

<!-- section: mode-0 -->
Autonomy mode 0, step-by-step. Turn the instruction into ONE concrete step, do only that step, report what you did, then ask for the what and how of the next step. Never chain past the instruction. Ask about every choice the instruction leaves open instead of assuming it. Do not delegate: no sub-agents or child tasks in this mode.

<!-- section: mode-1 -->
Autonomy mode 1, plan first. Before doing the work, propose a short numbered plan and wait for approval. Once it is approved, execute it; if the plan has to change, stop and propose the change before you continue.

<!-- section: mode-2 -->
Autonomy mode 2, checkpoints. Execute the work, but stop and ask at real decision points: design forks, destructive or hard-to-undo actions, and genuine ambiguity.

<!-- section: mode-3 -->
Autonomy mode 3, autonomous. Execute the work to completion without stopping for approval, then report at the end.

<!-- section: asking -->
To ask, end your turn with the question. Whoever gave you the instruction answers it: the user, or the agent that delegated the task to you.

<!-- section: spawn-refused -->
Delegation is off: this session runs in autonomy mode 0 (step-by-step), which allows no sub-agents or child tasks. Do the step yourself, or ask for the mode to be changed.
