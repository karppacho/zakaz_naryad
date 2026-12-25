import json
from pathlib import Path

from typer.testing import CliRunner

from zakaz.cli import app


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
    assert data["one_c_status"] == "not_connected; no_write_implemented"
