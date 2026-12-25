"""Export the Cars report from the existing signed-in browser context."""

from __future__ import annotations

import base64
import re
from typing import TYPE_CHECKING

from zakaz.drivematics_xlsx import _MAX_FILE_BYTES, read_report_bytes

if TYPE_CHECKING:
    from playwright.sync_api import BrowserContext, Download, Page

_ORIGIN = "https://drivematics.yandex.ru"
CARS_URL = f"{_ORIGIN}/cars"
_BUTTON = "Скачать XLSX"
_BUTTON_UNAVAILABLE = (
    "На странице «Машины» нужна одна видимая кнопка «Скачать XLSX». Проверьте вход в кабинет."
)
_FILENAME = re.compile(r"cars_[0-9]{13}\.xlsx")
_REQUIRED_HEADERS = {"vin", "пробег"}
_CAR_HEADERS = _REQUIRED_HEADERS | {"модель", "номер", "sh"}
_ACTION_TIMEOUT_MS = 5_000
_RELOAD_TIMEOUT_MS = 15_000
_DOWNLOAD_TIMEOUT_MS = 20_000

_READ_BLOB = """async ({url, pageUrl, limit}) => {
    const target = new URL(url);
    if (location.href !== pageUrl || target.protocol !== "blob:" ||
        target.origin !== new URL(pageUrl).origin) throw Error("Unexpected report source");
    const response = await fetch(target, {
        credentials: "omit", redirect: "error", signal: AbortSignal.timeout(15000)
    });
    if (!response.ok || !response.body ||
        Number(response.headers.get("Content-Length")) > limit) throw Error("Invalid report size");
    const reader = response.body.getReader();
    const chunks = [];
    let size = 0;
    for (;;) {
        const {done, value} = await reader.read();
        if (done) break;
        size += value.byteLength;
        if (size > limit) {
            await reader.cancel();
            throw Error("Report too large");
        }
        chunks.push(value);
    }
    return new Promise((resolve, reject) => {
        const file = new FileReader();
        file.onload = () => resolve(file.result.split(",")[1]);
        file.onerror = () => reject(Error("Cannot read report"));
        file.readAsDataURL(new Blob(chunks));
    });
}"""


class DrivematicsExportError(ValueError):
    """An export failure with a message suitable for the operator."""


def export_cars_xlsx(context: BrowserContext) -> tuple[str, bytes]:
    """Download bounded bytes from the Cars page for validation in the import pipeline."""
    try:
        pages = [page for page in context.pages if page.url == CARS_URL and not page.is_closed()]
        if not pages:
            raise DrivematicsExportError(
                "Откройте страницу «Машины» Драйвматики в рабочем Chrome и войдите в кабинет."
            )
        if len(pages) > 1:
            raise DrivematicsExportError(
                "В рабочем Chrome открыто несколько вкладок «Машины». Для выгрузки нужна одна."
            )
        page = pages[0]
        _check_page(page)
        response = page.reload(wait_until="domcontentloaded", timeout=_RELOAD_TIMEOUT_MS)
        _check_page(page)
        if response is not None and response.status in (401, 403):
            raise DrivematicsExportError("Войдите в кабинет Драйвматики в рабочем Chrome.")

        buttons = page.get_by_role("button", name=_BUTTON, exact=True)
        try:
            buttons.first.wait_for(state="visible", timeout=_ACTION_TIMEOUT_MS)
        except Exception:
            _check_page(page)
            raise DrivematicsExportError(_BUTTON_UNAVAILABLE) from None
        _check_page(page)
        if buttons.count() != 1 or not buttons.is_visible():
            raise DrivematicsExportError(_BUTTON_UNAVAILABLE)
        _check_headers(page)

        # A handle stays bound to this document even if the tab navigates during the click.
        button = buttons.element_handle(timeout=_ACTION_TIMEOUT_MS)
        with page.expect_download(timeout=_DOWNLOAD_TIMEOUT_MS) as event:
            _check_page(page)
            button.click(timeout=_ACTION_TIMEOUT_MS)
        download = event.value
        _check_page(page)
        filename, content = _read_download(page, download)
        _check_page(page)
        return filename, content
    except DrivematicsExportError:
        raise
    except Exception:
        raise DrivematicsExportError(
            "Не удалось получить файл XLSX из вкладки «Машины». Проверьте вход в кабинет."
        ) from None


def _check_page(page: Page) -> None:
    if page.is_closed() or page.url != CARS_URL:
        raise DrivematicsExportError("Вкладка «Машины» изменилась во время выгрузки.")


def _check_headers(page: Page) -> None:
    labels = page.get_by_role("columnheader").all_inner_texts()
    if not labels:
        tables = page.locator("table:visible")
        if tables.count() == 1:
            labels = tables.locator("tr").first.locator("th, td").all_inner_texts()

    names = {" ".join(label.casefold().split()) for label in labels}
    if "пробег, км" in names:
        names.add("пробег")
    if names & _CAR_HEADERS and not _REQUIRED_HEADERS <= names:
        raise DrivematicsExportError("В таблице «Машины» должны быть столбцы «VIN» и «Пробег».")


def _read_download(page: Page, download: Download) -> tuple[str, bytes]:
    name = download.suggested_filename
    url = download.url
    blob = url.startswith(f"blob:{_ORIGIN}/")
    if not _FILENAME.fullmatch(name) or not (blob or url.startswith(f"{_ORIGIN}/")):
        raise DrivematicsExportError("Драйвматика вернула неожиданную загрузку XLSX.")

    try:
        path = download.path()
    except Exception:
        path = None
    if path is not None:
        return name, read_report_bytes(path)
    if not blob:
        raise DrivematicsExportError("Браузер не передал файл XLSX после нажатия «Скачать XLSX».")

    _check_page(page)
    encoded = page.evaluate(_READ_BLOB, {"url": url, "pageUrl": CARS_URL, "limit": _MAX_FILE_BYTES})
    if not isinstance(encoded, str) or len(encoded) > 4 * ((_MAX_FILE_BYTES + 2) // 3):
        raise DrivematicsExportError("Браузер вернул XLSX недопустимого размера.")
    return name, base64.b64decode(encoded, validate=True)
