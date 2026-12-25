"""Read-only rendered 1C grids; production 1C is never contacted by these tests."""

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

KIT_DIRECTORY = Path(__file__).resolve().parents[1] / "tools/windows_1c"


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def reader():
    return load_module("tested_grid_reader", KIT_DIRECTORY / "grid_reader.py")


@pytest.fixture(scope="module")
def kit():
    return load_module("tested_grid_read_launcher", KIT_DIRECTORY / "launch_1c.py")


def table(kind="works", *, headers=None, cells=None):
    if headers is None:
        headers = ["Работа", "Количество", "Цена", "Сумма"]
    if cells is None:
        cells = [["Замена фильтра", "1", "1 250,00", "1 250,00"]]
    root = "form2_" + (
        "НеисправностиИРаботы" if kind == "works" else "ЗапчастиИМатериалыСобственные"
    )
    return {
        "kind": kind,
        "technical_root": root,
        "columns": [
            {"index": index, "text": text, "visible": True, "truncated": False}
            for index, text in enumerate(headers)
        ],
        "rows": [
            {"index": index, "cells": list(values), "truncated": False}
            for index, values in enumerate(cells)
        ],
        "rendered_row_count": len(cells),
        "truncated": False,
    }


class Frame:
    def __init__(self, url, tables=(), *, error=None):
        self.url = url
        self.tables = list(tables)
        self.error = error
        self.evaluations = 0

    def evaluate(self, _script):
        self.evaluations += 1
        return {"tables": self.tables, **({"error": self.error} if self.error else {})}


class Page:
    def __init__(self, frames, url):
        self.frames = frames
        self.url = url

    def is_closed(self):
        return False


def save(reader, kit, tmp_path, tables=None, *, frames=None, validate=None):
    if frames is None:
        frames = [Frame(kit.ONE_C_URL, tables if tables is not None else [table()])]
    page = Page(frames, kit.ONE_C_URL)
    return reader.save_grid_read(
        page, tmp_path / "reports", validate or (lambda page: None), kit.allowed_url,
    )


def read_table(path):
    return json.loads(path.read_text(encoding="utf-8"))["tables"][0]


def test_fresh_partial_read_does_not_merge_documents_or_claim_completeness(reader, kit, tmp_path):
    calls = []
    first = save(reader, kit, tmp_path, validate=lambda page: calls.append(page))
    second = save(reader, kit, tmp_path)
    assert first != second
    assert first.is_file() and second.is_file()
    assert len(calls) == 2
    report = json.loads(first.read_text(encoding="utf-8"))
    assert report["schema"] == "zakaz.local-grid-read.v1"
    snapshot = report["tables"][0]
    assert snapshot["scope"] == "rendered_rows"
    assert snapshot["complete"] is False
    assert snapshot["document_identity_verified"] is False
    assert snapshot["rows"][0]["mapped"]["name"] == "Замена фильтра"
    assert not list(first.parent.glob("*.tmp"))


def test_dynamic_headers_preserve_zero_money_and_unknown_columns(reader, kit, tmp_path):
    data = table(
        headers=["Сумма", "Баллы", "Работа", "Цена", "Кол-во"],
        cells=[["0,00", "неизвестно", "Проверка уровня", "0,00", "0"]],
    )
    snapshot = read_table(save(reader, kit, tmp_path, [data]))
    row = snapshot["rows"][0]
    assert row["cells"] == data["rows"][0]["cells"]
    assert row["mapped"]["name"] == "Проверка уровня"
    assert row["mapped"]["quantity"] == "0"
    assert row["mapped"]["price"] == "0,00"
    assert row["mapped"]["amount"] == "0,00"
    assert snapshot["warnings"]["unknown_columns"] == [1]


@pytest.mark.parametrize("kind", ["works", "materials_observed"])
@pytest.mark.parametrize("actual", ["0", "2"])
def test_planned_and_actual_quantities_stay_separate_when_columns_move(
    reader, kit, tmp_path, kind, actual,
):
    if kind == "works":
        headers = [
            "Количество факт", "Работа", "Количество план", "Сумма скидки/наценки руб.",
            "Описание неисправности", "N", "Группа платежей",
        ]
        values = [actual, "Контрольная операция", "7", "125,00", "Осмотр узла", "1", "Основная"]
    else:
        headers = [
            "Артикул", "Количество факт", "", "Номенклатура", "Количество план",
            "Сумма скидки/наценки руб.", "Единица измерения", "N", "Группа платежей",
            "Склад", "Характеристика", "Серия", "Код",
        ]
        values = [
            "TEST-123", actual, "", "Тестовый расходник", "7", "125,00", "шт", "1",
            "Основная", "Тестовый склад", "", "", "TEST",
        ]
    snapshot = read_table(save(reader, kit, tmp_path, [table(kind, headers=headers, cells=[values])]))
    row = snapshot["rows"][0]
    assert row["cells"] == values
    assert row["mapped"]["quantity_planned"] == "7"
    assert row["mapped"]["quantity_actual"] == actual
    assert row["mapped"]["discount_surcharge_amount"] == "125,00"
    assert "quantity" not in row["mapped"]
    assert "price" not in row["mapped"]
    assert "amount" not in row["mapped"]
    assert "quantity" not in snapshot["warnings"]["missing_fields"]
    assert "quantity_actual" not in snapshot["warnings"]["missing_fields"]


@pytest.mark.parametrize("kind", ["works", "materials_observed"])
def test_planned_quantity_cannot_substitute_for_missing_actual_quantity(reader, kit, tmp_path, kind):
    headers = ["Работа" if kind == "works" else "Номенклатура", "Количество план"]
    data = table(kind, headers=headers, cells=[["Тестовая позиция", "9"]])
    snapshot = read_table(save(reader, kit, tmp_path, [data]))
    mapped = snapshot["rows"][0]["mapped"]
    assert mapped["quantity_planned"] == "9"
    assert "quantity_actual" not in mapped
    assert "quantity" not in mapped
    assert "quantity_actual" in snapshot["warnings"]["missing_fields"]
    assert "quantity" not in snapshot["warnings"]["missing_fields"]


def test_generic_quantity_satisfies_legacy_requirement_alongside_plan(reader, kit, tmp_path):
    data = table(
        headers=["Работа", "Количество план", "Количество", "Цена", "Сумма"],
        cells=[["Контрольная операция", "8", "3", "100,00", "300,00"]],
    )
    snapshot = read_table(save(reader, kit, tmp_path, [data]))
    mapped = snapshot["rows"][0]["mapped"]
    assert mapped["quantity"] == "3"
    assert mapped["quantity_planned"] == "8"
    assert "quantity_actual" not in mapped
    assert snapshot["warnings"]["missing_fields"] == []


def test_discount_surcharge_amount_cannot_supply_price_or_work_amount(reader, kit, tmp_path):
    data = table(
        headers=["Работа", "Сумма скидки/наценки руб.", "Количество факт"],
        cells=[["Проверка", "0,00", "1"]],
    )
    snapshot = read_table(save(reader, kit, tmp_path, [data]))
    mapped = snapshot["rows"][0]["mapped"]
    assert mapped["discount_surcharge_amount"] == "0,00"
    assert "price" not in mapped and "amount" not in mapped
    assert {"price", "amount"} <= set(snapshot["warnings"]["missing_fields"])


def test_ambiguous_actual_quantity_is_not_replaced_by_plan(reader, kit, tmp_path):
    data = table(
        headers=["Работа", "Количество план", "Количество факт", "Количество факт"],
        cells=[["Контрольная операция", "5", "0", "2"]],
    )
    snapshot = read_table(save(reader, kit, tmp_path, [data]))
    assert snapshot["rows"][0]["mapped"]["quantity_planned"] == "5"
    assert "quantity_actual" not in snapshot["rows"][0]["mapped"]
    assert "quantity" not in snapshot["rows"][0]["mapped"]
    assert "quantity_actual" in snapshot["warnings"]["ambiguous_fields"]
    assert "quantity_actual" in snapshot["warnings"]["missing_fields"]


def test_empty_icon_cells_preserve_material_article_and_unit_alignment(reader, kit, tmp_path):
    data = table(
        "materials_observed",
        headers=["N", "", "Номенклатура", "Артикул", "Единица измерения", "Количество"],
        cells=[["1", "", "Фильтр", "FA-123", "шт", "1"]],
    )
    snapshot = read_table(save(reader, kit, tmp_path, [data]))
    assert snapshot["kind"] == "materials_observed"
    assert snapshot["rows"][0]["cells"][1] == ""
    assert snapshot["rows"][0]["mapped"] == {
        "name": "Фильтр", "article": "FA-123", "unit": "шт", "quantity": "1",
    }


def test_duplicate_and_missing_semantics_are_not_guessed(reader, kit, tmp_path):
    data = table(headers=["Работа", "Цена", "Цена", "Норма времени"],
                 cells=[["Проверка", "100,00", "200,00", "2"]])
    snapshot = read_table(save(reader, kit, tmp_path, [data]))
    assert "price" not in snapshot["column_mapping"]
    assert "price" not in snapshot["rows"][0]["mapped"]
    assert "quantity" not in snapshot["rows"][0]["mapped"]
    assert "price" in snapshot["warnings"]["ambiguous_fields"]
    assert "quantity" in snapshot["warnings"]["missing_fields"]


def test_hidden_columns_cannot_export_injected_values(reader, kit, tmp_path):
    data = table()
    data["columns"][1].update({"visible": False, "text": "hidden-header-secret"})
    data["rows"][0]["cells"][1] = "hidden-cell-secret"
    path = save(reader, kit, tmp_path, [data])
    payload = path.read_text(encoding="utf-8")
    assert "hidden-header-secret" not in payload
    assert "hidden-cell-secret" not in payload
    assert read_table(path)["rows"][0]["cells"][1] is None


def test_only_explicit_export_fields_are_written(reader, kit, tmp_path):
    data = table()
    data.update({"url": "https://private.example/?token=url-secret", "cookies": "cookie-secret"})
    data["columns"][0]["value"] = "column-value-secret"
    data["rows"][0].update({"html": "row-html-secret", "headers": "headers-secret"})
    path = save(reader, kit, tmp_path, [data])
    assert "secret" not in path.read_text(encoding="utf-8")
    assert "html" not in read_table(path)["rows"][0]


@pytest.mark.parametrize("late", [False, True])
def test_authentication_guards_prevent_any_published_read(reader, kit, tmp_path, late):
    frame = Frame(kit.ONE_C_URL, [table()])
    calls = 0

    def guard(_page):
        nonlocal calls
        calls += 1
        if not late or calls == 2:
            raise RuntimeError("authentication visible")

    with pytest.raises((RuntimeError, reader.ReadBlocked)):
        save(reader, kit, tmp_path, frames=[frame], validate=guard)
    assert frame.evaluations == (1 if late else 0)
    assert not (tmp_path / "reports").exists()


def test_external_frames_are_not_read(reader, kit, tmp_path):
    external = Frame("https://external.example/Alpha/ru/?token=private-secret", [table()])
    first_party = Frame(kit.ONE_C_URL, [table()])
    path = save(reader, kit, tmp_path, frames=[external, first_party])
    assert external.evaluations == 0
    assert first_party.evaluations == 1
    assert "external.example" not in path.read_text(encoding="utf-8")


@pytest.mark.parametrize("case", ["missing", "duplicate", "unknown", "width", "editing", "layout"])
def test_unsafe_or_unrecognized_layout_cannot_publish(reader, kit, tmp_path, case):
    data = table()
    tables, error = [data], None
    if case == "missing":
        tables = []
    elif case == "duplicate":
        tables.append(table())
    elif case == "unknown":
        data["technical_root"] = "form2_ЧужаяТаблица"
    elif case == "width":
        data["rows"][0]["cells"].pop()
    else:
        error = case
    with pytest.raises(reader.ReadBlocked):
        save(reader, kit, tmp_path, frames=[Frame(kit.ONE_C_URL, tables, error=error)])
    assert not (tmp_path / "reports").exists()


def test_collection_limits_are_explicit(reader, kit, tmp_path):
    data = table(cells=[["X" * 1200, "1", "2", "2"]] * 205)
    snapshot = read_table(save(reader, kit, tmp_path, [data]))
    assert len(snapshot["rows"]) <= 200
    assert len(snapshot["rows"][0]["cells"][0]) <= 1000
    assert snapshot["truncated"]
    assert snapshot["complete"] is False


def test_column_limit_and_uncaptured_rendered_rows_are_marked(reader, kit, tmp_path):
    headers = ["Работа", "Количество"] + [f"Дополнительная {index}" for index in range(52)]
    values = ["Проверка", "1"] + [str(index) for index in range(52)]
    data = table(headers=headers, cells=[values])
    snapshot = read_table(save(reader, kit, tmp_path, [data]))
    assert len(snapshot["columns"]) == 50
    assert len(snapshot["rows"][0]["cells"]) == 50
    assert snapshot["truncated"]
    data = table()
    data["rendered_row_count"] = 3
    snapshot = read_table(save(reader, kit, tmp_path, [data]))
    assert snapshot["rendered_row_count"] == 3
    assert len(snapshot["rows"]) == 1
    assert snapshot["truncated"]


def test_failed_atomic_write_preserves_existing_files(reader, kit, tmp_path, monkeypatch):
    first = save(reader, kit, tmp_path)
    before = first.read_bytes()

    def failed_replace(*_):
        raise OSError("destination unavailable")

    monkeypatch.setattr(reader.os, "replace", failed_replace)
    with pytest.raises(OSError):
        save(reader, kit, tmp_path)
    assert first.read_bytes() == before
    assert list(first.parent.glob("*.json")) == [first]
    assert not list(first.parent.glob("*.tmp"))


@pytest.mark.skipif(
    os.environ.get("ZAKAZ_RUN_BROWSER_CHECK") != "1",
    reason="Opt-in real Chromium check: ZAKAZ_RUN_BROWSER_CHECK=1",
)
def test_actual_browser_div_grid_keeps_alignment_and_excludes_private_scopes(tmp_path, kit):
    chromium = kit.find_chrome() if sys.platform == "win32" else shutil.which("chromium")
    python = sys.executable if sys.platform == "win32" else sys._base_executable
    if chromium is None:
        pytest.skip("Optional browser check needs Chrome or Chromium")
    check = subprocess.run([python, "-c", "import playwright.sync_api"], capture_output=True)
    if check.returncode:
        pytest.skip("Optional browser check needs Playwright in the browser test interpreter")
    script = r'''
import json
import sys
from html import escape
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import launch_1c as kit
import grid_reader as reader
from playwright.sync_api import sync_playwright

def cell(text):
    # None is an actual icon column from the probe: title exists without Text.
    return '<div class="gridBox"><div class="gridBoxTitle">' + (
        '<div class="gridBoxText">' + escape(text) + '</div>' if text is not None else ''
    ) + '</div></div>'

def line(values):
    return '<div class="gridLine">' + ''.join(cell(value) for value in values) + '</div>'

def grid(headers, rows, kind='materials_observed'):
    root = 'form2_' + ('НеисправностиИРаботы' if kind == 'works' else 'ЗапчастиИМатериалыСобственные')
    return '<div id="' + root + '" class="grid"><div class="gridContent">' + (
        '<div class="gridHead">' + line(headers) + '</div>'
        '<div class="gridBody">' + ''.join(line(row) for row in rows) + '</div>'
        '<div class="gridHead gridFoot">' + line(['footer-secret'] * len(headers)) + '</div>'
    ) + '</div></div>'

with sync_playwright() as pw:
    browser = pw.chromium.launch(executable_path=sys.argv[2], headless=True, chromium_sandbox=True)
    context = browser.new_context(ignore_https_errors=False)
    page = context.new_page()
    page.route('**/*', lambda route: route.fulfill(status=200, content_type='text/html', body='<html><body></body></html>'))
    page.goto(kit.ONE_C_URL)
    context.add_cookies([{'name':'session','value':'cookie-secret','url':kit.ONE_C_URL}])
    page.evaluate("localStorage.setItem('secret','local-secret');sessionStorage.setItem('secret','session-secret')")
    # The order is intentional: quantity/article/price do not occupy generic fixed offsets.
    headers = ['N', '', 'Номенклатура', 'Артикул', 'Единица измерения', 'Количество', 'Цена', 'Сумма']
    values = ['1', None, 'Фильтр', 'FA-123', 'шт', '1', '0,00', '0,00']
    base = grid(headers, [values])
    extras = '<input id="ordinary" value="outside-field-secret"><div id="form2_ЧужаяТаблица">unrelated-grid-secret</div>'
    page.set_content(base + extras)
    page.locator('.gridBody .gridBoxText').nth(1).evaluate(
        "el => { el.innerHTML += '<span hidden>hidden-value-secret</span><span style=\"opacity:0\">opacity-value-secret</span><input type=\"hidden\" value=\"hidden-input-secret\">' }"
    )
    directory = Path(sys.argv[3]) / 'reports'
    path = reader.save_grid_read(page, directory, kit.collect_report, kit.allowed_url)
    report = json.loads(path.read_text(encoding='utf-8'))
    payload = json.dumps(report, ensure_ascii=False)
    assert 'secret' not in payload and 'https://' not in payload
    snapshot = report['tables'][0]
    assert snapshot['scope'] == 'rendered_rows' and snapshot['complete'] is False
    assert snapshot['document_identity_verified'] is False
    assert len(snapshot['columns']) == 8 and len(snapshot['rows']) == 1
    assert snapshot['rows'][0]['cells'] == ['1', '', 'Фильтр', 'FA-123', 'шт', '1', '0,00', '0,00']
    assert snapshot['rows'][0]['mapped']['article'] == 'FA-123'
    assert snapshot['rows'][0]['mapped']['unit'] == 'шт'
    assert snapshot['rows'][0]['mapped']['price'] == '0,00'
    assert snapshot['rendered_row_count'] == 1
    original_files = {p.name: p.read_bytes() for p in directory.glob('*.json')}

    # A visible editor is a transient uncommitted state, not a stable row value.
    for editor in ('<input value="active-secret">', '<textarea>active-secret</textarea>',
                   '<div contenteditable="true">active-secret</div>', '<select><option>active-secret</option></select>'):
        page.set_content(base)
        page.locator('.gridBody .gridBox').first.evaluate('(el, html) => el.innerHTML += html', editor)
        try:
            reader.save_grid_read(page, directory, kit.collect_report, kit.allowed_url)
        except reader.ReadBlocked:
            pass
        else:
            raise AssertionError('Active editing was not blocked')

    # Reordered monetary/quantity columns map by actual labels, not offsets.
    page.set_content(grid(['Сумма', 'Работа', 'Цена', 'Кол-во'], [['0,00', 'Проверка', '0,00', '0']], 'works'))
    path = reader.save_grid_read(page, directory, kit.collect_report, kit.allowed_url)
    mapped = json.loads(path.read_text(encoding='utf-8'))['tables'][0]['rows'][0]['mapped']
    assert mapped['name'] == 'Проверка' and mapped['quantity'] == '0'
    assert mapped['price'] == '0,00' and mapped['amount'] == '0,00'

    # Duplicate visible grids or changing row widths must not produce a best guess.
    for invalid in (base + base.replace('form2_', 'form3_'),
                    grid(headers, [values[:-1]])):
        page.set_content(invalid)
        try:
            reader.save_grid_read(page, directory, kit.collect_report, kit.allowed_url)
        except reader.ReadBlocked:
            pass
        else:
            raise AssertionError('Ambiguous/misaligned grid was not blocked')

    page.set_content(base + '<input type="password" value="password-secret">')
    try:
        reader.save_grid_read(page, directory, kit.collect_report, kit.allowed_url)
    except (reader.ReadBlocked, kit.ReportBlocked):
        pass
    else:
        raise AssertionError('Authentication guard was not applied')
    for name, content in original_files.items():
        assert (directory / name).read_bytes() == content
    context.close()
    browser.close()
print('synthetic-grid-reader: passed')
'''
    result = subprocess.run(
        [python, "-c", script, str(KIT_DIRECTORY), chromium, str(tmp_path)],
        capture_output=True, text=True, timeout=50,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "synthetic-grid-reader: passed" in result.stdout
