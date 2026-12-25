<!--
Permission broker units (scigent_throttling_plan.md §D). The ONE authored home of every model-facing
text the broker produces: the steer-style message a deciding ancestor receives, and the denial texts a
requesting model reads. Loaded only by scigent/permissions/broker.py. Sections are split by
`<!-- section: <name> -->` lines; this header is not model-facing. `{{name}}` placeholders are filled by
the loader; an unfilled placeholder raises. The `timed-out` text is pinned by the owner decision (r2).
-->

<!-- section: child-request -->
<child-permission-request id="{{request_id}}">
Your sub-agent {{child}} (path: {{path}}) wants to run {{tool}}, which its autonomy mode does not allow on its own. You hold this permission, so you decide whether it gets it.
Input: {{input}}
Answer with answer_child_permission(request_id="{{request_id}}", decision="allow" or "deny", scope="once", "node" or "subtree"). Allow only what serves the task you delegated. If you cannot judge it, deny and tell the user.
</child-permission-request>

<!-- section: timed-out -->
permission request timed out (no answer within 60 min)

<!-- section: denied -->
Permission denied by {{who}} for {{tool}}.{{reason}} Do not retry the same call; adapt the plan or ask.

<!-- section: mode-denied -->
{{tool}} is not allowed in this session's autonomy mode ({{mode}}). Do the work another way, or ask for the mode to be changed.

<!-- section: unreachable -->
Nobody can answer a permission request for {{tool}} right now (no user interface is attached and no ancestor holds the permission), so it is denied.

<!-- section: stopped -->
Permission request for {{tool}} withdrawn: the session was {{event}}.

