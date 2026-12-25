"""WS1: active-directory path semantics (resolve, ``..``, symlinks, Windows, NUL, FUSE; child checks)."""

from __future__ import annotations

import ast
import os
import sys
from pathlib import Path

import pytest

from scigent.code_dev import interfaces as I
from scigent.code_dev.workspace import active_dir as A
from scigent.code_dev.workspace.active_dir import (
    ActiveDir,
    Refusal,
    change_dir,
    check_active_dir,
    display,
    is_within,
    make_active_dir,
    relativize_for_share,
    resolve_path,
    validate_child_dir,
)

REPO = Path(__file__).resolve().parents[3]
WIN = os.name == "nt"
windows_only = pytest.mark.skipif(not WIN, reason="Windows path semantics")
posix_only = pytest.mark.skipif(WIN, reason="POSIX path semantics")


def _link_dir(target: Path, link: Path) -> None:
    """A directory symlink, or a junction on Windows when symlinks need privileges."""
    try:
        os.symlink(target, link, target_is_directory=True)
        return
    except (OSError, NotImplementedError):
        pass
    if WIN:
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
        return
    pytest.skip("cannot create a directory symlink here")


@pytest.fixture
def tree(tmp_path: Path) -> dict[str, Path]:
    """root/{src/kernel, sibling, srcx}, outside/, root/src/esc -> outside (link)."""
    root = tmp_path / "root"
    (root / "src" / "kernel").mkdir(parents=True)
    (root / "sibling").mkdir()
    (root / "srcx").mkdir()
    (root / "src" / "file.py").write_text("x = 1\n", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    return {"tmp": tmp_path, "root": root, "src": root / "src", "outside": outside}


def _ok(res: A.ResolvedPath) -> A.ResolvedPath:
    assert res.ok, res.refusal
    return res


def _reason(obj: object) -> str | None:
    refusal = obj.refusal if isinstance(obj, A.ResolvedPath) else obj
    assert isinstance(refusal, Refusal), obj
    return refusal.detail.get("reason")


# --------------------------------------------------------------------------------------------
# make_active_dir / key identity
# --------------------------------------------------------------------------------------------


def test_make_active_dir_normalises_and_keys_like_dir_key(tree: dict[str, Path]) -> None:
    raw = str(tree["src"]) + os.sep + "kernel" + os.sep + ".." + os.sep
    ad = make_active_dir(raw)
    assert ad.logical == os.path.normpath(str(tree["src"]))
    assert not ad.logical.endswith(("/", "\\"))
    assert ad.real == os.path.realpath(ad.logical)
    assert ad.key == I.dir_key(ad.logical) == os.path.normcase(ad.real)


@pytest.mark.parametrize("bad", ["", "   ", "rel/dir", "a\x00b", 42, None])
def test_make_active_dir_rejects_unusable(bad: object) -> None:
    with pytest.raises(ValueError):
        make_active_dir(bad)  # type: ignore[arg-type]


def test_make_active_dir_accepts_pathlike(tree: dict[str, Path]) -> None:
    assert make_active_dir(tree["root"]).logical == os.path.normpath(str(tree["root"]))


# --------------------------------------------------------------------------------------------
# resolve_path
# --------------------------------------------------------------------------------------------


def test_relative_absolute_dot_dotdot_trailing(tree: dict[str, Path]) -> None:
    cwd = make_active_dir(tree["src"])
    root = os.path.normpath(str(tree["root"]))
    assert _ok(resolve_path(cwd, "kernel")).logical == os.path.join(cwd.logical, "kernel")
    assert _ok(resolve_path(cwd, ".")).logical == cwd.logical
    assert _ok(resolve_path(cwd, "./kernel/")).logical == os.path.join(cwd.logical, "kernel")
    assert _ok(resolve_path(cwd, "..")).logical == root
    assert _ok(resolve_path(cwd, "../sibling/../srcx")).logical == os.path.join(root, "srcx")
    assert _ok(resolve_path(cwd, str(tree["outside"]))).logical == os.path.normpath(str(tree["outside"]))
    assert _ok(resolve_path(cwd, Path("kernel"))).logical == os.path.join(cwd.logical, "kernel")


def test_missing_path_still_resolves(tree: dict[str, Path]) -> None:
    cwd = make_active_dir(tree["src"])
    res = _ok(resolve_path(cwd, "not/there.py"))
    assert res.logical == os.path.join(cwd.logical, "not", "there.py")
    assert is_within(res.key, cwd.key)


def test_dotdot_above_filesystem_root_clamps(tree: dict[str, Path]) -> None:
    cwd = make_active_dir(tree["src"])
    res = _ok(resolve_path(cwd, os.sep.join([".."] * 64)))
    assert os.path.dirname(res.logical) == res.logical  # a filesystem root


def test_home_expansion(tree: dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tree["root"]))
    monkeypatch.setenv("USERPROFILE", str(tree["root"]))
    cwd = make_active_dir(tree["outside"])
    assert _ok(resolve_path(cwd, "~")).logical == os.path.normpath(str(tree["root"]))
    assert _ok(resolve_path(cwd, "~/src")).logical == os.path.join(os.path.normpath(str(tree["root"])), "src")
    assert _ok(resolve_path(cwd, "~user")).logical == os.path.join(cwd.logical, "~user")


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        ("", "empty"),
        ("  \t", "empty"),
        ("a\x00b", "nul_byte"),
        ("\x00", "nul_byte"),
        (b"x", "not_a_string"),
        (None, "not_a_string"),
    ],
)
def test_refuses_bad_spellings(tree: dict[str, Path], raw: object, reason: str) -> None:
    res = resolve_path(make_active_dir(tree["src"]), raw)  # type: ignore[arg-type]
    assert not res.ok and res.code == I.INVALID_PATH
    assert _reason(res) == reason
    assert "\x00" not in str(res.refusal.detail.get("path"))


def test_resolve_never_raises_on_garbage(tree: dict[str, Path]) -> None:
    cwd = make_active_dir(tree["src"])
    for raw in ["\ud800", "..\\..", "a" * 5000, "////", "\\\\", "::", "%s", "C:", "D:x", "\\\\?\\", "\\\\.\\x"]:
        resolve_path(cwd, raw)


def test_unresolved_path_cannot_become_active_dir(tree: dict[str, Path]) -> None:
    with pytest.raises(ValueError):
        resolve_path(make_active_dir(tree["src"]), "").as_active_dir()


# --------------------------------------------------------------------------------------------
# FUSE: refused by string analysis, never realpath'd
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("raw", ["/dbfs", "/dbfs/", "/dbfs/main/x", "//dbfs", "/./dbfs/a", "/tmp/../dbfs", "\\dbfs\\x"])
def test_fuse_mount_refused_without_touching_the_filesystem(
    tree: dict[str, Path], raw: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    cwd = make_active_dir(tree["src"])

    def tripwire(*_a: object, **_k: object) -> str:
        raise AssertionError("realpath called on a FUSE path")

    monkeypatch.setattr(A.os.path, "realpath", tripwire)
    res = resolve_path(cwd, raw)
    assert not res.ok and _reason(res) == "fuse_mount"


def test_fuse_lookalikes_allowed(tree: dict[str, Path]) -> None:
    cwd = make_active_dir(tree["src"])
    assert resolve_path(cwd, "dbfs").ok  # relative name, not the mount
    assert not A._is_mount_spelling("/dbfsx/a") and not A._is_mount_spelling("/data/dbfs")


@posix_only
def test_relative_path_from_cwd_under_mount_refused() -> None:
    cwd = ActiveDir("/dbfs/main", "/dbfs/main", "/dbfs/main")  # a stored row, never resolved
    res = resolve_path(cwd, "x")
    assert not res.ok and _reason(res) == "fuse_mount"
    with pytest.raises(ValueError):
        make_active_dir("/dbfs/main")


def test_mount_roots_match_fuse_scope() -> None:
    tree = ast.parse((REPO / "scigent" / "kernel" / "fuse_scope.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and getattr(node.target, "id", None) == "MOUNT_ROOTS":
            assert ast.literal_eval(node.value) == A.MOUNT_ROOTS
            return
    pytest.fail("MOUNT_ROOTS not found in kernel/fuse_scope.py")


# --------------------------------------------------------------------------------------------
# Symlinks: logical '..' vs real identity
# --------------------------------------------------------------------------------------------


def test_symlink_logical_vs_real(tree: dict[str, Path]) -> None:
    link = tree["root"] / "link"
    _link_dir(tree["outside"], link)
    (tree["outside"] / "inner").mkdir()
    cwd = make_active_dir(link)
    assert cwd.logical == os.path.normpath(str(link))
    assert cwd.key == make_active_dir(tree["outside"]).key  # identity follows the link
    inner = _ok(resolve_path(cwd, "inner"))
    assert inner.logical == os.path.join(cwd.logical, "inner")
    # '..' collapses lexically: back to root, not to the link target's parent (bash `cd -L`)
    up = _ok(resolve_path(cwd, ".."))
    assert up.logical == os.path.normpath(str(tree["root"]))
    assert up.key == make_active_dir(tree["root"]).key


# --------------------------------------------------------------------------------------------
# Windows
# --------------------------------------------------------------------------------------------


@windows_only
def test_windows_case_insensitive_identity(tree: dict[str, Path]) -> None:
    a = make_active_dir(str(tree["src"]))
    b = make_active_dir(str(tree["src"]).upper())
    c = make_active_dir(str(tree["src"]).replace("\\", "/"))
    assert a.key == b.key == c.key
    assert is_within(make_active_dir(str(tree["src"] / "kernel").swapcase()).key, a.key)


@windows_only
def test_windows_drive_letters_and_rooted(tree: dict[str, Path]) -> None:
    cwd = make_active_dir(tree["src"])
    drive = os.path.splitdrive(cwd.logical)[0]
    other = "Q:" if drive.upper() != "Q:" else "R:"
    assert _reason(resolve_path(cwd, f"{other}foo")) == "drive_relative"
    assert _ok(resolve_path(cwd, f"{other}\\foo")).logical == f"{other}\\foo"
    assert _ok(resolve_path(cwd, "\\rooted\\x")).logical == f"{drive}\\rooted\\x"
    assert _ok(resolve_path(cwd, drive.lower() + "\\")).logical.upper() == drive.upper() + "\\"


@windows_only
def test_windows_namespace_prefixes(tree: dict[str, Path]) -> None:
    cwd = make_active_dir(tree["outside"])
    long = _ok(resolve_path(cwd, "\\\\?\\" + str(tree["src"])))
    assert long.logical == os.path.normpath(str(tree["src"]))
    assert long.key == make_active_dir(tree["src"]).key
    unc = _ok(resolve_path(cwd, "\\\\?\\UNC\\srv\\share\\x"))
    assert unc.logical == "\\\\srv\\share\\x"
    assert _reason(resolve_path(cwd, "\\\\.\\PhysicalDrive0")) == "device_namespace"
    assert _reason(resolve_path(cwd, "//./COM1")) == "device_namespace"


@windows_only
@pytest.mark.parametrize(
    "name", ["NUL", "nul", "nul.txt", "CON", "con.py", "Aux", "COM1", "lpt9.log", "NUL .txt", "CONIN$"]
)
def test_windows_device_names_refused(tree: dict[str, Path], name: str) -> None:
    cwd = make_active_dir(tree["src"])
    assert _reason(resolve_path(cwd, name)) == "device_name"
    assert _reason(resolve_path(cwd, f"sub\\{name}\\x")) == "device_name"


@windows_only
@pytest.mark.parametrize("name", ["nulx", "console", "com10", "lpt0", "auxiliary.py"])
def test_windows_device_lookalikes_allowed(tree: dict[str, Path], name: str) -> None:
    assert resolve_path(make_active_dir(tree["src"]), name).ok


@windows_only
@pytest.mark.parametrize(
    "name", ["ab:stream", "sub\\a:stream", "file.txt::$DATA", "a?b", "a*b", "a<b", "a|b", 'a"b', "a\x01b"]
)
def test_windows_forbidden_characters_refused(tree: dict[str, Path], name: str) -> None:
    assert _reason(resolve_path(make_active_dir(tree["src"]), name)) == "forbidden_character"


@windows_only
def test_windows_unc_root_is_within() -> None:
    assert is_within("\\\\srv\\share\\x", "\\\\srv\\share")
    assert not is_within("\\\\srv\\sharex", "\\\\srv\\share")
    assert is_within("c:\\x", "c:\\")


@posix_only
def test_posix_leading_double_slash_collapses(tree: dict[str, Path]) -> None:
    cwd = make_active_dir(tree["src"])
    assert _ok(resolve_path(cwd, "//tmp/x")).logical == "/tmp/x"


# --------------------------------------------------------------------------------------------
# is_within
# --------------------------------------------------------------------------------------------


def test_is_within_component_wise() -> None:
    s = os.sep
    root = f"{s}a{s}b" if not WIN else "c:\\a\\b"
    assert is_within(root, root)
    assert is_within(root + os.sep + "c", root)
    assert not is_within(root + "c", root)  # sibling sharing a prefix
    assert not is_within(os.path.dirname(root), root)  # parent
    assert not is_within("", root) and not is_within(root, "")
    fs_root = os.path.splitdrive(root)[0] + os.sep
    assert is_within(root, fs_root)


# --------------------------------------------------------------------------------------------
# validate_child_dir: equal / sub / sibling / parent / '..' / symlink escape
# --------------------------------------------------------------------------------------------


def test_child_equal(tree: dict[str, Path]) -> None:
    parent = make_active_dir(tree["root"])
    assert validate_child_dir(parent, None) == parent
    assert validate_child_dir(parent, "") == parent
    assert validate_child_dir(parent, "   ") == parent
    assert validate_child_dir(parent, ".") == parent
    assert validate_child_dir(parent, str(tree["root"])) == parent


def test_child_sub(tree: dict[str, Path]) -> None:
    parent = make_active_dir(tree["root"])
    child = validate_child_dir(parent, "src/kernel")
    assert isinstance(child, ActiveDir)
    assert child.logical == os.path.join(parent.logical, "src", "kernel")
    assert display(child, relative_to=parent) == "./src/kernel"
    assert validate_child_dir(parent, str(tree["src"])) == make_active_dir(tree["src"])
    # a '..' that stays inside is fine
    assert validate_child_dir(parent, "src/kernel/../../sibling") == make_active_dir(tree["root"] / "sibling")


@pytest.mark.parametrize("req", ["..", "../outside", "src/../../outside", "../root/../outside"])
def test_child_parent_and_dotdot_escape_refused(tree: dict[str, Path], req: str) -> None:
    parent = make_active_dir(tree["root"])
    out = validate_child_dir(parent, req)
    assert isinstance(out, Refusal) and out.code == I.OUTSIDE_PARENT_SCOPE
    assert out.detail["reason"] == "child_outside_parent"
    assert out.detail["parent"] == parent.logical


def test_child_sibling_refused(tree: dict[str, Path]) -> None:
    parent = make_active_dir(tree["src"])
    for req in ["../sibling", str(tree["root"] / "srcx"), str(tree["outside"])]:
        out = validate_child_dir(parent, req)
        assert isinstance(out, Refusal) and out.code == I.OUTSIDE_PARENT_SCOPE, req


def test_child_symlink_escape_refused(tree: dict[str, Path]) -> None:
    _link_dir(tree["outside"], tree["root"] / "esc")
    parent = make_active_dir(tree["root"])
    out = validate_child_dir(parent, "esc")  # lexically inside, really outside
    assert isinstance(out, Refusal) and out.code == I.OUTSIDE_PARENT_SCOPE


def test_child_symlink_into_tree_allowed(tree: dict[str, Path]) -> None:
    _link_dir(tree["src"], tree["root"] / "alias")
    parent = make_active_dir(tree["root"])
    child = validate_child_dir(parent, "alias")
    assert isinstance(child, ActiveDir) and child.key == make_active_dir(tree["src"]).key


def test_child_must_be_a_directory(tree: dict[str, Path]) -> None:
    parent = make_active_dir(tree["root"])
    for req in ["src/file.py", "missing"]:
        out = validate_child_dir(parent, req)
        assert isinstance(out, Refusal) and out.code == I.INVALID_PATH and out.detail["reason"] == "not_a_directory"


def test_child_invalid_spelling(tree: dict[str, Path]) -> None:
    out = validate_child_dir(make_active_dir(tree["root"]), "a\x00b")
    assert isinstance(out, Refusal) and out.code == I.INVALID_PATH and out.detail["reason"] == "nul_byte"


def test_child_checked_against_parent_current_dir(tree: dict[str, Path]) -> None:
    parent_now = make_active_dir(tree["src"])  # the parent moved into src after starting at root
    out = validate_child_dir(parent_now, "../sibling")
    assert isinstance(out, Refusal)


# --------------------------------------------------------------------------------------------
# change_dir and check_active_dir
# --------------------------------------------------------------------------------------------


def test_cd_relative_and_dotdot_unbounded(tree: dict[str, Path]) -> None:
    cur = make_active_dir(tree["src"])
    assert change_dir(cur, "kernel") == make_active_dir(tree["src"] / "kernel")
    assert change_dir(cur, "..") == make_active_dir(tree["root"])
    assert change_dir(cur, str(tree["outside"])) == make_active_dir(tree["outside"])


def test_cd_target_must_be_existing_directory(tree: dict[str, Path]) -> None:
    cur = make_active_dir(tree["src"])
    for raw in ["missing", "file.py"]:
        out = change_dir(cur, raw)
        assert isinstance(out, Refusal) and out.code == I.INVALID_PATH and out.detail["reason"] == "not_a_directory"
    out = change_dir(cur, "")
    assert isinstance(out, Refusal) and out.detail["reason"] == "empty"


def test_cd_bound_parent_privileges(tree: dict[str, Path]) -> None:
    """Q2: a child spawned in src may go up to root (its parent's dir) but no further."""
    parent_scope = make_active_dir(tree["root"])

    def bound(target: ActiveDir) -> str | None:
        return None if is_within(target.key, parent_scope.key) else I.OUTSIDE_PARENT_SCOPE

    cur = make_active_dir(tree["src"])
    assert change_dir(cur, "..", bound=bound) == parent_scope
    out = change_dir(cur, "../..", bound=bound)
    assert isinstance(out, Refusal) and out.code == I.OUTSIDE_PARENT_SCOPE and out.detail["reason"] == "outside_scope"


def test_cd_bound_checked_before_existence(tree: dict[str, Path]) -> None:
    probed: list[str] = []

    def is_dir(p: str) -> bool:
        probed.append(p)
        return True

    out = change_dir(
        make_active_dir(tree["src"]), "../../x", bound=lambda _t: I.ACCESS_CONTRACT_REQUIRED, is_dir=is_dir
    )
    assert isinstance(out, Refusal) and out.code == I.ACCESS_CONTRACT_REQUIRED
    assert probed == []


def test_cd_bound_sees_resolved_target_through_symlink(tree: dict[str, Path]) -> None:
    _link_dir(tree["outside"], tree["root"] / "esc")
    root = make_active_dir(tree["root"])
    out = change_dir(root, "esc", bound=lambda t: None if is_within(t.key, root.key) else I.OUTSIDE_PARENT_SCOPE)
    assert isinstance(out, Refusal) and out.code == I.OUTSIDE_PARENT_SCOPE


def test_check_active_dir(tree: dict[str, Path]) -> None:
    assert check_active_dir(make_active_dir(tree["src"])) is None
    gone = make_active_dir(tree["root"] / "gone")
    out = check_active_dir(gone)
    assert isinstance(out, Refusal) and out.code == I.ACTIVE_DIR_MISSING and out.detail["path"] == gone.logical


# --------------------------------------------------------------------------------------------
# display and relativize_for_share
# --------------------------------------------------------------------------------------------


def test_display_forms(tree: dict[str, Path]) -> None:
    root = make_active_dir(tree["root"])
    assert display(root, relative_to=root) == "."
    assert display(make_active_dir(tree["src"] / "kernel"), relative_to=root) == "./src/kernel"
    assert display(make_active_dir(tree["outside"]), relative_to=root, home=str(tree["tmp"])) == "~/outside"
    assert display(root, home=str(tree["root"])) == "~"
    assert display(root, home=str(tree["outside"])) == root.logical
    assert display(str(tree["src"]), relative_to=root) == "./src"


def test_display_relative_through_symlink(tree: dict[str, Path]) -> None:
    _link_dir(tree["src"], tree["outside"] / "alias")
    root = make_active_dir(tree["root"])
    assert display(make_active_dir(tree["outside"] / "alias"), relative_to=root, home="") == "./src"


def test_relativize_for_share(tree: dict[str, Path]) -> None:
    root = make_active_dir(tree["root"])
    assert relativize_for_share(str(tree["root"]), root) == "."
    assert relativize_for_share(str(tree["src"] / "file.py"), root) == "./src/file.py"
    assert relativize_for_share(str(tree["src"] / "file.py"), root.logical) == "./src/file.py"
    assert relativize_for_share(str(tree["outside"] / "secret.txt"), root) == "<outside>/secret.txt"
    assert relativize_for_share(str(tree["root"]) + "x" + os.sep + "y.py", root) == "<outside>/y.py"
    assert relativize_for_share("src/a.py", root) == "./src/a.py"
    assert relativize_for_share("./src/../a.py", root) == "./a.py"
    assert relativize_for_share("../up/a.py", root) == "<outside>/a.py"
    assert relativize_for_share("", root) == "<outside>"
    assert relativize_for_share("a\x00b", root) == "<outside>"
    fs_root = os.path.splitdrive(root.logical)[0] + os.sep
    assert relativize_for_share(fs_root, root) == "<outside>"
    for out in (relativize_for_share(str(tree["outside"] / "s"), root),):
        assert str(tree["tmp"]) not in out and "\\" not in out


@windows_only
def test_relativize_for_share_windows_case(tree: dict[str, Path]) -> None:
    root = make_active_dir(tree["root"])
    assert relativize_for_share(str(tree["src"] / "File.py").upper(), root) == "./SRC/FILE.PY"
    assert relativize_for_share("D:rel.py", root) == "<outside>/rel.py"


# --------------------------------------------------------------------------------------------
# Purity
# --------------------------------------------------------------------------------------------


def test_active_dir_imports_only_stdlib_and_code_dev_pins() -> None:
    allowed_scigent = {"scigent.code_dev.interfaces", "scigent.code_dev.workspace.step_policy"}
    for name in ("active_dir.py", "context.py", "__init__.py"):
        src = (REPO / "scigent" / "code_dev" / "workspace" / name).read_text(encoding="utf-8")
        assert "\r\n" not in src, f"{name} must use LF endings"
        for node in ast.walk(ast.parse(src)):
            mods: list[str] = []
            if isinstance(node, ast.ImportFrom) and node.module:
                mods = [node.module]
            elif isinstance(node, ast.Import):
                mods = [a.name for a in node.names]
            for mod in mods:
                if mod.startswith("scigent"):
                    assert mod in allowed_scigent, (name, mod)
                else:
                    assert mod.split(".")[0] in sys.stdlib_module_names, (name, mod)


def test_refusals_carry_codes_from_interfaces(tree: dict[str, Path]) -> None:
    cwd = make_active_dir(tree["src"])
    outs = [
        resolve_path(cwd, "").refusal,
        validate_child_dir(cwd, ".."),
        change_dir(cwd, "missing"),
        check_active_dir(make_active_dir(tree["root"] / "gone")),
    ]
    for out in outs:
        assert isinstance(out, Refusal) and out.code in I.WORKSPACE_ERROR_CODES
        assert set(out.detail) >= {"reason", "path"}
