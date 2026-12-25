## Your active directory

You work in an active directory, like a shell's current directory.

- Relative paths in every code tool resolve against it. `..` works as in a Unix shell.
- Your current active directory is stated at the start of each turn and in every
  `change_directory` result. Use `change_directory` to move. A `cd` inside a `bash` command lasts
  for that command only and does not move you.
- Searches and listings start from your active directory unless you pass another root.
- Region ids are shown relative to your active directory; an id starting with `//` is relative to
  the project root.
- Reading outside your active directory is allowed (system paths excepted). Writing outside it needs
  an access contract that only the user can grant; you cannot grant one yourself. If a write is
  refused for that reason, ask the user or keep the change inside your directory.
