"""Deterministic path patterns the check should resolve (and allow inside the reach)."""

import os
from pathlib import Path

import pandas as pd

HERE = Path(__file__).parent
DATA = HERE / "data"
OUT = HERE / "out"


def out_file(name: str) -> Path:
    return OUT / f"{name}.csv"


def save(df: pd.DataFrame, target: Path) -> None:
    df.to_csv(target, index=False)


def main() -> None:
    OUT.mkdir(exist_ok=True)
    for path in sorted(DATA.glob("*.csv")):           # anything under data/
        df = pd.read_csv(path)
        save(df, out_file(path.stem))                  # anything under out/ (param + return value)
    for i, cond in enumerate(["control", "treated"]):
        with open(OUT / f"run_{i:03d}_{cond}.txt", "w") as fh:   # numbered file under out/
            fh.write(cond)
    for name in os.listdir(DATA):
        print(os.path.getsize(os.path.join(DATA, name)))
    for root, _dirs, files in os.walk(DATA):
        for f in files:
            open(os.path.join(root, f)).close()        # read under data/
    log = OUT / "log.txt" if os.name == "nt" else OUT / "log-posix.txt"
    log.write_text("ok")
    (OUT / "old.txt").unlink(missing_ok=True)


if __name__ == "__main__":
    main()
