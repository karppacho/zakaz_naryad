"""Verify the identity printed on a 1C work order using local PDFs."""

from dataclasses import replace
from io import BytesIO

import pytest

from zakaz import one_c_pdf
from zakaz.one_c_pdf import _verify_pdf
from zakaz.one_c_search import OrderCandidate

pytest.importorskip("pypdf", reason="PDF verification requires the browser extra")

ORDER = OrderCandidate("26110580026", "05.11.2026 14:52:20", "М501ОТ797")
HEADING = "ЗАКАЗ-НАРЯД на ремонт автомобиля № 26110580026 от 05 ноября 2026 г."
VEHICLE = "Гос. №: М501ОТ797"


def printed_form(*lines: str) -> bytes:
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    writer = PdfWriter()
    page = writer.add_blank_page(width=595, height=842)
    # Explicit single-byte glyph names give the test PDF a Cyrillic text layer.
    glyphs = " ".join(f"/uni{code:04X}" for code in range(0x0410, 0x0450))
    resources = (
        "<< /Font << /F1 << /Type /Font /Subtype /Type1 /BaseFont /Arial "
        "/Encoding << /Type /Encoding /BaseEncoding /WinAnsiEncoding "
        f"/Differences [185 /numero 192 {glyphs}] >> >> >> >>"
    )
    page[NameObject("/Resources")] = DictionaryObject.read_from_stream(
        BytesIO(resources.encode("ascii")), None
    )
    instructions = ["BT /F1 12 Tf 42 780 Td 18 TL"]
    for line in lines:
        instructions.extend((f"<{line.encode('cp1251').hex()}> Tj", "T*"))
    instructions.append("ET")
    stream = DecodedStreamObject()
    stream.set_data("\n".join(instructions).encode("ascii"))
    page.replace_contents(stream)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


@pytest.mark.parametrize("printed_date", ["05 ноября 2026", "05.11.2026"])
@pytest.mark.parametrize("register_time", ["0:00:00", "14:52:20"])
def test_accepts_pdf_with_matching_printed_order_date_and_vehicle(printed_date, register_time):
    heading = HEADING.replace("05 ноября 2026", printed_date)
    _verify_pdf(printed_form(heading, VEHICLE), replace(ORDER, date=f"05.11.2026 {register_time}"))


@pytest.mark.parametrize(("heading", "vehicle", "footer"), [
    (HEADING.replace(ORDER.number, ORDER.number + "1"), VEHICLE, ""),
    (HEADING.replace(ORDER.number, "26110580027"), VEHICLE, f"Основание: № {ORDER.number}"),
    (HEADING.replace("05 ноября", "06 ноября"), VEHICLE, ""),
    (HEADING, "Гос. №: М501ОТ77", f"Предыдущий автомобиль: {ORDER.plate}"),
    ("Реестр документов", VEHICLE, ORDER.number),
])
def test_rejects_pdf_without_matching_order_fields(heading, vehicle, footer):
    with pytest.raises(ValueError):
        _verify_pdf(printed_form(heading, vehicle, footer), ORDER)


@pytest.mark.parametrize("data", [
    b"<html>1C</html>", b"MOXCEL\x00\x01", b"%PDF-1.7\nnot a document\n%%EOF",
])
def test_rejects_non_pdf_and_broken_pdf(data):
    with pytest.raises(ValueError):
        _verify_pdf(data, ORDER)


def test_rejects_oversized_pdf_even_with_matching_fields(monkeypatch):
    pdf = printed_form(HEADING, VEHICLE)
    monkeypatch.setattr(one_c_pdf, "_MAX_BYTES", len(pdf) - 1)
    with pytest.raises(ValueError):
        _verify_pdf(pdf, ORDER)
