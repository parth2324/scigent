"""Code-dev workspace: the session's active directory and the per-session policies around it.

- :mod:`~scigent.code_dev.workspace.active_dir`: pure path semantics (resolve against the active
  directory, ``..``, symlinks, Windows spellings, FUSE refusal), equal-or-subdir checks, the child
  directory rule, ``cd``, display and share relativization (WS1).
- :mod:`~scigent.code_dev.workspace.context`: the ``current_active_dir()`` ContextVar bound around
  every code-dev tool call (WS1).
- :mod:`~scigent.code_dev.workspace.step_policy` / :mod:`~scigent.code_dev.workspace.depth`: mode-0
  per-turn caps and the delegation depth rule (WS2).

Nothing is imported eagerly here, so importing one module never drags in the others.
"""
