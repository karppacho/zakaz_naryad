import json
import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tools.windows_1c import run_mileage_hidden as worker


def test_hidden_worker_records_lifecycle_and_returns_child_result(tmp_path, monkeypatch):
    database = str(tmp_path / "pilot.db")
    journal = tmp_path / "pilot.mileage-run.json"
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)

    def run(argv, **kwargs):
        assert argv == [
            str(Path(sys.executable).with_name("python.exe")), "-X", "utf8", "-m",
            "zakaz.cli", "mileage-daily", "--database", database,
        ]
        assert kwargs == dict(
            cwd=Path(worker.__file__).resolve().parents[2], creationflags=0x08000000,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=False,
        )
        status = json.loads(journal.read_text(encoding="utf-8"))
        assert status == {"started_at": status["started_at"], "finished_at": None, "exit_code": None}
        return SimpleNamespace(returncode=39, stderr=b"untrusted traceback")

    monkeypatch.setattr(subprocess, "run", run)
    assert worker.main(database) == 39
    status = json.loads(journal.read_text(encoding="utf-8"))
    assert status["exit_code"] == 39
    assert set(status) == {"started_at", "finished_at", "exit_code"}
    assert datetime.fromisoformat(status["started_at"]) <= datetime.fromisoformat(status["finished_at"])


def test_hidden_worker_only_keeps_safe_database_diagnostic_and_clears_on_restart(tmp_path, monkeypatch):
    database = str(tmp_path / "pilot.db")
    journal = tmp_path / "pilot.mileage-run.json"
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    diagnostic = b"ZAKAZ_DB_FAILURE stage=claim_binding sqlite=SQLITE_BUSY code=5"
    errors = b"private trace\n" + diagnostic + b"\r\nprivate operands\xff"
    monkeypatch.setattr(subprocess, "run", Mock(side_effect=[
        SimpleNamespace(returncode=1, stderr=errors),
        SimpleNamespace(returncode=0, stderr=errors),
    ]))
    assert worker.main(database) == 1
    failed = json.loads(journal.read_text(encoding="utf-8"))
    assert failed["database_error"] == {"stage": "claim_binding", "sqlite": "SQLITE_BUSY", "code": 5}
    assert "private" not in journal.read_text(encoding="utf-8")
    assert worker.main(database) == 0
    assert "database_error" not in json.loads(journal.read_text(encoding="utf-8"))


@pytest.mark.parametrize("line", [
    b"ZAKAZ_DB_FAILURE stage=private sqlite=SQLITE_BUSY code=5",
    b"ZAKAZ_DB_FAILURE stage=claim_binding sqlite=SQLITE_SECRET code=5",
    b"ZAKAZ_DB_FAILURE stage=claim_binding sqlite=SQLITE_BUSY code=1",
    b"ZAKAZ_DB_FAILURE stage=claim_binding sqlite=SQLITE_BUSY code=5 SELECT private",
    b"unknown",
])
def test_hidden_worker_rejects_noncanonical_diagnostics(tmp_path, monkeypatch, line):
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(subprocess, "run", Mock(return_value=SimpleNamespace(returncode=1, stderr=line)))
    assert worker.main(str(tmp_path / "pilot.db")) == 1
    status = json.loads((tmp_path / "pilot.mileage-run.json").read_text(encoding="utf-8"))
    assert "database_error" not in status


def test_hidden_worker_understands_daily_cli_failure(monkeypatch, capsys):
    import sqlite3

    import typer

    from zakaz import mileage_commands
    from zakaz.mileage_daily import MileageDatabaseError

    async def busy(*args, **kwargs):
        error = sqlite3.OperationalError("sensitive driver data")
        error.sqlite_errorname, error.sqlite_errorcode = "SQLITE_BUSY", sqlite3.SQLITE_BUSY
        raise MileageDatabaseError("save_vehicle", error)

    monkeypatch.setattr(mileage_commands, "_sync", busy)
    with pytest.raises(typer.Exit) as failure:
        mileage_commands.mileage_daily(database=None, days_per_car=4)
    assert failure.value.exit_code == 1
    stderr = capsys.readouterr().err
    assert "sensitive driver data" not in stderr
    assert worker._database_error(stderr.encode()) == {
        "stage": "save_vehicle", "sqlite": "SQLITE_BUSY", "code": sqlite3.SQLITE_BUSY,
    }


def test_versioned_mileage_worker_uses_only_kit_code_with_existing_working_directory(tmp_path, monkeypatch):
    kit = tmp_path / "release" / "ZAKAZ-1C"
    source = kit / ".bot-source" / "src" / "zakaz"
    source.mkdir(parents=True)
    (source / "__init__.py").write_text("", encoding="utf-8")
    (source / "cli.py").write_text(
        "import sys, pathlib; assert sys.argv[1:3] == ['mileage-daily', '--database']; "
        "pathlib.Path('marker').write_text(sys.argv[3]); raise SystemExit(29)", encoding="utf-8",
    )
    monkeypatch.setattr(worker, "__file__", str(kit / "run_mileage_hidden.py"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0, raising=False)
    real_run = subprocess.run

    def run(argv, **kwargs):
        assert "-I" in argv and kwargs["cwd"] == tmp_path
        return real_run([sys.executable, *argv[1:]], **kwargs, timeout=15)

    monkeypatch.setattr(subprocess, "run", run)
    db = str(tmp_path / "copy.db")
    assert worker.main(db) == 29
    assert (tmp_path / "marker").read_text(encoding="utf-8") == db
    (source / "__init__.py").unlink()
    assert worker.main(db) != 29


def test_status_file_failure_preserves_exit_code(tmp_path, monkeypatch):
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(subprocess, "run", Mock(return_value=SimpleNamespace(returncode=72, stderr=b"")))
    monkeypatch.setattr(os, "replace", Mock(side_effect=PermissionError("locked")))
    assert worker.main(str(tmp_path / "pilot.db")) == 72
    assert list(tmp_path.iterdir()) == []


def test_worker_cannot_start_child(tmp_path, monkeypatch):
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(subprocess, "run", Mock(side_effect=FileNotFoundError("python.exe")))
    assert worker.main(str(tmp_path / "pilot.db")) == 1
    assert json.loads((tmp_path / "pilot.mileage-run.json").read_text())["exit_code"] == 1


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell")
def test_installer_with_offline_scheduler(tmp_path):
    project = tmp_path / "test project"
    kit = project / "tools/windows_1c"
    kit.mkdir(parents=True)
    installer = kit / "install_mileage_schedule.ps1"
    shutil.copyfile(Path(worker.__file__).with_name(installer.name), installer)
    for name in [
        ".venv/Scripts/python.exe", ".venv/Scripts/pythonw.exe", ".private/bot-test/zakaz.db",
        "tools/windows_1c/run_mileage_hidden.py",
    ]:
        path = project / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    harness = tmp_path / "exercise.ps1"
    harness.write_text(r"""
param($Installer)
$ErrorActionPreference = 'Stop'
Import-Module Microsoft.PowerShell.Management,Microsoft.PowerShell.Utility
$global:PSModuleAutoLoadingPreference = 'None'
$env:PSModulePath = ''
if (Get-Module ScheduledTasks) { throw 'The scheduler module must be absent' }
function Get-ScheduledTask($TaskPath,$TaskName) { $global:entry }
function New-ScheduledTaskAction($Execute,$Argument,$WorkingDirectory) {
    [pscustomobject]@{Execute=$Execute; Arguments=$Argument; WorkingDirectory=$WorkingDirectory}
}
function New-ScheduledTaskPrincipal($UserId,$LogonType,$RunLevel) { [pscustomobject](@{} + $PSBoundParameters) }
function New-ScheduledTaskTrigger([switch]$Daily,$At,[switch]$AtLogOn,$User) {
    [pscustomobject]@{StartBoundary=$null; AtLogOn=$AtLogOn.IsPresent; User=$User}
}
function New-ScheduledTaskSettingsSet($MultipleInstances,[switch]$StartWhenAvailable,[switch]$Hidden,
    [switch]$AllowStartIfOnBatteries,[switch]$DontStopIfGoingOnBatteries,$RestartInterval,$RestartCount,
    $ExecutionTimeLimit) { [pscustomobject](@{} + $PSBoundParameters) }
function Register-ScheduledTask($TaskName,$TaskPath,$Description,$Principal,$Action,$Settings,$Trigger) {
    if ($global:entry) { throw 'Attempted to register twice' }
    $global:entry = [pscustomobject]@{TaskName=$TaskName; Description=$Description; Principal=$Principal;
        Actions=@($Action); Settings=$Settings; Triggers=$Trigger; State='Ready'}
}
function Set-ScheduledTask($TaskName,$TaskPath,$Principal,$Action,$Settings,$Trigger) { $global:updates++ }
function Enable-ScheduledTask($TaskName,$TaskPath) { throw 'Unexpected enable' }
& $Installer -WhatIf
if ($global:entry) { throw 'Dry run registered a task' }
& $Installer
if ($entry.TaskName -ne 'ZAKAZ-STELS-DailyMileage' -or $entry.Principal.LogonType -ne 'Interactive' -or
    $entry.Principal.RunLevel -ne 'Limited' -or $entry.Settings.MultipleInstances -ne 'IgnoreNew' -or
    !$entry.Settings.Hidden -or !$entry.Settings.StartWhenAvailable -or $entry.Settings.RestartCount -ne 3 -or
    $entry.Settings.RestartInterval.TotalMinutes -ne 30) { throw 'Wrong task settings' }
$hours = @($entry.Triggers | Where-Object { !$_.AtLogOn } | ForEach-Object {
    if ($_.StartBoundary -notmatch 'T([0-9]{2}):15:00\+03:00$') { throw 'Wrong day boundary' }
    $Matches[1]
})
if (($hours -join ',') -ne '02,08,14,20' -or !$entry.Triggers[4].AtLogOn -or
    $entry.Triggers[4].User -ne $entry.Principal.UserId) { throw 'Wrong schedule' }
& $Installer
if ($updates -ne 1) { throw 'Owned task was not updated' }
$entry.State = 'Running'
& $Installer
if ($updates -ne 1) { throw 'A running task changed' }
$entry.Description = 'unrelated task'
try { & $Installer; throw 'Foreign task accepted' }
catch { if ($_.Exception.Message -notlike 'An existing task*another installation*') { throw } }
if ($updates -ne 1 -or (Get-Module ScheduledTasks)) { throw 'Task isolation failed' }
""", encoding="ascii")
    subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
         "-File", str(harness), str(installer)], check=True, timeout=30,
    )
