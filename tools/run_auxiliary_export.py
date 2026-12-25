"""One local Beta + Gamma pass, using only the verified Windows kit's read worker."""

import argparse
import asyncio
import hashlib
import json
import os
import re
import sys
import tempfile
import time
import tomllib
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

PROJECT = Path(__file__).resolve().parents[1]
BASES = ("Beta", "Gamma")
HOST = "one-c.example.invalid:8443"
STAGES = {"restore", "busy", "stale", "register", "pdf", "verify_pdf", "audit", "period",
          "search", "print", "cancelled", "origin", "route", "document", "ownership", "request",
          "source", "read", "local", "login", "closed", "loading", "unavailable", "boundary", "filtered",
          "navigation"}


def log(*fields):
    print(datetime.now().isoformat(timespec="seconds"), *fields, flush=True)


def _local(path: Path) -> Path:
    if str(path).startswith(("//", "\\\\")) or ".." in path.parts:
        raise ValueError("path")
    path = path.absolute()
    if path.resolve() != path or path.drive.startswith("\\\\"):
        raise ValueError("path")
    return path


def verify(kit: Path, version=None, digest=None):
    kit = _local(kit)
    if kit.name != "ZAKAZ-1C":
        raise ValueError("kit")
    raw = _local(kit / "BUILD_INFO.json").read_bytes()
    found = hashlib.sha256(raw).hexdigest()
    if digest and digest.lower() != found:
        raise ValueError("manifest")
    info = json.loads(raw)
    if info["format"] != 1 or not info["files"]:
        raise ValueError("format")
    checked = set()
    for name, sha in info["files"].items():
        path = _local(kit.parent / name)
        if not path.is_relative_to(kit) or hashlib.sha256(path.read_bytes()).hexdigest() != sha:
            raise ValueError("file")
        checked.add(path)
    source = kit / ".bot-source"
    project = source / "pyproject.toml"
    if (project not in checked or not (source / "src/zakaz/__init__.py").is_file()
            or not all(kit / f"{m}.py" in checked for m in ("grid_reader", "document_reader", "launch_1c"))
            or any(p not in checked for p in kit.rglob("*.py"))):
        raise ValueError("coverage")
    package = tomllib.loads(project.read_text(encoding="utf-8"))["project"]
    if package["name"] != "zakaz" or (version and version != package["version"]):
        raise ValueError("version")
    return source / "src", package["version"], found


def _imports(src, expected):
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(src))
    from playwright.sync_api import sync_playwright

    import zakaz
    from zakaz import base_export_requests as requests
    from zakaz import one_c_worker as worker
    from zakaz.contract_check_browser import contract_tab_signed_in
    from zakaz.fleet_sync import CachedHistoryReader

    if zakaz.__version__ != expected or any(
        not Path(mod.__file__).resolve().is_relative_to(src)
        for key, mod in tuple(sys.modules.items())
        if (key == "zakaz" or key.startswith("zakaz.")) and getattr(mod, "__file__", None)
    ):
        raise ValueError("imports")
    return SimpleNamespace(worker=worker, requests=requests, cached=CachedHistoryReader,
                           signed_in=contract_tab_signed_in, playwright=sync_playwright)


def _directories(output: Path):
    private = _local(PROJECT / ".private")
    directory = _local(output)
    if not directory.is_relative_to(private / "exports") or directory == private / "exports":
        raise ValueError("output")
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    profile = Path(tempfile.mkdtemp(prefix="aux-chrome-", dir=private))
    return directory, profile


def _timeout_evidence(exc):
    """Reduce Playwright's own action log to fixed labels; never return its text."""
    events = getattr(exc, "_log", None) or exc.message.partition("Call log:\n")[2].splitlines()
    reasons = {
        "element is not stable": "unstable",
        "element is not enabled": "disabled",
        "element is disabled": "disabled",
        "element is not visible": "hidden",
        "element is hidden": "hidden",
        "element is outside of the viewport": "outside_viewport",
        "element was detached from the dom, retrying": "detached",
        "element is not attached to the dom": "detached",
        "waiting for scheduled navigations to finish": "navigation",
    }
    reason, waiting, click = None, "unknown", "unconfirmed"
    for event in events:
        if not isinstance(event, str):
            continue
        line = re.sub(r"^(?:\d+\s*×\s*)?-?\s*", "", event.strip().casefold())
        if line.endswith(" intercepts pointer events"):
            reason = "pointer_intercepted"
        elif line in reasons:
            reason = reasons[line]
        elif line == "waiting for element to be stable":
            waiting = "waiting_stable"
        elif line.startswith("waiting for element to be "):
            waiting = "waiting_actionable"
        elif line.startswith("waiting for locator("):
            waiting = "waiting_target"
        elif line == "performing click action":
            click = "started"
        elif line == "click action done":
            # The browser action completed; this does not prove 1C accepted it.
            click = "completed"
    return reason or waiting, f"click={click}"


def _register_stage(frame, exc):
    """Classify only known parser branches, never copy a source value into the log."""
    name = frame.f_code.co_name
    if name == "_parse" and type(exc) is ValueError:
        for code in ("filtered", "boundaries", "count"):
            if exc.args == (code,):
                return code
    if name == "_parse_register":
        for key, code in (("_HEADER_ERROR", "headers"), ("_ROW_ERROR", "row_shape")):
            if key in frame.f_globals and exc.args == (frame.f_globals[key],):
                return code
    if name == "_verify_visible_rows":
        values = frame.f_locals
        if exc is values.get("mismatch"):
            if "start" not in values:
                return "visible_empty"
            if values["start"] is None:
                return "visible_identity"
            if "sample" not in values:
                return "visible_boundary"
            if "expected" not in values:
                return "visible_length"
            if values["expected"] != values["entry"]:
                return "visible_fields"
            return "visible_reason" if values["reason"] != values["expected_reason"] else "visible_vin"
    return "-"


def _trace(frame, event, arg):
    if event == "call":
        if frame.f_globals.get("__name__") not in {
            "zakaz.base_export_browser", "zakaz.base_export_forms", "zakaz.one_c_register",
            "zakaz.one_c_list",
        }:
            return None
        frame.f_trace_lines = False
        if frame.f_code.co_name in {"_open_from_home", "_navigate_home", "read_register", "refresh_browser_register"}:
            log("entered", frame.f_code.co_name)
    elif event == "return" and frame.f_code.co_name == "_navigate_home":
        state = frame.f_locals.get("state")
        log("menu", state if state in ("sent", "covered", "blocked", "loading", "menu") else "unknown")
    elif event == "return" and frame.f_code.co_name == "_turn" and isinstance(arg, dict):
        log("journal page", "first", arg.get("atStart") is True, "last", arg.get("atEnd") is True,
            "rows", len(arg.get("rows", ())), "today_removed", arg.get("retainedToday") is True)
    elif event == "return" and frame.f_code.co_name == "read_register" and arg is not None:
        pages = frame.f_locals.get("pages")
        if isinstance(pages, list) and type(getattr(arg, "count", None)) is int:
            log("journal pages", len(pages), "unique rows", arg.count)
    elif event == "return" and isinstance(arg, tuple) and frame.f_code.co_name in {"_parse_register", "_parse"}:
        log("journal file rows" if frame.f_code.co_name == "_parse_register" else "journal period rows",
            len(arg))
    elif event == "exception":
        kind, exc, _ = arg
        if kind.__name__ == "TimeoutError" and kind.__module__.startswith("playwright."):
            log("diagnostic", frame.f_code.co_name, frame.f_lineno, "TimeoutError", *_timeout_evidence(exc))
        elif kind not in (StopIteration, GeneratorExit):
            stage = str(exc) if kind.__name__ == "ExportError" and str(exc) in STAGES else _register_stage(frame, exc)
            log("diagnostic", frame.f_code.co_name, frame.f_lineno, kind.__name__, stage)
    return _trace


def _state(page, base, signed_in):
    if page.is_closed():
        return "closed"
    try:
        url = urlsplit(page.url)
        if (url.scheme != "https" or url.netloc != HOST
                or not url.path.casefold().startswith(f"/{base.casefold()}/")):
            return "loading"
        if signed_in(page, base=base):
            menu = page.locator("#themesCellLimiter .themeBox .themeBoxName:visible")
            return "home" if menu.filter(has_text="Автосервис").count() == 1 else "signed_in"
        if page.locator('input[type="password"]:visible, #authWindow:visible').count():
            return "login"
    except Exception:
        pass  # The login form can disappear during a navigation.
    return "loading"


def _login(context, signed_in):
    pages = {}
    for base in BASES:
        page = next((p for p in context.pages if p.url == "about:blank"), None) or context.new_page()
        pages[base] = page
        page.goto(f"https://{HOST}/{base}/ru/", wait_until="commit", timeout=20000)
    deadline = time.monotonic() + 600
    last, ready_at = {}, None
    while context.pages and time.monotonic() < deadline:
        states = {b: _state(p, b, signed_in) for b, p in pages.items()}
        if states != last:
            log("auth", states)
            last = states
        if "closed" in states.values():
            break
        if all(s == "home" for s in states.values()):
            if ready_at is None:
                ready_at = time.monotonic()
            if time.monotonic() - ready_at >= 5:
                for base, page in pages.items():
                    tabs = page.locator("#openedCell_cont .openedItem:not(#openedCell_cmd_HOME)").count()
                    fields = page.locator('input[id$="_ФормаКоманднаяПанельСписокСтрокаПоиска_i0"]:visible').count()
                    log(base, "initial tabs", tabs, "search fields", fields)
                    if tabs or fields:
                        raise RuntimeError("expected empty home")
                return
        else:
            ready_at = None
        context.pages[-1].wait_for_timeout(500)
    raise TimeoutError("login")


def _worker(api, kit, profile):
    class DedicatedTabs(api.worker._BrowserSession):
        def start(self):
            if self.playwright is not None:
                raise RuntimeError("restart")
            self.document, self.launcher = api.worker._load_helpers(kit)
            self.playwright = api.playwright().start()
            chrome = self.launcher.find_chrome()
            self._use_native_contract_pager = os.name == "nt" and chrome is not None
            env = {k: v for k, v in os.environ.items() if not any(
                w in k.upper() for w in ("TOKEN", "SECRET", "KEY", "PASSWORD", "ZAKAZ_", "DEBUG", "AWS_", "AZURE_")
            )}
            self.context = self.playwright.chromium.launch_persistent_context(
                str(profile), env=env, handle_sigint=False, handle_sigterm=False, handle_sighup=False,
                **api.worker._browser_launch_options(chrome),
            )
            self.context.set_default_timeout(8000)
            _login(self.context, api.signed_in)
            sys.settrace(_trace)

        def close(self):
            sys.settrace(None)
            # This thread owns Playwright. Keep the driver's event loop alive until the user exits.
            while self.context and self.context.pages:
                try:
                    self.context.pages[-1].wait_for_timeout(500)
                except Exception:
                    time.sleep(.25)
            if self.playwright:
                self.playwright.stop()

    session = DedicatedTabs(profile, kit, "")
    return api.worker.OneCReadWorker(profile, kit, "", _backend_factory=lambda: session, _startup_timeout=680)


async def _one(requests, cached, directory, base, period):
    listener = asyncio.create_task(requests.serve_exports(cached, directory))
    try:
        while not (directory / "waiting").is_file():
            if listener.done():
                raise RuntimeError("listener")
            await asyncio.sleep(.1)
        result = await asyncio.to_thread(requests.request_collection, directory, base, period)
        log(base, "submitted", result.name)
        last = None
        while not result.is_file():
            if listener.done():
                raise RuntimeError("listener")
            folder = directory / base
            progress = ((folder / "register.json").is_file(), sum(1 for _ in (folder / "pdf").glob("*.json")))
            if progress != last:
                log(base, "register", progress[0], "pdf_receipts", progress[1])
                last = progress
            await asyncio.sleep(.5)
        receipt = json.loads(result.read_bytes())
        state = receipt["state"]
        stage = receipt.get("stage", "audit")
        if state not in {"failed", "partial", "complete"} or stage not in STAGES:
            raise ValueError("receipt")
        log(base, "receipt", state, stage)
        return {"base": base, "receipt": result.name, "state": state, "stage": stage}
    finally:
        listener.cancel()
        await asyncio.gather(listener, return_exceptions=True)


async def run(api, kit, profile, directory, period, version, digest):
    worker = _worker(api, kit, profile)
    cached = api.cached(None, worker)
    summary = {"version": version, "manifest": digest, "results": [], "state": "login"}

    def save(state):
        summary["state"] = state
        api.requests.atomic_write(directory / "run.json", json.dumps(summary).encode())

    save("login")
    try:
        await worker.start()
        save("ready")
        for base in BASES:
            if not worker._thread.is_alive():
                raise RuntimeError("closed")
            save(base)
            item = await _one(api.requests, cached, directory, base, period)
            summary["results"].append(item)
            save("received")
        complete = all(item["state"] == "complete" for item in summary["results"])
        save("complete" if complete else "incomplete")
        return 0 if complete else 1
    except BaseException as exc:
        summary["error"] = type(exc).__name__
        log("failure", summary["state"], summary["error"])
        save("stopped")
        raise
    finally:
        log("no more requests; waiting for user to close export Chrome")
        await worker.close()
        if worker._thread is not None:
            await asyncio.to_thread(worker._thread.join)


def main():
    parser = argparse.ArgumentParser(description="Две разовые выгрузки в отдельном Chrome без запуска бота.")
    parser.add_argument("--kit", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--since", required=True, type=date.fromisoformat)
    parser.add_argument("--through", required=True, type=date.fromisoformat)
    parser.add_argument("--expected-version")
    parser.add_argument("--manifest-sha256")
    args = parser.parse_args()
    try:
        kit = _local(args.kit)
        src, version, digest = verify(kit, args.expected_version, args.manifest_sha256)
        api = _imports(src, version)
        if not callable(getattr(api.worker, "_browser_launch_options", None)):
            log("unsupported kit", version, "missing shared Alpha browser options")
            return 1
        period = api.requests.Period(args.since, args.through)
        if args.through > api.requests._now().date():
            raise ValueError("period")
        directory, profile = _directories(args.output)
        log("release verified", version, digest, "profile", profile.name)
        return asyncio.run(run(api, kit, profile, directory, period, version, digest))
    except Exception as exc:
        log("failed", type(exc).__name__)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
