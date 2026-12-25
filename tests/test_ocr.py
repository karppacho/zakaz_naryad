from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from zakaz.ocr import LocalOCR, OCRFailed, OCRUnavailable


def test_missing_russian_language_is_explicit_and_never_falls_back(monkeypatch, tmp_path):
    monkeypatch.setattr("zakaz.ocr.pytesseract.get_languages", lambda config: ["eng", "osd"])
    called = []
    monkeypatch.setattr("zakaz.ocr.pytesseract.image_to_string", lambda *a, **kw: called.append(1))
    with pytest.raises(OCRUnavailable, match="rus"):
        LocalOCR().recognize(tmp_path / "unused.png")
    assert called == []


def test_normalized_copy_removed_and_original_unchanged(monkeypatch, tmp_path):
    original = tmp_path / "original.jpg"
    Image.new("RGB", (100, 80), "white").save(original)
    before = original.read_bytes()
    seen: list[Path] = []
    monkeypatch.setattr("zakaz.ocr.pytesseract.get_languages", lambda config: ["rus", "eng"])

    def recognize(path, **kwargs):
        seen.append(Path(path))
        assert Path(path).is_file()
        assert kwargs["lang"] == "rus+eng"
        assert 0 < kwargs["timeout"] <= 30
        return "Заказ-наряд №102"

    monkeypatch.setattr("zakaz.ocr.pytesseract.image_to_string", recognize)
    result = LocalOCR(timeout_seconds=30).recognize(original)
    assert result.engine == "tesseract-local"
    assert result.text == "Заказ-наряд №102"
    assert original.read_bytes() == before
    assert seen and all(not path.exists() for path in seen)


def test_timeout_removes_temporary_image(monkeypatch, tmp_path):
    original = tmp_path / "original.png"
    Image.new("RGB", (100, 80), "white").save(original)
    monkeypatch.setattr("zakaz.ocr.pytesseract.get_languages", lambda config: ["rus", "eng"])
    seen: list[Path] = []

    def timeout(path, **kwargs):
        seen.append(Path(path))
        raise RuntimeError("Tesseract process timeout")

    monkeypatch.setattr("zakaz.ocr.pytesseract.image_to_string", timeout)
    with pytest.raises(OCRFailed, match="время"):
        LocalOCR().recognize(original)
    assert seen and all(not path.exists() for path in seen)


def test_empty_ocr_is_actionable_error(monkeypatch, tmp_path):
    original = tmp_path / "original.png"
    Image.new("RGB", (100, 80), "white").save(original)
    monkeypatch.setattr("zakaz.ocr.pytesseract.get_languages", lambda config: ["rus", "eng"])
    monkeypatch.setattr("zakaz.ocr.pytesseract.image_to_string", lambda *a, **kw: " \n")
    with pytest.raises(OCRFailed, match="не распознан"):
        LocalOCR().recognize(original)


def test_table_cells_preserve_zero_and_unknown_values_and_exclude_footer(monkeypatch, tmp_path):
    from decimal import Decimal

    from zakaz.parser import parse_order

    original = tmp_path / "table.png"
    Image.new("RGB", (600, 500), "white").save(original)
    before = original.read_bytes()
    monkeypatch.setattr("zakaz.ocr.pytesseract.get_languages", lambda config: ["rus", "eng"])
    monkeypatch.setattr("zakaz.ocr.extract_work_table", lambda *args: SimpleNamespace(
        top=Image.new("L", (600, 100), "white"),
        bottom=Image.new("L", (600, 100), "white"),
        text="ремонт | 2.00 | 1250,00 | 2500,00\nпроверка | 1.00 | 0,00 | \n",
    ))
    seen = []

    def recognize(path, **kwargs):
        seen.append(Path(path))
        if Path(path).stem == "header":
            return "Заказ-наряд №324 от 15.10.2026\nНаименования работ"
        return ("Расходные материалы\nмасло | 4 | 500,00 | 2000,00\n"
                "Рекомендации\nзамена ремня | 1 | 1000,00 | 1000,00\n"
                "Итого по заказ-наряду: 2500,00")

    monkeypatch.setattr("zakaz.ocr.pytesseract.image_to_string", recognize)
    result = LocalOCR().recognize(original)
    draft = parse_order(result.text)
    assert [work.name for work in draft.works] == ["ремонт", "проверка"]
    assert draft.works[0].quantity == Decimal("2")
    assert draft.works[0].amount == Decimal("2500")
    assert draft.works[1].price == 0
    assert draft.works[1].amount is None
    assert draft.total == Decimal("2500")
    assert original.read_bytes() == before
    assert seen and all(not path.exists() for path in seen)


def test_table_processing_cannot_reset_the_shared_timeout(monkeypatch, tmp_path):
    original = tmp_path / "table.png"
    Image.new("RGB", (600, 500), "white").save(original)
    monkeypatch.setattr("zakaz.ocr.pytesseract.get_languages", lambda config: ["rus", "eng"])
    clock = [0.0]
    monkeypatch.setattr("zakaz.ocr.monotonic", lambda: clock[0])

    def slow_table(*args):
        clock[0] = 31.0
        return None

    monkeypatch.setattr("zakaz.ocr.extract_work_table", slow_table)
    called = []
    monkeypatch.setattr("zakaz.ocr.pytesseract.image_to_string", lambda *a, **k: called.append(1))
    with pytest.raises(OCRFailed, match="время"):
        LocalOCR(timeout_seconds=30).recognize(original)
    assert called == []
