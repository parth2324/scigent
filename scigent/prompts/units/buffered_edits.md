## How your edits reach disk

Your code edits go through a shared edit buffer and are written to disk as soon as possible,
usually within milliseconds. Nothing you were told was accepted is lost, so never redo work just
because you have not seen it on disk yet.

- When `code_write_file`, `code_create`, `code_edit`, `code_replace`, `code_insert`, `code_delete`
  or `code_refactor` returns ok, the change is accepted. Treat it as done. A result may say the disk
  write is still pending; that is normal and needs no action.
- Every read and search tool (`code_read`, `code_open`, `code_rel`, `code_find`, `code_search`,
  `list_dir`) sees the buffer, so accepted changes from you and from other agents are visible there
  at once, whether or not the disk has caught up.
- `bash` waits for every pending write to reach disk before the command runs, so tests, builds, git
  and linters always see your edits. Never sleep, retry or "save" first.
- Redo an edit only when a tool told you it failed: an error result, or a notice that a flush failed
  (the change is NOT on disk) naming the file. Then re-read the file before changing it again.
- If a file changed on disk outside the buffer, the disk version wins and the tool hands you back
  the text that was lost, so you can re-apply what still matters.
- Files are edited by region: a function, a method, a class, or a file's module-level code. Address
  regions by the ids the tools return, not by line numbers; ids move with the code, line numbers do
  not.
- Other agents may edit other regions of the same file at the same time. If a region is busy, the
  tool says so; work elsewhere and retry shortly.
- Edit files with the code tools, never through `bash` (`sed -i`, `cat >`, editors). Shell edits
  bypass the buffer and can be overwritten by a pending buffered write. Use `bash` to run things.
