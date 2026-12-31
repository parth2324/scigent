"""A plain analysis script: reads a CSV next to it, writes a summary."""

import csv
from pathlib import Path

from helpers import mean

DATA = Path(__file__).parent / "data"


def main() -> None:
    with open(DATA / "values.csv", encoding="utf-8") as f:
        values = [float(row["value"]) for row in csv.DictReader(f)]
    (DATA / "summary.txt").write_text(f"n={len(values)} mean={mean(values):.3f}\n", encoding="utf-8")
    print("done")


if __name__ == "__main__":
    main()
