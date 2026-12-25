"""Run the scheduled mileage command without opening a window in the operator's session."""

import json
import os
import re
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile

# This wrapper runs outside the installed package. Never persist the child's raw stderr.
_DATABASE_STAGES = {
    "load_catalog", "load_trusted_history", "reconcile_registry", "load_readings", "claim_binding",
    "save_readings", "load_track_state", "save_track", "load_binding_recovery", "calculate_vehicle",
    "save_vehicle", "complete_roster", "open_database",
}


def _database_error(stderr: bytes) -> dict | None:
    for line in stderr.splitlines():
        match = re.fullmatch(
            rb"ZAKAZ_DB_FAILURE stage=([a-z_]+) sqlite=(SQLITE_[A-Z_0-9]+|unknown) code=(-1|[0-9]{1,5})", line,
        )
        if match:
            stage, name, code = match[1].decode("ascii"), match[2].decode("ascii"), int(match[3])
            if stage in _DATABASE_STAGES and (name == "unknown" or getattr(sqlite3, name, None) == code):
                return {"stage": stage, "sqlite": name, "code": code}
    return None


def save_status(database: str, started: str, finished: str | None, exit_code: int | None,
                database_error: dict | None = None) -> None:
    destination = Path(database).with_suffix(".mileage-run.json")
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=destination.parent, delete=False) as stream:
            temporary = Path(stream.name)
            status = {"started_at": started, "finished_at": finished, "exit_code": exit_code}
            if database_error is not None:
                status["database_error"] = database_error
            json.dump(status, stream)
        os.replace(temporary, destination)
    except OSError:
        # A locked or read-only status file must never change the worker's result.
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def main(database: str) -> int:
    wrapper = Path(__file__).resolve()
    project = wrapper.parents[2]
    executable = Path(sys.executable).with_name("python.exe")
    command = [str(executable), "-X", "utf8"]
    if wrapper.parent.name != "windows_1c":
        # In a versioned kit, never fall back to an older editable installation.
        # The scheduler's existing working directory still supplies operator settings.
        project = Path.cwd()
        source = wrapper.parent / ".bot-source" / "src"
        command.extend([
            "-I", "-c",
            "import runpy,sys; from pathlib import Path; src = sys.argv.pop(1); "
            "sys.path.insert(0, src); import zakaz; "
            "Path(zakaz.__file__).resolve().relative_to(Path(src).resolve()); "
            "runpy.run_module('zakaz.cli', run_name='__main__', alter_sys=True)",
            str(source),
        ])
    else:
        command.extend(["-m", "zakaz.cli"])
    started = datetime.now(UTC).isoformat()
    save_status(database, started, None, None)
    diagnostic = None
    try:
        child = subprocess.run(
            [*command, "mileage-daily", "--database", database],
            cwd=project,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            creationflags=subprocess.CREATE_NO_WINDOW,
            check=False,
        )
        result = child.returncode
        if result:
            diagnostic = _database_error(child.stderr)
    except OSError:
        result = 1
    save_status(database, started, datetime.now(UTC).isoformat(), result, diagnostic)
    return result


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1]))
