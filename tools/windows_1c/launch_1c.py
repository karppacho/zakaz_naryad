"""Local manual 1C login. No credentials or browser session are exported."""

from __future__ import annotations

import json
import os
import queue
import re
import sys
import threading
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

ONE_C_URL = "https://one-c.example.invalid:8443/Alpha/ru/"
ROOT = Path(__file__).resolve().parent
MAX_CONTROLS = 600
MAX_LAYOUT_NODES = 1200
MAX_COLUMNS = 150

# Read visible control metadata only. Never read input values, HTML, browser storage,
# cookies, network requests, screenshots or the accessibility tree's input values.
CONTROL_SCRIPT = r"""() => {
    const visible = el => {
        if (!el.getClientRects().length) return false;
        for (let node = el; node; node = node.parentElement) {
            const style = getComputedStyle(node);
            if (style.visibility === 'hidden' || style.visibility === 'collapse'
                || style.display === 'none' || Number(style.opacity) === 0) return false;
        }
        return true;
    };
    const fieldSelector = 'input,select,textarea,[role="textbox"],[contenteditable]:not([contenteditable="false"])';
    const excludedTextSelector = fieldSelector
        + ',td,[role="cell"],[role="gridcell"],th[scope="row"],[role="rowheader"]';
    const controlText = el => {
        if (el.matches(excludedTextSelector)) return '';
        // A button may wrap an editable widget: omit its descendants as well.
        const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT, {
            acceptNode(node) {
                const parent = node.parentElement;
                return parent && visible(parent) && !parent.closest(excludedTextSelector + ',script,style')
                    ? NodeFilter.FILTER_ACCEPT : NodeFilter.FILTER_REJECT;
            }
        });
        let text = '', node;
        while ((node = walker.nextNode()) && text.length < 160) text += ' ' + node.textContent;
        return text.slice(0, 160);
    };
    const authName = /^(username|user_name|password|passwd|inputsms|smscode|otp|captcha|login)$/i;
    const fields = [...document.querySelectorAll('input,textarea,[role="textbox"]')];
    const authentication = fields.some(el => visible(el) && (
        el.type === 'password'
        || /^(username|current-password|new-password|one-time-code)$/i.test(el.autocomplete || '')
        || authName.test(el.id || '') || authName.test(el.name || '')
    ));
    if (authentication) return {authentication: true, controls: [], truncated: false};
    const nodes = [...document.querySelectorAll(
        'button,[role="button"],a,[role="menuitem"],[role="tab"],input,select,textarea,[role="textbox"]'
    )].filter(visible);
    const controls = nodes.slice(0, 600).map(el => {
        const tag = el.tagName.toLowerCase();
        return {
            tag, role: el.getAttribute('role') || '',
            type: tag === 'input' ? el.type : '',
            id: el.id || '', name: el.getAttribute('name') || '',
            // Field labels can be bound to their current contents in custom widgets.
            text: controlText(el),
            disabled: el.matches(':disabled,[aria-disabled="true"]')
        };
    });
    // 1C also uses div/span widgets without standard ARIA roles. Only export
    // technical identifiers and relationships, never their text or cell contents.
    const layout = [];
    let layoutTruncated = false;
    for (const el of document.querySelectorAll(
        '[id^="form"],[role="grid"],[role="table"],[role="treegrid"]'
    )) {
        if (!visible(el)) continue;
        const id = el.id || '', role = el.getAttribute('role') || '';
        if (!/^form\d+_/.test(id) && !['grid', 'table', 'treegrid'].includes(role)) continue;
        if (el.closest('td,[role="cell"],[role="gridcell"]')) continue;
        if (layout.length >= 1200) { layoutTruncated = true; break; }
        let parent = el.parentElement;
        while (parent && !/^form\d+_/.test(parent.id || '')) parent = parent.parentElement;
        layout.push({tag: el.tagName.toLowerCase(), role, id, parent: parent ? parent.id : ''});
    }
    const headerNodes = [...document.querySelectorAll('th,[role="columnheader"]')]
        .filter(el => visible(el) && !el.matches('th[scope="row"],[role="rowheader"]'));
    const columns = headerNodes.slice(0, 150).map(el => ({
        tag: el.tagName.toLowerCase(), id: el.id || '', text: controlText(el)
    }));
    return {
        authentication: false, controls, truncated: nodes.length > 600,
        layout, layout_truncated: layoutTruncated,
        columns, columns_truncated: headerNodes.length > 150
    };
}"""


class ReportBlocked(Exception):
    """A report cannot safely be collected on the current screen."""


class AuthenticationRequired(ReportBlocked):
    """The session cannot read business data until the operator signs in."""


def find_chrome() -> Path | None:
    """Locate the installed browser executable, never a personal browser profile."""
    if sys.platform != "win32":
        return None
    import winreg

    candidates = []
    key_name = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe"
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            try:
                with winreg.OpenKey(hive, key_name, 0, winreg.KEY_READ | view) as key:
                    value, _ = winreg.QueryValueEx(key, None)
                if isinstance(value, str):
                    candidates.append(Path(value.strip('"')))
            except OSError:
                pass
    for name in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        directory = os.environ.get(name)
        if directory:
            candidates.append(Path(directory) / "Google/Chrome/Application/chrome.exe")
    return next((path for path in candidates if path.is_file()), None)


def failure_code(value: object) -> str:
    """Only return known code syntax, never an error's potentially private text."""
    match = re.search(r"\bnet::(ERR_[A-Z0-9_]{1,80})\b", str(value))
    return match.group(1) if match else "NETWORK_FAILURE"


class LoadDiagnostics:
    """Bounded error categories; no URLs, headers, bodies, messages or stacks."""

    def __init__(self, browser: str):
        self.browser = browser
        self.events = deque(maxlen=80)
        self.total_events = 0
        self.navigation = "not_started"

    def record(self, event: dict) -> None:
        self.total_events += 1
        self.events.append(event)

    def attach(self, page) -> None:
        def failed(request):
            self.record({
                "kind": "network", "code": failure_code(request.failure),
                "resource": self.resource_type(request.resource_type),
                "first_party": allowed_url(request.url),
            })

        def response(received):
            if received.status >= 400:
                self.record({
                    "kind": "http", "status": int(received.status),
                    "resource": self.resource_type(received.request.resource_type),
                    "first_party": allowed_url(received.url),
                })

        def page_error(error):
            name = getattr(error, "name", "Error")
            known = {"Error", "TypeError", "ReferenceError", "SyntaxError", "RangeError",
                     "EvalError", "URIError", "AggregateError"}
            self.record({"kind": "javascript", "name": name if name in known else "Error"})

        page.on("requestfailed", failed)
        page.on("response", response)
        page.on("pageerror", page_error)
        page.on("crash", lambda: self.record({"kind": "page_crash"}))

    @staticmethod
    def resource_type(value: str) -> str:
        known = {"document", "script", "stylesheet", "image", "font", "xhr", "fetch",
                 "websocket", "eventsource", "media", "manifest"}
        return value if value in known else "other"

    def save(self, page, directory: Path) -> Path:
        url = page.url
        state = "1c_login" if allowed_url(url) and login_url(url) else (
            "1c" if allowed_url(url) else "blank" if url == "about:blank" else "other"
        )
        counts = None
        if allowed_url(url):
            try:
                raw_counts = page.evaluate("""() => ({
                    ready: document.readyState,
                    elements: document.querySelectorAll('*').length,
                    frames: document.querySelectorAll('iframe,frame').length,
                    scripts: document.scripts.length
                })""")
                ready = raw_counts.get("ready")
                counts = {"ready": ready if ready in {"loading", "interactive", "complete"} else "unknown"}
                for key in ("elements", "frames", "scripts"):
                    value = raw_counts.get(key)
                    counts[key] = max(0, min(value, 10000000)) if type(value) is int else None
            except Exception:
                # The page may navigate or close while a diagnostic is requested.
                pass
        report = {
            "schema": "zakaz.local-load.v1", "browser": self.browser,
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "page_state": state, "navigation": self.navigation, "dom_counts": counts,
            "events": list(self.events), "events_dropped": max(0, self.total_events - 80),
        }
        directory.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        path = directory / f"one-c-load-{stamp}.json"
        with path.open("x", encoding="utf-8") as stream:
            json.dump(report, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        return path


def read_command(context, page) -> str:
    """Keep Playwright's event dispatcher responsive while the user logs in."""
    commands = queue.Queue(maxsize=1)

    def read():
        try:
            command = input("s — собрать документ; n — новый снимок; h — справка; q — закрыть: ")
        except (EOFError, OSError):
            command = "q"
        commands.put(command.strip())

    threading.Thread(target=read, daemon=True).start()
    while True:
        try:
            return commands.get_nowait()
        except queue.Empty:
            # This RPC yields to the sync dispatcher's loop instead of blocking it
            # on input(). Browser events (including new tabs) keep being delivered.
            try:
                page.wait_for_timeout(100)
            except Exception:
                pages = [candidate for candidate in context.pages if not candidate.is_closed()]
                if not pages:
                    return "q"
                page = pages[-1]


def allowed_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        target = urlsplit(ONE_C_URL)
        return (
            parsed.scheme == target.scheme
            and parsed.hostname == target.hostname
            and parsed.port == target.port
            and parsed.username is None
            and parsed.password is None
            and parsed.path.startswith('/Alpha/')
        )
    except ValueError:
        return False


def login_url(url: str) -> bool:
    return bool(re.search(r"/(login|auth|signin)(/|$)", urlsplit(url).path, re.I))


def clean_label(value: object) -> str:
    value = " ".join(str(value).split())[:160]
    # Remove URL query/fragment, which may contain session references.
    value = re.sub(r"https?://\S+", "[ссылка]", value, flags=re.I)
    value = re.sub(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", "[email]", value)
    value = re.sub(r"[A-Za-z0-9_+/=-]{28,}", "[идентификатор]", value)
    value = re.sub(r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b", "[идентификатор]", value, flags=re.I)
    return value


def collect_report(page) -> dict:
    if page.is_closed() or not allowed_url(page.url) or login_url(page.url):
        raise ReportBlocked("Сначала войдите в 1С и откройте рабочий экран.")
    frame_reports = []
    remaining = MAX_CONTROLS
    remaining_layout = MAX_LAYOUT_NODES
    remaining_columns = MAX_COLUMNS
    for frame in page.frames:
        # External and blank frames are deliberately excluded.
        if not allowed_url(frame.url):
            continue
        if login_url(frame.url):
            raise AuthenticationRequired("На экране входа отчёт не сохраняется.")
        result = frame.evaluate(CONTROL_SCRIPT)
        if result.get("authentication"):
            raise AuthenticationRequired("Закройте окно входа, пароля или SMS перед сохранением отчёта.")
        raw_controls = result.get("controls", [])
        controls = []
        for control in raw_controls[:remaining]:
            controls.append({
                key: bool(control.get(key)) if key == "disabled" else clean_label(control.get(key, ""))
                for key in ("tag", "role", "type", "id", "name", "text", "disabled")
            })
        remaining -= len(controls)
        raw_layout = result.get("layout", [])
        layout = [
            {key: clean_label(node.get(key, "")) for key in ("tag", "role", "id", "parent")}
            for node in raw_layout[:remaining_layout]
        ]
        remaining_layout -= len(layout)
        raw_columns = result.get("columns", [])
        columns = [
            {key: clean_label(column.get(key, "")) for key in ("tag", "id", "text")}
            for column in raw_columns[:remaining_columns]
        ]
        remaining_columns -= len(columns)
        frame_reports.append({
            "frame": len(frame_reports),
            "controls": controls,
            "truncated": bool(result.get("truncated")) or len(raw_controls) > len(controls),
            "layout": layout,
            "layout_truncated": bool(result.get("layout_truncated")) or len(raw_layout) > len(layout),
            "columns": columns,
            "columns_truncated": bool(result.get("columns_truncated")) or len(raw_columns) > len(columns),
        })
    if not frame_reports:
        raise ReportBlocked("Не найден рабочий экран 1С. Откройте его и повторите.")
    if not any(frame["controls"] or frame["layout"] or frame["columns"] for frame in frame_reports):
        raise ReportBlocked("На экране нет элементов для отчёта. При белом экране введите d для диагностики.")
    # Recheck after collection, in case navigation occurred while reading frames.
    if not allowed_url(page.url) or login_url(page.url):
        raise ReportBlocked("Экран изменился. Повторите сохранение после входа.")
    return {
        "schema": "zakaz.local-ui-map.v2",
        "application": ONE_C_URL,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "frames": frame_reports,
    }


def save_report(page, directory: Path) -> Path:
    report = collect_report(page)
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    path = directory / f"one-c-screen-{stamp}.json"
    # Exclusive creation avoids overwriting an earlier diagnostic report.
    with path.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    return path


def run() -> int:
    from playwright.sync_api import Error, sync_playwright

    # The bootstrap uses Python -I. Explicitly allow only this kit's directory
    # for its own helper; arbitrary current-directory/PYTHONPATH imports stay off.
    sys.path.insert(0, str(ROOT))
    try:
        from document_reader import DocumentReadBlocked, DocumentReadSession
        from grid_reader import ReadBlocked, save_grid_read
        from table_probe import ProbeBlocked, TableProbeSession
    except ImportError:
        print("Не хватает файлов комплекта. Полностью распакуйте обновлённый архив.")
        return 1
    table_probe = TableProbeSession()
    document_reader = DocumentReadSession()
    print("\n1С: ручной вход на вашем ПК")
    print("Введите логин, пароль и SMS только в открывшемся браузере.")
    print("Сессия хранится в .private; эту папку и весь комплект после входа не пересылайте.")
    print("Скрипт открывает сайт и читает структуру экрана по вашей команде.")
    print("Команда r сохраняет фактические данные открытой таблицы в локальный JSON.")
    print("Команда s собирает один заказ-наряд: Общие данные → Автоработы → Материалы заказчика.")
    print("На каждой вкладке введите s + Enter; три части сохранятся в одном файле.")
    print("Не нажимайте в 1С создание/изменение документов на этом этапе.\n")
    chrome = find_chrome()
    browser_name = "chrome" if chrome else "chromium"
    print("Браузер: установленный Google Chrome." if chrome else "Браузер: Chromium из комплекта.")
    profile = ROOT / ".private" / ("chrome" if chrome else "browser")
    profile.mkdir(parents=True, exist_ok=True)
    diagnostics = LoadDiagnostics(browser_name)
    with sync_playwright() as playwright:
        try:
            options = {"channel": "chrome", "executable_path": str(chrome)} if chrome else {}
            context = playwright.chromium.launch_persistent_context(
                str(profile), headless=False, ignore_https_errors=False,
                accept_downloads=False, chromium_sandbox=True,
                **options,
            )
        except Error:
            print("Не удалось открыть браузер. Закройте прежнее окно этого комплекта и повторите запуск.")
            return 1
        try:
            context.on("page", diagnostics.attach)
            for existing_page in context.pages:
                diagnostics.attach(existing_page)
            page = context.pages[0] if context.pages else context.new_page()
            try:
                response = page.goto(ONE_C_URL, wait_until="domcontentloaded", timeout=60000)
                diagnostics.navigation = f"HTTP_{response.status}" if response else "no_response"
            except Error as error:
                code = "TIMEOUT" if type(error).__name__ == "TimeoutError" else failure_code(error)
                diagnostics.navigation = code
                print("Сайт не загрузился полностью. Проверьте сеть и сообщение в браузере.")
                print(f"Код загрузки: {code}. Для отчёта введите d.")
                print("При ошибке сертификата не обходите её: сообщите текст ошибки без личных данных.")
            while True:
                print("\nПосле входа откройте список заказ-нарядов или нужный справочник.")
                command = read_command(context, page)
                if command.lower() in {"q", "й", "exit"}:
                    break
                if command.lower() in {"n", "т"}:
                    document_reader.reset()
                    print("Начат новый снимок. Откройте «Общие данные» нужного документа и введите s.")
                    continue
                if command.lower() in {"h", "р"}:
                    print("s — добавить текущую вкладку в один снимок документа; n — начать другой снимок.")
                    print("r — прочитать отдельную таблицу; t — структура таблиц; d — ошибки загрузки.")
                    print("Enter — карта экрана; q — закрыть комплект.")
                    continue
                pages = [p for p in context.pages if not p.is_closed()]
                if not pages:
                    print("Окно браузера закрыто. Завершаю работу.")
                    break
                try:
                    if command.lower() in {"d", "в"}:
                        report_path = diagnostics.save(pages[-1], ROOT / "reports")
                    else:
                        one_c_pages = [p for p in pages if allowed_url(p.url)]
                        if not one_c_pages:
                            raise ReportBlocked("Рабочая страница 1С не открылась. Введите d для диагностики.")
                        if command.lower() in {"s", "ы"}:
                            report_path = document_reader.save_current(
                                one_c_pages[-1], ROOT / "reports", collect_report, allowed_url,
                            )
                        elif command.lower() in {"t", "е"}:
                            report_path = table_probe.save(
                                one_c_pages[-1], ROOT / "reports", collect_report, allowed_url,
                            )
                        elif command.lower() in {"r", "к"}:
                            report_path = save_grid_read(
                                one_c_pages[-1], ROOT / "reports", collect_report, allowed_url,
                            )
                        else:
                            report_path = save_report(one_c_pages[-1], ROOT / "reports")
                except (ReportBlocked, ProbeBlocked, ReadBlocked, DocumentReadBlocked) as error:
                    print(str(error))
                except (Error, OSError):
                    print("Не удалось сохранить отчёт. Дождитесь загрузки и проверьте доступ к папке.")
                else:
                    print(f"Сохранено: {report_path}")
                    if command.lower() in {"s", "ы"}:
                        captured = document_reader.captured_sections
                        print(f"Частей документа собрано: {len(captured)} из 3.")
                        labels = {"general": "Общие данные", "works": "Автоработы", "materials": "Материалы заказчика"}
                        missing = [label for section, label in labels.items() if section not in captured]
                        if missing:
                            print(f"Дальше откройте «{missing[0]}» и снова введите s + Enter.")
                        else:
                            print("Все три части собраны. Сверьте номер документа, машину и пробег в файле.")
                            print("Передайте один one-c-document JSON из reports для проверки.")
                        if document_reader.status.get("row_counts_verified"):
                            print("Число прочитанных строк совпадает со счётчиками обеих вкладок.")
                        else:
                            print("Проверка количества строк по обеим вкладкам пока не завершена.")
                    if command.lower() in {"r", "к"}:
                        print("Файл содержит данные отрисованных строк таблицы, включая названия и числа.")
                        print("Сверьте их с экраном. Полнота всего документа пока не подтверждена.")
                    if command.lower() in {"t", "е"}:
                        print(f"Таблиц в общем отчёте: {len(table_probe.captured_kinds)} из 2.")
                        if len(table_probe.captured_kinds) < 2:
                            print("Откройте вторую вкладку и снова введите t. Результат попадёт в тот же файл.")
                        else:
                            print("Обе таблицы обследованы. Передайте один файл one-c-tables из reports.")
                    print("Перед отправкой откройте JSON в Блокноте и проверьте названия на личные данные.")
                    print("Передавайте только этот JSON. Папку .private не передавайте.")
        finally:
            context.close()
    return 0


if __name__ == "__main__":
    if sys.argv[1:] == ["--check-browser"]:
        raise SystemExit(0 if find_chrome() else 1)
    if sys.argv[1:]:
        print("Неизвестный параметр запуска.")
        raise SystemExit(2)
    try:
        raise SystemExit(run())
    except (KeyboardInterrupt, EOFError):
        print("\nРабота завершена.")
