"""Copy the runtime icon/brand subset into the Qt shell's resources (dev-time tool, Qt-free).

Run: ``python branding/tools/sync_runtime_resources.py [--check]``

The app runs from source and from the bundle's ``app/`` copy of ``scigent/``; neither has
``branding/`` beside it, so the runtime subset is committed under
``scigent/platforms/qt/shell/resources/`` (docs/UI_PHASE_B.md §2.8):

    icons/scigent-{16,20,24,32,40,48,64,96,128,256,512}.png    == branding/icons/png/scigent-N.png
    icons/template/scigent-{16,18,22,32,36,44,64}Template.png  == branding/icons/template/...
    brand/scigent-{mark,wordmark,logo}.svg                     == branding/svg/... (currentColor kept)
    SOURCES.sha256   "<sha256>  <resource path>  <- <branding path>"

Every file is a byte copy; nothing is rendered. ``branding/tools/make_icons.py`` calls this
script at the end. ``--check`` writes nothing and exits 1 on any byte drift, a missing or extra
file under ``resources/``, or a stale manifest.
"""

from __future__ import annotations

import argparse
import hashlib
import sys
from pathlib import Path

BRANDING = Path(__file__).resolve().parent.parent
REPO = BRANDING.parent
RESOURCES = REPO / "scigent" / "platforms" / "qt" / "shell" / "resources"
MANIFEST = "SOURCES.sha256"

ICON_SIZES = (16, 20, 24, 32, 40, 48, 64, 96, 128, 256, 512)
TEMPLATE_SIZES = (16, 18, 22, 32, 36, 44, 64)
BRAND_SVGS = ("mark", "wordmark", "logo")


def mapping() -> list[tuple[str, str]]:
    """``(resource path, branding path)`` pairs, both POSIX and relative to their roots."""
    pairs = [(f"icons/scigent-{n}.png", f"icons/png/scigent-{n}.png") for n in ICON_SIZES]
    pairs += [
        (f"icons/template/scigent-{n}Template.png", f"icons/template/scigent-{n}Template.png") for n in TEMPLATE_SIZES
    ]
    pairs += [(f"brand/scigent-{k}.svg", f"svg/scigent-{k}.svg") for k in BRAND_SVGS]
    return pairs


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def manifest_text(pairs: list[tuple[str, str]], branding: Path = BRANDING) -> str:
    return "".join(f"{_sha((branding / src).read_bytes())}  {dst}  <- branding/{src}\n" for dst, src in pairs)


def check(resources: Path = RESOURCES, branding: Path = BRANDING) -> list[str]:
    """Return the list of problems (empty means in sync)."""
    problems: list[str] = []
    pairs = mapping()
    for dst, src in pairs:
        s, d = branding / src, resources / dst
        if not s.is_file():
            problems.append(f"missing source branding/{src}")
        elif not d.is_file():
            problems.append(f"missing {dst}")
        elif s.read_bytes() != d.read_bytes():
            problems.append(f"drift {dst} != branding/{src}")
    expected = {dst for dst, _ in pairs} | {MANIFEST}
    if resources.is_dir():
        for p in sorted(resources.rglob("*")):
            rel = p.relative_to(resources).as_posix()
            if p.is_file() and rel not in expected and "__pycache__" not in rel:
                problems.append(f"unexpected {rel}")
    m = resources / MANIFEST
    if not problems:
        if not m.is_file():
            problems.append(f"missing {MANIFEST}")
        elif m.read_bytes() != manifest_text(pairs, branding).encode():
            problems.append(f"stale {MANIFEST}")
    return problems


def sync(resources: Path = RESOURCES, branding: Path = BRANDING) -> int:
    pairs = mapping()
    expected = {dst for dst, _ in pairs} | {MANIFEST}
    if resources.is_dir():  # drop stale files from an older layout
        for p in sorted(resources.rglob("*"), reverse=True):
            rel = p.relative_to(resources).as_posix()
            if p.is_file() and rel not in expected and "__pycache__" not in rel:
                p.unlink()
            elif p.is_dir() and not any(p.iterdir()):
                p.rmdir()
    for dst, src in pairs:
        d = resources / dst
        d.parent.mkdir(parents=True, exist_ok=True)
        data = (branding / src).read_bytes()
        if not d.is_file() or d.read_bytes() != data:
            d.write_bytes(data)
    (resources / MANIFEST).write_bytes(manifest_text(pairs, branding).encode())
    return len(pairs)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--check", action="store_true", help="verify only; exit 1 on drift")
    args = ap.parse_args(argv)
    if args.check:
        problems = check()
        for p in problems:
            print(p, file=sys.stderr)
        if problems:
            print("runtime resources out of sync: run python branding/tools/sync_runtime_resources.py", file=sys.stderr)
            return 1
        print(f"runtime resources in sync ({RESOURCES.relative_to(REPO).as_posix()})")
        return 0
    n = sync()
    print(f"synced {n} files + {MANIFEST} into {RESOURCES.relative_to(REPO).as_posix()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
