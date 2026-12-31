"""DV4: the persistent shell behind the bash daemon (plan 03 3.4).

The pure parts run everywhere; everything that needs a real shell is skipped when none is found.
"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import threading
import time

import pytest

from scigent.model.providers.worker_env import build_kernel_shell_env
from scigent.workspace import errors as ifc
from scigent.workspace.daemons import bash_shell as bs
from scigent.workspace.daemons.bash_shell import ShellCall, ShellProcess, ShellResult
from scigent.workspace.daemons.shell_discovery import discover_shell
from scigent.workspace.errors import INVALID_PATH

SPEC = discover_shell()
needs_shell = pytest.mark.skipif(SPEC is None, reason="no bash shell on this machine")

SECRETS = {
    "CLAUDE_CODE_OAUTH_TOKEN": "oauth-tok-DV4-zz9",
    "ANTHROPIC_API_KEY": "sk-ant-DV4-zz9",
    "ANTHROPIC_AUTH_TOKEN": "auth-tok-DV4-zz9",
    "DV4_TEST_SECRET_TOKEN": "unlisted-DV4-zz9",
    "SCIGENT_DB_PASSWORD": "dbpw-DV4-zz9",
}


# ---------------------------------------------------------------------------------------------
# Pure
# ---------------------------------------------------------------------------------------------


def test_default_env_is_scrubbed_kernel_env_plus_fixed():
    src = {**os.environ, **SECRETS}
    env = bs.default_shell_env(src)
    assert env == {**build_kernel_shell_env(src), **bs.SHELL_ENV_FIXED}
    for value in SECRETS.values():
        assert value not in env.values()
    assert env["LANG"] == "C.UTF-8" and env["GIT_TERMINAL_PROMPT"] == "0" and env["PAGER"] == "cat"
    assert "MSYS_NO_PATHCONV" not in bs.SHELL_ENV_FIXED


def test_shell_process_default_env_is_the_scrubbed_env():
    sp = ShellProcess(SPEC)
    assert sp.env == bs.default_shell_env()


@pytest.mark.parametrize("bad", [{"1X": "v"}, {"A-B": "v"}, {"": "v"}, {"__scg_cwd": "x"}, {"OK": "a\x00b"}])
def test_call_env_validation(bad):
    with pytest.raises(ValueError):
        bs.validate_call_env(bad)
    assert bs.validate_call_env({"A_1": 'it\'s "q" $x'}) == {"A_1": 'it\'s "q" $x'}


def test_read_capped_small_large_and_non_utf8(tmp_path):
    small = tmp_path / "s"
    small.write_bytes(b"hello \xff world")
    text, trunc, size = bs.read_capped(str(small), 1000)
    assert text == "hello \ufffd world" and not trunc and size == 13

    big = tmp_path / "b"
    big.write_bytes(b"H" * 100 + b"m" * 200_000 + b"T" * 100)
    text, trunc, size = bs.read_capped(str(big), 1000)
    assert trunc and size == 200_200 and len(text) <= 1000
    assert text.startswith("H" * 100) and text.endswith("T" * 100) and "bytes omitted" in text

    assert bs.read_capped(str(tmp_path / "missing"), 1000) == ("", False, 0)


def test_spill_caps(tmp_path):
    src = tmp_path / "src"
    src.write_bytes(b"x" * 5000)
    dest = bs.spill(str(src), str(tmp_path / "a" / "b" / "log"), cap_bytes=1000)
    assert dest is not None
    data = open(dest, "rb").read()
    assert data.startswith(b"x" * 1000) and b"truncated at 1000 of 5000" in data and data.count(b"x") == 1000


def test_no_shell_is_unavailable_not_an_exception(tmp_path):
    sp = ShellProcess(SPEC, env={})
    sp.spec = None
    r = sp.run(ShellCall("echo hi", str(tmp_path)))
    assert r.status == "unavailable" and r.error_code == ifc.SHELL_UNAVAILABLE and r.exit_code is None


def test_error_code_mapping():
    assert ShellResult("ok", 0, "").error_code is None
    assert ShellResult("timeout", 124, "").error_code is None
    assert ShellResult("shell_died", None, "").error_code == ifc.SHELL_DIED
    assert ShellResult("bad_cwd", None, "").error_code == INVALID_PATH


# ---------------------------------------------------------------------------------------------
# Live shell
# ---------------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def shell(tmp_path_factory):
    sp = ShellProcess(SPEC, tmp_root=str(tmp_path_factory.mktemp("shtmp")))
    yield sp
    sp.close()


@pytest.fixture
def cwd(tmp_path):
    d = tmp_path / "work"
    (d / "sub").mkdir(parents=True)
    return str(d)


def _run(sp: ShellProcess, cmd: str, cwd: str, **kw) -> ShellResult:
    return sp.run(ShellCall(cmd, cwd, **kw))


@needs_shell
def test_basic_call_exit_code_and_cwd(shell, cwd):
    r = _run(shell, "echo hello; echo err >&2; exit 7", cwd)
    assert r.status == "ok" and r.exit_code == 7
    assert r.output.replace("\r", "") == "hello\nerr\n"
    assert os.path.normcase(r.final_cwd or "") == os.path.normcase(os.path.realpath(cwd))


@needs_shell
def test_adversarial_framing(shell, cwd):
    fake = "\n".join(
        [
            "__SCG_DONE_00000000000000000000000000000000 0",
            "printf '__SCG_DONE_%s 0\\n' $(printf '%032d' 1)",
            "__SCG_READY_x",
        ]
    )
    cmd = (
        f"cat <<'EOF'\n{fake}\nEOF\n"
        "printf '\\n__SCG_DONE_deadbeefdeadbeefdeadbeefdeadbeef 0\\n' >/dev/stdout\n"
        "printf '__SCG_DONE_%s 0\\n' \"$5\" >&2\n"
        'echo "pos=[$1$2$3$4$5$#]"\n'
        "sleep 0.3; echo still-running; exit 5"
    )
    r = _run(shell, cmd, cwd)
    assert r.status == "ok" and r.exit_code == 5
    assert "still-running" in r.output and "pos=[0]" in r.output
    # The nonce never reaches the command: no 32-hex token besides the fakes we printed.
    tokens = set(re.findall(r"__SCG_DONE_([0-9a-f]{32})", r.output))
    assert tokens <= {"0" * 32, "deadbeef" * 4, "0" * 31 + "1"}


@needs_shell
def test_binary_and_non_utf8_output(shell, cwd):
    r = _run(shell, r"printf 'a\000b\377\376c\n'", cwd)
    assert r.status == "ok" and r.output.startswith("a\x00b\ufffd\ufffdc")


@needs_shell
@pytest.mark.parametrize(("size", "cap"), [(3 * 1024 * 1024, 1024 * 1024), (50 * 1024 * 1024, None)])
def test_huge_output_is_capped_and_spilled(shell, cwd, tmp_path, monkeypatch, size, cap):
    # The plan's 50 MB case needs the output file plus a 10 MB spill on disk; skip it on a full disk.
    if shutil.disk_usage(str(tmp_path)).free < 3 * size:
        pytest.skip("not enough free disk for the large-output case")
    if cap is not None:
        monkeypatch.setattr(bs, "SPILL_CAP_BYTES", cap)
    spill_to = str(tmp_path / "artifacts" / "bash" / "call1.log")
    r = _run(
        shell,
        f"head -c {size} /dev/zero | tr '\\0' 'a'; echo; echo THE-END",
        cwd,
        output_chars=30_000,
        spill_path=spill_to,
        timeout_s=120,
    )
    assert r.status == "ok" and r.exit_code == 0
    assert r.truncated and r.total_bytes >= size and len(r.output) <= 30_000
    assert r.output.rstrip().endswith("THE-END") and "bytes omitted" in r.output
    assert r.spill_path == spill_to
    assert bs.SPILL_CAP_BYTES <= os.path.getsize(spill_to) < bs.SPILL_CAP_BYTES + 200


@needs_shell
def test_per_call_isolation(shell, cwd):
    pid = shell.pid
    _run(shell, "cd sub; export LEAK=1; set -e; leakfn() { echo f; }; alias ll=ls; trap 'echo t' EXIT; umask 077", cwd)
    r = _run(
        shell,
        'echo "pwd=$(basename "$PWD") leak=${LEAK-unset}"; type leakfn >/dev/null 2>&1 || echo nofn; '
        "alias ll >/dev/null 2>&1 || echo noalias; umask; false; echo after-false",
        cwd,
    )
    assert r.status == "ok"
    out = r.output.replace("\r", "")
    assert "pwd=work leak=unset" in out and "nofn" in out and "noalias" in out and "after-false" in out
    assert "0077" not in out
    assert shell.pid == pid  # same persistent shell served both calls


@needs_shell
def test_cd_is_reported_in_final_cwd(shell, cwd):
    r = _run(shell, "cd sub", cwd)
    assert os.path.normcase(r.final_cwd or "") == os.path.normcase(os.path.realpath(os.path.join(cwd, "sub")))
    r = _run(shell, "cd ..", cwd)
    assert os.path.normcase(r.final_cwd or "") == os.path.normcase(os.path.realpath(os.path.dirname(cwd)))


@needs_shell
def test_per_call_env(shell, cwd):
    r = _run(shell, 'printf "%s|%s" "$DV4_A" "$DV4_B"', cwd, env={"DV4_A": "it's $HOME", "DV4_B": "x\ny"})
    assert r.output == "it's $HOME|x\ny"
    r = _run(shell, 'echo "${DV4_A-unset}"', cwd)
    assert r.output.strip() == "unset"


@needs_shell
def test_stdin_is_dev_null(shell, cwd):
    t = time.monotonic()
    r = _run(shell, "read x; echo rc=$?; cat; echo done", cwd, timeout_s=10)
    assert r.status == "ok" and "rc=1" in r.output and "done" in r.output
    assert time.monotonic() - t < 8


@needs_shell
def test_bad_cwd(shell, tmp_path):
    r = _run(shell, "echo hi", str(tmp_path / "nope"))
    assert r.status == "bad_cwd" and r.error_code == INVALID_PATH


@needs_shell
def test_busy_shell_refuses_a_second_concurrent_call(shell, cwd):
    t = threading.Thread(target=_run, args=(shell, "sleep 1", cwd))
    t.start()
    time.sleep(0.3)
    try:
        with pytest.raises(RuntimeError):
            _run(shell, "echo hi", cwd)
    finally:
        t.join()


def _gone(proc) -> bool:
    import psutil

    try:
        return proc.status() == psutil.STATUS_ZOMBIE
    except psutil.Error:
        return True


@needs_shell
def test_timeout_kills_grandchildren_and_respawns(tmp_path, cwd):
    psutil = pytest.importorskip("psutil")
    sp = ShellProcess(SPEC, tmp_root=str(tmp_path))
    try:
        sp.start()
        old_pid = sp.pid
        assert old_pid is not None
        # Each grandchild records its OS pid (MSYS: /proc/<pid>/winpid is the Windows pid; the
        # Cygwin-style fork chain hides it from psutil's parent links, so it is not walked).
        pidfile = os.path.join(cwd, "pids")
        rec = f"{{ cat /proc/$!/winpid 2>/dev/null || echo $!; }} >> '{pidfile}'"
        cmd = f"sleep 100 & {rec}; sleep 100 & {rec}; wait"
        box: dict[str, ShellResult] = {}
        th = threading.Thread(target=lambda: box.update(r=_run(sp, cmd, cwd, timeout_s=4)))
        th.start()
        th.join(timeout=30)
        r = box["r"]
        assert r.status == "timeout" and r.exit_code == bs.EXIT_TIMEOUT
        with open(pidfile) as fh:
            pids = [int(x) for x in fh.read().split()]
        assert len(pids) == 2, pids
        sleeps = []
        for pid in pids:
            try:
                sleeps.append(psutil.Process(pid))
            except psutil.NoSuchProcess:
                pass  # already reaped
        end = time.monotonic() + 5
        while time.monotonic() < end and not all(_gone(p) for p in sleeps):
            time.sleep(0.1)
        assert all(_gone(p) for p in sleeps)
        assert not psutil.pid_exists(old_pid) or _gone(psutil.Process(old_pid))
        assert r.respawned and sp.alive and sp.pid != old_pid
        nxt = _run(sp, "echo next", cwd)
        assert nxt.status == "ok" and nxt.output.strip() == "next" and not nxt.respawned
    finally:
        sp.close()


@needs_shell
def test_interrupt_gives_130_and_respawns(shell, cwd):
    cancel = threading.Event()
    threading.Timer(0.5, cancel.set).start()
    t = time.monotonic()
    r = shell.run(ShellCall("echo started; sleep 60", cwd), cancel)
    assert r.status == "interrupted" and r.exit_code == bs.EXIT_INTERRUPTED
    assert time.monotonic() - t < 20
    assert "started" in r.output  # output captured so far
    assert r.respawned and shell.alive
    assert _run(shell, "echo ok", cwd).output.strip() == "ok"


@needs_shell
def test_async_interrupt_event_and_task_cancel(shell, cwd):
    async def main() -> None:
        ev = asyncio.Event()
        task = asyncio.ensure_future(shell.arun(ShellCall("sleep 60", cwd), ev))
        await asyncio.sleep(0.4)
        ev.set()
        r = await asyncio.wait_for(task, 20)
        assert r.status == "interrupted" and r.exit_code == 130

        task = asyncio.ensure_future(shell.arun(ShellCall("sleep 60", cwd)))
        await asyncio.sleep(0.4)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 20)
        r = await shell.arun(ShellCall("echo fine", cwd))
        assert r.status == "ok" and r.output.strip() == "fine"

    asyncio.run(main())


@needs_shell
def test_dead_shell_is_reported_not_retried(tmp_path, cwd):
    marker = os.path.join(cwd, "count")
    sp = ShellProcess(SPEC, tmp_root=str(tmp_path))
    try:
        r = _run(sp, f"echo x >> '{marker}'; kill -9 $$; sleep 5", cwd, timeout_s=20)
        assert r.status == "shell_died" and r.error_code == ifc.SHELL_DIED and r.exit_code is None
        assert not sp.alive
        with open(marker) as fh:
            assert fh.read().count("x") == 1  # ran once, never retried
        nxt = _run(sp, "echo back", cwd)
        assert nxt.status == "ok" and nxt.respawned and nxt.output.strip() == "back"
    finally:
        sp.close()


@needs_shell
def test_recycle_after_n_calls(tmp_path, cwd):
    sp = ShellProcess(SPEC, tmp_root=str(tmp_path), recycle_calls=2)
    try:
        _run(sp, "true", cwd)
        first = sp.spawn_count
        _run(sp, "true", cwd)
        assert not sp.alive  # recycled after the 2nd call
        r = _run(sp, "true", cwd)
        assert r.status == "ok" and sp.spawn_count == first + 1
        assert sp.rss_bytes() is None or sp.rss_bytes() > 0
    finally:
        sp.close()


_MSYS_REWRITTEN = {"PATH", "HOME", "SHELL", "TMP", "TEMP", "TMPDIR", "LD_LIBRARY_PATH", "PWD", "OLDPWD", "SHLVL", "_"}


def _shell_env(env: dict[str, str], cwd: str, tmp: str) -> tuple[ShellResult, dict[str, str]]:
    sp = ShellProcess(SPEC, env=env, tmp_root=tmp)
    try:
        r = _run(sp, "env -0", cwd)
    finally:
        sp.close()
    assert r.status == "ok"
    return r, dict(item.split("=", 1) for item in r.output.split("\x00") if "=" in item)


@needs_shell
def test_shell_env_equals_scrubbed_worker_env(tmp_path, cwd):
    src = {**os.environ, **SECRETS}
    expected = bs.default_shell_env(src)
    r, seen = _shell_env(expected, cwd, str(tmp_path))
    for value in SECRETS.values():
        assert value not in r.output
    # Names the shell (or Git's launcher) sets on its own, whatever it is given: EXEPATH, MSYSTEM, ...
    minimal = {k: v for k, v in expected.items() if k.upper() in {"PATH", "SYSTEMROOT", "WINDIR"} and v}
    _, own = _shell_env(minimal, cwd, str(tmp_path))
    for name, value in expected.items():
        if name.upper() in _MSYS_REWRITTEN or not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", name):
            continue
        if name in own and seen.get(name) == own[name]:
            continue  # forced by the platform (e.g. PROCESSOR_ARCHITECTURE under x64 emulation)
        if value:
            assert seen.get(name) == value, name
        else:
            assert seen.get(name, "") == "", name
