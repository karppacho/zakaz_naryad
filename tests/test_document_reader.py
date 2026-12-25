"""Consolidated read-only document snapshots; production 1C is never contacted."""

import copy
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from zakaz.onec_snapshot import load_one_c_snapshot

KIT_DIRECTORY = Path(__file__).resolve().parents[1] / "tools/windows_1c"


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def reader():
    load_module("grid_reader", KIT_DIRECTORY / "grid_reader.py")
    return load_module("tested_document_reader", KIT_DIRECTORY / "document_reader.py")


@pytest.fixture(scope="module")
def kit():
    return load_module("tested_document_launcher", KIT_DIRECTORY / "launch_1c.py")


def metadata(*, general=True, number="TEST-001", date="13.11.2026 12:13:21", prefix="form2"):
    return {
        "form_prefix": prefix,
        "general": {
            "vehicle": "Тестовая машина Т123ЕСТ77", "model": "Тестовая модель",
            "mileage": "123456", "counterparty": "Тестовый контрагент",
            "reason": "Проверка узла", "warehouse": "Тестовый склад", "date": "13.11.2026",
        } if general else {},
        "headings": [{"number": number, "date": date, "semantic": True, "font_size": 20}],
        "tab_counts": {"works": [1], "customer_materials": [2], "sto_materials": [99]},
    }


def table(kind="works", count=1, prefix="form2"):
    if kind == "works":
        headers = ["Работа", "Количество план", "Количество факт", "Цена", "Сумма"]
        values = ["Тестовая работа", "1", "1", "0,00", "0,00"]
        name = "НеисправностиИРаботы"
    else:
        headers = ["Номенклатура", "Артикул", "Единица измерения", "Количество факт"]
        values = ["Тестовый расходник", "TEST-123", "шт", "1"]
        name = "ЗапчастиИМатериалыСобственные"
    return {
        "kind": kind, "technical_root": f"{prefix}_{name}",
        "columns": [{"index": i, "text": text, "visible": True, "truncated": False}
                    for i, text in enumerate(headers)],
        "rows": [{"index": i, "cells": list(values), "truncated": False} for i in range(count)],
        "rendered_row_count": count, "truncated": False,
    }


class Frame:
    def __init__(self, url, meta, tables=(), *, ending=None):
        self.url = url
        self.meta = meta
        self.ending = ending
        self.tables = list(tables)
        self.evaluations = []

    def evaluate(self, script, history=False):
        is_grid = "const readCell = cell" in script
        self.evaluations.append("grid" if is_grid else "metadata")
        if is_grid:
            return {"tables": copy.deepcopy(self.tables)}
        if self.ending is not None and self.evaluations.count("metadata") > 1:
            return copy.deepcopy(self.ending)
        return copy.deepcopy(self.meta)


class Page:
    def __init__(self, frames, url):
        self.frames = frames
        self.url = url

    def is_closed(self):
        return False


def save(reader, kit, session, directory, meta=None, tables=(), *, validate=None, frames=None):
    if frames is None:
        frames = [Frame(kit.ONE_C_URL, meta or metadata(), tables)]
    return session.save_current(
        Page(frames, kit.ONE_C_URL), directory, validate or (lambda _page: None), kit.allowed_url,
    )


def test_three_sections_consolidate_in_one_file_without_claiming_whole_document(reader, kit, tmp_path):
    session = reader.DocumentReadSession()
    path = save(reader, kit, session, tmp_path)
    assert save(reader, kit, session, tmp_path, metadata(general=False), [table()]) == path
    assert save(reader, kit, session, tmp_path, metadata(general=False), [table("materials_observed", 2)]) == path
    assert session.captured_sections == ("general", "works", "materials")
    report = json.loads(path.read_text(encoding="utf-8"))
    assert report["schema"] == "zakaz.local-document.v1"
    assert report["document"]["number"] == "TEST-001"
    assert report["sections"]["general"]["fields"]["mileage"] == "123456"
    assert report["sections"]["works"]["counter"]["matched"] is True
    assert report["sections"]["materials"]["counter"]["expected"] == 2
    assert report["sections"]["materials"]["counter"]["read"] == 2
    assert report["sections"]["materials"]["material_ownership_verified"] is False
    assert session.status["sections_complete"] is True
    assert session.status["row_counts_verified"] is True
    assert session.status["complete"] is False
    assert report["complete"] is False
    assert list(tmp_path.glob("*.json")) == [path]
    assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.parametrize("changed", [
    {"number": "TEST-002"}, {"date": "14.11.2026 12:13:21"}, {"prefix": "form3"},
])
def test_different_document_cannot_replace_or_mix_existing_sections(reader, kit, tmp_path, changed):
    session = reader.DocumentReadSession()
    path = save(reader, kit, session, tmp_path)
    before = path.read_bytes()
    meta = metadata(general=False, **changed)
    with pytest.raises(reader.DocumentReadBlocked):
        save(reader, kit, session, tmp_path, meta, [table(prefix=changed.get("prefix", "form2"))])
    assert path.read_bytes() == before
    assert session.captured_sections == ("general",)


def test_pending_capture_stays_on_initial_document_and_rejects_editing(reader, kit, tmp_path):
    meta = metadata()
    session = reader.DocumentReadSession(meta)
    frame = Frame(kit.ONE_C_URL, meta)
    page = Page([frame], kit.ONE_C_URL)

    def capture():
        return session.save_current(page, tmp_path, lambda _: None, kit.allowed_url, expected_section="works")

    with pytest.raises(reader.SectionLoading):
        capture()
    original_evaluate = frame.evaluate
    frame.evaluate = lambda script: {"error": "editing"} if script == reader.GRID_READ_SCRIPT else original_evaluate(script)
    with pytest.raises(reader.DocumentReadBlocked) as error:
        capture()
    assert not isinstance(error.value, reader.SectionLoading)
    frame.evaluate = original_evaluate
    frame.meta = metadata(number="TEST-002")
    frame.tables = [table()]
    with pytest.raises(reader.DocumentChanged):
        capture()
    assert not list(tmp_path.iterdir()) and session.captured_sections == ()


def test_short_grid_is_only_saved_after_all_counted_rows_appear(reader, kit, tmp_path):
    session = reader.DocumentReadSession()
    frame = Frame(kit.ONE_C_URL, metadata(), [table("materials_observed", 1)])
    page = Page([frame], kit.ONE_C_URL)
    with pytest.raises(reader.SectionLoading):
        session.save_current(page, tmp_path, lambda _: None, kit.allowed_url, expected_section="materials")
    assert not list(tmp_path.iterdir())
    frame.tables = [table("materials_observed", 2)]
    path = session.save_current(page, tmp_path, lambda _: None, kit.allowed_url, expected_section="materials")
    report = json.loads(path.read_text(encoding="utf-8"))
    assert report["sections"]["materials"]["counter"]["matched"] is True


@pytest.mark.parametrize("material_counts,confirmed_empty", [([0], True), ([], False)])
def test_history_order_with_optional_fields_and_empty_rendered_table(reader, kit, tmp_path, material_counts, confirmed_empty):
    meta = metadata()
    meta["general"] = {"vehicle": "А123ВС799 - Тестовая машина"}
    meta["tab_counts"]["customer_materials"] = material_counts
    frame = Frame(kit.ONE_C_URL, meta)
    page = Page([frame], kit.ONE_C_URL)

    def capture(session, kind):
        return session.save_current(page, tmp_path, lambda _: None, kit.allowed_url, expected_section=kind)

    with pytest.raises(reader.SectionLoading):
        capture(reader.DocumentReadSession(meta), "general")
    session = reader.DocumentReadSession(meta, history=True)
    capture(session, "general")
    with pytest.raises(reader.SectionLoading):
        capture(session, "works")  # Missing grid is never a zero-row section.
    assert session.captured_sections == ("general",)
    frame.tables = [table()]
    capture(session, "works")
    frame.tables = [table("materials_observed", 0)]
    snapshot = load_one_c_snapshot(capture(session, "materials"))
    assert snapshot.plate == "А123ВС799" and snapshot.mileage is None
    assert len(snapshot.works) == 1 and snapshot.materials == []
    assert snapshot.source_row_counts_verified == confirmed_empty
    assert ("materials.row_count_unverified" in snapshot.issues) == (not confirmed_empty)


@pytest.mark.parametrize("empty", [False, True])
@pytest.mark.parametrize("mirrored", [False, True])
def test_history_reads_customer_and_sto_tables_separately(reader, kit, tmp_path, empty, mirrored):
    meta = metadata()
    meta["general"] = {"vehicle": "А123ВС799"}
    meta["tab_counts"].update(customer_materials=[] if empty else [1], sto_materials=[] if empty else [1])
    frame = Frame(kit.ONE_C_URL, meta)
    page = Page([frame], kit.ONE_C_URL)
    groups = ("materials", "sto_on_customer_grid") if mirrored else ("customer_materials", "sto_materials")
    session = reader.DocumentReadSession(meta, history=True, material_sections=groups)

    def capture(kind):
        return session.save_current(page, tmp_path, lambda _: None, kit.allowed_url, expected_section=kind)

    capture("general")
    frame.tables = [table()]
    capture("works")
    count = 0 if empty else 1
    customer = table("customer_materials", count)
    customer.update(technical_root="form2_ЗапчастиИМатериалы", empty_marker=empty)
    own = table("materials_observed", count)
    own["empty_marker"] = empty
    customer_table, sto_table = (own, customer) if mirrored else (customer, own)
    frame.tables = [sto_table]
    with pytest.raises(reader.SectionLoading):
        capture(groups[0])
    frame.tables = [customer_table]
    path = capture(groups[0])
    original = path.read_bytes()
    frame.tables = [sto_table]
    frame.meta = {**meta, "headings": metadata(number="TEST-002")["headings"]}
    with pytest.raises(reader.DocumentChanged):
        capture(groups[1])
    assert path.read_bytes() == original
    frame.meta = meta
    path = capture(groups[1])
    snapshot = load_one_c_snapshot(path, history=True)
    assert snapshot.source_row_counts_verified
    assert "materials.row_count_unverified" not in snapshot.issues
    assert session.captured_sections == ("general", "works", *groups)
    if empty:
        assert not snapshot.materials
    else:
        first, second = snapshot.materials
        assert first.name == second.name and first.material_group == "customer" and second.material_group == "sto"


def test_history_empty_marker_cannot_override_positive_badge(reader, kit, tmp_path):
    meta = metadata()
    frame = Frame(kit.ONE_C_URL, meta, [dict(table("works", 0), empty_marker=True)])
    page = Page([frame], kit.ONE_C_URL)
    session = reader.DocumentReadSession(meta, history=True)
    with pytest.raises(reader.SectionLoading):
        session.save_current(page, tmp_path, lambda _: None, kit.allowed_url, expected_section="works")
    assert not session.captured_sections


def test_initial_and_late_guards_preserve_files_and_state(reader, kit, tmp_path):
    session = reader.DocumentReadSession()
    frame = Frame(kit.ONE_C_URL, metadata())

    def blocked(_page):
        raise RuntimeError("authentication blocked")

    directory = tmp_path / "reports"
    with pytest.raises(RuntimeError, match="authentication"):
        save(reader, kit, session, directory, frames=[frame], validate=blocked)
    assert frame.evaluations == []
    assert not directory.exists()
    path = save(reader, kit, session, directory)
    before = path.read_bytes()
    calls = []

    def late(_page):
        calls.append(True)
        if len(calls) == 2:
            raise RuntimeError("authentication changed")

    with pytest.raises(RuntimeError, match="authentication changed"):
        save(reader, kit, session, directory, metadata(general=False), [table()], validate=late)
    assert path.read_bytes() == before
    assert session.captured_sections == ("general",)


def test_navigation_during_capture_cannot_produce_mixed_document(reader, kit, tmp_path):
    session = reader.DocumentReadSession()
    frame = Frame(kit.ONE_C_URL, metadata(), ending=metadata(number="TEST-999"))
    with pytest.raises(reader.DocumentReadBlocked):
        save(reader, kit, session, tmp_path, frames=[frame])
    assert not list(tmp_path.glob("*.json"))
    assert session.captured_sections == ()


@pytest.mark.parametrize("ending_fields", [{}, {"vehicle": "Тестовая машина"}])
def test_general_section_cannot_disappear_during_capture(reader, kit, tmp_path, ending_fields):
    ending = metadata()
    ending["general"] = ending_fields
    frame = Frame(kit.ONE_C_URL, metadata(), ending=ending)
    with pytest.raises(reader.DocumentReadBlocked):
        save(reader, kit, reader.DocumentReadSession(), tmp_path, frames=[frame])
    assert not list(tmp_path.glob("*.json"))


def test_semantic_identity_is_not_claimed_when_final_heading_is_only_observed(reader, kit, tmp_path):
    ending = metadata()
    ending["headings"][0]["semantic"] = False
    frame = Frame(kit.ONE_C_URL, metadata(), ending=ending)
    path = save(reader, kit, reader.DocumentReadSession(), tmp_path, frames=[frame])
    assert json.loads(path.read_text(encoding="utf-8"))["document"]["identity_verified"] is False


def test_only_allowlisted_business_fields_and_allowed_frame_are_read(reader, kit, tmp_path):
    meta = metadata()
    meta["general"].update({"driver": "driver-secret", "phone": "phone-secret", "password": "password-secret"})
    meta["url"] = "https://private.example/?token=url-secret"
    external = Frame("https://identity.example/login", metadata(number="EXTERNAL"))
    frame = Frame(kit.ONE_C_URL, meta)
    session = reader.DocumentReadSession()
    path = save(reader, kit, session, tmp_path, frames=[external, frame])
    serialized = path.read_text(encoding="utf-8")
    assert "secret" not in serialized
    assert external.evaluations == []
    assert "123456" in serialized


@pytest.mark.parametrize("counts,expected,matched", [
    ([1, 1], 1, True), ([1, 2], None, None), ([4], 4, False), ([], None, None),
])
def test_counter_deduplication_ambiguity_and_missing_rows_remain_explicit(
    reader, kit, tmp_path, counts, expected, matched,
):
    meta = metadata(general=False)
    meta["tab_counts"]["works"] = counts
    session = reader.DocumentReadSession()
    path = save(reader, kit, session, tmp_path, meta, [table()])
    counter = json.loads(path.read_text(encoding="utf-8"))["sections"]["works"]["counter"]
    assert counter["expected"] == expected
    assert counter["read"] == 1
    assert counter["matched"] is matched
    assert session.status["complete"] is False


def test_changed_count_for_an_already_read_other_table_cannot_keep_stale_success(reader, kit, tmp_path):
    session = reader.DocumentReadSession()
    path = save(reader, kit, session, tmp_path, metadata(general=False), [table()])
    before = path.read_bytes()
    meta = metadata(general=False)
    meta["tab_counts"]["works"] = [2]
    with pytest.raises(reader.DocumentReadBlocked):
        save(reader, kit, session, tmp_path, meta, [table("materials_observed", 2)])
    assert path.read_bytes() == before
    assert session.captured_sections == ("works",)


def test_disappearing_counter_downgrades_stored_match_instead_of_claiming_verification(reader, kit, tmp_path):
    session = reader.DocumentReadSession()
    path = save(reader, kit, session, tmp_path, metadata(general=False), [table()])
    meta = metadata(general=False)
    meta["tab_counts"]["works"] = []
    save(reader, kit, session, tmp_path, meta, [table("materials_observed", 2)])
    report = json.loads(path.read_text(encoding="utf-8"))
    assert report["sections"]["works"]["counter"]["matched"] is None
    assert session.status["row_counts_verified"] is False


def test_recapturing_current_table_with_changed_count_replaces_it_safely(reader, kit, tmp_path):
    session = reader.DocumentReadSession()
    path = save(reader, kit, session, tmp_path, metadata(general=False), [table()])
    meta = metadata(general=False)
    meta["tab_counts"]["works"] = [2]
    assert save(reader, kit, session, tmp_path, meta, [table(count=2)]) == path
    snapshot = json.loads(path.read_text(encoding="utf-8"))["sections"]["works"]
    assert len(snapshot["rows"]) == 2
    assert snapshot["counter"] == {"source": "works", "expected": 2, "read": 2, "matched": True}


@pytest.mark.parametrize("semantic,expected_verified", [(True, True), (False, False)])
def test_heading_selection_ignores_other_open_nav_document(reader, kit, tmp_path, semantic, expected_verified):
    meta = metadata()
    meta["headings"] = [
        {"number": "OTHER-001", "date": "12.11.2026 12:13:21", "semantic": False, "font_size": 12},
        {"number": "TEST-001", "date": "13.11.2026 12:13:21", "semantic": semantic, "font_size": 20},
    ]
    path = save(reader, kit, reader.DocumentReadSession(), tmp_path, meta)
    identity = json.loads(path.read_text(encoding="utf-8"))["document"]
    assert identity["number"] == "TEST-001"
    assert identity["identity_verified"] is expected_verified


def test_equal_prominence_different_documents_is_ambiguous(reader, kit, tmp_path):
    meta = metadata()
    meta["headings"] = [
        {"number": "FIRST", "date": "13.11.2026 12:13:21", "semantic": False, "font_size": 20},
        {"number": "SECOND", "date": "13.11.2026 12:13:21", "semantic": False, "font_size": 20},
    ]
    with pytest.raises(reader.DocumentReadBlocked):
        save(reader, kit, reader.DocumentReadSession(), tmp_path, meta)
    assert not list(tmp_path.glob("*.json"))


def test_failed_atomic_write_preserves_prior_snapshot_and_state(reader, kit, tmp_path, monkeypatch):
    session = reader.DocumentReadSession()
    path = save(reader, kit, session, tmp_path)
    before = path.read_bytes()

    def failed_replace(*_args):
        raise OSError("destination unavailable")

    monkeypatch.setattr(reader.os, "replace", failed_replace)
    with pytest.raises(OSError, match="destination unavailable"):
        save(reader, kit, session, tmp_path, metadata(general=False), [table()])
    assert path.read_bytes() == before
    assert session.captured_sections == ("general",)
    assert not list(tmp_path.glob("*.tmp"))


def test_reset_starts_new_file_preserving_previous_document(reader, kit, tmp_path):
    session = reader.DocumentReadSession()
    first = save(reader, kit, session, tmp_path)
    session.reset()
    assert session.captured_sections == ()
    second = save(reader, kit, session, tmp_path, metadata(number="TEST-002"))
    assert first != second
    assert json.loads(first.read_text(encoding="utf-8"))["document"]["number"] == "TEST-001"
    assert json.loads(second.read_text(encoding="utf-8"))["document"]["number"] == "TEST-002"


@pytest.mark.skipif(
    os.environ.get("ZAKAZ_RUN_BROWSER_CHECK") != "1",
    reason="Opt-in real Chromium check: ZAKAZ_RUN_BROWSER_CHECK=1",
)
def test_actual_browser_three_sections_counts_headings_and_private_fields(tmp_path, kit):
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
import document_reader as reader
from playwright.sync_api import sync_playwright

def cell(text):
    return '<div class="gridBox"><div class="gridBoxTitle">' + (
        '<div class="gridBoxText">'+escape(text)+'</div>' if text is not None else ''
    ) + '</div></div>'

def line(values):
    return '<div class="gridLine">'+''.join(cell(value) for value in values)+'</div>'

def grid(kind):
    if kind == 'works':
        suffix='НеисправностиИРаботы'
        headers=['Работа','Количество план','Количество факт','Цена','Сумма']
        values=[['Тестовая работа','2','1','0,00','0,00']]
    else:
        suffix='ЗапчастиИМатериалыСобственные'
        headers=['N','','Номенклатура','Артикул','Единица измерения','Количество факт']
        values=[['1',None,'Расходник A','TEST-1','шт','1'], ['2',None,'Масло тестовое','','литр','7']]
    return '<div class="grid" id="form2_'+suffix+'"><div class="gridContent">'+(
        '<div class="gridHead">'+line(headers)+'</div>'
        '<div class="gridBody">'+''.join(line(values) for values in values)
        +'<span>Автоработы (999)</span></div>'
        '<div class="gridHead gridFoot">'+line(['footer-secret']*len(headers))+'</div>'
    )+'</div></div>'

def html(section, *, doc='TEST-001', password=False):
    headings='<nav style="font-size:12px"><span>Заказ-наряд OTHER-001 от 12.11.2026 12:13:21</span><span>Заказ-наряд '+doc+' от 13.11.2026 12:13:21</span></nav>'
    headings+='<h1 style="font-size:20px">Заказ-наряд '+doc+' от 13.11.2026 12:13:21</h1>'
    tabs='<div id="form2_Страницы"><span><b>Автоработы (1)</b></span><span>Материалы заказчика (<b>2</b>)</span><span>Материалы СТО (99)</span></div>'
    fields=''
    if section == 'general':
        for name,value in {'ТС1':'Т123ЕСТ77','Модель':'Тестовая модель','Пробег':'123456','Контрагент':'Тестовый контрагент','Склад':'Тестовый склад','Дата':'13.11.2026'}.items():
            fields+='<input id="form2_'+name+'_i0" value="'+escape(value)+'">'
        fields+='<textarea id="form2_ПричинаОбращения_i0">Осмотр узла</textarea>'
    else:
        fields=grid(section)
    extras='<input id="form2_Водитель_i0" value="driver-secret"><input id="form2_Телефон_i0" value="phone-secret"><input type="password" style="display:none" value="hidden-password-secret">'
    if password:
        extras+='<input type="password" value="visible-password-secret">'
    return headings+'<div id="form2_container">'+tabs+fields+extras+'</div><div>Автоработы (777)</div>'

with sync_playwright() as pw:
    browser=pw.chromium.launch(executable_path=sys.argv[2],headless=True,chromium_sandbox=True)
    context=browser.new_context(ignore_https_errors=False)
    page=context.new_page()
    page.route('**/*', lambda route: route.fulfill(status=200,content_type='text/html',body='<html><body></body></html>'))
    page.goto(kit.ONE_C_URL)
    context.add_cookies([{'name':'session','value':'cookie-secret','url':kit.ONE_C_URL}])
    page.evaluate("localStorage.setItem('s','local-secret');sessionStorage.setItem('s','session-secret')")
    directory=Path(sys.argv[3])/'reports'
    session=reader.DocumentReadSession()
    paths=[]
    for section in ('general','works','materials'):
        page.set_content(html(section))
        paths.append(session.save_current(page,directory,kit.collect_report,kit.allowed_url))
    assert len(set(paths))==1
    report=json.loads(paths[0].read_text(encoding='utf-8'))
    assert session.captured_sections==('general','works','materials')
    assert report['document']['number']=='TEST-001'
    assert report['document']['identity_verified'] is True
    assert report['sections']['general']['fields']['vehicle']=='Т123ЕСТ77'
    assert report['sections']['works']['counter']['expected']==1
    assert report['sections']['works']['counter']['matched'] is True
    assert report['sections']['materials']['counter']['expected']==2
    assert report['sections']['materials']['counter']['matched'] is True
    assert report['sections']['materials']['rows'][0]['cells'][1]==''
    assert report['complete'] is False
    assert session.status['sections_complete'] is True
    assert session.status['row_counts_verified'] is True
    payload=json.dumps(report,ensure_ascii=False)
    assert 'secret' not in payload and 'OTHER-001' not in payload
    # Real 1C tabs can use labels/strong/em and a hidden radio sibling. Looking
    # only at div/span/a or discarding wrappers containing any input loses them.
    variant = html('works')
    old_tabs = '<div id="form2_Страницы"><span><b>Автоработы (1)</b></span><span>Материалы заказчика (<b>2</b>)</span><span>Материалы СТО (99)</span></div>'
    unusual_tabs = """<fieldset>
        <label><input type="radio" hidden value="Автоработы (888)">
            <strong>Автоработы</strong><small> (1)</small></label>
        <label><input type="radio" hidden value="radio-secret">
            <em>Материалы заказчика</em><b> (2)</b></label>
        <input type="text" value="Автоработы (887)">
        <input type="button" role="textbox" value="Автоработы (882)">
        <input type="button" autocomplete="one-time-code" value="Материалы заказчика (881)">
        <textarea>Материалы заказчика (886)</textarea>
        <div role="textbox">Автоработы (509)</div>
        <label hidden>Материалы заказчика (884)</label>
        <span style="opacity:0">Автоработы (883)</span>
        <div aria-label="attribute-secret">Неизвестная вкладка</div>
    </fieldset><div id="form2_Страницы"></div>"""
    variant = variant.replace(old_tabs, unusual_tabs)
    variant += '<div id="form9_container"><label>Автоработы (777)</label><label>Материалы заказчика (778)</label></div>'
    page.set_content(variant)
    measured = page.evaluate(reader.DOCUMENT_READ_SCRIPT)
    assert measured['tab_counts']['works'] == [1], measured['tab_counts']
    assert measured['tab_counts']['customer_materials'] == [2], measured['tab_counts']
    assert 'secret' not in json.dumps(measured)
    # Accessibility captions and native button captions use the same exact
    # public labels. No textbox values or arbitrary attributes are returned.
    captions = """<div id="form2_Страницы_div">
        <input type="button" value="Автоработы (1)" title="button-secret">
        <span role="tab" aria-label="Материалы заказчика (2)"><i>иконка</i></span>
        <label title="Материалы СТО (99)"><i>другая иконка</i></label>
    </div>"""
    page.set_content(html('works').replace(old_tabs, captions))
    measured = page.evaluate(reader.DOCUMENT_READ_SCRIPT)
    assert measured['tab_counts'] == {'works':[1], 'customer_materials':[2], 'sto_materials':[99]}
    assert 'secret' not in json.dumps(measured)
    # Known form-specific tab containers can be siblings of the body container.
    page.set_content(html('works').replace(old_tabs, '') + captions)
    measured = page.evaluate(reader.DOCUMENT_READ_SCRIPT)
    assert measured['tab_counts'] == {'works':[1], 'customer_materials':[2], 'sto_materials':[99]}
    # Conflicting channels must stay unverified, never pick the first caption.
    page.set_content(html('works').replace(old_tabs, captions.replace(
        'aria-label="Материалы заказчика (2)"',
        'aria-label="Материалы заказчика (2)" title="Материалы заказчика (3)"',
    )))
    measured = page.evaluate(reader.DOCUMENT_READ_SCRIPT)
    assert sorted(measured['tab_counts']['customer_materials']) == [2,3]
    assert reader._counts(measured['tab_counts'])['customer_materials'] is None
    # Two equal-sized open-window tabs remain visible while the user chooses a
    # different order. The native form header and selected tab identify the active one.
    selected = 'Заказ-наряд TEST-002 от 13.11.2026 12:13:21'
    old = 'Заказ-наряд TEST-001 от 12.11.2026 12:13:21'
    active = f'<div id="VW_page2headerTopLine_title" class="toplineBoxTitle" title="{selected}"></div>'
    tab = f'<div id="openedCell_cmd_11111111-2222-3333-4444-555555555555" class="openedItem dots select" title="{selected}">{selected}</div>'
    general_input = '<input id="form2_ТС1_i0" value="А123ВС799">'
    def metadata_for(header, selected_tab, heading=''):
        page.set_content(general_input + header + '<div id="openedCell_cont"><div class="openedItem dots">' +
                         old + '</div>' + selected_tab + '</div>' + heading)
        return page.evaluate(reader.DOCUMENT_READ_SCRIPT)
    measured = metadata_for(active, tab)
    found = reader._identity(measured, history=True)
    assert found['number'] == 'TEST-002' and found['identity_method'] == 'native_active_heading'
    def must_refuse(measured, history):
        try:
            reader._identity(measured, history=history)
        except reader.DocumentHeadingUnavailable:
            return
        raise AssertionError('Ambiguous native headings were accepted')
    must_refuse(measured, False)
    # The native tab can display a separate document-number badge below the caption.
    split = tab.replace('>' + selected + '<', '><div class="openedItemTitle dots">' + selected
                        + '</div><div class="openedItemNumber dots">TEST-002</div>'
                        + '<div class="ico iHoverRound openedClose"></div><')
    assert reader._identity(metadata_for(active, split), history=True)['number'] == 'TEST-002'
    must_refuse(metadata_for(active, split.replace('>TEST-002<','>TEST-001<')), True)
    must_refuse(metadata_for(active, split.replace('openedItemTitle dots','unrelated')), True)
    for header, selected_tab, heading in (
        (active.replace(selected, old), tab, ''), (active + active, tab, ''),
        (active, tab + tab, ''), (active, tab.replace('openedCell_cmd_', 'foreign_'), ''),
        (active, tab.replace('>' + selected + '<', '>' + old + '<'), ''),
        (active, tab, '<h1>' + old + '</h1>'),
    ):
        must_refuse(metadata_for(header, selected_tab, heading), True)
    before=paths[0].read_bytes()
    for section,kwargs in [('general',{'doc':'TEST-002'}),('general',{'password':True})]:
        page.set_content(html(section,**kwargs))
        try:
            session.save_current(page,directory,kit.collect_report,kit.allowed_url)
        except (reader.DocumentReadBlocked,kit.ReportBlocked):
            pass
        else:
            raise AssertionError('Changed identity or authentication was accepted')
        assert paths[0].read_bytes()==before
    context.close()
    browser.close()
print('synthetic-document-read: passed')
'''
    result = subprocess.run(
        [python, "-c", script, str(KIT_DIRECTORY), chromium, str(tmp_path)],
        capture_output=True, text=True, timeout=45,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "synthetic-document-read: passed" in result.stdout
