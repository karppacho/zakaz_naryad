"""Local-only OCR. This module has no network client or cloud fallback."""
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

import pytesseract
from PIL import Image, ImageOps, UnidentifiedImageError

from zakaz.domain import Draft
from zakaz.table_ocr import extract_work_table


class OCRUnavailable(RuntimeError):
    """Tesseract or a requested language is not installed."""


class OCRFailed(RuntimeError):
    """An image could not be read within the configured local limits."""


@dataclass(frozen=True)
class OCRResult:
    text: str
    engine: str = "tesseract-local"
    notes: list[str] = field(default_factory=list)
    draft: Draft | None = None


class LocalOCR:
    def __init__(self, languages: str = "rus+eng", timeout_seconds: int = 60):
        requested = [lang.strip() for lang in languages.split("+") if lang.strip()]
        if not requested or any(not lang.replace("_", "").isalnum() for lang in requested):
            raise ValueError("Укажите языки Tesseract, например rus+eng")
        if timeout_seconds <= 0:
            raise ValueError("Время ожидания OCR должно быть больше нуля")
        self.languages = "+".join(requested)
        self.timeout_seconds = timeout_seconds

    def recognize(self, path: Path) -> OCRResult:
        """Read a private, temporary normalized copy and always remove it afterwards.

        EXIF orientation, grayscale and contrast are handled here. Orientation detection is
        conservative. Recognized six-column work grids are rectified and read as cells;
        other layouts use the ordinary full-page OCR fallback. The OCR time budget is
        shared between table, header and footer recognition (OSD is capped at 10 s).
        """
        try:
            available = set(pytesseract.get_languages(config=""))
        except (pytesseract.TesseractNotFoundError, OSError) as exc:
            raise OCRUnavailable("Не найден локальный Tesseract; установите tesseract-ocr") from exc
        missing = set(self.languages.split("+")) - available
        if missing:
            raise OCRUnavailable("Не установлены языки Tesseract: " + ", ".join(sorted(missing)))

        notes = ["Результат локального OCR необходимо сверить с исходной фотографией"]
        try:
            with Image.open(path) as original:
                if original.width * original.height > 40_000_000:
                    raise OCRFailed("Изображение превышает ограничение 40 мегапикселей")
                image = ImageOps.exif_transpose(original).convert("RGB")
        except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
            raise OCRFailed("Не удалось прочитать изображение") from exc

        image = ImageOps.autocontrast(ImageOps.grayscale(image))
        # Bound CPU and memory consumption; resizing never changes the uploaded original.
        max_side = max(image.size)
        scale = min(3200 / max_side, 2) if max_side < 1800 or max_side > 3200 else 1
        if scale != 1:
            image = image.resize(
                (max(1, round(image.width * scale)), max(1, round(image.height * scale))),
                Image.Resampling.LANCZOS,
            )

        with TemporaryDirectory(prefix="zakaz-ocr-") as temp_dir:
            temp_path = Path(temp_dir) / "normalized.png"
            image.save(temp_path)
            if "osd" in available:
                try:
                    orientation = pytesseract.image_to_osd(
                        str(temp_path),
                        output_type=pytesseract.Output.DICT,
                        timeout=min(10, self.timeout_seconds),
                    )
                    rotation = int(orientation.get("rotate", 0))
                    confidence = float(orientation.get("orientation_conf", 0))
                    if rotation in (90, 180, 270) and confidence >= 10:
                        image = image.rotate(-rotation, expand=True)
                        image.save(temp_path)
                        notes.append(f"Поворот по ориентации текста: {rotation}°")
                    elif rotation:
                        notes.append("Ориентация текста сомнительна: проверьте поворот фотографии")
                except (pytesseract.TesseractError, RuntimeError, ValueError):
                    notes.append("Автоматически определить поворот не удалось")
            else:
                notes.append("Язык osd не установлен; доступен только поворот из EXIF")
            try:
                deadline = monotonic() + self.timeout_seconds

                def remaining() -> float:
                    budget = deadline - monotonic()
                    if budget <= 0:
                        raise OCRFailed("Превышено время локального распознавания")
                    return budget

                table = extract_work_table(image, self.languages, remaining())
                if table is None:
                    text = pytesseract.image_to_string(
                        str(temp_path), lang=self.languages, config="--psm 6",
                        timeout=remaining(),
                    )
                else:
                    parts = []
                    for name, part in (("header", table.top), ("footer", table.bottom)):
                        part_path = Path(temp_dir) / f"{name}.png"
                        part.save(part_path)
                        parts.append(pytesseract.image_to_string(
                            str(part_path), lang=self.languages, config="--psm 6",
                            timeout=remaining(),
                        ))
                    text = (parts[0] + "\nНаименования работ\n" + table.text
                            + "\nИтого работ\n" + parts[1])
                    notes.append("Таблица работ распознана по ячейкам; сверьте названия и артикулы")
            except pytesseract.TesseractNotFoundError as exc:
                raise OCRUnavailable("Не найден локальный Tesseract") from exc
            except pytesseract.TesseractError as exc:
                raise OCRFailed("Локальный Tesseract не смог распознать изображение") from exc
            except RuntimeError as exc:
                raise OCRFailed("Превышено время локального распознавания") from exc

        if not text.strip():
            raise OCRFailed("Текст не распознан; загрузите более читаемое фото")
        return OCRResult(text=text, notes=notes)
