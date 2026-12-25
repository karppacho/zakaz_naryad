"""Build a source-only local 1C kit; never include runtime profiles or reports."""

from __future__ import annotations

import argparse
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

KIT_FILES = (
    "Start_1C.cmd",
    "launch_1c.py",
    "table_probe.py",
    "grid_reader.py",
    "document_reader.py",
    "contract_pager.ps1",
    "requirements.in",
    "requirements.lock",
    "README_RU.md",
    ".gitignore",
)


def build_archive(destination: Path) -> None:
    source = Path(__file__).resolve().parent / "windows_1c"
    for name in KIT_FILES:
        path = source / name
        if not path.is_file() or path.is_symlink():
            raise ValueError(f"Missing regular kit file: {name}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(destination, "w", compression=ZIP_DEFLATED) as archive:
        for name in KIT_FILES:
            archive.write(source / name, f"ZAKAZ-1C/{name}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    build_archive(args.output)
    print(args.output)
