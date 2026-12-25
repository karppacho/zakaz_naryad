import asyncio
from datetime import date
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import select
from test_service import stored_draft

from zakaz.catalog import (
    CatalogItem,
    CatalogSnapshot,
    confirmed_material_defaults,
    enrich_draft,
    save_snapshot,
)
from zakaz.catalog_store import CatalogStore
from zakaz.config import Settings
from zakaz.domain import Draft, MaterialProposal, WorkLine, validate_draft
from zakaz.fill_jobs import FillJobStore
from zakaz.fill_preflight import PLAN, prepare_order, saved_plan, summary_pages
from zakaz.material_aliases import MaterialAlias
from zakaz.service import ConflictError, DraftService, PermissionDenied
from zakaz.storage import AuditEvent, MaterialAliasRow, OilStandardRow, OilVehicleRow

FIRST = MaterialAlias("code1", "Фильтр воздушный ASIN.FA2518", "ASIN.FA2518")
SECOND = MaterialAlias("code2", "Фильтр воздушный FA8888", "FA8888")


def write_catalog(service, targets, digest):
    save_snapshot(CatalogSnapshot(source_sha256=digest, items=[
        CatalogItem(id=f"{digest}:{i}", code=target.code, name=target.name) for i, target in enumerate(targets)
    ]), service.settings.catalog_path)


def draft(code="FA.258", *, performed=True):
    return Draft(works=[WorkLine(name="ТО ДВС", part_codes=[code], performed=performed)],
                 materials=[MaterialProposal(name=f"Материал ({code})", article=code, source_work=0)])


@pytest_asyncio.fixture
async def service(tmp_path):
    settings = Settings(_env_file=None, admin_id=100, initial_worker_ids="200,300", work_suggest_enabled=False,
                        database_url=f"sqlite+aiosqlite:///{tmp_path / 'aliases.db'}",
                        storage_dir=tmp_path / "files", catalog_path=tmp_path / "catalog.json")
    instance = DraftService(settings)
    await instance.initialize()
    try:
        write_catalog(instance, [FIRST, SECOND], "first")
        yield instance
    finally:
        await instance.close()


async def test_alias_survives_restart_and_reimport_and_keeps_paper_code(service):
    _, _, record = await stored_draft(service, content=draft())
    args = (200, record.id, 1, 0)
    saved = await service.remember_material_alias(*args, FIRST)
    assert saved.revision and saved != FIRST
    write_catalog(service, [SECOND, FIRST], "new")
    assert await service.remember_material_alias(*args, FIRST) == saved
    assert await service.remember_material_alias(*args, FIRST, saved.revision) == saved
    async with service.sessions() as session:
        row = await session.get(MaterialAliasRow, "FA258")
        assert row.confirmed_by == 200 and row.confirmed_at and row.catalog_code == FIRST.code
        events = (await session.scalars(select(AuditEvent).where(AuditEvent.action == "material_alias_confirmed"))).all()
        assert len(events) == 1 and events[0].details["revision"] == saved.revision
    other = DraftService(service.settings)
    try:
        assert await other.material_aliases(["FA.258", "fa-258", "not-a-code"]) == {"FA258": saved}
        assert (await other.get_draft(200, record.id)).content.materials[0].article == "FA.258"
    finally:
        await other.close()


async def gearbox_stock(service, filter_card):
    """Include the independent litre requirement when reviewing a filter alias."""
    oil = CatalogItem(id="gear-oil", name="Масло АКПП Rolf Professional Dexron VI")
    materials = CatalogSnapshot(source_sha256="b" * 64, items=[filter_card, oil])
    await CatalogStore(service.sessions).replace("materials", materials, expected_count=2)
    async with service.sessions.begin() as session:
        session.add_all([
            OilVehicleRow(code="1", plate="А123ВС777", model="EXEED LX", gearbox="АКПП",
                          registration_certificate="1234567890"),
            OilStandardRow(model_key="EXEED LX", model="LX", make="EXEED", gearbox="АКПП",
                           gearbox_oil=oil.name, gearbox_litres="7"),
        ])
    return materials


async def test_reopening_309_uses_confirmed_filter_unit_and_entered_quantity_for_review(service):
    work = "Работы по замене масла АКПП"
    target = MaterialAlias("", "Фильтр масляный тонкой очистки АКПП Chery/Exeed - DOUBLE FORCE DFT425CF", "DFT425CF")
    catalog = CatalogStore(service.sessions)
    await catalog.replace("works", CatalogSnapshot(source_sha256="a" * 64, items=[
        CatalogItem(id="w", name=work)]), expected_count=1)
    await gearbox_stock(service, CatalogItem(id="filter", name=target.name))
    raw = Draft(source_number="309", source_date=date(2026, 11, 26), plate="А123ВС777", mileage=10000, total=2500,
                works=[WorkLine(name=work, quantity=1, price=2500, amount=2500, part_codes=["DFT425"])],
                materials=[MaterialProposal(name="Материал (DFT425)", article="DFT425", source_work=0,
                                            source="document; quantity_requires_review")])
    _, _, first = await stored_draft(service, content=raw)
    await service.remember_material_alias(200, first.id, 1, 0, target)
    changed = first.content.model_copy(deep=True)
    changed.materials[0].quantity = Decimal("2")
    await service.replace_draft(200, first.id, 1, changed)
    record = await service.get_draft(200, first.id)
    prepared = await prepare_order(service, record, 200, test_save=True)
    assert not prepared.problems and not prepared.material_question and not prepared.works.pending
    assert not validate_draft(prepared.works.draft)
    line, oil = prepared.plan.materials
    assert (oil.quantity, oil.unit) == (7, "л")
    assert (line.name, line.unit, line.quantity) == (target.name, "шт", 2)
    assert "2\u00a0шт" in "\n".join(summary_pages(prepared.plan, record.content, test_save=True))
    plan = PLAN.dump_python(prepared.plan, mode="json")
    reviewed = await service.review_draft(200, first.id, 2, enqueue_preview=True, test_save=True, prepared_plan=plan)
    assert reviewed.reviewed_version == 2 and reviewed.content.materials[0].unit == "шт"
    assert (await FillJobStore(service.sessions).get(200, first.id, 2)).prepared_plan == plan


async def test_old_317_pads_without_alias_use_piece_norm_in_preflight_and_review(service):
    article = "SP2545"
    pads = CatalogItem(id="pads", name="Колодки тормозные задние Chery/Exeed/Tenet - SANGSIN SP2545",
                       article=article)
    catalog = CatalogStore(service.sessions)
    await catalog.replace("works", CatalogSnapshot(source_sha256="a" * 64, items=[
        CatalogItem(id="w", name="ЗАМЕНА КОЛОДОК ЗАДНИЕ К-Т")]), expected_count=1)
    await catalog.replace("materials", CatalogSnapshot(source_sha256="b" * 64, items=[pads]), expected_count=1)
    raw = Draft(source_number="317", plate="А123ВС777", mileage=10000, total=1200, ocr_engine="openai:test",
                works=[WorkLine(name="замена колодки (SP2545) зад", quantity=1, price=1200, amount=1200,
                                part_codes=[article])],
                materials=[MaterialProposal(name=pads.name, article=article, source_work=0, catalog_id=pads.id,
                                            candidates=[pads.id], unit="шт", source="document; default_quantity_1")])
    _, _, stored = await stored_draft(service, content=raw)
    record = await service.get_draft(200, stored.id)
    assert record.content.materials[0].quantity is None
    assert not await service.material_aliases([article])

    prepared = await prepare_order(service, record, 200, test_save=True)
    assert not prepared.problems and not prepared.material_question and not prepared.works.pending
    line, = prepared.plan.materials
    assert (line.name, line.unit, line.quantity) == (pads.name, "шт", 1)
    assert "1\u00a0шт" in "\n".join(summary_pages(prepared.plan, record.content, test_save=True))
    jobs = FillJobStore(service.sessions)
    assert await jobs.get(200, record.id, record.version, mode="test_save") is None

    plan = PLAN.dump_python(prepared.plan, mode="json")
    reviewed = await service.review_draft(200, record.id, record.version, enqueue_preview=True,
                                          test_save=True, prepared_plan=plan)
    assert reviewed.reviewed_version == record.version
    assert reviewed.content.materials[0].quantity == 1
    job = await jobs.get(200, record.id, record.version, mode="test_save")
    assert job is not None and job.state == "queued" and job.prepared_plan == plan
    fresh_record = await service.get_draft(200, record.id)
    restored_plan = saved_plan(fresh_record, job)
    assert restored_plan is not None
    restored_line, = restored_plan.materials
    assert (restored_line.catalog_article, restored_line.quantity, restored_line.unit) == (article, 1, "шт")
    assert not await service.material_aliases([article])


async def test_old_318_assigns_both_stock_pad_sets_when_preparing_an_order(service):
    rear = CatalogItem(id="rear", name="Колодки тормозные задние Geely Atlas PRO - SP1239")
    front = CatalogItem(id="front", name="Колодки тормозные передние Geely Atlas Pro -  SANGSIN SP2279")
    catalog = CatalogStore(service.sessions)
    await catalog.replace("works", CatalogSnapshot(source_sha256="a" * 64, items=[
        CatalogItem(id="rear-work", name="ЗАМЕНА КОЛОДОК ЗАДНИЕ К-Т"),
        CatalogItem(id="front-work", name="ЗАМЕНА ПЕРЕДНИХ КОЛОДОК К-Т"),
    ]), expected_count=2)
    await catalog.replace("materials", CatalogSnapshot(source_sha256="b" * 64, items=[rear, front]), expected_count=2)
    raw = Draft(source_number="318", plate="А123ВС777", mileage=10000, total=2400, ocr_engine="openai:test",
                works=[
                    WorkLine(name="замена колодки (SP1239)", quantity=1, price=1200, amount=1200, part_codes=["SP1239"]),
                    WorkLine(name="замена колодки (SP2279) X70", quantity=1, price=1200, amount=1200,
                             part_codes=["SP2279"]),
                ], materials=[
                    MaterialProposal(name=rear.name, article="SP1239", source_work=0, catalog_id=rear.id,
                                     unit="шт", source="document; quantity_requires_review"),
                    MaterialProposal(name=front.name, article="SP2279", source_work=1, catalog_id=front.id,
                                     unit="шт", source="document; quantity_requires_review"),
                ])
    _, _, stored = await stored_draft(service, content=raw)
    record = await service.get_draft(200, stored.id)
    assert not await service.material_aliases(["SP1239", "SP2279"])

    prepared = await prepare_order(service, record, 200, test_save=True)

    assert not prepared.problems and not prepared.material_question and not prepared.works.pending
    assert [(line.name, line.catalog_article, line.unit, line.quantity) for line in prepared.plan.materials] == [
        (rear.name, "SP1239", "шт", 1), (front.name, "SP2279", "шт", 1),
    ]
    assert [work.one_c_name for work in prepared.works.draft.works] == [
        "ЗАМЕНА КОЛОДОК ЗАДНИЕ К-Т", "ЗАМЕНА ПЕРЕДНИХ КОЛОДОК К-Т",
    ]


async def test_new_dft425_order_with_prefilled_norm_keeps_alias_through_review(service):
    source_article = "DFT425"
    work = "Работы по замене масла АКПП"
    target = MaterialAlias("", "Фильтр масляный тонкой очистки АКПП Chery/Exeed - DOUBLE FORCE DFT425CF", "DFT425CF")
    materials = await gearbox_stock(service, CatalogItem(id="filter", name=target.name, article=target.article))
    catalog = CatalogStore(service.sessions)
    await catalog.replace("works", CatalogSnapshot(source_sha256="a" * 64, items=[
        CatalogItem(id="w", name=work)]), expected_count=1)
    _, _, previous = await stored_draft(service, content=draft(source_article))
    await service.remember_material_alias(200, previous.id, previous.version, 0, target)

    raw = Draft(source_number="319", source_date=date(2026, 12, 7), plate="А123ВС777", mileage=10000,
                total=2500, ocr_engine="openai:test",
                works=[WorkLine(name=work, quantity=1, price=2500, amount=2500, part_codes=[source_article])])
    aliases = await service.material_aliases([source_article])
    _, _, stored = await stored_draft(service, content=enrich_draft(raw, materials, aliases=aliases))
    record = await service.get_draft(200, stored.id)
    row, oil = record.content.materials
    assert (oil.quantity, oil.unit) == (7, "л")
    assert (row.article, row.name, row.quantity, row.unit) == (source_article, target.name, 1, "шт")
    assert row.quantity_confirmed_for_work is None

    prepared = await prepare_order(service, record, 200, test_save=True)
    assert not prepared.problems and not prepared.material_question and not prepared.works.pending
    line, oil = prepared.plan.materials
    assert (oil.quantity, oil.unit) == (7, "л")
    assert (line.catalog_article, line.quantity, line.unit) == (target.article, 1, "шт")
    assert "1\u00a0шт" in "\n".join(summary_pages(prepared.plan, record.content, test_save=True))
    plan = PLAN.dump_python(prepared.plan, mode="json")
    reviewed = await service.review_draft(200, record.id, record.version, enqueue_preview=True,
                                          test_save=True, prepared_plan=plan)
    assert reviewed.reviewed_version == record.version and reviewed.content.materials[0].quantity == 1
    job = await FillJobStore(service.sessions).get(200, record.id, record.version, mode="test_save")
    assert job is not None and job.state == "queued" and job.prepared_plan == plan


@pytest.mark.parametrize(("name", "confirmed_name", "quantity", "unit", "expected"), [
    ("Масло АКПП", "Масло АКПП", None, None, (None, "л")),
    ("Фильтр АКПП", "Снятый с учёта фильтр", 2, None, (2, None)),
    ("Фильтр АКПП", "Фильтр АКПП", 0, None, (0, "шт")),
    ("Фильтр АКПП", "Фильтр АКПП", 3, "уп", (3, "уп")),
])
def test_confirmed_defaults_respect_stock_identity_and_entered_measures(name, confirmed_name, quantity, unit, expected):
    content = draft("DFT425")
    content.materials[0].quantity = Decimal(quantity) if quantity is not None else None
    content.materials[0].unit = unit
    aliases = {"DFT425": MaterialAlias("", confirmed_name, "DFT425CF")}
    snapshot = CatalogSnapshot(source_sha256="test", items=[CatalogItem(id="item", name=name, article="DFT425CF")])
    resolved = confirmed_material_defaults(content, snapshot, aliases).materials[0]
    assert (resolved.quantity, resolved.unit) == expected
    assert (content.materials[0].quantity, content.materials[0].unit) == (quantity, unit)


async def test_confirmation_checks_owner_role_version_material_and_current_catalog(service):
    _, _, record = await stored_draft(service, content=draft())
    for user in (300, 100, 1):
        with pytest.raises(PermissionDenied):
            await service.remember_material_alias(user, record.id, 1, 0, FIRST)
        with pytest.raises(PermissionDenied):
            await service.forget_material_alias(user, record.id, 1, 0, "revision")
    with pytest.raises(ConflictError):
        await service.remember_material_alias(200, record.id, 2, 0, FIRST)
    with pytest.raises(ValueError):
        await service.remember_material_alias(200, record.id, 1, -1, FIRST)
    _, _, skipped = await stored_draft(service, content=draft(performed=False))
    with pytest.raises(ValueError):
        await service.remember_material_alias(200, skipped.id, 1, 0, FIRST)
    write_catalog(service, [SECOND], "changed")
    with pytest.raises(ConflictError):
        await service.remember_material_alias(200, record.id, 1, 0, FIRST)
    await service.remove_worker(100, 200)
    with pytest.raises(PermissionDenied):
        await service.remember_material_alias(200, record.id, 1, 0, SECOND)
    assert not await service.material_aliases(["FA258"])


async def test_concurrent_first_choices_and_stale_undo_can_never_overwrite(service):
    _, _, a = await stored_draft(service, owner=200, content=draft())
    _, _, b = await stored_draft(service, owner=300, content=draft("FA-258"))
    args_a = (200, a.id, 1, 0)
    args_b = (300, b.id, 1, 0)
    results = await asyncio.gather(service.remember_material_alias(*args_a, FIRST),
                                   service.remember_material_alias(*args_b, SECOND), return_exceptions=True)
    winner, = [r for r in results if isinstance(r, MaterialAlias)]
    assert sum(isinstance(r, ConflictError) for r in results) == 1
    alternate = SECOND if winner.code == FIRST.code else FIRST
    newer = await service.remember_material_alias(*args_a, alternate, winner.revision)
    assert newer.revision != winner.revision
    with pytest.raises(ConflictError):
        await service.forget_material_alias(*args_b, winner.revision)
    with pytest.raises(ConflictError):
        await service.remember_material_alias(*args_b, winner, winner.revision)
    assert await service.material_aliases(["FA258"]) == {"FA258": newer}
    await service.forget_material_alias(*args_a, newer.revision)
    assert not await service.material_aliases(["FA258"])
    with pytest.raises(ConflictError):
        await service.remember_material_alias(*args_b, winner, newer.revision)


async def test_original_confirmation_can_undo_its_article_after_draft_rows_change(service, monkeypatch):
    _, _, record = await stored_draft(service, content=draft())
    old = (200, record.id, 1, 0)
    saved = await service.remember_material_alias(*old, FIRST)
    with monkeypatch.context() as patch:
        def second_session_forbidden(*args):
            pytest.fail("replace_draft must read aliases through the existing transaction")
        patch.setattr(service, "material_aliases", second_session_forbidden)
        await service.replace_draft(200, record.id, 1, draft("NEW123"))
    new = (200, record.id, 2, 0)
    replacement = await service.remember_material_alias(*new, SECOND)
    for forged in ((200, record.id, 1, 1), new):
        with pytest.raises(ConflictError):
            await service.forget_material_alias(*forged, saved.revision)
    _, _, other = await stored_draft(service, owner=300, content=draft())
    with pytest.raises(ConflictError):
        await service.forget_material_alias(300, other.id, 1, 0, saved.revision)
    with pytest.raises(PermissionDenied):
        await service.forget_material_alias(300, record.id, 1, 0, saved.revision)
    await service.forget_material_alias(*old, saved.revision)
    assert await service.material_aliases(["FA258", "NEW123"]) == {"NEW123": replacement}
