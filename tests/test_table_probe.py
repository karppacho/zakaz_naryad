"""Targeted 1C technical metadata; tests never contact production 1C."""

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
def probe():
    return load_module("tested_table_probe", KIT_DIRECTORY / "table_probe.py")


@pytest.fixture(scope="module")
def kit():
    return load_module("tested_probe_launcher", KIT_DIRECTORY / "launch_1c.py")


def table(kind="works", *, caption="Количество", nodes=None):
    root = "form2_" + (
        "НеисправностиИРаботы" if kind == "works" else "ЗапчастиИМатериалыСобственные"
    )
    if nodes is None:
        nodes = [{
            "tag": "div", "role": "", "id": root, "classes": ["grid"],
            "parent": None, "path": [], "children": 1, "caption": caption,
        }]
    return {
        "kind": kind, "technical_root": root, "nodes": nodes,
        "counts": {"elements": len(nodes), "table": 1, "td": 2, "th": 0,
                   "canvas": 0, "iframe": 0},
        "truncated": False,
    }


class Frame:
    def __init__(self, url, tables):
        self.url = url
        self.tables = tables
        self.evaluations = 0

    def evaluate(self, _script):
        self.evaluations += 1
        return {"tables": self.tables}


class Page:
    def __init__(self, frames, url):
        self.frames = frames
        self.url = url

    def is_closed(self):
        return False


def saved(session, tmp_path, kit, frames, validate=None):
    page = Page(frames, kit.ONE_C_URL)
    return session.save(page, tmp_path / "reports", validate or (lambda page: None), kit.allowed_url)


def test_single_report_consolidates_and_replaces_each_kind(probe, kit, tmp_path):
    session = probe.TableProbeSession()
    frame = Frame(kit.ONE_C_URL, [table()])
    calls = []
    path = saved(session, tmp_path, kit, [frame], lambda page: calls.append(page))
    assert len(calls) == 2
    assert session.captured_kinds == ("works",)
    frame.tables = [table("materials_observed")]
    assert saved(session, tmp_path, kit, [frame]) == path
    assert session.captured_kinds == ("works", "materials_observed")
    frame.tables = [table(caption="Цена")]
    assert saved(session, tmp_path, kit, [frame]) == path
    report = json.loads(path.read_text(encoding="utf-8"))
    assert report["schema"] == "zakaz.local-table-probe.v1"
    assert len(report["tables"]) == 2
    works = next(item for item in report["tables"] if item["kind"] == "works")
    assert works["nodes"][0]["caption"] == "Цена"
    assert list((tmp_path / "reports").glob("*.json")) == [path]
    assert not list((tmp_path / "reports").glob("*.tmp"))


def test_initial_guard_prevents_evaluation_and_file_creation(probe, kit, tmp_path):
    session = probe.TableProbeSession()
    frame = Frame(kit.ONE_C_URL, [table()])

    def blocked(_page):
        raise RuntimeError("authentication still visible")

    with pytest.raises((RuntimeError, probe.ProbeBlocked)):
        saved(session, tmp_path, kit, [frame], blocked)
    assert frame.evaluations == 0
    assert not (tmp_path / "reports").exists()
    assert session.captured_kinds == ()


def test_late_guard_preserves_existing_file_and_session(probe, kit, tmp_path):
    session = probe.TableProbeSession()
    frame = Frame(kit.ONE_C_URL, [table()])
    path = saved(session, tmp_path, kit, [frame])
    before = path.read_bytes()
    frame.tables = [table("materials_observed")]
    calls = 0

    def navigation_to_login(_page):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("authentication appeared during collection")

    with pytest.raises((RuntimeError, probe.ProbeBlocked)):
        saved(session, tmp_path, kit, [frame], navigation_to_login)
    assert calls == 2
    assert path.read_bytes() == before
    assert session.captured_kinds == ("works",)


def test_failed_atomic_write_preserves_snapshot_and_cleans_temporary_file(
    probe, kit, tmp_path, monkeypatch
):
    session = probe.TableProbeSession()
    frame = Frame(kit.ONE_C_URL, [table()])
    path = saved(session, tmp_path, kit, [frame])
    before = path.read_bytes()
    frame.tables = [table("materials_observed")]

    def unavailable_destination(*_args):
        raise OSError("destination unavailable")

    monkeypatch.setattr(probe.os, "replace", unavailable_destination)
    with pytest.raises(OSError):
        saved(session, tmp_path, kit, [frame])
    assert path.read_bytes() == before
    assert session.captured_kinds == ("works",)
    assert not list(path.parent.glob("*.tmp"))


def test_external_frame_is_never_evaluated(probe, kit, tmp_path):
    external = Frame("https://external.example/Alpha/ru/?token=private-secret", [table()])
    frame = Frame(kit.ONE_C_URL, [table()])
    report = json.loads(saved(probe.TableProbeSession(), tmp_path, kit, [external, frame]).read_text())
    assert external.evaluations == 0
    assert frame.evaluations == 1
    assert "external.example" not in json.dumps(report)


@pytest.mark.parametrize("tables", [[], [table(), table()]])
def test_absent_or_ambiguous_grid_creates_no_report(probe, kit, tmp_path, tables):
    with pytest.raises(probe.ProbeBlocked):
        saved(probe.TableProbeSession(), tmp_path, kit, [Frame(kit.ONE_C_URL, tables)])
    assert not (tmp_path / "reports").exists()


def test_unknown_root_and_kind_cannot_be_exported(probe, kit, tmp_path):
    row = table()
    row["technical_root"] = "form2_ЧужаяТаблица"
    with pytest.raises(probe.ProbeBlocked):
        saved(probe.TableProbeSession(), tmp_path, kit, [Frame(kit.ONE_C_URL, [row])])
    row = table()
    row["kind"] = "private-kind-secret"
    with pytest.raises(probe.ProbeBlocked):
        saved(probe.TableProbeSession(), tmp_path, kit, [Frame(kit.ONE_C_URL, [row])])
    assert not (tmp_path / "reports").exists()


def test_field_allowlists_and_identifier_redaction(probe, kit, tmp_path):
    node = table()["nodes"][0]
    node.update({
        "id": "550e8400-e29b-41d4-a716-446655440000",
        "classes": ["grid", "A" * 50], "caption": "unknown-caption-secret",
        "text": "cell-text-secret", "value": "field-value-secret", "title": "title-secret",
        "html": "html-secret", "data": "data-secret",
    })
    data = table(nodes=[node])
    data.update({"text": "table-secret", "cookies": "cookie-secret", "url": "https://secret.example/"})
    data["counts"]["private-count-secret"] = "count-secret"
    path = saved(probe.TableProbeSession(), tmp_path, kit, [Frame(kit.ONE_C_URL, [data])])
    payload = path.read_text(encoding="utf-8")
    assert "secret" not in payload
    assert "550e8400" not in payload
    assert "A" * 50 not in payload
    node_report = json.loads(payload)["tables"][0]["nodes"][0]
    assert set(node_report) == {
        "tag", "role", "id", "classes", "parent", "path", "children", "caption"
    }
    assert node_report["caption"] == ""


def test_caps_bound_nodes_paths_classes_and_counts(probe, kit, tmp_path):
    row = table()
    node = row["nodes"][0]
    node.update({"classes": ["grid"] * 20, "path": [0] * 25, "children": 999999999})
    row["nodes"] = [dict(node) for _ in range(probe.MAX_NODES + 5)]
    row["counts"].update({"elements": 999999999, "td": -1})
    path = saved(probe.TableProbeSession(), tmp_path, kit, [Frame(kit.ONE_C_URL, [row])])
    snapshot = json.loads(path.read_text(encoding="utf-8"))["tables"][0]
    assert len(snapshot["nodes"]) <= probe.MAX_NODES
    assert snapshot["truncated"]
    assert all(len(item["path"]) <= probe.MAX_DEPTH for item in snapshot["nodes"])
    assert all(len(item["classes"]) <= 10 for item in snapshot["nodes"])
    assert all(0 <= value <= 1000000 for value in snapshot["counts"].values())


@pytest.mark.skipif(
    os.environ.get("ZAKAZ_RUN_BROWSER_CHECK") != "1",
    reason="Opt-in real Chromium check: ZAKAZ_RUN_BROWSER_CHECK=1",
)
def test_actual_browser_custom_td_headers_and_private_values(probe, kit, tmp_path):
    chromium = kit.find_chrome() if sys.platform == "win32" else shutil.which("chromium")
    python = sys.executable if sys.platform == "win32" else sys._base_executable
    if chromium is None:
        pytest.skip("Optional browser check needs system Chromium")
    check = subprocess.run([python, "-c", "import playwright.sync_api"], capture_output=True)
    if check.returncode:
        pytest.skip("Optional browser check needs Playwright in the browser test interpreter")
    script = r"""
import json
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import launch_1c as kit
import table_probe as probe
from playwright.sync_api import sync_playwright

with sync_playwright() as pw:
    browser = pw.chromium.launch(executable_path=sys.argv[2], headless=True, chromium_sandbox=True)
    context = browser.new_context(ignore_https_errors=False)
    page = context.new_page()
    page.route("**/*", lambda route: route.fulfill(status=200, content_type="text/html", body="<html><body></body></html>"))
    page.goto(kit.ONE_C_URL)
    context.add_cookies([{"name":"session","value":"cookie-secret","url":kit.ONE_C_URL}])
    page.evaluate("localStorage.setItem('secret','local-secret');sessionStorage.setItem('secret','session-secret')")
    session = probe.TableProbeSession()
    directory = Path(sys.argv[3]) / 'reports'
    page.set_content('''
      <div id="form2_Автоработы_div"><div id="form2_НеисправностиИРаботы" class="grid">
        <table><tr><td class="gridHeader">Количество</td><td><span>Цена</span></td><td>Сумма</td></tr>
          <tr><td id="row-1">arbitrary-row-secret</td><td>
            <input value="input-secret"><textarea>textarea-secret</textarea>
            <div contenteditable="true">editable-secret</div><div role="textbox">textbox-secret</div>
            <input value="Цена"><textarea>Количество</textarea>
          </td><td><span hidden>hidden-secret</span></td></tr>
        </table><canvas width="20" height="20"></canvas>
        <div style="opacity:0"><span>opacity-secret</span></div>
      </div></div>
      <div id="form2_ЧужаяТаблица">unrelated-grid-secret</div>
    ''')
    path = session.save(page, directory, kit.collect_report, kit.allowed_url)
    report = json.loads(path.read_text(encoding='utf-8'))
    assert len(report['tables']) == 1
    works = report['tables'][0]
    assert works['kind'] == 'works'
    assert works['counts']['table'] == 1 and works['counts']['td'] >= 6
    assert works['counts']['canvas'] == 1
    captions = [node['caption'] for node in works['nodes'] if node['caption']]
    for label in ('Количество', 'Цена', 'Сумма'):
        assert label in captions, (label, captions)
    assert captions.count('Количество') == 1, captions
    assert captions.count('Цена') == 1, captions
    assert 'secret' not in path.read_text(encoding='utf-8')
    page.set_content('''
      <div id="form2_МатериалыСТО_div"><div id="form2_ЗапчастиИМатериалыСобственные">
        <table><tr><td>Артикул</td><td>Количество</td></tr>
        <tr><td>material-row-secret</td><td>quantity-secret</td></tr></table>
      </div></div>
    ''')
    assert session.save(page, directory, kit.collect_report, kit.allowed_url) == path
    report = json.loads(path.read_text(encoding='utf-8'))
    assert {item['kind'] for item in report['tables']} == {'works','materials_observed'}
    assert 'secret' not in path.read_text(encoding='utf-8')
    before = path.read_bytes()
    page.set_content('<input type="password" value="password-secret">')
    try:
        session.save(page, directory, kit.collect_report, kit.allowed_url)
    except (kit.ReportBlocked, probe.ProbeBlocked):
        pass
    else:
        raise AssertionError('Authentication was not blocked')
    assert path.read_bytes() == before
    assert len(list(directory.glob('*.json'))) == 1
    context.close()
    browser.close()
print('targeted-browser-probe: passed')
"""
    result = subprocess.run(
        [python, "-c", script, str(KIT_DIRECTORY), chromium, str(tmp_path)],
        capture_output=True, text=True, timeout=45,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "targeted-browser-probe: passed" in result.stdout
