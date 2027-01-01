<!-- The request to relay a user message to a running delegated agent: sent as a user message to the
     host (same-process agent) or as a query to the fan-out coordinator (new-process agent). Loaded ONLY
     by scigent/delegation/fanout_prompts.py. -->
<!-- section: relay -->
[scigent runtime] The user asked to pass a message to the running delegated agent {{agent_id}}. Call SendMessage once with to="{{agent_id}}", a short summary, and message set to the text below exactly as written. Do nothing else for this request.

{{message}}
