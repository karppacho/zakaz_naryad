"""Save the selected order's native 1C spreadsheet print form as a PDF."""

from __future__ import annotations

import base64
import re
from datetime import datetime
from io import BytesIO

from zakaz.one_c_search import OrderCandidate, validated_plate

_MAX_BYTES = 50 * 1024 * 1024  # Maximum document upload through the hosted Telegram Bot API.
_PDF_TYPE = "Документ PDF (*.pdf)"
_MONTHS = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
_PLATE_LETTERS = "АВЕКМНОРСТУХABEKMHOPCTYX"
_REGISTRATION = re.compile(
    rf"Гос\.\s*(?:№|номер)\s*:?\s*([{_PLATE_LETTERS}]\s*\d{{3}}\s*"
    rf"[{_PLATE_LETTERS}]{{2}}\s*\d{{2,3}})(?![\w])", re.I,
)
_HEADING = re.compile(
    r"ЗАКАЗ[\s‐‑–—-]*НАРЯД(?:\s+на\s+ремонт\s+автомобиля)?\s*№\s*"
    r"([^\s№]+)\s+от\s+(\d{2}\.\d{2}\.\d{4}|\d{1,2}\s+[а-я]+\s+\d{4})(?!\d)", re.I,
)


def _verify_pdf(data: bytes, order: OrderCandidate) -> str:
    from pypdf import PdfReader

    if (len(data) > _MAX_BYTES or not data.startswith(b"%PDF-")
            or not data.rstrip().endswith(b"%%EOF")):
        raise ValueError("Invalid PDF envelope")
    try:
        pdf = PdfReader(BytesIO(data))
        text = pdf.pages[0].extract_text() if not pdf.is_encrypted else ""
    except Exception:
        raise ValueError("Unreadable print form") from None
    heading = _HEADING.match(text.lstrip())
    vehicle = _REGISTRATION.search(text)
    day = datetime.strptime(order.date.split()[0], "%d.%m.%Y")
    dates = {day.strftime("%d.%m.%Y"), f"{day.day} {_MONTHS[day.month - 1]} {day.year}",
             f"{day.day:02} {_MONTHS[day.month - 1]} {day.year}"}
    if (not heading or heading[1] != order.number or " ".join(heading[2].lower().split()) not in dates
            or not vehicle or validated_plate(vehicle[1]) != order.plate):
        raise ValueError("The print form does not identify the selected order and vehicle")
    return text


# The pilot profile blocks automatic downloads. Read only the short-lived URL handed
# to this page by the native Save As dialog, using the same signed-in browser.
_FETCH_FILE = """async ({url, limit}) => {
    const file = new URL(url);
    const base = location.pathname.split('/')[1];
    if (file.origin !== location.origin || file.username || file.password || !base ||
        file.pathname.split('/')[1]?.toLowerCase() !== base.toLowerCase() ||
        /%(?:2f|5c)/i.test(file.pathname)) throw Error('origin or base');
    const response = await fetch(file, {credentials:'same-origin', mode:'same-origin',
        redirect:'error', signal:AbortSignal.timeout(15000)});
    if (response.status !== 200 || !response.body ||
        !/^attachment\\b/i.test(response.headers.get('Content-Disposition') || '') ||
        !/^(application\\/pdf|application\\/octet-stream)(;|$)/i.test(response.headers.get('Content-Type') || '') ||
        Number(response.headers.get('Content-Length')) > limit) throw Error('file');
    const reader = response.body.getReader();
    const chunks = [];
    let size = 0;
    for (;;) {
        const {done, value} = await reader.read();
        if (done) break;
        size += value.byteLength;
        if (size > limit) { await reader.cancel(); throw Error('size'); }
        chunks.push(value);
    }
    const blob = new Blob(chunks);
    return new Promise((resolve,reject) => {
        const file = new FileReader();
        file.onload = () => resolve(file.result.split(',')[1]);
        file.onerror = () => reject(Error('read'));
        file.readAsDataURL(blob);
    });
}"""


def export_history_pdf(browser, selected: OrderCandidate, cancelled) -> bytes:
    page, frame, prefix = browser._page_and_form()

    def in_print_session():
        return (not page.is_closed() and browser.launcher.allowed_url(page.url)
                and not browser.launcher.login_url(page.url) and browser.launcher.allowed_url(frame.url)
                and not browser.launcher.login_url(frame.url))

    def check():
        if cancelled.is_set() or not in_print_session():
            raise ValueError("Print session changed or was cancelled")

    def click(locator):
        check()
        locator.click(timeout=5000)

    def visible(element_id):
        return frame.locator(f'[id="{element_id}"]:visible')

    check()
    heading = browser.document._identity(frame.evaluate(browser.document.DOCUMENT_READ_SCRIPT), history=True)
    if not selected.matches_heading(heading["number"], heading["date"]):
        raise ValueError("The active order changed before printing")
    preview_titles = frame.locator('[id^="VW_page"][id$="headerTopLine_title"][title="Заказ-наряд"]:visible')
    if frame.locator('[id$="_SpreadsheetDocument"]:visible').count():
        raise ValueError("A different print form is already open")
    click(visible(f"{prefix}_ФормаПечать"))
    menu = visible(f"{prefix}_ФормаДокументЗаявкиНаРемонтПечатьЗаказНаряда")
    click(menu.filter(has_text=re.compile(r"^\s*Печать\s+заказ-наряда\s*$", re.I)))
    preview = dialog = None
    try:
        preview_titles.wait_for(state="visible", timeout=12000)
        title_id = preview_titles.get_attribute("id")
        match = re.fullmatch(r"(VW_page\d+)headerTopLine_title", title_id or "")
        if not match:
            raise ValueError("Unknown print window")
        window = match[1]
        sheet = frame.locator(f'#{window}formContent .moxelContainer[id$="_SpreadsheetDocument"]:visible')
        sheet.wait_for(state="visible", timeout=8000)
        preview = window
        check()
        click(visible(f"{preview}headerTopLine_cmd_MoreButton"))
        file_menu = visible("FileBand").filter(has_text=re.compile(r"^Файл$"))
        file_menu.hover(timeout=4000)
        save_as = frame.locator(".submenuBlock:visible").filter(has_text=re.compile(r"^Сохранить\s+как(?:\.\.\.|…)$"))
        click(save_as)
        type_field = frame.locator('input[id$="_FileType_i0"]:visible')
        type_field.wait_for(state="visible", timeout=5000)
        match = re.fullmatch(r"(form\d+)_FileType_i0", type_field.get_attribute("id") or "")
        if not match or visible(f"{match[1]}_FileName_i0").count() != 1:
            raise ValueError("Unknown Save As dialog")
        dialog = match[1]
        if type_field.input_value() != _PDF_TYPE:
            click(visible(f"{dialog}_FileType_DLB"))
            click(frame.locator(".eddText:visible").get_by_text(_PDF_TYPE, exact=True))
            frame.wait_for_function(
                "([id, value]) => document.getElementById(id)?.value === value",
                arg=[f"{dialog}_FileType_i0", _PDF_TYPE], timeout=5000,
            )
        with page.expect_download(timeout=15000) as event:
            click(visible(f"{dialog}_OK").filter(has_text=re.compile(r"^OK$")))
        download = event.value
        check()
        if (not download.suggested_filename.lower().endswith(".pdf")
                or not browser.launcher.allowed_url(download.url) or browser.launcher.login_url(download.url)):
            raise ValueError("Unexpected print download")
        encoded = frame.evaluate(_FETCH_FILE, {"url": download.url, "limit": _MAX_BYTES})
        data = base64.b64decode(encoded, validate=True)
        _verify_pdf(data, selected)
        check()
        return data
    finally:
        # Only dismiss the Save As dialog and print window created by this job.
        if in_print_session():
            if dialog and visible(f"{dialog}_Cancel").count() == 1:
                visible(f"{dialog}_Cancel").click(timeout=2500)
            title = visible(f"{preview}headerTopLine_title") if preview else None
            if title is not None and title.count() == 1 and title.get_attribute("title") == "Заказ-наряд":
                close = visible(f"{preview}headerTopLine_cmd_CloseButton")
                if close.count() == 1 and close.get_attribute("title") == "Закрыть":
                    close.click(timeout=3000)
