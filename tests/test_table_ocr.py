"""Generated tables exercise segmentation without publishing customer photographs."""
import os
from pathlib import Path

import pytesseract
import pytest
from PIL import Image, ImageDraw, ImageFont

from zakaz.parser import parse_order
from zakaz.table_ocr import extract_work_table

FONT = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
if os.name == "nt":
    FONT = Path(os.environ["WINDIR"]) / "Fonts/DejaVuSans.ttf"


def ruled_table(*, materials=False, text=True, first_value="2300,00"):
    image = Image.new("L", (1200, 1200), "white")
    draw = ImageDraw.Draw(image)
    # Different positions, proportions and values from the real uploaded document.
    xs = [40, 80, 160, 800, 900, 1030, 1160]
    if materials:
        xs.insert(4, 850)
    ys = [250 + index * 32 for index in range(7)]
    for x in xs:
        draw.line((x, ys[0], x, ys[-1]), fill=0, width=2)
    for y in ys:
        draw.line((xs[0], y, xs[-1], y), fill=0, width=2)
    if text and not materials:
        font = ImageFont.truetype(str(FONT), 18) if FONT.exists() else ImageFont.load_default()
        cells = [
            ["№", "Код", "Наименование", "Кол. оп.", "Цена", "Всего"],
            ["1", "2", "3", "4", "5", "6"],
            ["1", "", "замена фильтра", "1.00", first_value, first_value],
            ["2", "", "проверка", "2.00", "0,00", "0,00"],
            ["3", "", "регулировка", "", "", ""],
            ["Итого работ:", "", "", "3", "на сумму:", "2300,00"],
        ]
        for row, values in enumerate(cells):
            for col, value in enumerate(values):
                if value:
                    draw.text((xs[col] + 5, ys[row] + 5), value, font=font, fill=0)
    return image


def test_blank_image_never_calls_ocr(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("An image without a grid must not invoke table OCR")

    monkeypatch.setattr("zakaz.table_ocr.pytesseract.image_to_string", unexpected)
    assert extract_work_table(Image.new("L", (1200, 1200), "white"), "rus+eng", 5) is None


def test_seven_column_materials_grid_is_not_read_as_works(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("A materials grid must not be interpreted as a six-column work grid")

    monkeypatch.setattr("zakaz.table_ocr.pytesseract.image_to_string", unexpected)
    assert extract_work_table(ruled_table(materials=True, text=False), "rus+eng", 5) is None


def test_six_column_grid_requires_work_column_labels(monkeypatch):
    calls = []

    def unrelated_header(*args, **kwargs):
        calls.append(1)
        return "Наименование Остаток Склад Примечание"

    monkeypatch.setattr("zakaz.table_ocr.pytesseract.image_to_string", unrelated_header)
    assert extract_work_table(ruled_table(text=False), "rus+eng", 5) is None
    assert calls, "The synthetic grid should reach semantic header validation"


@pytest.mark.parametrize("subtotal", [False, True])
def test_work_prefix_removes_only_the_ruled_divider_and_never_truncates_rows(monkeypatch, subtotal):
    seen = []
    cells = iter([
        "Наименование Кол. оп. Цена Всего", "1 2", "3", "4", "5", "6",
        "1", "ремонт", "1,00", "-23,00", "-23,00", "1",
        "Итого работ" if subtotal else "2", "замена", "2,00", "0,00", "0,00", "2",
        "3", "осмотр", "", "", "", "3", "Итого работ:",
    ])

    def recognize(image, **kwargs):
        seen.append(image)
        return next(cells)

    monkeypatch.setattr("zakaz.table_ocr.pytesseract.image_to_string", recognize)
    original = ruled_table(text=False)
    image = original.copy()
    result = extract_work_table(image, "rus+eng", 5)
    assert image.tobytes() == original.tobytes()
    if subtotal:
        assert result is None  # Another operation below a subtotal must not disappear.
        return
    assert result is not None
    assert result.text.splitlines() == [
        "ремонт | 1,00 | -23,00 | -23,00", "замена | 2,00 | 0,00 | 0,00", "осмотр |  |  | ",
    ]
    assert not (seen[-1] == 0).any()  # No vertical rule in the blank two-column total label.


def require_local_tesseract():
    if not FONT.exists():
        pytest.skip("DejaVu font is required to generate the Russian table labels")
    try:
        available = set(pytesseract.get_languages(config=""))
    except (pytesseract.TesseractNotFoundError, OSError):
        pytest.skip("Local Tesseract is not installed")
    if not {"rus", "eng"} <= available:
        pytest.skip("Russian and English Tesseract models are required")


def test_real_tesseract_on_generated_grid_preserves_unknown_and_zero():
    require_local_tesseract()
    image = ruled_table()
    original = image.tobytes()
    result = extract_work_table(image, "rus+eng", 45)
    assert result is not None
    draft = parse_order("Наименования работ\n" + result.text + "\nИтого работ")
    assert len(draft.works) == 3
    assert "фильтра" in draft.works[0].name
    assert draft.works[0].quantity == 1
    assert draft.works[0].price == draft.works[0].amount == 2300
    assert draft.works[1].quantity == 2
    assert draft.works[1].price == draft.works[1].amount == 0
    assert draft.works[2].quantity is None
    assert draft.works[2].price is None
    assert draft.works[2].amount is None
    assert result.top.height < image.height
    assert result.bottom.height < image.height
    assert image.tobytes() == original


def test_real_tesseract_does_not_turn_negative_cells_into_positive_values():
    from decimal import Decimal

    from zakaz.domain import validate_draft

    require_local_tesseract()
    result = extract_work_table(ruled_table(first_value="-2300,00"), "rus+eng", 45)
    assert result is not None
    draft = parse_order("Наименования работ\n" + result.text + "\nИтого работ")
    assert draft.works[0].price == draft.works[0].amount == Decimal("-2300")
    assert any(issue.code == "negative_price" for issue in validate_draft(draft))
