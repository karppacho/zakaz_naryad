"""Private, temporary copies of selected Заказ-наряд backup entries, never the active SQLite files."""

import hashlib
import json
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def verified_backup(directory: Path, *, include_mileage: bool = False):
    manifest = json.loads((directory / "backup-integrity.json").read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or not isinstance(manifest.get("files"), dict):
        raise ValueError("Нет перечня проверенных файлов резерва.")
    with tempfile.TemporaryDirectory(prefix="zakaz-audit-") as temp:
        workspace = Path(temp)
        targets = [workspace / "zakaz.db"]
        if include_mileage:
            targets.extend([workspace / "zakaz-pilot.db", workspace / "drivematics-reports/schedule.sqlite3"])
        for target in targets:
            source = directory / target.name
            expected = manifest["files"].get(target.name)
            if source.is_symlink() or not source.is_file() or not expected:
                raise ValueError("Нет проверенного файла резерва.")
            target.parent.mkdir(mode=0o700, exist_ok=True)
            shutil.copyfile(source, target)
            with target.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
                    raise ValueError("Контрольная сумма резерва не совпала.")
        yield workspace
