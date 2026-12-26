import json
import os
import subprocess
import sys
from pathlib import Path

from typer.testing import CliRunner

from zakaz.cli import app

WESTERN_CODE_PAGE = {"PYTHONUTF8": "0", "PYTHONIOENCODING": "cp1252"}


def test_parse_command_produces_reviewable_json(tmp_path, monkeypatch):
    monkeypatch.setenv("ZAKAZ_CATALOG_PATH", str(tmp_path / "absent.json"))
    output = tmp_path / "draft.json"
    example = Path(__file__).resolve().parents[1] / "examples/order_102.txt"
    result = CliRunner().invoke(app, ["parse", str(example), "--output", str(output)])
    assert result.exit_code == 0, result.output
    data = json.loads(output.read_text(encoding="utf-8"))
    assert data["draft"]["source_number"] == "102"
    assert data["draft"]["mileage"] is None
    assert "mileage_required" in {issue["code"] for issue in data["issues"]}
    assert data["one_c_status"] == "not_used_in_parse"


def test_redirected_parse_is_utf8_on_a_western_code_page(tmp_path):
    example = Path(__file__).resolve().parents[1] / "examples/order_001.txt"
    output = tmp_path / "draft.json"
    with output.open("wb") as stream:
        subprocess.run(
            [sys.executable, "-m", "zakaz.cli", "parse", str(example)],
            env={**os.environ, **WESTERN_CODE_PAGE, "ZAKAZ_CATALOG_PATH": str(tmp_path / "absent.json")},
            stdout=stream,
            check=True,
        )
    data = json.loads(output.read_text(encoding="utf-8"))
    assert data["draft"]["plate"] == "А001АА00"
    assert data["one_c_status"] == "not_used_in_parse"


def test_redirected_errors_are_utf8_on_a_western_code_page(tmp_path):
    source = tmp_path / "snapshot.json"
    source.write_text("{}", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-m", "zakaz.cli", "one-c", "inspect", str(source), "--output", str(source)],
        env={**os.environ, **WESTERN_CODE_PAGE},
        capture_output=True,
    )
    assert result.returncode == 1
    assert "Для результата выберите отдельный файл" in result.stderr.decode("utf-8")
