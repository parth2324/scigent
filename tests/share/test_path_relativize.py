"""Code-dev share export paths (CODE_DEV_RUNTIME_PLAN I9; 01 section 3.8).

Under the ROOT session's active directory a path ships as ``./rel``; any other absolute path as
``<outside>/basename``; a path that is (or contains) a guarded root ships as the workspace
placeholder, so a user-name directory never travels as a basename.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from typing import Any

import pytest
import sqlalchemy as sa
from state.ledger_support import add_message, add_session, make_sqlite_state_db

from scigent.config import ScigentConfig
from scigent.share.contract import RedactionPolicy, SnapshotPin
from scigent.share.redact import (
    WORKSPACE_PLACEHOLDER,
    redact_text,
    relativize_active_dir_paths,
    residual_path_spans,
)

SID = "a1b2c3d4-0000-4000-8000-0000000000d1"


@pytest.fixture
def root(tmp_path: Any) -> str:
    proj = tmp_path / "home" / "alice" / "proj"
    (proj / "src" / "kernel").mkdir(parents=True)
    return str(proj)


def test_paths_under_root_become_relative(root: str) -> None:
    inner = os.path.join(root, "src", "kernel", "agent.py")
    text, count = relativize_active_dir_paths(f"edited {inner} and {root} today", root)
    assert text == "edited ./src/kernel/agent.py and . today"
    assert count == 2
    assert root not in text


def test_outside_paths_are_reduced_to_basename(root: str, tmp_path: Any) -> None:
    other = str(tmp_path / "elsewhere" / "secret_layout" / "notes.txt")
    text, count = relativize_active_dir_paths(f"read {other}", root)
    assert text == "read <outside>/notes.txt"
    assert count == 1


def test_foreign_platform_absolute_paths_are_outside(root: str) -> None:
    posix = "/srv/team/layout/data.csv"
    win = r"D:\corp\team\layout\report.docx"
    text, _ = relativize_active_dir_paths(f"{posix} {win}", root)
    if os.name == "nt":
        assert "<outside>/data.csv" in text
    assert "<outside>/report.docx" in text
    assert "team" not in text and "corp" not in text


def test_guarded_root_or_ancestor_never_leaks_its_basename(root: str) -> None:
    home = os.path.dirname(root)  # .../home/alice
    text, _ = relativize_active_dir_paths(f"cd {home}", root)
    assert "alice" not in text
    assert text == f"cd {WORKSPACE_PLACEHOLDER}"
    policy_root = os.path.join(os.path.dirname(os.path.dirname(root)), "bob")
    text, _ = relativize_active_dir_paths(f"see {policy_root}", root, path_roots=(policy_root,))
    assert "bob" not in text


def test_uris_and_tilde_are_left_to_the_older_passes(root: str) -> None:
    for sample in ("s3://bucket/key/x", "~/proj/a.py"):
        text, count = relativize_active_dir_paths(sample, root)
        assert (text, count) == (sample, 0)


def test_outputs_are_not_absolute_path_shapes(root: str, tmp_path: Any) -> None:
    sample = f"{os.path.join(root, 'src', 'a.py')} {tmp_path / 'x' / 'y' / 'z.py'}"
    text, _ = relativize_active_dir_paths(sample, root)
    assert residual_path_spans(text) == []


def test_no_root_is_a_no_op() -> None:
    assert relativize_active_dir_paths("/a/b/c", "") == ("/a/b/c", 0)


def test_redact_text_applies_the_pass_only_with_an_active_dir(root: str, tmp_path: Any) -> None:
    inner = os.path.join(root, "src", "kernel", "agent.py")
    outside = str(tmp_path / "elsewhere" / "x" / "notes.txt")
    sample = f"{inner} {outside}"
    plain = redact_text(sample, RedactionPolicy(path_roots=(str(tmp_path),)))
    assert "./src/kernel/agent.py" not in plain.text and plain.text.count(WORKSPACE_PLACEHOLDER) == 2
    coded = redact_text(sample, RedactionPolicy(path_roots=(str(tmp_path),), active_dir_root=root))
    assert coded.text == "./src/kernel/agent.py <outside>/notes.txt"
    assert coded.paths_rewritten == 2 and coded.residual_paths == 0


def test_identity_runs_before_the_active_dir_pass(tmp_path: Any) -> None:
    root = str(tmp_path / "Users" / "owner@org.example" / "proj")
    policy = RedactionPolicy(owner_email="owner@org.example", owner_display_name="Ann", active_dir_root=root)
    out = redact_text(f"{os.path.join(root, 'a.py')} by owner@org.example", policy)
    assert out.text == "./a.py by Ann"
    assert "org.example" not in out.text


# --- end to end over a real (SQLite) StateDB -------------------------------------------------------


def test_export_reads_the_root_active_dir(monkeypatch: pytest.MonkeyPatch, root: str, tmp_path: Any) -> None:
    from scigent.share import export as ex
    from scigent.telemetry import identity as idm

    monkeypatch.setattr(idm, "build_identity_denylist", lambda *a, **k: idm.SecretIdentity(entries=()))
    ex._IDENTITY_CACHE.clear()
    db = make_sqlite_state_db()
    add_session(db, SID, last_turn_id=2)
    with db._engine.begin() as conn:
        conn.execute(sa.text("UPDATE sessions SET active_dir=:d WHERE id=:id"), {"d": root, "id": SID})
    inner = os.path.join(root, "src", "kernel", "agent.py")
    outside = str(tmp_path / "elsewhere" / "layout" / "notes.txt")
    add_message(db, SID, role="user", turn_id=1, text=f"fix {inner} using {outside}")
    last = add_message(
        db, SID, role="assistant", turn_id=1, text=json.dumps([{"type": "text", "text": f"done in {inner}"}])
    )

    def fake_freeze(sid: str, *, user_id_int: int, frozen_at: str, label_members: Any, **_kw: Any) -> SnapshotPin:
        with db._engine.begin() as conn:
            rows = [
                dict(r)
                for r in conn.execute(
                    sa.text(
                        "SELECT id, parent_session_id, title, active_agent_id, started_at, "
                        "1 AS spawn_order, NULL AS spawn_message_id FROM sessions WHERE id=:r"
                    ),
                    {"r": sid},
                ).mappings()
            ]
        members = label_members(rows, root_session_id=sid)
        return SnapshotPin(root_session_id=sid, members=tuple(members), message_watermark=last, frozen_at=frozen_at)

    monkeypatch.setattr(db, "freeze_share_pin", fake_freeze)
    html = ex.export_session_share_html(
        ScigentConfig(), db, SID, caller="local", now=datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
    ).html
    assert "./src/kernel/agent.py" in html
    assert "&lt;outside&gt;/notes.txt" in html
    assert root not in html and "elsewhere" not in html
