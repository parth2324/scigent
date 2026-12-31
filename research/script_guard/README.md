# Script guard: running model-written Python inside a session's access contracts

Research proof of concept. Nothing here is wired into Scigent yet.

## Threat model

A model writes a Python script and the session runs it. The model is not an attacker, but it can
be wrong or biased, and the script can then:

- **read outside the session's reach.** Whatever it reads can end up in the model's context, so
  the read alone is the damage.
- **destroy information.** It can overwrite, truncate or delete files it shouldn't.

The script runs under the **user's own interpreter**, usually a project `.venv` with its own (and
private) packages. We don't build or modify that interpreter; we add the restrictions on top.

Out of scope: a deliberately hostile script engineered to evade the guard. Only an OS sandbox
covers that (see Later layers).

## Layers

| # | Layer | When | Status |
|---|-------|------|--------|
| 1 | **Static pre-run check** (`static_check.py`) | Before launch, and when the model writes the file | POC, matured |
| 2 | **Launcher** (`launch.py`) | Starts the interpreter so the guard is installed before the script's first line | POC |
| 3 | **Runtime guard** (an audit hook) | Every file access, import, process start and native-library load | Stub: records events only |
| 4 | **Venv classification** | When a venv is first used or changes | Later |
| 5 | **Native file-open hook** (`NtCreateFile` / libc `open`) | File opens done by compiled libraries | Later, optional |
| 6 | **OS sandbox** (AppContainer, Landlock, Seatbelt) | Everything, including deliberate bypasses | Later |

Each layer assumes the one before it can be wrong. Each one keeps working when a later one is
added.

## 1. Static pre-run check

The check parses the script and every local module it imports, but runs nothing. It keeps going
until it has seen every module, and its result is one of:

- `ok`: the script may run;
- `needs_approval`: a literal path is outside the reach. The user is asked **once, before the
  run**, instead of the script being refused halfway through;
- `refused`: the script uses something outside the allowed subset. The model gets the exact rule
  and the line, and rewrites the script.

### The allowed subset

A list of forbidden *names* never ends: anything banned can be reached through introspection
without being named. The check therefore enforces structural rules first, and uses name lists
only for the standard library.

**Structural rules**

| Rule | Refuses | Why |
|------|---------|-----|
| `dunder-attribute` | `x.__class__`, `f.__globals__`, `m.__dict__`, …; allowed: `__init__`, `__name__`, `__qualname__`, `__doc__`, `__version__`, `__enter__`, `__exit__`, `__post_init__` | Introspection escapes (`().__class__.__base__.__subclasses__()`) |
| `dunder-name` | Bare `__builtins__`, `__import__`, `__loader__`, `__spec__`, …; allowed: `__name__`, `__file__`, `__doc__`, `__all__`, `__version__`, `__author__`, `__slots__` | Every module has `__builtins__` as a plain global name |
| `dunder-key` | `x["__builtins__"]` | Namespace dictionaries are read with string keys, not attributes |
| `refused-builtin` | `exec`, `eval`, `compile`, `breakpoint`, `globals`, `locals`, `vars`, `__import__`, called *or* passed around | They run code, or hand back namespace dictionaries |
| `dynamic-attribute`, `aliased-reflection` | `getattr`, `setattr`, `delattr` unless called directly with a literal name (`getattr(os, "rem" + "ove")` and `g = getattr` are refused) | A computed name defeats every other rule |
| `frame-attribute` | `f_globals`, `f_back`, `tb_frame`, `gi_frame`, `co_code`, … | They reach frames, code objects and globals without dunder names |
| `star-import` | `from x import *` | The analysis needs to know every name |
| `global-rebind` | Assigning `sys.path`, `sys.stdout`, `os.environ[...]` | They change what loads or runs later |

**Name lists (standard library and known native loaders)**

- **Refused modules**, grouped by why:
  - **native code:** `ctypes`, `_ctypes`, `cffi`, `_winapi`, `msvcrt`, `winreg`, `fcntl`, `mmap`;
  - **processes:** `subprocess`, `multiprocessing`, `concurrent.futures.process`, `pty`,
    `webbrowser`, sub-interpreters;
  - **code loading and introspection:** `marshal`, `pickle` and pickle-backed modules, `gc`,
    `inspect`, `importlib`, `imp`, `zipimport`, `runpy`, `code`, `codeop`, `types`, `builtins`;
  - **building and installing:** `pip`, `ensurepip`, `venv`, `setuptools`, `distutils`,
    `pyximport`;
  - **signals and debugging:** `signal`, `faulthandler`, `sys.monitoring`;
  - **known third-party native loaders:** `numpy.ctypeslib`, `win32api`, `clr`, `jpype`.
- **Network modules**, refused unless the session allows network: `socket`, `ssl`, `http`,
  `urllib.request`, `requests`, `httpx`, …
- **Refused members of allowed modules:**
  - **`os`:** `system`, `popen`, `startfile`, `add_dll_directory`, `kill`, every `spawn*`/`exec*`,
    `fork`, `posix_spawn*`, `putenv`;
  - **`sys`:** `modules`, `_getframe`, `meta_path`, `path_hooks`, `settrace`, `setprofile`,
    `addaudithook`, `remote_exec`;
  - **`platform`:** its process-starting helpers.

Import aliases are followed: `import os as o; o.system(...)` and `from os import system` are both
refused. The standard-library lists depend on the Python version; check them against CPython's
audit events table whenever a new Python version is supported.

### What the check reports

- **Imports**, classified as standard library, local (analysed recursively) and third-party
  (checked against the venv at launch; see layer 4).
- **File operations**, each as read, write or delete. Recognised calls:
  - built-in `open` (the mode decides read or write);
  - `os` and `shutil` file functions, `glob`, `sqlite3.connect`;
  - `pathlib.Path` methods;
  - pandas `read_*` and `.to_*`, numpy `load`/`save`/`loadtxt`/`savetxt`/`fromfile`/`tofile`;
  - `savefig`.
- **Every path each operation can touch**, decided before the run:

  | The path | Verdict |
  |---|---|
  | Determined, and inside the reach | green light |
  | Determined, but outside the reach | `ask`: one question to the user before the run |
  | **Not determinable** | `refuse` (`dynamic-path`): the model rewrites it |

- **Pins**: the sha256 of every analysed file.

### How paths are determined

The evaluator works out the *set* of values an expression can take. It is flow-insensitive: every
assignment of a name, anywhere in its scope, adds its possible values, so `if/else` assignments and
reassignments become a union. It can evaluate:

- **Building blocks:** literals, `__file__`, `/`, `+`, f-strings, `os.path.join`, `Path(...)`,
  `.parent`/`.name`/`.stem`/`.suffix`, `with_suffix`/`with_name`, `resolve()`, `os.path.dirname`/
  `basename`/`abspath`, `os.getcwd()`, `Path.home()`, and `a if c else b`.
- **Names in any scope:** module constants, function locals, `with ... as`, walrus, tuple
  unpacking.
- **Function parameters:** the union of the arguments at every call site, plus defaults. A
  function that's passed around as a value instead of called makes its parameters undeterminable.
  An uncalled function's operations never run, so they're ignored.
- **Local function calls:** the union of the function's `return` values.
- **Loops and comprehensions:**
  - over literal lists, tuples and dict keys or items: each element;
  - over `Path.glob`/`rglob`/`iterdir`, `glob.glob` (the fixed folder before the first wildcard),
    `os.listdir`, `os.scandir` and `os.walk` of a fixed folder: **"anything under that folder"**,
    shown as `<dir>\**`;
  - `sorted`/`list`/`reversed` wrappers, `enumerate`, `zip`.
- **Numbers:** `range`/`enumerate` counters and arithmetic on them can't contain a path separator,
  so `f"run_{i:03d}.png"` under a fixed folder is deterministic.
- **`sys.argv[i]`:** the real argument when the command line is known. The launcher always passes
  it.
- **File objects:** a value from `open(...)`, `with open(...) as f` or `io.StringIO` is a handle,
  already checked where it was opened, so `pd.read_csv(f)` isn't flagged twice.

**What makes a path undeterminable, so the script is refused:** data read at run time (`json`
config, file contents), `input()`, `os.environ`, unknown `sys.argv`, attributes of arbitrary
objects, and calls into third-party code. A `..` after an unknown component also makes it
undeterminable, since "under that folder" would no longer hold. A `..` among known components is
simply resolved and checked.

**Telling `pathlib` methods from string methods:** `.unlink()`, `.write_text()`, `.replace()` and
the like count as file operations only when the receiver is a `pathlib` object. That's decided by
how the receiver is produced (constructors, `/`, path methods, loops over `glob`/`iterdir`,
parameters whose every argument is a path), so `"a".replace("a", "b")` is never mistaken for a
rename.

```
python static_check.py --read examples --write examples/data examples/ok_analysis.py   # ok
python static_check.py --read examples examples/ok_analysis.py                         # needs_approval
python static_check.py --read examples --write examples/out examples/patterns.py       # ok
python static_check.py --write examples examples/dynamic.py                            # refused
python static_check.py --write examples examples/bad_script.py                         # refused
```
Options go before the script: everything after it is the script's own command line, which
resolves `sys.argv[i]`.

## 2. Getting the guard into the interpreter

The launcher builds the interpreter's command line itself, so a script can't skip the guard:

```
<venv python> -I -B -c <BOOTSTRAP> <run-config.json> [script args]
```

- **`-I` (isolated mode):** ignores every `PYTHON*` environment variable and the user's own
  site-packages, so nothing outside the launcher decides what loads first. A venv's own
  site-packages still load. The run config is passed as a file because `-I` also ignores the
  environment.
- **`-B`:** imports don't write `__pycache__`. Without it, the first run of a local module creates
  files in the script's folder; the POC's event log showed exactly that (`os.mkdir`,
  `os.rename`, `marshal.dumps`).
- **What the bootstrap does:**
  1. it checks the **pins** and exits with code 126 if any analysed file changed after the check;
  2. it installs the **audit hook** with `sys.addaudithook`, which can't be removed for the rest
     of the process;
  3. it runs the script with `runpy.run_path(script, run_name="__main__")`, so the script sees the
     same `sys.argv`, `sys.path[0]` and `__name__` as when started directly.
- **Re-entrancy:** the hook's own log writes use a handle opened *before* the hook was installed,
  so they raise no audit events. A thread-local flag stops the hook from calling itself.
- **Unpinned imports:** importing a local file that wasn't analysed is flagged
  (`unpinned_local`).

### Making the launcher the only way in (inside Scigent)

- **On the shell's `PATH`:** `contract_bash` puts a `python` shim ahead of everything. The shim
  calls this launcher with the session's venv interpreter.
- **In the command policy:** it refuses calling other interpreters directly (`py`,
  `C:\…\python.exe`, another venv's `python`), and refuses `-c` or `-m` code that hasn't passed the
  static check.
- **On the write path:** `contract_write_file` runs the static check when a `.py` file is written,
  so problems show up while the model is still writing.

```
python launch.py --read examples --write examples/data examples/ok_analysis.py
```

## 3. Runtime guard (to design next)

The bootstrap's `decide(event, args)` is the seam. It allows everything for now. The real guard
will:

- **check reach** on `open`, `os.*`, `shutil.*`, `sqlite3.connect` and `mmap`. It resolves the
  real path, links included, and raises `PermissionError` outside the reach, with a message that
  tells the model to ask the user;
- **back up before destroying**: before a write-mode open of an existing file, truncate,
  remove, rename-over or `rmtree`, it copies the original into the session's `trash/`, up to a
  size cap. That makes destruction undoable;
- **police imports**: on each `import` event it maps the module to its distribution and applies
  the venv classification. It refuses native extensions loaded from outside the venv;
- **refuse native and process escapes**: `ctypes.dlopen`, `os.add_dll_directory`,
  `subprocess.Popen`, `os.system`, `os.exec*`, and `exec` of code that wasn't pinned;
- **keep a record**: every file read or written is reported back to the session, for the ledger
  and for the workspace buffer's reconcile.

## 4. Venv classification (later)

- **Scan:** each installed distribution is scanned once and cached by name, version and file
  hashes. The scan reads the import table of every `.pyd`, `.so` and `.dll`, including bundled
  `*.libs/` folders.
- **Three classes:**

  | Class | Means | Default |
  |---|---|---|
  | Python I/O | Pure Python; every file access goes through Python | allowed |
  | Compute-only native | No file or loader functions imported | allowed |
  | Native I/O or loader | Imports `CreateFileW`, `NtCreateFile`, `fopen`, `open`, `MapViewOfFile`, `LoadLibrary*`, `dlopen` or `GetProcAddress` | denied, unless on a curated list or approved by the user |

- **Curated list:** entries are earned by a conformance test that calls the package's file
  functions on a path outside the reach under the guard and expects a refusal.
- **What the user can do with a refused package:** approve it for the session or the project, or
  run the model's command themselves in their own terminal. Either way it's the user's choice,
  and it's recorded.

## Later layers

- **Native file-open hook:** a small per-platform helper that patches `NtCreateFile` (Windows) or
  preloads over libc `open`/`openat`/`fopen` (Linux, macOS). It applies the same reach check to
  files opened by compiled libraries, which would make h5py and pyarrow usable under the guard.
- **OS sandbox:** AppContainer on Windows, Landlock on Linux, Seatbelt on macOS. These are kernel
  boundaries, so they also hold against deliberate bypasses: direct system calls, or a crafted
  native library.

## Known limits of the POC

- **Static check:**
  - it only sees file operations it recognises. Anything else, such as `tempfile`, a third-party
    `save(path)`, or a method on an object it can't identify as a `Path`, is left to the runtime
    guard;
  - it's flow-insensitive, so a value set can be wider than what actually runs. That can cause an
    unnecessary `ask`, never a missed path;
  - the `.to_csv`/`.savefig` family is matched by method name, so a user class with a `to_csv`
    method is reported as a write;
  - value sets are capped at 64 alternatives; anything larger counts as undeterminable;
  - third-party packages are listed, not classified.
- **Runtime guard:** records events and enforces nothing yet.
- **Audit hooks don't see** files opened inside C libraries. That's what layers 4 and 5 are for.

## Files

| File | What it is |
|------|------------|
| `static_check.py` | The pre-run check: library (`check()`) and CLI |
| `launch.py` | The launcher, with the in-interpreter bootstrap and the event summary |
| `examples/ok_analysis.py`, `examples/helpers.py`, `examples/data/values.csv` | A script that passes, with a local import and data |
| `examples/patterns.py` | Deterministic path patterns: parameters, returns, `glob`, `os.walk`, numbered names, `if/else` |
| `examples/dynamic.py` | Paths that can't be determined before the run; all refused |
| `examples/bad_script.py` | A script that breaks most rules; never meant to run |
