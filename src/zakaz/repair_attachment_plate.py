"""Use only explicit vehicle fields in the original order, never attachment metadata."""

import re
from io import BytesIO
from typing import NamedTuple
from zipfile import ZipFile

from defusedxml import ElementTree

from zakaz.one_c_pdf import _REGISTRATION
from zakaz.one_c_search import validated_plate
from zakaz.vehicle_attachment_docx import _W, _paragraph
from zakaz.vehicle_attachment_parse import _DOCUMENT_NUMBERS, _PDFIUM_LOCK

_LABEL = re.compile(r"(?<!\w)гос\.?[ \t]*(?:№|номер\b)[ \t]*:?", re.I)
_TITLE_PREFIX = re.compile(r"(?:предварительный|приложение\s+\d+\s+к|квитанция\s+к)?", re.I)
_VEHICLE = re.compile(r"(?:автомобиль\s*:[^\n;]{0,100}|год выпуска\s*:\s*(?:[0-9]{4})?)?", re.I)
_END = re.compile(
    r"(?im)^\s*(?:перечень выполняемых работ|выполненные работы|работы|материалы|код работы|"
    r"причина обращения|комментарий|примечание|рекомендации|наименование|№\s+наименование)\b"
)


def _pdf_text(content: bytes) -> tuple[str, str] | None:
    import pypdfium2 as pdfium

    if not content.rstrip().endswith(b"%%EOF"):
        return None
    texts = []
    with _PDFIUM_LOCK, pdfium.PdfDocument(content) as document:
        if not 1 <= len(document) <= 40:
            return None
        for index in range(len(document)):
            page = document[index]
            try:
                layer = page.get_textpage()
                try:
                    if not 0 < layer.count_chars() <= 70000:
                        return None
                    text = layer.get_text_bounded()
                    if not text.strip():
                        return None
                    texts.append(text)
                    if index == 0:
                        # The header may be printed last in the PDF content stream.
                        width, height = page.get_size()
                        header = layer.get_text_bounded(0, height * .7, width, height)
                finally:
                    layer.close()
            finally:
                page.close()
    return header, "\n".join(texts)


def _word_text(content: bytes) -> tuple[str, str] | None:
    with ZipFile(BytesIO(content)) as archive:
        parts = [item for item in archive.infolist() if item.filename == "word/document.xml"]
        if len(parts) != 1 or parts[0].file_size > 48 * 1024 * 1024:
            return None
        body = ElementTree.fromstring(archive.read(parts[0]), forbid_dtd=True).find(_W + "body")
    if body is None or any(body.find(".//" + _W + tag) is not None
                           for tag in ("vanish", "webHidden", "del")):
        return None
    lines = [text for p in body.iter(_W + "p") if (text := _paragraph(p))]
    return "\n".join(lines[:32]), "\n".join(lines)


def _plate(header: str, text: str) -> str | None:
    # Word can put the label and value in adjacent paragraphs. Canonicalize
    # only the label, so both formats use the same anchored 1C plate matcher.
    header = _LABEL.sub("Гос.номер:", _END.split(header, maxsplit=1)[0])
    heading = _DOCUMENT_NUMBERS.search(header)
    if not heading or len({n.casefold() for n in _DOCUMENT_NUMBERS.findall(text)}) != 1:
        return None
    title_prefix = header[:heading.start()].rsplit("\n", 1)[-1].strip()
    if not _TITLE_PREFIX.fullmatch(title_prefix):
        return None
    fields = header[heading.end():]
    candidate = None
    for label in _LABEL.finditer(fields):
        prefix = fields[fields.rfind("\n", 0, label.start()) + 1:label.start()].strip()
        if not _VEHICLE.fullmatch(prefix):
            continue
        match = _REGISTRATION.match(fields, label.start())
        if not match:
            return None
        candidate = validated_plate(match[1])
        break
    if not candidate:
        return None
    # A second, conflicting or unreadable field anywhere makes attribution unsafe.
    full = _LABEL.sub("Гос.номер:", text)
    if not _LABEL.search(full):
        return None
    for label in _LABEL.finditer(full):
        match = _REGISTRATION.match(full, label.start())
        if not match or validated_plate(match[1]) != candidate:
            return None
        end = full.find("\n", match.end())
        tail = full[match.end():end if end >= 0 else None].strip(" \t\r,;")
        if tail and not re.match(r"(?:VIN|пробег|год выпуска|цвет)\b", tail, re.I):
            return None
    return candidate


class AttachmentHeader(NamedTuple):
    plate: str | None = None
    preliminary: bool = False


def read_attachment_header(content: bytes) -> AttachmentHeader:
    """Keep the preliminary flag even when the previous parser saved only the lines."""
    if not content or len(content) > 64 * 1024 * 1024:
        return AttachmentHeader()
    try:
        if content.startswith(b"%PDF-"):
            parts = _pdf_text(content)
        elif content.startswith(b"PK"):
            parts = _word_text(content)
        else:
            return AttachmentHeader()
        if not parts:
            return AttachmentHeader()
        return AttachmentHeader(_plate(*parts), "предварительн" in parts[1].casefold())
    except Exception:
        # Damaged, encrypted or unsupported files provide no attribution evidence.
        return AttachmentHeader()
