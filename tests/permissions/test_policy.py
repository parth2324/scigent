"""Mode policy table (throttling plan D.2 step 2)."""

from __future__ import annotations

import pytest

from scigent.permissions import policy


@pytest.mark.parametrize(
    ("tool", "args", "category"),
    [
        ("Read", {}, "read"),
        ("Write", {}, "write"),
        ("Edit", {}, "write"),
        ("Bash", {"command": "rm -rf build"}, "shell"),
        ("Bash", {"command": "git status"}, "read"),
        ("Bash", {"command": "ls -la | grep x"}, "read"),
        ("Bash", {"command": "ls > out.txt"}, "shell"),
        ("Bash", {"command": "git push"}, "shell"),
        ("Bash", {"command": "find . -delete"}, "shell"),
        ("Bash", {"command": "cat a; rm b"}, "shell"),
        ("Bash", {"command": "echo $(whoami)"}, "shell"),
        ("WebFetch", {}, "network"),
        ("Agent", {}, "spawn"),
        ("mcp__scigent_tools__delegate_task", {}, "spawn"),
        ("AskUserQuestion", {}, "question"),
        ("mcp__scigent_tools__memory", {}, "other"),
    ],
)
def test_classify(tool: str, args: dict, category: str) -> None:
    assert policy.classify(tool, args) == category


def test_unconfigured_mode_keeps_todays_behaviour() -> None:
    for tool in ("Write", "Bash", "WebFetch", "Agent", "Read", "mcp__scigent_tools__memory"):
        assert policy.mode_verdict(tool, {"command": "rm x"}, None) == "allow"
    assert policy.mode_verdict("AskUserQuestion", {}, None) == "ask"


def test_table_cells() -> None:
    assert [policy.mode_verdict("Write", {}, m) for m in range(4)] == ["ask", "ask", "allow", "allow"]
    assert [policy.mode_verdict("Read", {}, m) for m in range(4)] == ["allow"] * 4
    # Q5: step-by-step allows no children at all.
    assert policy.mode_verdict("Agent", {}, 0) == "deny"
    assert policy.mode_verdict("Agent", {}, 3) == "allow"
    # read-only bash is auto-allowed even at mode 0 (Q5)
    assert policy.mode_verdict("Bash", {"command": "git log -3"}, 0) == "allow"
    assert policy.mode_verdict("Bash", {"command": "pytest"}, 0) == "ask"


def test_invalid_mode_is_most_restrictive() -> None:
    assert policy.verdict_for("write", 9) == "ask"
    assert policy.verdict_for("spawn", True) == "deny"  # type: ignore[arg-type]


# Review finding 5: PowerShell grouping/subexpressions and writing or executing flags of allowlisted
# programs must never classify as a read (modes 0 and 1 would auto-allow them).
@pytest.mark.parametrize(
    ("tool", "command"),
    [
        ("PowerShell", "echo (Remove-Item -Recurse -Force src)"),
        ("PowerShell", "cat @(Set-Content a.py x)"),
        ("PowerShell", 'echo "$(Remove-Item x)"'),
        ("PowerShell", "ls | where { $_.Delete() }"),
        ("PowerShell", "ls | % Delete"),
        ("PowerShell", "sort \u2013o main.py"),
        ("Bash", "echo $HOME"),
        ("Bash", "rg --pre ./x.sh foo ."),
        ("Bash", "rg --pre=./x.sh foo ."),
        ("Bash", "sort -o main.py /dev/null"),
        ("Bash", "sort -uomain.py a"),
        ("Bash", "sort --output=main.py a"),
        ("Bash", "sort --out=main.py a"),
        ("Bash", "sort --compress-program=./x a"),
        ("Bash", "sort /O main.py a"),
        ("Bash", "git diff --output=src/main.py"),
        ("Bash", "git log --output src/main.py"),
        ("Bash", "git show --outp=x HEAD"),
        ("Bash", "git diff --ext-diff"),
        ("Bash", "git branch newbranch"),
        ("Bash", "git remote add evil https://x"),
        ("Bash", "tree -o out.txt"),
        ("Bash", "tree --output=out.txt"),
        ("Bash", "date -s 2020-01-01"),
        ("Bash", "file -C -m magic"),
        ("Bash", "uniq in.txt out.txt"),
        ("Bash", "find . -fprint0 out"),
        ("Bash", "./cat x"),
        ("Bash", "bin/ls"),
        ("Bash", "ls || rm x"),
        ("mcp__scigent_tools__bash", "sort -o main.py a"),
    ],
)
def test_writing_or_executing_shell_is_never_read(tool: str, command: str) -> None:
    assert policy.classify(tool, {"command": command}) == "shell"
    assert policy.mode_verdict(tool, {"command": command}, 0) == "ask"


@pytest.mark.parametrize(
    "command",
    [
        "git log --oneline -5",
        "git diff --stat",
        "git branch -a",
        "git branch --show-current",
        "git remote -v",
        "git remote get-url origin",
        "sort -u names.txt",
        "rg -n foo src",
        "tree -L 2",
        "uniq -c sorted.txt",
        "cat a.txt | sort | uniq -c",
    ],
)
def test_plain_reads_stay_read(command: str) -> None:
    assert policy.classify("Bash", {"command": command}) == "read"
