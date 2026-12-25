"""Stage original vehicle attachments from native 1C downloads for the bot importer."""

import argparse
import hashlib
import json
import mimetypes
import os
import re
import shutil
import tempfile
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from threading import Event

from tools.windows_1c import launch_1c as launcher
from zakaz.one_c_fleet import _fleet_field, _move, _wait_chunk
from zakaz.one_c_worker import OneCReadError
from zakaz.vehicle_attachment_import import ExportedFile, is_order_filename


def table_file_id(filename: str, sha: str, occurrences: Counter) -> str:
    """The Files tab is a vehicle table with no per-row native navigation link."""
    digest = hashlib.sha256(filename.encode("utf-8") + b"\0" + sha.encode("ascii")).hexdigest()
    occurrences[digest] += 1
    return f"content-name-v1:{digest}:{occurrences[digest]}"


def append_record(path: Path, record: dict) -> None:
    with path.open("a", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(record, ensure_ascii=False) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def stage_download(directory: Path, origin: Path, *, vehicle_code: str, registration: str | None,
                   source_id: str, filename: str, media_type: str | None = None) -> ExportedFile:
    """Publish bytes first, then a complete manifest line. Source paths never use a 1C title."""
    if not vehicle_code.strip() or not source_id.strip() or not is_order_filename(filename):
        raise ValueError("Не подтверждены автомобиль, ссылка на файл или название заказ-наряда.")
    size = origin.stat().st_size
    if not size:
        raise ValueError("1С вернула пустой файл.")
    with origin.open("rb") as stream:
        sha = hashlib.file_digest(stream, "sha256").hexdigest()
    directory.mkdir(parents=True, exist_ok=True)
    blob = directory / "originals" / sha
    blob.parent.mkdir(exist_ok=True)
    if blob.exists():
        with blob.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != sha:
                raise ValueError("Контрольная сумма ранее выгруженного файла не совпадает.")
    else:
        # The importer still needs room for the SQLite transaction and its journal.
        if shutil.disk_usage(directory).free < 1024**3 + 3 * size:
            raise OSError("Недостаточно свободного места для оригинала и его импорта в БД.")
        with tempfile.NamedTemporaryFile(dir=blob.parent, suffix=".part", delete=False) as handle:
            temporary = Path(handle.name)
        try:
            shutil.copyfile(origin, temporary)
            with temporary.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != sha:
                    raise ValueError("Файл изменился во время выгрузки.")
            temporary.replace(blob)
        finally:
            temporary.unlink(missing_ok=True)
    result = ExportedFile(vehicle_code=vehicle_code, registration=registration, source_id=source_id,
                          filename=filename, path=blob.relative_to(directory).as_posix(), sha256=sha,
                          media_type=media_type)
    append_record(directory / "manifest.jsonl", result.model_dump(exclude_none=True))
    return result


def _records(path):
    if not path.is_file():
        return []
    with path.open(encoding="utf-8") as stream:
        return [json.loads(line) for line in stream if line.strip()]


def _code(value):
    return " ".join(value.split())


def _grid(page, field):
    prefix = field.get_attribute("id").split("_", 1)[0]
    grid = page.locator(f"#{prefix}_Список.grid:visible")
    head = grid.locator(".gridHead:not(.gridFoot) .gridBox").filter(has_text=re.compile(r"^Код$"))
    if head.count() != 1:
        raise ValueError("Не определён столбец кода автомобиля.")
    return grid, head.get_attribute("colindex")


def _active_tab(page):
    return page.locator("#openedCell_cont .openedItem.dots.select:visible")


def _directory_field(page, cancelled):
    from playwright.sync_api import TimeoutError as BrowserTimeout

    try:
        return _fleet_field(page, launcher, cancelled)
    except BrowserTimeout:
        # On the first load Chrome can report a slow navigation after 1C has
        # already accepted the click. Confirm the native list before retrying.
        page.locator('.toplineBoxTitle[title="Автомобили"]:visible').wait_for(timeout=20000)
        return _fleet_field(page, launcher, cancelled)


def _move_verified(page, field, chunk, action):
    from playwright.sync_api import TimeoutError as BrowserTimeout

    cancelled = Event()
    for attempt in range(3):
        try:
            return _move(page, launcher, field, cancelled, chunk, action)
        except (BrowserTimeout, OneCReadError):
            # The native pager can accept a click before Chrome acknowledges it.
            # First wait for its result. Reclick only if the original page is
            # still present; _move also verifies the exact rows before clicking.
            try:
                return _wait_chunk(page, launcher, field, cancelled, before=chunk)
            except OneCReadError:
                current = _wait_chunk(page, launcher, field, cancelled)
                if current != chunk:
                    return current
                if attempt == 2:
                    raise


def _file_rows(grid):
    return grid.locator(":scope > .gridContent > .gridBody > .gridLine:visible").evaluate_all(
        """rows => rows.map(row => [0, 1].map(index => {
            const cells = row.querySelectorAll(':scope > .gridBox[colindex="' + index + '"]');
            if (cells.length !== 1) return null;
            const cell = cells[0];
            const text = cell.innerText.trim();
            if (text) return text;
            if (cell.querySelector('a, img, button, [role="link"], [aria-label], [title]:not([title=""])'))
                return null;
            return '';
        }))""")


def _collect_files(page, prefix, directory, code, plate, expected, published):
    grid = page.locator(f"#{prefix}_Файлы.grid:visible")
    grid.wait_for(timeout=12000)
    headers = grid.locator(".gridHead:not(.gridFoot) .gridBox").all_inner_texts()
    if [s.strip() for s in headers[:2]] != ["N", "Имя файла"]:
        raise ValueError("Изменились колонки вкладки Файлы.")
    if expected == 0:
        # An empty grid can render before 1C finishes its asynchronous tab switch.
        body = grid.locator(":scope > .gridContent > .gridBody")
        body.wait_for(state="visible", timeout=6000)
        page.wait_for_timeout(400)
        if grid.locator('[aria-busy="true"]:visible').count() or _file_rows(grid):
            raise ValueError("Пустая таблица файлов не подтверждена.")
        return 0
    names = {}
    matches = 0
    occurrences = Counter()
    deadline = time.monotonic() + 10
    previous = ()
    while True:
        rows = _file_rows(grid)
        if rows and tuple(rows[0]) != previous:
            deadline = time.monotonic() + 10
            previous = tuple(rows[0])
        for index, filename in rows:
            if not index or not index.isdecimal() or filename is None:
                raise ValueError(f"Не подтверждены ячейки N и имени файла: номер {index!r}, имя {filename!r}.")
            ordinal = int(index)
            if ordinal in names:
                if names[ordinal] != filename:
                    raise ValueError("Список файлов автомобиля изменился.")
                continue
            if ordinal != len(names) + 1:
                raise ValueError("Пропущена строка при чтении файлов автомобиля.")
            if filename == "":
                # A saved, numbered row may genuinely have no filename. Check
                # the same ordinal again after rendering, independently of any
                # later rows which can still contain repair orders.
                page.wait_for_timeout(300)
                confirmation = [name for number, name in _file_rows(grid) if number == index]
                if confirmation != [""]:
                    raise ValueError("Пустое имя файла не подтверждено повторным чтением.")
                append_record(directory / "blank-filenames.jsonl", {
                    "vehicle_code": code, "row_number": ordinal, "utc": datetime.now(UTC).isoformat(),
                })
            names[ordinal] = filename
            if not is_order_filename(filename):
                continue
            row = grid.locator(".gridBody > .gridLine").filter(has=page.locator(
                '.gridBox[colindex="0"]', has_text=re.compile(rf"^{ordinal}$")))
            if row.count() != 1 or row.locator('[colindex="1"]').inner_text().strip() != filename:
                raise ValueError("Строка вложения изменилась перед скачиванием.")
            if shutil.disk_usage(directory).free < 1024**3:
                raise OSError("Недостаточно свободного места для продолжения выгрузки.")
            row.locator('[colindex="0"]').click(timeout=3500)
            if not row.evaluate("r=>r.classList.contains('select')"):
                raise ValueError("1С не подтвердила выбранную строку вложения.")
            save = page.locator(f'a[id="{prefix}_ФайлыСкачать"]:visible')
            if save.count() != 1 or save.inner_text().strip() != "Скачать":
                raise ValueError("Не найдена штатная команда Скачать.")
            with page.expect_download(timeout=60000) as result:
                save.click(timeout=6000)
            download = result.value
            try:
                if download.suggested_filename != filename:
                    raise ValueError("Имя скачанного файла отличается от выбранного.")
                original = download.path()
                if original is None or download.failure():
                    raise OSError("1С не завершила выгрузку вложения.")
                with original.open("rb") as stream:
                    digest = hashlib.file_digest(stream, "sha256").hexdigest()
                identity = table_file_id(filename, digest, occurrences)
                if (code, identity) not in published:
                    stage_download(directory, original, vehicle_code=code, registration=plate or None,
                                   source_id=identity, filename=filename, media_type=mimetypes.guess_type(filename)[0])
                    published.add((code, identity))
                matches += 1
            finally:
                download.delete()
        if len(names) == expected:
            return matches
        if len(names) > expected or time.monotonic() >= deadline:
            raise ValueError("Число файлов в таблице не совпало с подписью вкладки.")
        if rows:
            body = grid.locator(":scope > .gridContent > .gridBody")
            body.hover(timeout=3000)
            page.mouse.wheel(0, max(110, int(body.bounding_box()["height"] * .65)))
        page.wait_for_timeout(150)


def _vehicle(page, field, directory, code, plate, published):
    grid, column = _grid(page, field)
    code_pattern = r"\s+".join(re.escape(part) for part in code.split())
    cell = grid.locator(f'.gridBody > .gridLine > .gridBox[colindex="{column}"]').filter(
        has_text=re.compile(rf"^\s*{code_pattern}\s*$"))
    if cell.count() != 1:
        raise ValueError("Автомобиль с этим кодом неоднозначен на странице справочника.")
    if _active_tab(page).get_attribute("title") != "Автомобили":
        raise ValueError("Активный список автомобилей изменился.")
    old_tabs = set(page.locator("#openedCell_cont .openedItem.dots").evaluate_all("es=>es.map(e=>e.id)"))
    cell.dblclick(timeout=5000)
    files_tab = page.locator('[id^="thpage_form"][id$="_ГруппаФайлы"]:visible')
    files_tab.wait_for(timeout=16000)
    tab_id = _active_tab(page).get_attribute("id")
    if tab_id in old_tabs or not (_active_tab(page).get_attribute("title") or "").endswith("(Список ТС)"):
        raise ValueError("Новая штатная карточка автомобиля не подтверждена.")
    prefix = files_tab.get_attribute("id").split("_")[1]
    try:
        if _code(page.locator(f"#{prefix}_Код_i0").input_value()) != code:
            raise ValueError("Код в открытой карточке отличается от строки справочника.")
        caption = files_tab.locator("[data-content]").get_attribute("data-content") or ""
        count = re.fullmatch(r"Файлы(?:\s*\(\s*([\d\s]+)\s*\))?", caption.strip())
        if count is None:
            raise ValueError("Неизвестная подпись вкладки Файлы.")
        total = int("".join((count[1] or "0").split()))
        files_tab.click(timeout=5000)
        matched = _collect_files(page, prefix, directory, code, plate, total, published)
        final_caption = files_tab.locator("[data-content]").get_attribute("data-content") or ""
        if final_caption != caption:
            raise ValueError("Число вложений изменилось во время просмотра.")
        return {"vehicle_code": code, "registration": plate, "files": total, "matched": matched}
    finally:
        current = _active_tab(page)
        if current.count() == 1 and current.get_attribute("id") == tab_id:
            if page.locator("#modalSurface:visible").count() or page.locator(".toplineBoxTitle[title$=' *']:visible").count():
                raise ValueError("Есть изменённая карточка или диалог. Выгрузка остановлена.")
            current.locator('.openedClose[title="Закрыть"]').click(timeout=4000)
            page.locator('.toplineBoxTitle[title="Автомобили"]:visible').wait_for(timeout=10000)


def export_fleet(page, directory: Path, *, limit: int | None = None, attempted: set | None = None):
    """Visit native directory rows, resume by vehicle code, and prove full native pagination."""
    directory.mkdir(parents=True, exist_ok=True)
    completed = {row["vehicle_code"]: row for row in _records(directory / "vehicles.jsonl")}
    published = {(row["vehicle_code"], row["source_id"]) for row in _records(directory / "manifest.jsonl")}
    field = _directory_field(page, Event())
    chunk = _wait_chunk(page, launcher, field, Event())
    if not chunk["atStart"]:
        chunk = _move_verified(page, field, chunk, "first")
    if not chunk["atStart"]:
        raise ValueError("Не подтверждено начало справочника.")
    seen = {}
    visits = 0
    previous = ()
    attempted = attempted if attempted is not None else set()
    while True:
        rows = [tuple(row) for row in chunk["rows"]]
        codes = tuple(row[0] for row in rows)
        overlap = next((n for n in range(min(len(previous), len(codes)), 0, -1) if previous[-n:] == codes[:n]), 0)
        if (previous and overlap == len(codes) or any(seen.get(r[0]) != r for r in rows[:overlap])
                or any(code in seen for code in codes[overlap:])):
            raise ValueError("Страницы справочника изменились или повторились.")
        for code, plate, model in rows[overlap:]:
            seen[code] = (code, plate, model)
            if code in completed and completed[code]["registration"] == plate:
                continue
            if code in attempted:
                continue
            attempted.add(code)
            visits += 1
            try:
                entry = _vehicle(page, field, directory, code, plate, published)
            except Exception as exc:
                append_record(directory / "errors.jsonl", {"vehicle_code": code, "error_type": type(exc).__name__,
                                                          "detail": str(exc).splitlines()[0][:220] if str(exc) else "",
                                                          "utc": datetime.now(UTC).isoformat()})
                if isinstance(exc, OSError) or page.is_closed():
                    raise
                if page.locator("#modalSurface:visible,.toplineBoxTitle[title$=' *']:visible").count():
                    raise
                directory_tab = page.locator('#openedCell_cont .openedItem.dots[title="Автомобили"]:visible')
                if not page.locator('.toplineBoxTitle[title="Автомобили"]:visible').count():
                    directory_tab.click(timeout=3500)
                field.wait_for(timeout=8000)
                if limit and visits >= limit:
                    return {"vehicles_done": len(completed), "batch": True}
                continue
            append_record(directory / "vehicles.jsonl", entry)
            completed[code] = entry
            if limit and visits >= limit:
                return {"vehicles_done": len(completed), "batch": True}
        if chunk["atEnd"]:
            break
        current = _wait_chunk(page, launcher, field, Event())
        if current["rows"] != chunk["rows"]:
            raise ValueError("Список автомобилей сместился после просмотра карточки.")
        previous = codes
        chunk = _move_verified(page, field, current, "next")
    if not seen:
        raise ValueError("Не удалось подтвердить список автомобилей.")
    missing = [code for code, (_, plate, _) in seen.items()
               if code not in completed or completed[code]["registration"] != plate]
    if missing:
        return {"vehicles_total": len(seen), "vehicles_done": len(seen) - len(missing),
                "missing": missing, "complete": False}
    summary = {"vehicles_total": len(seen), "vehicles_done": len(seen),
               "attachments": sum(completed[code]["matched"] for code in seen),
               "utc": datetime.now(UTC).isoformat()}
    marker = directory / "export-complete.json"
    marker.with_suffix(".part").write_text(json.dumps(summary), encoding="utf-8")
    marker.with_suffix(".part").replace(marker)
    return summary


def _session_ready(page):
    return not page.is_closed() and launcher.allowed_url(page.url) and any(
        launcher.allowed_url(frame.url) and frame.locator("#themesCellLimiter .themeBoxName:visible").count()
        for frame in page.frames
    )


def _rotate_page(context, page, *, reload_browser=False):
    # Reopening the native directory releases its cached forms without ending
    # the 1C login. A full browser reload may require signing in again.
    if page.context != context or not _session_ready(page):
        raise ValueError("Рабочая вкладка выгрузки не подтверждена.")
    if page.locator("#modalSurface:visible,.toplineBoxTitle[title$=' *']:visible").count():
        raise ValueError("В текущей вкладке есть изменённая карточка или диалог.")
    if not reload_browser:
        tab = _active_tab(page)
        if tab.count() != 1 or tab.get_attribute("title") != "Автомобили":
            raise ValueError("Не подтверждена вкладка справочника для повторного открытия.")
        tab.locator('.openedClose[title="Закрыть"]').click(timeout=6000)
        page.locator('.toplineBoxTitle[title="Автомобили"]:visible').wait_for(state="hidden", timeout=8000)
        page.request_gc()
        return page
    page.reload(wait_until="domcontentloaded", timeout=120000)
    indicated_login = False
    while not page.is_closed() and not _session_ready(page):
        if not indicated_login and page.locator('input[type="password"]:visible').count():
            print("Для продолжения войдите в 1С в открытом окне выгрузки.", flush=True)
            indicated_login = True
        page.wait_for_timeout(500)
    if page.is_closed():
        raise ValueError("Окно выгрузки закрыто.")
    page.request_gc()
    return page


def run_export_session(context, page, directory: Path, *, batch_size=30, reload_after=0):
    """Rotate only private pages and retry individual failures after covering the entire directory."""
    for _ in range(2):
        attempted = set()
        visits = 0
        while True:
            summary = export_fleet(page, directory, limit=batch_size, attempted=attempted)
            if not summary.get("batch"):
                break
            _runtime_status(directory, "running", vehicles_done=summary["vehicles_done"])
            visits += batch_size
            reload_browser = bool(reload_after and visits >= reload_after)
            page = _rotate_page(context, page, reload_browser=reload_browser)
            if reload_browser:
                visits = 0
        if "missing" not in summary:
            print(f"Проверено автомобилей: {summary['vehicles_done']}. Файлов: {summary['attachments']}.", flush=True)
            return True
        print(f"Требуют повторной проверки: {len(summary['missing'])}.", flush=True)
    return False


def _runtime_status(directory, state, **details):
    destination = directory / "export-runtime.json"
    temporary = directory / f"export-runtime-{os.getpid()}.part"
    payload = {"state": state, "pid": os.getpid(), "utc": datetime.now(UTC).isoformat(), **details}
    temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    temporary.replace(destination)


def supervise_export(context, page, directory: Path, *, batch_size=30, reload_after=0):
    """Keep the same logged-in window across temporary failures and resume durable progress."""
    from playwright.sync_api import Error as BrowserError

    directory.mkdir(parents=True, exist_ok=True)
    while not page.is_closed():
        _runtime_status(directory, "running")
        try:
            complete = run_export_session(context, page, directory, batch_size=batch_size, reload_after=reload_after)
            if complete:
                _runtime_status(directory, "complete")
                return True
            reason = "Есть непрочитанные карточки"
        except (BrowserError, OneCReadError, ValueError, OSError) as exc:
            reason = f"{type(exc).__name__}: {(str(exc).splitlines() or [''])[0][:220]}"
        _runtime_status(directory, "retrying", reason=reason)
        append_record(directory / "export-retries.jsonl",
                      {"utc": datetime.now(UTC).isoformat(), "reason": reason})
        print(f"Выгрузка продолжится из сохранённого журнала. {reason}", flush=True)
        if page.is_closed():
            break
        page.wait_for_timeout(15000)
        # Do not change a modal dialog or a form with unsaved edits.
        while not page.is_closed():
            if not _session_ready(page):
                _runtime_status(directory, "waiting_for_login_or_1c")
            elif page.locator("#modalSurface:visible,.toplineBoxTitle[title$=' *']:visible").count():
                _runtime_status(directory, "waiting_for_dialog_or_unsaved_form")
            else:
                break
            page.wait_for_timeout(5000)
    _runtime_status(directory, "browser_closed")
    return False


def keep_exporting(context, page, directory: Path, **options):
    """Outermost guard for an existing private window, including a lost browser pipe."""
    while not (directory / "export-complete.json").is_file():
        try:
            if page.is_closed() or (context.browser and not context.browser.is_connected()):
                _runtime_status(directory, "browser_closed")
                return False
            if supervise_export(context, page, directory, **options):
                return True
        except Exception as exc:
            reason = f"{type(exc).__name__}: {(str(exc).splitlines() or [''])[0][:220]}"
            _runtime_status(directory, "retrying", reason=reason)
            append_record(directory / "export-retries.jsonl",
                          {"utc": datetime.now(UTC).isoformat(), "reason": reason})
            time.sleep(15)
    return True


def main(argv=None):
    from playwright.sync_api import sync_playwright

    project = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(description="Выгрузить оригиналы заказ-нарядов из вкладки Файлы автомобилей.")
    parser.add_argument("--output", type=Path, default=project / ".private" / "vehicle-order-attachments")
    parser.add_argument("--reload-after", type=int, default=0,
                        help="Обновлять окно браузера после указанного числа машин. 1С может запросить вход.")
    args = parser.parse_args(argv)
    if args.reload_after < 0:
        parser.error("--reload-after должен быть неотрицательным")
    directory = args.output.resolve()
    directory.mkdir(parents=True, exist_ok=True)
    if (directory / "export-complete.json").exists():
        print("Эта выгрузка уже завершена. Для нового снимка укажите другую папку через --output.")
        return 0
    profile = project / ".private" / "vehicle-files-chrome"
    with sync_playwright() as playwright:
        context = playwright.chromium.launch_persistent_context(
            str(profile), channel="chrome", headless=False, chromium_sandbox=True,
            accept_downloads=True, no_viewport=True, handle_sigint=False,
        )
        try:
            page = context.new_page()
            _runtime_status(directory, "waiting_for_login_or_1c")
            page.goto(launcher.ONE_C_URL, wait_until="domcontentloaded", timeout=120000)
            print("Если 1С запросила вход, войдите в открытом окне выгрузки.", flush=True)
            while not page.is_closed():
                if _session_ready(page):
                    break
                page.wait_for_timeout(1000)
            if page.is_closed():
                return 1
            if keep_exporting(context, page, directory, reload_after=args.reload_after):
                return 0
            print("Не все автомобили прочитаны. Причины записаны в errors.jsonl. Повторный запуск продолжит выгрузку.")
            return 1
        finally:
            context.close()


if __name__ == "__main__":
    raise SystemExit(main())
