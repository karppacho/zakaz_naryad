import asyncio
import hashlib
import json
import re
import sys
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from tools import run_auxiliary_export as runner
from zakaz import base_export_requests as server
from zakaz import one_c_worker
from zakaz.base_export import ExportError, Period
from zakaz.repair_period_audit import PeriodAudit

WINDOW = Period(date(2026, 12, 1), date(2026, 12, 22))
NOW = datetime(2026, 12, 23, tzinfo=UTC)


def _kit(tmp_path):
    kit = tmp_path / "ZAKAZ-1C"
    files = {}
    for path in ("grid_reader.py", "launch_1c.py", "document_reader.py",
                 ".bot-source/src/zakaz/__init__.py", ".bot-source/pyproject.toml"):
        file = kit / path
        file.parent.mkdir(parents=True, exist_ok=True)
        data = b'[project]\nname="zakaz"\nversion="0.42.1"\n' if path.endswith("toml") else b""
        file.write_bytes(data)
        files[f"ZAKAZ-1C/{path}"] = hashlib.sha256(data).hexdigest()
    manifest = json.dumps({"format": 1, "files": files}).encode()
    (kit / "BUILD_INFO.json").write_bytes(manifest)
    return kit, hashlib.sha256(manifest).hexdigest()


@pytest.mark.parametrize("bad", ["version", "digest", "missing", "extra", "modified"])
def test_kit_integrity(tmp_path, bad):
    kit, digest = _kit(tmp_path)
    version = "0.42.1"
    assert runner.verify(kit, version, digest) == (kit / ".bot-source/src", version, digest)
    if bad == "version":
        version = "0.41.0"
    elif bad == "digest":
        digest = "f" * 64
    elif bad == "missing":
        (kit / "document_reader.py").unlink()
    elif bad == "extra":
        (kit / ".bot-source/src/unexpected.py").write_bytes(b"")
    else:
        (kit / "grid_reader.py").write_bytes(b"modified")
    with pytest.raises((ValueError, FileNotFoundError)):
        runner.verify(kit, version, digest)


def test_only_new_private_directories(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "PROJECT", tmp_path)
    private = tmp_path / ".private"
    for path in (private / "chrome", private / "vehicle-files-chrome", private / "exports",
                 private / "exports/../chrome", tmp_path / "elsewhere"):
        with pytest.raises(ValueError):
            runner._directories(path)
    output = private / "exports/day/new"
    directory, profile = runner._directories(output)
    assert directory == output and profile.parent == private and profile.name.startswith("aux-chrome-")
    assert not list(directory.iterdir()) and not list(profile.iterdir())
    with pytest.raises(FileExistsError):
        runner._directories(output)
    assert len(list(private.glob("aux-chrome-*"))) == 1


class Page:
    def __init__(self, context):
        self.ctx = context
        self.url = "about:blank"
        self.ctx.pages.append(self)

    def goto(self, url, **kwargs):
        self.ctx.history.append(url)
        self.url = url

    def is_closed(self):
        return False

    def locator(self, selector):
        if "password" in selector:
            return SimpleNamespace(count=lambda: int(self.ctx.clock < 20))
        if "openedCell_cont" in selector or "СтрокаПоиска" in selector:
            return SimpleNamespace(count=lambda: int(getattr(self.ctx, "prepared", False)))
        assert "themeBoxName" in selector
        return SimpleNamespace(filter=lambda **kw: SimpleNamespace(count=lambda: int(self.ctx.clock >= 40)))

    def wait_for_timeout(self, ms):
        self.ctx.clock += ms / 1000


@pytest.mark.parametrize("authorized", [True, False])
def test_waits_for_both_home_pages_without_clicks(monkeypatch, authorized, capsys):
    context = SimpleNamespace(clock=0, history=[], pages=[])
    context.new_page = lambda: Page(context)
    Page(context)
    monkeypatch.setattr(runner, "time", SimpleNamespace(monotonic=lambda: context.clock))

    def signed_in(page, *, base):
        return (authorized or base == "Beta") and context.clock >= 20

    if authorized:
        runner._login(context, signed_in)
        assert context.clock == 45
    else:
        with pytest.raises(TimeoutError):
            runner._login(context, signed_in)
        assert context.clock == 600
    assert context.history == [f"https://one-c.example.invalid:8443/{b}/ru/" for b in runner.BASES]
    log = capsys.readouterr().out
    assert "login" in log and "signed_in" in log and "home" in log
    assert not any(url in log for url in context.history)


def test_prepared_journal_invalidates_autonomous_check(monkeypatch):
    context = SimpleNamespace(clock=40, history=[], pages=[], prepared=True)
    context.new_page = lambda: Page(context)
    monkeypatch.setattr(runner, "time", SimpleNamespace(monotonic=lambda: context.clock))
    with pytest.raises(RuntimeError, match="expected empty home"):
        runner._login(context, lambda page, **kwargs: True)


@pytest.mark.parametrize("url", [
    "https://one-c.example.invalid:8443/Gamma/ru/", "http://one-c.example.invalid:8443/Beta/ru/",
    "https://other.invalid/Beta/ru/", "https://one-c.example.invalid:8443/Beta-extra/ru/",
])
def test_no_authentication_probe_on_foreign_page(url):
    page = SimpleNamespace(url=url, is_closed=lambda: False)
    assert runner._state(page, "Beta", lambda *a, **k: pytest.fail("foreign page")) == "loading"


@pytest.mark.parametrize("failure", [False, True])
async def test_two_real_local_tickets_no_retries_or_live_browser(tmp_path, monkeypatch, failure, capsys):
    worker = SimpleNamespace(_thread=MagicMock(), start=AsyncMock(), close=AsyncMock())
    monkeypatch.setattr(runner, "_worker", lambda *args: worker)
    monkeypatch.setattr(server, "_now", lambda: NOW)
    calls = []

    async def collect(cached, directory, base, period, *, resume):
        assert cached is worker and directory == tmp_path and period == WINDOW and not resume
        calls.append(base)
        if failure and base == "Beta":
            raise ExportError("route")
        return PeriodAudit(base, WINDOW, NOW, 3, 2, 3, 0, 0, 1, Decimal("10"))

    monkeypatch.setattr(server, "collect_period", collect)
    requests = SimpleNamespace(
        serve_exports=lambda reader, path: server.serve_exports(reader, path, sleep=lambda _: asyncio.sleep(.01)),
        request_collection=server.request_collection, atomic_write=server.atomic_write,
    )
    api = SimpleNamespace(cached=lambda _, w: w, requests=requests)
    code = await runner.run(api, None, None, tmp_path, WINDOW, "0.42.1", "f" * 64)
    assert calls == ["Beta", "Gamma"] and code == int(failure)
    summary = json.loads((tmp_path / "run.json").read_bytes())
    assert summary["state"] == ("incomplete" if failure else "complete")
    assert [r["base"] for r in summary["results"]] == calls
    assert len(list(tmp_path.glob("*.request"))) == len(list(tmp_path.glob("*.result.json"))) == 2
    assert not (tmp_path / "waiting").exists()
    for item in summary["results"]:
        assert json.loads((tmp_path / item["receipt"]).read_bytes())["state"] == item["state"]
    worker.start.assert_awaited_once()
    worker.close.assert_awaited_once()
    worker._thread.join.assert_called_once()
    assert "no more requests" in capsys.readouterr().out


def test_diagnostics_do_not_log_exception_text(capsys):
    frame = SimpleNamespace(f_globals={"__name__": "zakaz.base_export_browser"},
                            f_code=SimpleNamespace(co_name="read_register"), f_lineno=55)
    assert runner._trace(frame, "call", None) is runner._trace
    assert frame.f_trace_lines is False
    for error in (ExportError("route"), ExportError("PRIVATE"), ValueError("PRIVATE")):
        runner._trace(frame, "exception", (type(error), error, None))
    lines = capsys.readouterr().out
    assert "PRIVATE" not in lines and "read_register 55 ExportError route" in lines
    frame.f_globals["__name__"] = "other"
    assert runner._trace(frame, "call", None) is None


@pytest.mark.parametrize(("problem", "expected"), [
    ("ok", "journal period rows 2"),
    ("filtered", "_parse ValueError filtered"),
    ("boundaries", "_parse ValueError boundaries"),
    ("count", "_parse ValueError count"),
    ("headers", "_parse_register ContractSourceError headers"),
    ("row", "_parse_register ContractSourceError row_shape"),
    ("empty", "_verify_visible_rows ContractSourceError visible_empty"),
    ("length", "_verify_visible_rows ContractSourceError visible_length"),
    ("missing", "_verify_visible_rows ContractSourceError visible_identity"),
    ("boundary", "_verify_visible_rows ContractSourceError visible_boundary"),
    ("total", "_verify_visible_rows ContractSourceError visible_fields"),
    ("reason", "_verify_visible_rows ContractSourceError visible_reason"),
    ("vin", "_verify_visible_rows ContractSourceError visible_vin"),
])
def test_real_parser_trace_before_generic_register_error(problem, expected, capsys):
    from test_base_export import PERIOD, Form, values

    from zakaz.base_export_forms import _call, _parse

    form = Form("Beta", values("10001", "PRIVATE"), values("10002", "SECRET"))
    form.open_register("ID", PERIOD)
    doc = replace(form.read_register(), full_list=True)
    if problem == "filtered":
        doc.first["search"] = "PRIVATE"
    elif problem == "boundaries":
        doc.first["atStart"] = False
    elif problem == "count":
        doc = replace(doc, count=3)
    elif problem == "headers":
        doc = replace(doc, text="PRIVATE\n" + doc.text)
    elif problem == "row":
        doc = replace(doc, text=doc.text.rstrip("\n"))
    elif problem == "empty":
        doc.last["rows"] = []
    elif problem == "length":
        doc = replace(doc, intermediate=({**doc.last, "atEnd": False, "rows": doc.last["rows"] * 2},))
    elif problem == "missing":
        doc.last["rows"][0]["number"] = "99999"
    elif problem == "boundary":
        doc.last["atStart"] = True
    elif problem == "total":
        doc.last["rows"][0]["total"] = "111"
    elif problem == "reason":
        doc.last["rows"][0]["reason"] = "PRIVATE"
    elif problem == "vin":
        doc.last["rows"][0]["vin"] = "XTA12345678901234"

    previous = sys.gettrace()
    try:
        sys.settrace(runner._trace)
        if problem == "ok":
            assert len(_call("register", _parse, doc)) == 2
        else:
            with pytest.raises(ExportError, match="^register$"):
                _call("register", _parse, doc)
    finally:
        sys.settrace(previous)
    output = capsys.readouterr().out
    assert not any(token in output for token in ("PRIVATE", "SECRET", "10001", "10002", "А123ВС00", "XTA12345678901234"))
    assert expected in re.sub(r" (\d+) (ValueError|ContractSourceError) ", r" \2 ", output)
    if problem == "ok":
        assert output.count("journal file rows 2") == 1
        assert "_verify_visible_rows" not in output


def test_register_progress_is_aggregate_only(capsys):
    page = {"rows": ["PRIVATE", "SECRET"], "atStart": False, "atEnd": True}
    frame = SimpleNamespace(f_code=SimpleNamespace(co_name="_turn"), f_locals={"pages": [page, page]})
    runner._trace(frame, "return", page)
    frame.f_code.co_name = "read_register"
    runner._trace(frame, "return", SimpleNamespace(count=3, text="SECRET"))
    runner._trace(frame, "return", None)
    assert [line.split(" ", 1)[1] for line in capsys.readouterr().out.splitlines()] == [
        "journal page first False last True rows 2 today_removed False",
        "journal pages 2 unique rows 3",
    ]


@pytest.mark.parametrize(("events", "reason", "click"), [
    (["<div id=PRIVATE>SECRET</div> intercepts pointer events"], "pointer_intercepted", "unconfirmed"),
    (["element is not stable", "waiting for element to be visible, enabled and stable"],
     "unstable", "unconfirmed"),
    (["waiting for element to be stable"], "waiting_stable", "unconfirmed"),
    (["element is not enabled"], "disabled", "unconfirmed"),
    (["element is not visible"], "hidden", "unconfirmed"),
    (["element is outside of the viewport"], "outside_viewport", "unconfirmed"),
    (["element was detached from the DOM, retrying"], "detached", "unconfirmed"),
    (["performing click action"], "unknown", "started"),
    (["performing click action", "click action done", "waiting for scheduled navigations to finish"],
     "navigation", "completed"),
    (["trial click action done", "PRIVATE click action done", "https://SECRET"], "unknown", "unconfirmed"),
])
def test_timeout_logs_only_fixed_evidence(events, reason, click, capsys):
    from playwright.sync_api import TimeoutError as PlaywrightTimeout

    frame = SimpleNamespace(f_code=SimpleNamespace(co_name="open_list"), f_lineno=621)
    exc = PlaywrightTimeout("Locator.click: PRIVATE SECRET\nCall log:\n" +
                            "\n".join(f"  -   {event}" for event in events))
    runner._trace(frame, "exception", (type(exc), exc, None))
    assert capsys.readouterr().out.split()[1:] == [
        "diagnostic", "open_list", "621", "TimeoutError", reason, f"click={click}",
    ]


def test_structured_timeout_log_takes_precedence_over_untrusted_text(capsys):
    from playwright.sync_api import TimeoutError as PlaywrightTimeout

    frame = SimpleNamespace(f_code=SimpleNamespace(co_name="order_list"), f_lineno=621)
    exc = PlaywrightTimeout("SECRET\nCall log:\n  - click action done")
    exc._log = ["  - waiting for locator('PRIVATE')", "  - element is not enabled"]
    runner._trace(frame, "exception", (type(exc), exc, None))
    line = capsys.readouterr().out
    assert line.endswith("TimeoutError disabled click=unconfirmed\n")
    assert "PRIVATE" not in line and "SECRET" not in line


def test_older_verified_kit_fails_before_profile_or_browser_start(tmp_path, monkeypatch, capsys):
    kit, digest = _kit(tmp_path)
    old = SimpleNamespace(worker=SimpleNamespace(), playwright=MagicMock())
    output = tmp_path / ".private/exports/new"
    monkeypatch.setattr(runner, "PROJECT", tmp_path)
    monkeypatch.setattr(runner, "_imports", lambda *_: old)
    monkeypatch.setattr(runner.sys, "argv", [
        "run", "--kit", str(kit), "--manifest-sha256", digest, "--output", str(output),
        "--since", "2026-12-01", "--through", "2026-12-22",
    ])
    assert runner.main() == 1
    assert "unsupported kit" in capsys.readouterr().out
    assert not (tmp_path / ".private").exists()
    old.playwright.assert_not_called()


@pytest.mark.parametrize("with_chrome", [True, False])
def test_dedicated_driver_matches_alpha_and_waits_for_user_exit(tmp_path, monkeypatch, with_chrome):
    from playwright import sync_api

    chrome = tmp_path / "chrome.exe" if with_chrome else None
    launcher = SimpleNamespace(
        find_chrome=lambda: chrome, ONE_C_URL="https://test.invalid/Alpha/",
        allowed_url=lambda _: True, login_url=lambda _: False,
    )
    monkeypatch.setattr(one_c_worker, "_load_helpers", lambda _: (None, launcher))
    standard = MagicMock()
    monkeypatch.setattr(sync_api, "sync_playwright", lambda: standard)
    alpha_launch = standard.start.return_value.chromium.launch_persistent_context
    alpha_launch.return_value.pages = [
        SimpleNamespace(url=launcher.ONE_C_URL, is_closed=lambda: False),
    ]
    one_c_worker._BrowserSession(tmp_path / "main", tmp_path, "").start()
    driver = MagicMock()
    context = driver.start.return_value.chromium.launch_persistent_context.return_value
    page = MagicMock()
    context.pages = [page]
    page.wait_for_timeout.side_effect = lambda _: context.pages.clear()  # User closes the window.
    monkeypatch.setattr(one_c_worker, "OneCReadWorker", lambda *args, **kwargs: kwargs["_backend_factory"]())
    api = SimpleNamespace(worker=one_c_worker, playwright=lambda: driver, signed_in=None)
    monkeypatch.setattr(runner, "_login", lambda *args: None)
    monkeypatch.setattr(runner, "sys", SimpleNamespace(settrace=MagicMock()))
    monkeypatch.setenv("ZAKAZ_BOT_TOKEN", "PRIVATE")
    profile = tmp_path / "new"
    session = runner._worker(api, tmp_path, profile)
    session.start()
    with pytest.raises(RuntimeError):
        session.start()
    launch = driver.start.return_value.chromium.launch_persistent_context
    launch.assert_called_once()
    assert launch.call_args.args == (str(profile),)
    assert launch.call_args.kwargs["headless"] is False
    assert "ZAKAZ_BOT_TOKEN" not in launch.call_args.kwargs["env"]
    actual = dict(launch.call_args.kwargs)
    del actual["env"]
    for key in ("handle_sigint", "handle_sigterm", "handle_sighup"):
        assert actual.pop(key) is False
    assert actual == {k: v for k, v in alpha_launch.call_args.kwargs.items() if k != "env"}
    assert not ({"viewport", "no_viewport"} & actual.keys())
    assert actual["ignore_https_errors"] is False and actual["accept_downloads"] is False
    assert actual["chromium_sandbox"] is True
    if with_chrome:
        assert actual["channel"] == "chrome" and actual["executable_path"] == str(chrome)
    else:
        assert not ({"channel", "executable_path", "args"} & actual.keys())
    session.close()
    page.wait_for_timeout.assert_called_once()
    context.close.assert_not_called()
    page.close.assert_not_called()
    driver.start.return_value.stop.assert_called_once()
