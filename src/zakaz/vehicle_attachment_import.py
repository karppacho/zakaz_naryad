"""Import original files exported from the Files tab of 1C vehicle cards."""

import asyncio
import hashlib
import re
import unicodedata
from collections import Counter
from collections.abc import Callable
from pathlib import Path, PureWindowsPath

from pydantic import BaseModel, Field, ValidationError, field_validator

_ORDER_TITLE = re.compile(
    r"(?<![^\W\d_])(?:заказ[\s_\-‐‑‒–—−]*наряд(?:ы|а|ов)?|зк)(?![^\W\d_])", re.IGNORECASE,
)


def is_order_filename(title: str) -> bool:
    return bool(_ORDER_TITLE.search(unicodedata.normalize("NFKC", title)))


class ExportedFile(BaseModel):
    vehicle_code: str = Field(min_length=1, max_length=100)
    registration: str | None = None
    source_id: str = Field(min_length=1, max_length=512)
    filename: str = Field(min_length=1)
    path: str = Field(min_length=1)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    media_type: str | None = None

    @field_validator("vehicle_code", "source_id", "filename", "path")
    @classmethod
    def meaningful_text(cls, value: str) -> str:
        if not value.strip() or "\x00" in value:
            raise ValueError("Ожидалось непустое значение из карточки файла")
        return value

    def read_original(self, root: Path) -> bytes:
        root = root.resolve(strict=True)
        relative = PureWindowsPath(self.path)
        if relative.anchor or ".." in relative.parts:
            raise ValueError("Файл находится вне каталога выгрузки")
        path = root.joinpath(*relative.parts).resolve(strict=True)
        if not path.is_relative_to(root) or not path.is_file():
            raise ValueError("Файл находится вне каталога выгрузки")
        content = path.read_bytes()
        if hashlib.sha256(content).hexdigest() != self.sha256:
            raise ValueError("Контрольная сумма файла отличается от выгрузки")
        return content


class OriginalUnavailable(ValueError):
    """A manifest entry does not identify a verified original."""


async def import_file(row: ExportedFile, root: Path, store, *, reparse: bool = False) -> dict[str, int]:
    """Import one published manifest entry. All original-file checks precede database writes."""
    from zakaz.vehicle_attachment_parse import parse_attachment
    from zakaz.vehicle_attachments import AttachmentParse

    if not is_order_filename(row.filename):
        return {"other_names": 1}
    try:
        content = await asyncio.to_thread(row.read_original, root)
    except (OSError, ValueError) as exc:
        raise OriginalUnavailable(str(exc) if isinstance(exc, ValueError) else "Файл недоступен для чтения") from exc
    cached = None if reparse else await store.parsed_for_hash(row.sha256)
    parsed = cached
    if parsed is None:
        try:
            parsed = await asyncio.to_thread(parse_attachment, row.filename, content)
        except Exception as exc:
            parsed = AttachmentParse(status="unreadable", detail=f"Ошибка локального разбора ({type(exc).__name__})")
    result = await store.put(vehicle_code=row.vehicle_code, source_id=row.source_id, filename=row.filename,
                             content=content, registration=row.registration, media_type=row.media_type,
                             parsed=parsed if cached is None else None)
    return {result: 1, parsed.status: 1}


async def import_manifest(
    manifest: Path, store, *, reparse: bool = False, report: Callable[[int, str], None] | None = None,
) -> dict[str, int]:
    root = manifest.resolve(strict=True).parent
    counts = Counter()
    latest = {}

    def error(line: int, message: str):
        counts["errors"] += 1
        if report:
            report(line, message)

    with manifest.open(encoding="utf-8-sig") as stream:
        for line, raw in enumerate(stream, 1):
            if not raw.strip():
                continue
            try:
                row = ExportedFile.model_validate_json(raw)
            except ValidationError:
                error(line, "Некорректная запись манифеста")
                continue
            latest[row.vehicle_code, row.source_id] = (line, row)

    for line, row in latest.values():
        try:
            counts.update(await import_file(row, root, store, reparse=reparse))
        except OriginalUnavailable as exc:
            error(line, str(exc))
    return dict(counts)
