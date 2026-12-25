#!/usr/bin/env python3
"""Make the PySide6 wheel's Qt frameworks signable, and thin universal2 Mach-O files to one arch.

    python3 packaging/macos/normalize_qt_frameworks.py <Contents/Resources> --arch arm64|x86_64

Wheels cannot carry symlinks, so the frameworks in the PySide6 wheel arrive *flattened*: no
``Versions/Current`` link, and the top-level ``<Name>`` binary / ``Resources`` are duplicate copies
of ``Versions/A``. ``codesign`` rejects that layout ("bundle format is ambiguous" / "unsealed
contents present in the bundle root"). This restores the canonical layout (what PyInstaller's Qt
hooks rebuild too):

    Name.framework/Versions/A/{Name, Resources, ...}   the only real files
    Name.framework/Versions/Current -> A
    Name.framework/Name -> Versions/Current/Name
    Name.framework/Resources -> Versions/Current/Resources

Every top-level entry other than ``Versions`` becomes such a link (a copy that exists in ``A`` is
deleted; an entry only at the top is moved into ``A`` first). Qt's install names already point into
``Versions/A`` (``@rpath/QtCore.framework/Versions/A/QtCore``), so nothing needs relinking.

``--arch``: the macOS wheel is universal2 but each DMG targets one arch, so every fat Mach-O under the
directory is thinned with ``lipo -thin`` (roughly halves PySide6 on disk). Run BEFORE signing.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path


def normalize_framework(fw: Path) -> bool:
    """Canonicalise one ``*.framework``; returns True when anything changed."""
    versions = fw / "Versions"
    current = versions / "Current"
    if current.is_symlink():
        return False  # already canonical
    real = versions / "A"
    if not real.is_dir():
        # A framework with no Versions/ at all: everything at the top becomes Versions/A.
        real.mkdir(parents=True)
    if current.exists():  # a flattened copy of A
        shutil.rmtree(current) if current.is_dir() else current.unlink()
    os.symlink("A", current)
    for entry in list(fw.iterdir()):
        if entry.name == "Versions":
            continue
        target = real / entry.name
        if target.exists():
            shutil.rmtree(entry) if entry.is_dir() and not entry.is_symlink() else entry.unlink()
        else:
            shutil.move(str(entry), str(target))
        os.symlink(f"Versions/Current/{entry.name}", entry)
    return True


def frameworks(root: Path) -> list[Path]:
    """Every ``*.framework`` under ``root``, deepest first (nested frameworks are sealed before their parent)."""
    found = [p for p in root.rglob("*.framework") if p.is_dir() and not p.is_symlink()]
    return sorted(found, key=lambda p: len(p.parts), reverse=True)


def thin(root: Path, arch: str) -> int:
    """``lipo -thin`` every fat Mach-O under ``root`` to ``arch``; returns how many were thinned."""
    n = 0
    for f in root.rglob("*"):
        if not f.is_file() or f.is_symlink():
            continue
        try:
            with open(f, "rb") as fh:
                magic = fh.read(4)
        except OSError:
            continue
        if magic not in (b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca"):  # FAT_MAGIC (either byte order)
            continue
        archs = subprocess.run(["lipo", "-archs", str(f)], capture_output=True, text=True)
        if archs.returncode != 0 or arch not in archs.stdout.split() or len(archs.stdout.split()) < 2:
            continue  # a Java class file shares the magic; or nothing to thin
        tmp = f.with_name(f.name + ".thin")
        subprocess.run(["lipo", "-thin", arch, str(f), "-output", str(tmp)], check=True)
        mode = f.stat().st_mode
        os.replace(tmp, f)
        os.chmod(f, mode)
        n += 1
    return n


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("resources", type=Path, help="Scigent.app/Contents/Resources")
    ap.add_argument("--arch", help="thin universal Mach-O files to this arch (arm64 / x86_64)")
    args = ap.parse_args()
    root = args.resources.resolve()
    if args.arch:
        print(f"thinned {thin(root, args.arch)} universal Mach-O files to {args.arch}", flush=True)
    changed = [fw for fw in frameworks(root) if normalize_framework(fw)]
    print(f"normalized {len(changed)} framework(s): {', '.join(sorted(f.name for f in changed)) or '-'}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
