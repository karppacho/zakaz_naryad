"""Privacy boundaries of the local manual-login helper; no production 1C access."""

import importlib.util
import json
import os
import runpy
import shutil
import subprocess
import sys
import threading
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

KIT_PATH = Path(__file__).resolve().parents[1] / "tools/windows_1c/launch_1c.py"
spec = importlib.util.spec_from_file_location("windows_1c_kit", KIT_PATH)
kit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(kit)


class Frame:
    def __init__(self, url=kit.ONE_C_URL, *, authentication=False, controls=(), layout=(), columns=()):
        self.url = url
        self.authentication = authentication
        self.controls = list(controls)
        self.layout = list(layout)
        self.columns = list(columns)
        self.evaluations = 0

    def evaluate(self, _script):
        self.evaluations += 1
        return {
            "authentication": self.authentication, "controls": self.controls,
            "layout": self.layout, "columns": self.columns,
        }


class Page:
    def __init__(self, frames, url=kit.ONE_C_URL):
        self.url = url
        self.frames = frames

    def is_closed(self):
        return False


@pytest.mark.parametrize("url", [
    "http://one-c.example.invalid:8443/Alpha/ru/",
    "https://one-c.example.invalid/Alpha/ru/",
    "https://one-c.example.invalid:8444/Alpha/ru/",
    "https://one-c.example.invalid.evil.example:8443/Alpha/ru/",
    "https://username:password@one-c.example.invalid:8443/Alpha/ru/",
    "https://one-c.example.invalid:8443/AlphaOther/ru/",
    "https://one-c.example.invalid:invalid/Alpha/ru/",
])
def test_other_origins_and_url_credentials_are_excluded(url):
    frame = Frame()
    with pytest.raises(kit.ReportBlocked):
        kit.collect_report(Page([frame], url))
    assert frame.evaluations == 0


def test_report_excludes_external_frames_url_tokens_and_unapproved_fields(tmp_path):
    external = Frame("https://identity.example/login", controls=[{"text": "external-secret"}])
    frame = Frame(controls=[{
        "tag": "input", "type": "text", "id": "customerNumber", "text": "",
        "value": "input-secret", "cookies": "cookie-secret", "html": "html-secret",
    }, {
        "tag": "button", "text": "Открыть https://one-c.example.invalid/path?session=secret#token",
        "name": "550e8400-e29b-41d4-a716-446655440000",
    }])
    page = Page([frame, external], kit.ONE_C_URL + "?session=url-secret#private-reference")
    path = kit.save_report(page, tmp_path)
    report = json.loads(path.read_text(encoding="utf-8"))
    serialized = json.dumps(report, ensure_ascii=False)
    for secret in ("input-secret", "cookie-secret", "html-secret", "external-secret",
                   "url-secret", "private-reference", "550e8400", "session=secret"):
        assert secret not in serialized
    assert external.evaluations == 0
    assert report["application"] == kit.ONE_C_URL
    assert report["frames"][0]["controls"][1]["text"] == "Открыть [ссылка]"


@pytest.mark.parametrize("frames,url", [
    ([Frame(authentication=True)], kit.ONE_C_URL),
    ([Frame(), Frame(authentication=True)], kit.ONE_C_URL),
    ([Frame()], "https://one-c.example.invalid:8443/Alpha/login/Index"),
])
def test_authentication_blocks_file_creation(tmp_path, frames, url):
    directory = tmp_path / "reports"
    with pytest.raises(kit.ReportBlocked):
        kit.save_report(Page(frames, url), directory)
    assert not directory.exists()


def test_limit_across_frames_does_not_skip_authentication_checks():
    controls = [{"tag": "button", "text": "Открыть"}] * 500
    layout = [{"tag": "div", "id": "form3_Автоработы"}] * 700
    columns = [{"tag": "th", "text": "Количество"}] * 90
    first = Frame(controls=controls, layout=layout, columns=columns)
    second = Frame(controls=controls, layout=layout, columns=columns)
    report = kit.collect_report(Page([first, second]))
    assert sum(len(frame["controls"]) for frame in report["frames"]) == kit.MAX_CONTROLS
    assert sum(len(frame["layout"]) for frame in report["frames"]) == kit.MAX_LAYOUT_NODES
    assert sum(len(frame["columns"]) for frame in report["frames"]) == kit.MAX_COLUMNS
    assert report["frames"][1]["truncated"]
    assert report["frames"][1]["layout_truncated"]
    assert report["frames"][1]["columns_truncated"]
    auth = Frame(authentication=True)
    with pytest.raises(kit.ReportBlocked):
        kit.collect_report(Page([first, second, auth]))
    assert auth.evaluations == 1


@pytest.mark.parametrize("section", ["layout", "columns"])
def test_v2_accepts_structure_without_standard_controls(tmp_path, section):
    values = ([{"tag": "div", "id": "form3_Автоработы", "parent": "form3_Карточка"}]
              if section == "layout" else [{"tag": "th", "text": "Количество"}])
    frame = Frame(**{section: values})
    path = kit.save_report(Page([frame]), tmp_path)
    report = json.loads(path.read_text(encoding="utf-8"))
    assert report["schema"] == "zakaz.local-ui-map.v2"
    assert report["frames"][0]["controls"] == []
    assert len(report["frames"][0][section]) == 1


def test_v2_exports_only_structure_allowlists_and_redacts_identifiers(tmp_path):
    external = Frame("https://identity.example/frame", layout=[{"id": "external-secret"}])
    frame = Frame(layout=[{
        "tag": "div", "role": "grid", "id": "form3_Автоработы",
        "parent": "550e8400-e29b-41d4-a716-446655440000",
        "text": "row-secret", "value": "input-secret", "html": "html-secret",
        "aria-label": "label-secret", "href": "https://example.test/?session=href-secret",
    }], columns=[{
        "tag": "th", "id": "form3_Количество", "text": "Количество",
        "value": "column-value-secret", "storage": "storage-secret", "rows": ["cell-secret"],
    }])
    path = kit.save_report(Page([frame, external]), tmp_path)
    serialized = path.read_text(encoding="utf-8")
    report = json.loads(serialized)
    assert "secret" not in serialized and "550e8400" not in serialized
    assert external.evaluations == 0
    layout = report["frames"][0]["layout"][0]
    assert set(layout) == {"tag", "role", "id", "parent"}
    assert layout["id"] == "form3_Автоработы"
    assert layout["parent"] == "[идентификатор]"
    column = report["frames"][0]["columns"][0]
    assert column == {"tag": "th", "id": "form3_Количество", "text": "Количество"}


def test_navigation_back_to_login_aborts_collection():
    frame = Frame()
    page = Page([frame])

    def navigated(_script):
        page.url = "https://one-c.example.invalid:8443/Alpha/login/Index"
        return {"authentication": False, "controls": []}

    frame.evaluate = navigated
    with pytest.raises(kit.ReportBlocked):
        kit.collect_report(page)


def test_archive_contains_only_source_allowlist_and_preserves_cmd_bytes(tmp_path, monkeypatch):
    packer_path = KIT_PATH.parent.parent / "build_windows_1c.py"
    packer_spec = importlib.util.spec_from_file_location("windows_1c_packer", packer_path)
    packer = importlib.util.module_from_spec(packer_spec)
    packer_spec.loader.exec_module(packer)
    fake_root = tmp_path / "source" / "tools"
    source = fake_root / "windows_1c"
    source.mkdir(parents=True)
    for name in packer.KIT_FILES:
        (source / name).write_bytes(b"@echo off\r\nexit /b 0\r\n" if name.endswith(".cmd") else b"source\n")
    for name in (".private/browser/cookies", ".venv/secrets", "reports/private.json", ".env"):
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("never-package-this-secret", encoding="utf-8")
    monkeypatch.setattr(packer, "__file__", str(fake_root / "build_windows_1c.py"))
    archive_path = tmp_path / "kit.zip"
    packer.build_archive(archive_path)
    with ZipFile(archive_path) as archive:
        assert set(archive.namelist()) == {f"ZAKAZ-1C/{name}" for name in packer.KIT_FILES}
        assert archive.read("ZAKAZ-1C/Start_1C.cmd") == b"@echo off\r\nexit /b 0\r\n"
        assert all(b"never-package-this-secret" not in archive.read(name) for name in archive.namelist())


@pytest.mark.parametrize("registered", [False, True])
def test_find_chrome_uses_registered_or_standard_executable(tmp_path, monkeypatch, registered):
    root = tmp_path / "Программы Chrome !"
    executable = root / ("Custom/chrome.exe" if registered else "Google/Chrome/Application/chrome.exe")
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"test executable; never run")
    opened_keys = []

    def open_key(hive, name, reserved, flags):
        opened_keys.append(name)
        if not registered:
            raise FileNotFoundError()
        return nullcontext("registered")

    registry = SimpleNamespace(
        HKEY_CURRENT_USER=1, HKEY_LOCAL_MACHINE=2,
        KEY_WOW64_64KEY=256, KEY_WOW64_32KEY=512, KEY_READ=1,
        OpenKey=open_key, QueryValueEx=lambda *_: (f'"{executable}"', 1),
    )
    monkeypatch.setitem(sys.modules, "winreg", registry)
    monkeypatch.setattr(sys, "platform", "win32")
    for name in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PROGRAMFILES", str(root))
    assert kit.find_chrome() == executable
    assert len(opened_keys) == 4
    assert set(opened_keys) == {
        r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe"
    }
    # Discovery must not read or reuse Chrome's User Data / personal profile.
    assert not (root / "Google/Chrome/User Data").exists()


@pytest.mark.parametrize("installed,expected", [(True, 0), (False, 1)])
def test_check_browser_exit_code_without_starting_playwright(tmp_path, monkeypatch, installed, expected):
    executable = tmp_path / "Google/Chrome/Application/chrome.exe"
    if installed:
        executable.parent.mkdir(parents=True)
        executable.write_bytes(b"never execute")

    def missing_registry(*_):
        raise FileNotFoundError()

    registry = SimpleNamespace(
        HKEY_CURRENT_USER=1, HKEY_LOCAL_MACHINE=2,
        KEY_WOW64_64KEY=256, KEY_WOW64_32KEY=512, KEY_READ=1,
        OpenKey=missing_registry,
    )
    monkeypatch.setitem(sys.modules, "winreg", registry)
    # If --check-browser imports Playwright, the check fails instead of launching anything.
    monkeypatch.setitem(sys.modules, "playwright.sync_api", None)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "argv", [str(KIT_PATH), "--check-browser"])
    for name in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    with pytest.raises(SystemExit) as result:
        runpy.run_path(str(KIT_PATH), run_name="__main__")
    assert result.value.code == expected


def test_console_wait_keeps_browser_events_on_main_thread(monkeypatch):
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    main_thread = threading.get_ident()
    pumps = []

    def manual_input(_prompt):
        assert threading.get_ident() != main_thread
        started.set()
        assert release.wait(3), "browser dispatcher did not run while input waited"
        finished.set()
        return " d "

    def pump(milliseconds):
        assert threading.get_ident() == main_thread
        assert started.wait(3)
        pumps.append(milliseconds)
        release.set()
        assert finished.wait(3)

    monkeypatch.setattr("builtins.input", manual_input)
    page = SimpleNamespace(wait_for_timeout=pump)
    assert kit.read_command(SimpleNamespace(pages=[page]), page) == "d"
    assert pumps and all(value == 100 for value in pumps)


def test_blank_screen_does_not_create_successful_ui_map(tmp_path):
    with pytest.raises(kit.ReportBlocked, match="диагностики"):
        kit.save_report(Page([Frame()]), tmp_path / "reports")
    assert not (tmp_path / "reports").exists()


def test_console_wait_switches_to_live_popup_when_original_page_closes(monkeypatch):
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    pumped = []

    def manual_input(_prompt):
        started.set()
        assert release.wait(3)
        finished.set()
        return "d"

    def original_closed(_milliseconds):
        assert started.wait(3)
        raise RuntimeError("target page closed")

    def popup_pump(_milliseconds):
        pumped.append("popup")
        release.set()
        assert finished.wait(3)

    original = SimpleNamespace(wait_for_timeout=original_closed, is_closed=lambda: True)
    popup = SimpleNamespace(wait_for_timeout=popup_pump, is_closed=lambda: False)
    monkeypatch.setattr("builtins.input", manual_input)
    assert kit.read_command(SimpleNamespace(pages=[original, popup]), original) == "d"
    assert pumped


class DiagnosticPage:
    def __init__(self, url=kit.ONE_C_URL, counts=None):
        self.url = url
        self.handlers = {}
        self.counts = counts or {"ready": "complete", "elements": 3, "frames": 0, "scripts": 1}
        self.evaluations = 0

    def on(self, name, callback):
        self.handlers[name] = callback

    def evaluate(self, _script):
        self.evaluations += 1
        return self.counts


def test_load_diagnostics_excludes_error_text_urls_and_arbitrary_dom_fields(tmp_path):
    page = DiagnosticPage(kit.ONE_C_URL + "?session=url-secret#private-reference", counts={
        "ready": "private-ready-secret", "elements": 25, "frames": -1, "scripts": "input-secret",
        "value": "dom-secret", "cookies": "cookie-secret", "stack": "stack-secret",
    })
    diagnostics = kit.LoadDiagnostics("chrome")
    diagnostics.attach(page)
    page.handlers["requestfailed"](SimpleNamespace(
        url=kit.ONE_C_URL + "?token=request-secret", resource_type="script",
        failure="net::ERR_CONNECTION_RESET https://private.example/?key=network-secret",
    ))
    request = SimpleNamespace(resource_type="unknown-resource-secret")
    page.handlers["response"](SimpleNamespace(
        status=503, url="https://external.example/?key=http-secret", request=request,
        headers={"Authorization": "header-secret"}, body="body-secret",
    ))
    page.handlers["pageerror"](SimpleNamespace(
        name="TypeError", message="password=error-secret", stack="stack-secret",
    ))
    page.handlers["pageerror"](SimpleNamespace(name="untrusted-name-secret"))
    page.handlers["crash"]()
    path = diagnostics.save(page, tmp_path)
    payload = path.read_text(encoding="utf-8")
    report = json.loads(payload)
    assert "secret" not in payload
    assert "https://" not in payload
    assert "private-reference" not in payload
    assert report["page_state"] == "1c"
    assert report["dom_counts"] == {"ready": "unknown", "elements": 25, "frames": 0, "scripts": None}
    assert report["events"] == [
        {"kind": "network", "code": "ERR_CONNECTION_RESET", "resource": "script", "first_party": True},
        {"kind": "http", "status": 503, "resource": "other", "first_party": False},
        {"kind": "javascript", "name": "TypeError"},
        {"kind": "javascript", "name": "Error"},
        {"kind": "page_crash"},
    ]


def test_load_diagnostics_bounds_events_and_excludes_external_dom(tmp_path):
    diagnostics = kit.LoadDiagnostics("chrome")
    page = DiagnosticPage("https://external.example/?token=private-secret")
    diagnostics.attach(page)
    request = SimpleNamespace(resource_type="fetch")
    page.handlers["response"](SimpleNamespace(status=200, url=kit.ONE_C_URL, request=request))
    for _ in range(85):
        page.handlers["pageerror"](SimpleNamespace(name="ReferenceError"))
    report = json.loads(diagnostics.save(page, tmp_path).read_text(encoding="utf-8"))
    assert len(report["events"]) == 80
    assert report["events_dropped"] == 5
    assert report["page_state"] == "other"
    assert report["dom_counts"] is None
    assert page.evaluations == 0


@pytest.mark.skipif(
    os.environ.get("ZAKAZ_RUN_BROWSER_CHECK") != "1",
    reason="Opt-in browser check: ZAKAZ_RUN_BROWSER_CHECK=1; requires sandbox-capable Chromium",
)
def test_actual_browser_omits_field_values_and_browser_secrets(tmp_path):
    """Use a synthetic site fulfilled in-process, never the production server."""
    chromium = kit.find_chrome() if sys.platform == "win32" else shutil.which("chromium")
    python = sys.executable if sys.platform == "win32" else sys._base_executable
    if chromium is None:
        pytest.skip("Optional browser check needs system Chromium")
    # The cloud image's base interpreter has Playwright; dev venv need not depend on it.
    check = subprocess.run(
        [python, "-c", "import playwright.sync_api"], capture_output=True,
    )
    if check.returncode:
        pytest.skip("Optional browser check needs Playwright in the browser test interpreter")
    script = r'''
import importlib.util
import json
import sys
from pathlib import Path
from playwright.sync_api import sync_playwright

spec = importlib.util.spec_from_file_location("windows_1c_kit", sys.argv[1])
kit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(kit)
with sync_playwright() as pw:
    browser = pw.chromium.launch(executable_path=sys.argv[2], headless=True, chromium_sandbox=True)
    context = browser.new_context(ignore_https_errors=False)
    page = context.new_page()
    page.route("**/*", lambda route: route.fulfill(status=200, content_type="text/html", body="<html><body></body></html>"))
    page.goto(kit.ONE_C_URL)
    page.set_content("""<button id="open">Открыть</button>
        <input id="mileage" value="input-secret">
        <textarea id="note">textarea-secret</textarea>
        <select id="car"><option selected>select-secret</option></select>
        <div role="textbox" id="custom">custom-secret</div>
        <button id="wrapped">Сохранить
            <textarea>nested-textarea-secret</textarea>
            <span role="textbox">nested-textbox-secret</span>
            <span contenteditable="true">nested-editable-secret</span>
            <span hidden>hidden-label-secret</span>
            <span style="opacity:0"><span>transparent-label-secret</span></span>
        </button>
        <input type="password" style="display:none" value="hidden-password-secret">
        <input id="inputSms" style="display:none" value="hidden-sms-secret">""")
    context.add_cookies([{"name": "session", "value": "cookie-secret", "url": kit.ONE_C_URL}])
    page.evaluate("localStorage.setItem('session','local-secret');sessionStorage.setItem('session','session-secret')")
    report = kit.collect_report(page)
    payload = json.dumps(report)
    for secret in ("input-secret", "textarea-secret", "select-secret", "custom-secret",
                   "nested-textarea-secret", "nested-textbox-secret", "nested-editable-secret",
                   "hidden-label-secret", "transparent-label-secret",
                   "hidden-password-secret", "hidden-sms-secret", "cookie-secret", "local-secret", "session-secret"):
        assert secret not in payload, secret
    assert report["frames"][0]["controls"][0]["text"] == "Открыть"
    wrapped = next(control for control in report["frames"][0]["controls"] if control["id"] == "wrapped")
    assert wrapped["text"] == "Сохранить"
    page.set_content("""<div id="form3_Карточка">
        <div id="form3_Страницы"><span id="form3_Автоработы">Автоработы</span></div>
        <div id="form3_Таблица" role="grid">
            <div id="form3_Заголовок" role="columnheader">Наименование
                <span role="textbox">header-field-secret</span>
                <span role="gridcell">header-cell-secret</span>
            </div>
            <div role="row"><div id="form3_Ячейка" role="gridcell">grid-cell-secret
                <a id="form3_ОткрытьСтроку">grid-link-secret</a>
                <input id="form3_Редактирование" value="grid-field-secret">
            </div></div>
        </div>
        <table id="form3_Материалы">
            <tr><th id="form3_Колонка">Количество
                <span hidden>hidden-header-secret</span><textarea>header-textarea-secret</textarea>
            </th></tr>
            <tr><th id="form3_Строка" scope="row">row-header-secret</th>
                <td id="form3_ТабличнаяЯчейка">table-cell-secret
                    <span id="form3_Значение">nested-cell-secret</span>
                    <button id="form3_КнопкаЯчейки">cell-button-secret</button>
                </td>
            </tr>
        </table>
        <div id="form3_РольЗаголовка" role="rowheader">role-row-header-secret</div>
        <div hidden><div id="form3_Скрыто">hidden-layout-secret</div></div>
        <div style="opacity:0"><span id="form3_Прозрачно">transparent-layout-secret</span></div>
    </div>""")
    structure = kit.collect_report(page)
    assert structure['schema'] == 'zakaz.local-ui-map.v2'
    assert 'secret' not in json.dumps(structure), json.dumps(structure)
    layout = {node['id']: node for node in structure['frames'][0]['layout']}
    assert layout['form3_Автоработы'] == {
        'tag': 'span', 'role': '', 'id': 'form3_Автоработы', 'parent': 'form3_Страницы'
    }
    assert layout['form3_Таблица']['role'] == 'grid'
    assert layout['form3_Заголовок']['parent'] == 'form3_Таблица'
    assert layout['form3_Колонка']['parent'] == 'form3_Материалы'
    for excluded in ('form3_Ячейка', 'form3_ОткрытьСтроку', 'form3_Редактирование',
                     'form3_ТабличнаяЯчейка', 'form3_Значение', 'form3_КнопкаЯчейки',
                     'form3_Скрыто', 'form3_Прозрачно'):
        assert excluded not in layout, excluded
    columns = structure['frames'][0]['columns']
    assert columns == [
        {'tag': 'div', 'id': 'form3_Заголовок', 'text': 'Наименование'},
        {'tag': 'th', 'id': 'form3_Колонка', 'text': 'Количество'}
    ], columns
    diagnostics = kit.LoadDiagnostics("chromium")
    diagnostics.attach(page)
    page.route("**/broken*", lambda route: route.abort("connectionrefused"))
    page.route("**/offline*", lambda route: route.fulfill(status=503, body="body-secret"))
    page.evaluate("""async () => {
        setTimeout(() => { throw new TypeError('javascript-secret https://private.example/?token=stack-secret') }, 0);
        await fetch('/Alpha/broken.js?key=request-secret').catch(() => null);
        await fetch('/Alpha/offline.js?key=http-secret').catch(() => null);
    }""")
    load_path = diagnostics.save(page, Path(sys.argv[3]))
    load_payload = load_path.read_text(encoding='utf-8')
    assert 'secret' not in load_payload and 'https://' not in load_payload
    load_report = json.loads(load_payload)
    assert any(item['kind'] == 'network' and item['code'] == 'ERR_CONNECTION_REFUSED' for item in load_report['events'])
    assert any(item['kind'] == 'http' and item['status'] == 503 for item in load_report['events'])
    assert any(item['kind'] == 'javascript' and item['name'] == 'TypeError' for item in load_report['events'])
    for field in ('<input type="password" value="password-secret">',
                  '<input id="inputSms" value="sms-secret">',
                  '<input autocomplete="one-time-code" value="otp-secret">',
                  '<input name="username" value="user-secret">'):
        page.set_content(field)
        try:
            kit.save_report(page, Path(sys.argv[3]) / "blocked")
        except kit.ReportBlocked:
            pass
        else:
            raise AssertionError("Authentication report was not blocked")
    assert not (Path(sys.argv[3]) / "blocked").exists()
    context.close()
    browser.close()
print("synthetic-browser-check: passed")
'''
    result = subprocess.run(
        [python, "-c", script, str(KIT_PATH), chromium, str(tmp_path)],
        capture_output=True, text=True, timeout=45,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "synthetic-browser-check: passed" in result.stdout
