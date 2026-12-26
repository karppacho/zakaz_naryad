import json
from collections import Counter
from unittest.mock import Mock

import pytest

from tools.windows_1c import vehicle_attachment_export as exporter
from tools.windows_1c.vehicle_attachment_export import stage_download


def test_export_preserves_original_and_two_vehicle_links(tmp_path, monkeypatch):
    monkeypatch.setattr(exporter.shutil, "disk_usage", Mock(return_value=Mock(free=2 * 1024**3)))
    original = tmp_path / "native-download"
    original.write_bytes(b"%PDF-example")
    directory = tmp_path / "staging"
    ids = [("01", "file-1"), ("02", "file-2")]
    for vehicle_code, source_id in ids:
        stage_download(directory, original, vehicle_code=vehicle_code, registration=None,
                       source_id=source_id, filename="ЗК 135.pdf")
    rows = [json.loads(line) for line in (directory / "manifest.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [(row["vehicle_code"], row["source_id"]) for row in rows] == ids
    assert rows[0]["path"] == rows[1]["path"]
    assert (directory / rows[0]["path"]).read_bytes() == original.read_bytes()


@pytest.mark.parametrize("title,body", [("Страховой полис.pdf", b"document"), ("Заказ-наряд.pdf", b"")])
def test_failed_download_never_publishes_a_manifest(tmp_path, title, body):
    source = tmp_path / "download"
    source.write_bytes(body)
    directory = tmp_path / "staging"
    with pytest.raises(ValueError):
        stage_download(directory, source, vehicle_code="001", registration=None, source_id="file-1", filename=title)
    assert not (directory / "manifest.jsonl").exists()


def test_native_table_identity_keeps_duplicate_names_and_bytes():
    seen = Counter()
    one = exporter.table_file_id("ЗК.pdf", "a" * 64, seen)
    two = exporter.table_file_id("ЗК.pdf", "a" * 64, seen)
    changed = exporter.table_file_id("ЗК.pdf", "b" * 64, seen)
    assert len({one, two, changed}) == 3
    reordered = Counter()
    assert exporter.table_file_id("ЗК.pdf", "b" * 64, reordered) == changed
    assert exporter.table_file_id("ЗК.pdf", "a" * 64, reordered) == one


def test_unreadable_car_does_not_hide_later_cars_or_publish_completion(tmp_path, monkeypatch):
    page, field = Mock(), Mock()
    page.is_closed.return_value = False
    page.locator.side_effect = lambda selector: Mock(count=lambda: int("Автомобили" in selector))
    cars = [["1", "", ""], ["2", "О111ОО000", ""], ["3", "О111ОО000", ""]]
    chunk = {"rows": cars, "atStart": True, "atEnd": True}
    monkeypatch.setattr(exporter, "_fleet_field", lambda *args: field)
    monkeypatch.setattr(exporter, "_wait_chunk", lambda *args: chunk)
    visits = []

    def open_car(page, field, directory, code, plate, published):
        visits.append(code)
        if code == "2" and visits.count(code) == 1:
            raise ValueError("Не подтверждена таблица")
        return {"vehicle_code": code, "registration": plate, "files": 0, "matched": 0}

    monkeypatch.setattr(exporter, "_vehicle", open_car)
    first = exporter.export_fleet(page, tmp_path)
    assert first["missing"] == ["2"]
    assert visits == ["1", "2", "3"]
    assert not (tmp_path / "export-complete.json").exists()
    assert exporter._records(tmp_path / "errors.jsonl")[0]["detail"] == "Не подтверждена таблица"
    second = exporter.export_fleet(page, tmp_path)
    assert second["vehicles_done"] == second["vehicles_total"] == 3
    assert visits == ["1", "2", "3", "2"]
    assert json.loads((tmp_path / "export-complete.json").read_text()) == second


def test_timed_out_click_that_did_move_never_advances_twice(monkeypatch):
    from playwright.sync_api import TimeoutError as BrowserTimeout

    original = {"rows": [["200", "", ""]]}
    advanced = {"rows": [["201", "", ""]]}
    move = Mock(side_effect=BrowserTimeout("timeout after sending click"))
    wait = Mock(return_value=advanced)
    monkeypatch.setattr(exporter, "_move", move)
    monkeypatch.setattr(exporter, "_wait_chunk", wait)
    assert exporter._move_verified(Mock(), Mock(), original, "next") == advanced
    assert move.call_count == 1
    assert wait.call_args.kwargs["before"] == original


def test_timed_out_click_that_did_not_move_retries_from_same_page(monkeypatch):
    from playwright.sync_api import TimeoutError as BrowserTimeout

    original = {"rows": [["200", "", ""]]}
    advanced = {"rows": [["201", "", ""]]}
    move = Mock(side_effect=[BrowserTimeout("timeout before click"), advanced])
    wait = Mock(side_effect=[exporter.OneCReadError("still on old page"), original])
    monkeypatch.setattr(exporter, "_move", move)
    monkeypatch.setattr(exporter, "_wait_chunk", wait)
    assert exporter._move_verified(Mock(), Mock(), original, "next") == advanced
    assert len(move.call_args_list) == 2
    assert all(call.args[-2:] == (original, "next") for call in move.call_args_list)


def test_supervisor_reuses_the_window_and_recovers_at_checkpoint(tmp_path, monkeypatch):
    page, context = Mock(), Mock()
    page.is_closed.return_value = False
    page.locator.return_value.count.return_value = 0
    monkeypatch.setattr(exporter, "_session_ready", lambda _: True)
    scan = Mock(side_effect=[exporter.OneCReadError("pager unresponsive"), True])
    monkeypatch.setattr(exporter, "run_export_session", scan)
    assert exporter.supervise_export(context, page, tmp_path)
    assert scan.call_count == 2
    assert all(call.args == (context, page, tmp_path) for call in scan.call_args_list)
    assert json.loads((tmp_path / "export-runtime.json").read_text())["state"] == "complete"
    assert "pager unresponsive" in exporter._records(tmp_path / "export-retries.jsonl")[0]["reason"]


def test_numbered_blank_is_confirmed_and_later_filenames_are_examined(tmp_path, monkeypatch):
    page = Mock()
    grid = page.locator.return_value
    grid.locator.return_value.all_inner_texts.return_value = ["N", "Имя файла"]
    rows = [["1", "Полис.pdf"], ["2", ""], ["3", "Последний файл.pdf"]]
    read = Mock(side_effect=[rows, rows])
    tested = Mock(return_value=False)
    monkeypatch.setattr(exporter, "_file_rows", read)
    monkeypatch.setattr(exporter, "is_order_filename", tested)
    assert exporter._collect_files(page, "form1", tmp_path, "981", None, 3, set()) == 0
    assert [call.args[0] for call in tested.call_args_list] == ["Полис.pdf", "", "Последний файл.pdf"]
    assert read.call_count == 2


@pytest.mark.parametrize("rows", [
    [[["1", None]]],
    [[["1", ""]], [["1", "Заказ-наряд.pdf"]]],
])
def test_missing_or_still_rendering_filename_never_counts_as_blank(tmp_path, monkeypatch, rows):
    page = Mock()
    grid = page.locator.return_value
    grid.locator.return_value.all_inner_texts.return_value = ["N", "Имя файла"]
    monkeypatch.setattr(exporter, "_file_rows", Mock(side_effect=rows))
    with pytest.raises(ValueError, match="(?i)не подтвержден"):
        exporter._collect_files(page, "form1", tmp_path, "981", None, 1, set())
