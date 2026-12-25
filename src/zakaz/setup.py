"""Local configuration editing. Secrets never become command arguments or logs."""
import os
import re
import tempfile
from pathlib import Path


def update_env(path: Path, values: dict[str, str]) -> None:
    """Preserve other dotenv settings; replace requested keys atomically with mode 0600."""
    for key, value in values.items():
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*", key) or re.search(r"[\r\n\x00]", value):
            raise ValueError("Недопустимый параметр конфигурации")
    if path.is_symlink():
        raise ValueError("Файл конфигурации не должен быть символической ссылкой")
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    result = []
    remaining = dict(values)
    replaced = set()
    for line in text.splitlines():
        match = re.match(r"\s*(?:export\s+)?([A-Z][A-Z0-9_]*)\s*=", line)
        key = match.group(1) if match else None
        if key in values:
            # Remove duplicate assignments instead of allowing a stale later one.
            if key not in replaced:
                result.append(f"{key}={values[key]}")
                replaced.add(key)
                remaining.pop(key, None)
        else:
            result.append(line)
    result.extend(f"{key}={value}" for key, value in remaining.items())
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(prefix=".zakaz-env-", dir=path.parent)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write("\n".join(result) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
