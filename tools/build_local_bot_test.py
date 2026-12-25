"""Build the source-only Windows bot + Chrome test kit, excluding all runtime data."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from tempfile import NamedTemporaryFile
from zipfile import ZIP_DEFLATED, ZipFile

PROJECT_FILES = ("pyproject.toml", "uv.lock", "alembic.ini", "migrations/script.py.mako")
# Non-Python files of the package that the bot reads at run time (the rules "wording -> 1C work").
DATA_FILES = ("src/zakaz/work_rules.csv",)
# Keep the browser helper allowlist aligned with build_windows_1c.KIT_FILES.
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
    "Start_Bot.cmd",
    "setup_local_bot.py",
    "secret_input.py",
    "run_local_bot.py",
    "run_mileage_hidden.py",
    "README_BOT_RU.md",
)
ARCHIVE_ROOT = "ZAKAZ-1C"


def _checked_path(root: Path, relative: str, *, directory: bool = False) -> Path:
    path = root
    for part in Path(relative).parts:
        path = path / part
        if path.is_symlink():
            raise ValueError(f"Symlink is not allowed in kit sources: {relative}")
    valid = path.is_dir() if directory else path.is_file()
    if not valid:
        raise ValueError(f"Missing regular kit source: {relative}")
    return path


def _source_files(root: Path) -> dict[str, Path]:
    files = {
        f".bot-source/{name}": _checked_path(root, name) for name in PROJECT_FILES
    }
    for tree in ("src/zakaz", "migrations"):
        directory = _checked_path(root, tree, directory=True)
        python_files = 0
        for path in sorted(directory.rglob("*")):
            relative = path.relative_to(root)
            if path.is_symlink():
                raise ValueError(f"Symlink is not allowed in kit sources: {relative}")
            if any(part.startswith(".") or part == "__pycache__" for part in relative.parts):
                continue
            if path.is_file() and path.suffix == ".py":
                _checked_path(root, relative.as_posix())
                files[f".bot-source/{relative.as_posix()}"] = path
                python_files += 1
        if not python_files:
            raise ValueError(f"No Python sources found: {tree}")
    for name in DATA_FILES:
        files[f".bot-source/{name}"] = _checked_path(root, name)
    for name in KIT_FILES:
        files[name] = _checked_path(root, f"tools/windows_1c/{name}")
    return files


def build_archive(destination: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    payload = {
        f"{ARCHIVE_ROOT}/{name}": path.read_bytes()
        for name, path in sorted(_source_files(root).items())
    }
    manifest = {
        "format": 1,
        "files": {name: hashlib.sha256(data).hexdigest() for name, data in payload.items()},
    }
    payload[f"{ARCHIVE_ROOT}/BUILD_INFO.json"] = (
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
    ).encode("utf-8")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=destination.parent, prefix=".zakaz-kit-", delete=False) as temp:
        temporary = Path(temp.name)
    try:
        with ZipFile(temporary, "w", compression=ZIP_DEFLATED) as archive:
            for name, data in payload.items():
                archive.writestr(name, data)
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "output", nargs="?", type=Path, default=Path("zakaz-bot-local-test-windows.zip")
    )
    args = parser.parse_args()
    build_archive(args.output)
    print(args.output)
