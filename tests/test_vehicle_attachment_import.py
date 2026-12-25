import hashlib
import json

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from zakaz.storage import Base
from zakaz.vehicle_attachment_import import import_manifest, is_order_filename
from zakaz.vehicle_attachments import AttachmentLine, AttachmentParse, VehicleAttachmentStore


@pytest.mark.parametrize("name", ["Заказ-наряд №42.pdf", "копия заказ‑наряда.tif", "ЗК123.jpg",
                                   "2026_зк_42.jpeg", "Заказ наряд.xls", "Заказ–наряд 8.pdf"])
def test_order_filenames(name):
    assert is_order_filename(name)


@pytest.mark.parametrize("name", ["Сказки.jpg", "Предзаказ-наряд.xml", "Заявка ЗКП.png", "Акт сверки.pdf"])
def test_other_filenames(name):
    assert not is_order_filename(name)


async def test_export_reimports_without_ocr_and_rejects_unverified_files(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'test.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    store = VehicleAttachmentStore(async_sessionmaker(engine, expire_on_commit=False))
    calls = []

    def parse(name, content):
        calls.append(content)
        return AttachmentParse(status="parsed", lines=(AttachmentLine(kind="work", name="Проверка"),))

    monkeypatch.setattr("zakaz.vehicle_attachment_parse.parse_attachment", parse)
    content = b"order fixture"
    (tmp_path / "scan").write_bytes(content)
    original = dict(vehicle_code="v1", source_id="id1", filename="ЗК42.jpg", path="scan",
                    sha256=hashlib.sha256(content).hexdigest())
    rows = [original, {**original, "vehicle_code": "v2"}, {**original, "source_id": "id2", "sha256": "0" * 64},
            {**original, "source_id": "id3", "path": "../other"},
            {**original, "source_id": "id4", "filename": "Акт.pdf"}]
    rows.extend({**original, **invalid} for invalid in (
        {"vehicle_code": " "}, {"source_id": "x" * 513}, {"vehicle_code": "x" * 101}, {"path": "\t"},
    ))
    rows.append({**original, "vehicle_code": "v3"})
    manifest = tmp_path / "manifest.jsonl"
    manifest.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    try:
        result = await import_manifest(manifest, store)
        assert result == {"added": 3, "parsed": 3, "errors": 6, "other_names": 1}
        assert (await import_manifest(manifest, store))["unchanged"] == 3
        assert calls == [content]
        assert (await store.get("v1", "id1")).content == content
        assert len(await store.search("проверка")) == 3
        assert len(await store.list_for_vehicle("v1")) == 1
    finally:
        await engine.dispose()
