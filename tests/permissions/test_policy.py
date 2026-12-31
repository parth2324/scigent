"""Mode policy table (throttling plan D.2 step 2)."""

from __future__ import annotations

import pytest

from scigent.permissions import policy

BASH = "mcp__scigent_tools__contract_bash"

@pytest.mark.parametrize(
    ("tool", "args", "category"),
    [
        ("mcp__scigent_tools__contract_read", {}, "workspace_read"),
        ("mcp__scigent_tools__contract_write_file", {}, "code_write"),
        ("mcp__scigent_tools__contract_edit", {}, "code_write"),
        ("Read", {}, "other"),  # no native CLI tool has a category of its own
        (BASH, {"command": "rm -rf build"}, "shell"),
        (BASH, {"command": "git status"}, "read"),
        (BASH, {"command": "ls -la | grep x"}, "read"),
        (BASH, {"command": "ls > out.txt"}, "shell"),
        (BASH, {"command": "git push"}, "shell"),
        (BASH, {"command": "find . -delete"}, "shell"),
        (BASH, {"command": "cat a; rm b"}, "shell"),
        (BASH, {"command": "echo $(whoami)"}, "shell"),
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
    for tool in (BASH, "WebFetch", "Agent", "mcp__scigent_tools__memory"):
        assert policy.mode_verdict(tool, {"command": "rm x"}, None) == "allow"
    assert policy.mode_verdict("AskUserQuestion", {}, None) == "ask"


def test_table_cells() -> None:
    assert [policy.mode_verdict("WebFetch", {}, m) for m in range(4)] == ["ask", "ask", "allow", "allow"]
    assert [policy.mode_verdict("mcp__scigent_tools__contract_read", {}, m) for m in range(4)] == ["allow"] * 4
    # Q5: step-by-step allows no children at all.
    assert policy.mode_verdict("Agent", {}, 0) == "deny"
    assert policy.mode_verdict("Agent", {}, 3) == "allow"
    # read-only bash is auto-allowed even at mode 0 (Q5)
    assert policy.mode_verdict(BASH, {"command": "git log -3"}, 0) == "allow"
    assert policy.mode_verdict(BASH, {"command": "pytest"}, 0) == "ask"


def test_invalid_mode_is_most_restrictive() -> None:
    assert policy.verdict_for("shell", 9) == "ask"
    assert policy.verdict_for("spawn", True) == "deny"  # type: ignore[arg-type]


# Review finding 5: PowerShell grouping/subexpressions and writing or executing flags of allowlisted
# programs must never classify as a read (modes 0 and 1 would auto-allow them).
@pytest.mark.parametrize(
    ("tool", "command"),
    [
        (BASH, "echo (Remove-Item -Recurse -Force src)"),
        (BASH, "cat @(Set-Content a.py x)"),
        (BASH, 'echo "$(Remove-Item x)"'),
        (BASH, "ls | where { $_.Delete() }"),
        (BASH, "ls | % Delete"),
        (BASH, "sort \u2013o main.py"),
        (BASH, "echo $HOME"),
        (BASH, "rg --pre ./x.sh foo ."),
        (BASH, "rg --pre=./x.sh foo ."),
        (BASH, "sort -o main.py /dev/null"),
        (BASH, "sort -uomain.py a"),
        (BASH, "sort --output=main.py a"),
        (BASH, "sort --out=main.py a"),
        (BASH, "sort --compress-program=./x a"),
        (BASH, "sort /O main.py a"),
        (BASH, "git diff --output=src/main.py"),
        (BASH, "git log --output src/main.py"),
        (BASH, "git show --outp=x HEAD"),
        (BASH, "git diff --ext-diff"),
        (BASH, "git branch newbranch"),
        (BASH, "git remote add evil https://x"),
        (BASH, "tree -o out.txt"),
        (BASH, "tree --output=out.txt"),
        (BASH, "date -s 2020-01-01"),
        (BASH, "file -C -m magic"),
        (BASH, "uniq in.txt out.txt"),
        (BASH, "find . -fprint0 out"),
        (BASH, "./cat x"),
        (BASH, "bin/ls"),
        (BASH, "ls || rm x"),
        (BASH, "sort -o main.py a"),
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
    assert policy.classify(BASH, {"command": command}) == "read"
