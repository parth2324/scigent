"""The session-ledger digest module was retired with LEDGER_ONLY; nothing may reintroduce it."""

from __future__ import annotations

import pytest


def test_digest_module_is_gone() -> None:
    with pytest.raises(ModuleNotFoundError):
        __import__("scigent.state.session_ledger_digest")
