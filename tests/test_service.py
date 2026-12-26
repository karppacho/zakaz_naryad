import asyncio
import io
import sys
from datetime import datetime, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
from PIL import Image
from pypdf import PdfWriter
from sqlalchemy import select, update

from zakaz.batch_delivery import _skip_automatic_review
from zakaz.catalog import CatalogItem, CatalogSnapshot
from zakaz.catalog_store import CatalogStore
from zakaz.config import Settings
from zakaz.domain import Draft, MaterialProposal, OrderOilAnswer, WorkLine
from zakaz.oil_store import OilSpec, remember_model_oil
from zakaz.order_preflight_models import DraftWorkChoice, WorkSearchPrompt
from zakaz.service import (
    ConflictError,
    DraftService,
    PermissionDenied,
    ReviewError,
    six_months_later,
)
from zakaz.storage import (
    AuditEvent,
    Batch,
    BatchDeferredDraft,
    DraftRow,
    FillJobRow,
    FleetVehicleRow,
    OilPromptRow,
    OilVehicleRow,
    Page,
    User,
    VehicleOilAnswerRow,
    WorkDecisionRow,
)
from zakaz.work_decisions import work_key


@pytest_asyncio.fixture
async def service(tmp_path):
    settings = Settings(
        _env_file=None,
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'test.db'}",
        storage_dir=tmp_path / "files",
        admin_id=100,
        initial_worker_ids="200,300",
    )
    instance = DraftService(settings)
    await instance.initialize()
    yield instance
    await instance.close()


def image_bytes(color="white"):
    buffer = io.BytesIO()
    Image.new("RGB", (100, 100), color).save(buffer, "JPEG")
    return buffer.getvalue()


def complete_draft():
    return Draft(
        plate="А123ВС002",
        mileage=123456,
        works=[
            WorkLine(
                name="Замена рейки",
                quantity=Decimal("1"),
                price=Decimal("5000"),
                amount=Decimal("5000"),
            )
        ],
        total=Decimal("5000"),
    )


async def stored_draft(service, owner=200, content=None):
    batch = await service.create_batch(owner)
    page = await service.add_page(owner, batch.id, image_bytes(), "../../unsafe.jpg")
    record = await service.save_draft(owner, batch.id, content or complete_draft(), [page.id])
    return batch, page, record


async def store_vehicle_draft(service, draft, attachment):
    if attachment == "photo":
        return await stored_draft(service, content=draft)
    batch = await service.create_batch(200)
    stream = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    writer.write(stream)
    page = await service.add_page(200, batch.id, stream.getvalue(), "order.pdf")
    return batch, page, await service.save_draft(200, batch.id, draft, [page.id])


def openai_draft_with_plate_alternatives(*alternatives):
    return complete_draft().model_copy(update={
        "ocr_engine": "openai:test",
        "plate": "Т503АВ000",
        "plate_raw": "T503AB 000",
        "model": "BELGEE X50",
        "uncertainties": ["Сверьте госномер: " + " или ".join(("Т503АВ000", *alternatives))],
    })


async def add_plate_cards(service, *, fleet=(), oil=()):
    async with service.sessions.begin() as session:
        session.add_all(FleetVehicleRow(code=code, registration=plate, plate=plate, model=model)
                        for code, plate, model in fleet)
        session.add_all(OilVehicleRow(code=code, plate=plate, model=model, gearbox="",
                                     registration_certificate="") for code, plate, model in oil)


@pytest.mark.parametrize(("source_model", "fleet", "oil", "expected_model"), [
    pytest.param("BELGEE X50", [("1", "Т503АВ000", "BELGEE X50")], [], "BELGEE X50", id="fleet"),
    pytest.param("BELGEE X50", [], [("1", "Т503АВ000", "Belgee X50")], "BELGEE X50", id="oil"),
    pytest.param(None, [("1", "Т503АВ000", "BELGEE X50")], [], "BELGEE X50", id="no-photo-model"),
    pytest.param("Geely Atlas", [("9 028", "Т503АВ000", "BELGEE X70")],
                 [("9028", "Т503АВ000", "Belgee X70")], "BELGEE X70", id="both"),
    pytest.param("Geely Atlas", [("1", "Т503АВ000", "BELGEE X70")],
                 [("1", "Т503АВ000", "Geely Atlas")], "BELGEE X70", id="stale-oil-model"),
    pytest.param("Geely Atlas", [("1", "Т503АВ000", "BELGEE X70")],
                 [("2", "Т503АВ000", "Geely Atlas")], "BELGEE X70", id="stale-oil-code"),
])
async def test_save_photo_drops_ocr_v_alternative_for_one_matching_card(service, source_model, fleet, oil,
                                                                      expected_model):
    await add_plate_cards(service, fleet=fleet, oil=oil)
    draft = openai_draft_with_plate_alternatives("Т503АV000").model_copy(update={"model": source_model})
    _, page, record = await stored_draft(service, content=draft)
    expected = draft.model_copy(update={"uncertainties": [], "pages": [page.id], "model": expected_model})
    assert record.version == 1 and record.state == "ready_for_review"
    assert record.content == expected
    assert (await service.get_draft(200, record.id)).content == expected


@pytest.mark.parametrize(("updates", "fleet", "oil"), [
    pytest.param({}, [], [], id="no-card"),
    pytest.param({}, [("1", "Т503АВ000", "")], [], id="no-card-model"),
    pytest.param({}, [("1", "Т503АВ000", "BELGEE X50"), ("2", "Т503АВ000", "BELGEE X70")], [],
                 id="duplicate-fleet-cards"),
    pytest.param({}, [("1", "Т503АВ001", "BELGEE X50")], [], id="different-card-region"),
    pytest.param({"plate_raw": "Т50?АВ000"}, [("1", "Т503АВ000", "BELGEE X50")], [],
                 id="unclear-raw-plate"),
    pytest.param({"plate": None}, [("1", "Т503АВ000", "BELGEE X50")], [], id="missing-selected-plate"),
    pytest.param({"ocr_engine": "manual"}, [("1", "Т503АВ000", "BELGEE X50")], [], id="manual"),
])
async def test_save_photo_keeps_ocr_v_alternative_without_unique_matching_evidence(service, updates, fleet, oil):
    await add_plate_cards(service, fleet=fleet, oil=oil)
    draft = openai_draft_with_plate_alternatives("Т503АV000").model_copy(update=updates)
    _, _, record = await stored_draft(service, content=draft)
    assert record.state == "needs_clarification"
    assert record.content.uncertainties == draft.uncertainties
    assert record.content.plate == draft.plate


async def test_save_photo_removes_only_the_ocr_v_alternative_from_a_mixed_warning(service):
    await add_plate_cards(service, fleet=[("1", "Т503АВ000", "BELGEE X50")])
    draft = openai_draft_with_plate_alternatives("Т503АV000", "Т503АВ001")
    draft.uncertainties.append("Сверьте цену второй позиции.")
    _, _, record = await stored_draft(service, content=draft)
    assert record.state == "needs_clarification"
    assert record.content.uncertainties == [
        "Сверьте госномер: Т503АВ000 или Т503АВ001", "Сверьте цену второй позиции.",
    ]


async def test_save_photo_does_not_apply_fleet_model_with_another_full_plate_candidate(service):
    await add_plate_cards(service, fleet=[("1", "Т503АВ000", "BELGEE X70")])
    draft = openai_draft_with_plate_alternatives("Т503АВ001").model_copy(update={"model": "Geely Atlas"})
    _, _, saved = await stored_draft(service, content=draft)
    assert saved.content.model == "Geely Atlas"
    assert saved.content.uncertainties == draft.uncertainties
    assert saved.state == "needs_clarification"


@pytest.mark.parametrize("attachment", ["photo", "pdf"])
async def test_unique_fleet_model_is_used_on_save_and_manual_plate_edit(service, attachment):
    from zakaz.bot import edit_draft

    await add_plate_cards(service, fleet=[("1", "А123ВС002", "BELGEE X70"), ("2", "Т503АВ000", "BELGEE X50")])
    source = complete_draft().model_copy(update={"model": "Geely Atlas", "plate_raw": "A123BC 002"})
    _, _, created = await store_vehicle_draft(service, source, attachment)
    assert created.state == "ready_for_review"
    assert created.content.model == "BELGEE X70"
    assert created.content.plate_raw == "A123BC 002"
    assert created.content.is_supplier_pdf is (attachment == "pdf")
    assert created.content.works == source.works
    assert created.content.total == source.total
    assert created.content.service_oil_vehicle is None
    event, = await service.audit_events(200, created.id)
    assert event["action"] == "draft_created"
    assert event["details"]["source_model"] == "Geely Atlas"
    assert event["details"]["after"]["model"] == "BELGEE X70"

    edited = edit_draft(created.content, "plate", "T503AB 000")
    saved = await service.replace_draft(200, created.id, created.version, edited)
    assert saved.version == 2 and saved.state == "ready_for_review"
    assert saved.content.plate == "Т503АВ000"
    assert saved.content.plate_raw == "T503AB 000"
    assert saved.content.model == "BELGEE X50"
    assert saved.content.works == source.works
    assert saved.content.is_supplier_pdf is (attachment == "pdf")
    assert saved.content.service_oil_vehicle is None


@pytest.mark.parametrize("mixed", [False, True])
async def test_inventory_source_is_recovered_from_legacy_pdf_attachments(service, mixed):
    batch = await service.create_batch(200)
    stream = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    writer.write(stream)
    pdf = await service.add_page(200, batch.id, stream.getvalue(), "переименован.jpg")
    pages = [pdf.id]
    if mixed:
        photo = await service.add_page(200, batch.id, image_bytes())
        pages.insert(0, photo.id)
    draft = complete_draft()
    draft.materials = [MaterialProposal(name="Фильтр", quantity=1, unit="шт", price=30, amount=30)]
    draft.total += 30
    record = await service.save_draft(200, batch.id, draft, pages)
    assert record.content.is_supplier_pdf and not record.content.stock_materials
    # Simulate a record imported with attachment IDs and no OCR marker.
    raw = record.content.model_dump(mode="json", exclude={"ocr_engine"})
    async with service.sessions.begin() as session:
        await session.execute(update(DraftRow).where(DraftRow.id == record.id).values(content=raw))
    loaded = await service.get_draft(200, record.id)
    assert loaded.content.is_supplier_pdf and loaded.content.materials == draft.materials
    assert (await service.list_drafts(200, batch.id))[0].content == loaded.content
    from zakaz.fill_jobs import FillJobStore
    from zakaz.one_c_worker import OneCReadError
    with pytest.raises(OneCReadError, match="настроить контрагента"):
        await FillJobStore(service.sessions).enqueue(200, record.id, record.version)
    edited = await service.replace_draft(200, record.id, 1, draft)
    assert edited.content.is_supplier_pdf and not edited.content.stock_materials
    assert edited.content.calculated_total == draft.total


async def test_legacy_pdf_marker_on_real_photo_preserves_costs_without_applying_supplier_profile(service):
    from zakaz.one_c_fill import require_fill_profile
    from zakaz.one_c_worker import OneCReadError

    photo = complete_draft()
    photo.source_contractor = 'ООО "УК ДЕМОСЕРВИС"'
    photo.ocr_engine = "pdf:demo_service"
    photo.materials = [MaterialProposal(name="Фильтр", quantity=1, unit="шт", price=30, amount=30)]
    photo.total += 30
    _, _, record = await stored_draft(service, content=photo)
    assert not record.content.is_supplier_pdf
    async with service.sessions.begin() as session:
        await session.execute(update(DraftRow).where(DraftRow.id == record.id)
                              .values(content=photo.model_dump(mode="json")))
    loaded = await service.get_draft(200, record.id)
    assert loaded.content.stock_materials == photo.materials and loaded.content.total == photo.total
    assert loaded.content.source_contractor == photo.source_contractor
    with pytest.raises(OneCReadError, match="настроить контрагента"):
        require_fill_profile(loaded.content)


async def test_pdf_work_edits_keep_separately_priced_parts_and_source_identity(service):
    draft = complete_draft()
    draft.ocr_engine = "pdf:demo_service"
    draft.source_contractor = "Тестовый поставщик"
    draft.materials = [MaterialProposal(name="Масло", quantity=Decimal("4.5"), unit="л",
                                        price=Decimal("20.50"), amount=Decimal("92.25"))]
    draft.total += Decimal("92.25")
    batch = await service.create_batch(200)
    stream = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    writer.write(stream)
    page = await service.add_page(200, batch.id, stream.getvalue(), "order.pdf")
    record = await service.save_draft(200, batch.id, draft, [page.id])
    changed = record.content.model_copy(deep=True)
    changed.works[0].name = "Исправленное название"
    changed.ocr_engine = "manual"
    changed.source_contractor = None
    result = await service.replace_draft(200, record.id, 1, changed)
    assert result.content.works[0].name == "Исправленное название"
    assert result.content.materials == draft.materials
    assert result.content.is_supplier_pdf and result.content.source_contractor == draft.source_contractor
    assert result.content.pages == [page.id]
    assert not any("пересобраны" in note for note in result.content.review_notes)
    with pytest.raises(ValueError, match="не требуют подбора по складу"):
        await service.forget_material_alias(200, record.id, 1, 0, "old-pdf-confirmation")


async def test_access_and_roles_are_separate(service):
    assert await service.get_role(100) == "admin"
    assert await service.get_role(200) == "worker"
    assert await service.get_role(999) is None
    for user in [100, 999]:
        with pytest.raises(PermissionDenied):
            await service.create_batch(user)
    with pytest.raises(PermissionDenied):
        await service.add_worker(200, 400)
    with pytest.raises(ValueError, match="не совмещаются"):
        await service.add_worker(100, 100)
    await service.add_worker(100, 400)
    assert await service.get_role(400) == "worker"


@pytest.mark.parametrize("initial_workers", ["", "200"])
async def test_offline_schema_initialization_does_not_consume_role_bootstrap(
    tmp_path, initial_workers
):
    database_url = f"sqlite+aiosqlite:///{tmp_path / 'bootstrap.db'}"
    common = {"_env_file": None, "database_url": database_url, "storage_dir": tmp_path / "files"}
    offline = DraftService(Settings(**common, initial_worker_ids=initial_workers))
    try:
        await offline.initialize()
        assert await offline.get_role(200) is None
    finally:
        await offline.close()
    configured = DraftService(Settings(**common, admin_id=100, initial_worker_ids="200"))
    try:
        await configured.initialize()
        assert await configured.get_role(100) == "admin"
        assert await configured.get_role(200) == "worker"
        await configured.remove_worker(100, 200)
        await configured.initialize()
        assert await configured.get_role(200) is None
    finally:
        await configured.close()


@pytest_asyncio.fixture
async def test_service(tmp_path):
    settings = Settings(
        _env_file=None,
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'worker-only.db'}",
        storage_dir=tmp_path / "files",
        test_mode=True,
        initial_worker_ids="10001",
    )
    instance = DraftService(settings)
    await instance.initialize()
    yield instance
    await instance.close()


async def test_explicit_test_mode_bootstraps_worker_without_fabricated_admin(test_service):
    assert await test_service.get_role(10001) == "worker"
    await test_service.create_batch(10001)
    async with test_service.sessions() as session:
        users = list(await session.scalars(select(User)))
        assert [(user.telegram_id, user.role) for user in users] == [(10001, "worker")]
    with pytest.raises(PermissionDenied):
        await test_service.add_worker(10001, 300)


async def test_finishing_test_replaces_role_pauses_batches_and_audits_once(test_service):
    batch, _, draft = await stored_draft(test_service, owner=10001)
    await test_service.finish_test(10001)
    assert await test_service.get_role(10001) == "admin"
    with pytest.raises(PermissionDenied):
        await test_service.get_draft(10001, draft.id)
    with pytest.raises(PermissionDenied):
        await test_service.create_batch(10001)
    await test_service.add_worker(10001, 300)
    assert await test_service.get_role(300) == "worker"
    await test_service.finish_test(10001)
    async with test_service.sessions() as session:
        assert (await session.get(Batch, batch.id)).state == "paused_access_revoked"
        events = list(
            await session.scalars(
                select(AuditEvent).where(AuditEvent.action == "test_worker_promoted_admin")
            )
        )
        assert len(events) == 1
        assert events[0].actor_type == "system"
        assert events[0].details["before"]["role"] == "worker"
        assert events[0].details["after"]["role"] == "admin"
    restarted = DraftService(test_service.settings)
    try:
        await restarted.initialize()
        assert await restarted.get_role(10001) == "admin"
        with pytest.raises(PermissionDenied):
            await restarted.list_batches(10001)
    finally:
        await restarted.close()


async def test_finish_test_disabled_in_regular_configuration(service):
    with pytest.raises(PermissionDenied):
        await service.finish_test(200)
    assert await service.get_role(200) == "worker"


async def test_finish_test_only_accepts_the_configured_sole_worker(test_service):
    with pytest.raises(PermissionDenied):
        await test_service.finish_test(300)
    assert await test_service.get_role(10001) == "worker"
    test_service.settings.initial_worker_ids = "10001,300"
    with pytest.raises(PermissionDenied):
        await test_service.finish_test(10001)
    assert await test_service.get_role(10001) == "worker"


async def test_finish_test_does_not_replace_an_existing_admin(tmp_path):
    settings = Settings(
        _env_file=None,
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'existing-admin.db'}",
        storage_dir=tmp_path / "files",
        admin_id=100,
        test_mode=True,
        initial_worker_ids="10001",
    )
    service = DraftService(settings)
    try:
        await service.initialize()
        with pytest.raises(ConflictError, match="уже назначен"):
            await service.finish_test(10001)
        assert await service.get_role(100) == "admin"
        assert await service.get_role(10001) == "worker"
    finally:
        await service.close()


async def test_finish_test_rejects_inactive_test_identity(test_service):
    async with test_service.sessions.begin() as session:
        await session.execute(
            update(User).where(User.telegram_id == 10001).values(active=False)
        )
    with pytest.raises(ValueError, match="Активный"):
        await test_service.finish_test(10001)
    assert await test_service.get_role(10001) is None


async def test_revocation_is_immediate_and_survives_bootstrap(service):
    batch, _, record = await stored_draft(service)
    await service.remove_worker(100, 200)
    assert await service.get_role(200) is None
    with pytest.raises(PermissionDenied):
        await service.get_draft(200, record.id)
    with pytest.raises(PermissionDenied):
        await service.list_pages(200, batch.id)
    with pytest.raises(PermissionDenied):
        await service.replace_draft(200, record.id, 1, complete_draft())
    await service.initialize()
    assert await service.get_role(200) is None
    # Other currently authorized employees can still read the repair record.
    assert (await service.get_draft(300, record.id)).id == record.id
    async with service.sessions() as session:
        from zakaz.storage import Batch

        row = await session.get(Batch, batch.id)
        assert row.state == "paused_access_revoked"


async def test_duplicate_photo_reuse_does_not_disclose_other_batches(service):
    first = await service.create_batch(200)
    page = await service.add_page(200, first.id, image_bytes(), "a.jpg")
    duplicate = await service.add_page(200, first.id, image_bytes(), "b.jpg")
    assert duplicate.id == page.id
    assert duplicate.duplicate
    assert len(await service.list_pages(200, first.id)) == 1
    second = await service.create_batch(300)
    separate = await service.add_page(300, second.id, image_bytes(), "a.jpg")
    assert separate.id != page.id
    assert not separate.duplicate
    with pytest.raises(PermissionDenied):
        await service.list_pages(300, first.id)


async def test_unsafe_input_and_filename(service):
    batch = await service.create_batch(200)
    with pytest.raises(ValueError):
        await service.add_page(200, batch.id, b"not an image", "looks-valid.jpg")
    page = await service.add_page(200, batch.id, image_bytes(), "../../outside.jpg")
    assert page.path.is_relative_to(service.root)
    assert "outside" not in str(page.path)
    if sys.platform != "win32":  # Windows uses ACLs instead of POSIX permission bits.
        assert page.path.stat().st_mode & 0o777 == 0o600


async def test_review_tracks_version_and_changes_invalidate_review(service):
    _, _, record = await stored_draft(service)
    reviewed = await service.review_draft(300, record.id, 1)
    assert reviewed.state == "reviewed_locally"
    assert reviewed.reviewed_version == 1
    # Repeated button click does not duplicate the review audit event.
    await service.review_draft(300, record.id, 1)
    reviewed_events = [
        e
        for e in await service.audit_events(200, record.id)
        if e["action"] == "draft_reviewed_locally"
    ]
    assert len(reviewed_events) == 1
    assert reviewed_events[0]["details"]["one_c_written"] is False
    changed = complete_draft().model_copy(update={"mileage": 123457})
    updated = await service.replace_draft(200, record.id, 1, changed)
    assert updated.version == updated.content.version == 2
    assert updated.reviewed_version is None
    with pytest.raises(ConflictError):
        await service.review_draft(200, record.id, 1)
    events = await service.audit_events(200, record.id)
    last = events[-1]
    assert last["details"]["before"]["mileage"] == 123456
    assert last["details"]["after"]["mileage"] == 123457


async def test_two_employees_cannot_silently_overwrite(service):
    _, _, record = await stored_draft(service)
    first = complete_draft().model_copy(update={"mileage": 200001})
    second = complete_draft().model_copy(update={"mileage": 200002})
    results = await asyncio.gather(
        service.replace_draft(200, record.id, 1, first),
        service.replace_draft(300, record.id, 1, second),
        return_exceptions=True,
    )
    assert sum(isinstance(result, ConflictError) for result in results) == 1
    current = await service.get_draft(200, record.id)
    assert current.version == 2
    assert current.content.mileage in [200001, 200002]


async def test_unknown_mileage_cannot_be_reviewed(service):
    _, _, record = await stored_draft(
        service, content=complete_draft().model_copy(update={"mileage": None})
    )
    assert record.state == "needs_clarification"
    with pytest.raises(ReviewError, match="пробег"):
        await service.review_draft(200, record.id, 1)


async def test_restart_preserves_drafts_and_recovers_interrupted_processing(service):
    batch, page, record = await stored_draft(service)
    await service.set_batch_state(200, batch.id, "processing")
    await service.set_page_state(200, page.id, "processing")
    restarted = DraftService(service.settings)
    try:
        await restarted.initialize()
        assert (await restarted.get_batch(200, batch.id)).state == "processing"
        assert (await restarted.list_pages(200, batch.id))[0].state == "processing"
        await restarted.initialize(recover_interrupted=True)
        assert (await restarted.get_batch(200, batch.id)).state == "interrupted"
        assert (await restarted.list_pages(200, batch.id))[0].state == "pending"
        assert (await restarted.get_draft(200, record.id)).content.mileage == 123456
    finally:
        await restarted.close()


async def test_bot_start_revises_saved_ocr_v_alternative_once(service):
    draft = openai_draft_with_plate_alternatives("Т503АV000")
    _, _, record = await stored_draft(service, content=draft)
    assert record.version == 1 and record.state == "needs_clarification"
    assert record.content.uncertainties == draft.uncertainties
    await add_plate_cards(service, fleet=[("1", "Т503АВ000", "BELGEE X50")])

    expected = record.content.model_copy(update={"version": 2, "uncertainties": []})
    await service.initialize(recover_interrupted=True)
    loaded = await service.get_draft(200, record.id)
    assert loaded.version == 2 and loaded.state == "ready_for_review"
    assert loaded.content == expected
    await service.initialize(recover_interrupted=True)
    assert (await service.get_draft(200, record.id)).content == expected
    events = await service.audit_events(200, record.id)
    changes = [event for event in events if event["action"] == "draft_changed"]
    assert len(changes) == 1
    assert changes[0]["details"]["before"]["uncertainties"] == draft.uncertainties
    assert changes[0]["details"]["after"]["uncertainties"] == []


async def test_bot_start_retries_pending_oil_for_a_single_dated_engine_service(service):
    name = "Масло моторное Sintec Platinum 7000 SAE 5W-40"
    gearbox = "Масло трансмиссионное Rolf DCT"
    await CatalogStore(service.sessions).replace(
        "materials", CatalogSnapshot(source_sha256="c" * 64, items=[
            CatalogItem(id="engine-bulk", name=name, article="ENGINE-BULK"),
            CatalogItem(id="gearbox-bulk", name=gearbox, article="GEARBOX-BULK"),
        ]), expected_count=2,
    )
    async with service.sessions.begin() as session:
        session.add(OilVehicleRow(code="1", plate="А123ВС002", model="EXEED LX", gearbox="АКПП",
                                  registration_certificate=""))

    source = complete_draft().model_copy(update={
        "model": "EXEED LX", "ocr_engine": "openai:test",
        "source_date": datetime.now(ZoneInfo("Europe/Moscow")).date(),
    })
    source.works[0].name = "ТО ДВС"
    async with service.sessions.begin() as session:
        assert await remember_model_oil(session, source, "gearbox", OilSpec(gearbox, Decimal(7)))
    records = {}
    labels = ("open", "conflict", "deferred", "cancelled", "both_oils", "confirmed")
    for message_id, label in enumerate(labels, 1):
        draft = source.model_copy(deep=True)
        draft.source_number = str(message_id)
        if label == "conflict":
            draft.materials = [MaterialProposal(name=name, quantity=7, unit="л", source="photo_oil",
                                                photo_oil_kind="engine")]
        if label == "both_oils":
            draft.works.append(WorkLine(name="ТО АКПП", quantity=1, price=1, amount=1))
            draft.total += 1
        batch, _, record = await stored_draft(service, content=draft)
        assert record.content.service_oil_pending == ["engine"]
        async with service.sessions.begin() as session:
            session.add(OilPromptRow(owner_id=200, message_id=message_id, draft_id=record.id,
                                    version=1, kind="engine"))
            if label == "deferred":
                session.add(BatchDeferredDraft(batch_id=batch.id, draft_id=record.id, message_id=message_id,
                                               callback_data="skip"))
            if label == "cancelled":
                (await session.get(Batch, batch.id)).state = "cancelled"
            if label == "confirmed":
                # Preserve a previously confirmed order volume still awaiting a usable stock card.
                record.content.service_oil_answers["engine"] = OrderOilAnswer(
                    name=name, litres=Decimal(6), source_date=draft.source_date, vehicle_scope="old-scope",
                )
                (await session.get(DraftRow, record.id)).content = record.content.model_dump(mode="json")
        records[label] = record

    async with service.sessions.begin() as session:
        assert await remember_model_oil(session, records["open"].content, "engine", OilSpec(name, Decimal(5)))

    await service.initialize(recover_interrupted=True)
    await service.initialize(recover_interrupted=True)
    active = await service.get_draft(200, records["open"].id)
    assert active.version == 2 and active.state == "ready_for_review"
    assert active.content.service_oil_pending == []
    oil, = active.content.materials
    assert (oil.name, oil.quantity, oil.catalog_id, oil.article) == (name, 5, "engine-bulk", "ENGINE-BULK")
    changes = [event for event in await service.audit_events(200, active.id) if event["action"] == "draft_changed"]
    change, = changes
    assert change["details"]["reason"] == "engine_oil_order_norm"
    async with service.sessions() as session:
        assert not (await session.scalars(select(FillJobRow))).all()
        assert await session.get(OilPromptRow, (200, 1)) is None
        deferred = records["deferred"]
        assert (await session.get(DraftRow, deferred.id)).version == 2
        assert await session.scalar(select(_skip_automatic_review(deferred.batch_id, 200, deferred.id, 2)))
        for label in ("conflict", "cancelled", "confirmed"):
            row = await session.get(DraftRow, records[label].id)
            assert row.version == 1 and row.source_draft() == records[label].content
            assert await session.get(OilPromptRow, (200, labels.index(label) + 1)) is not None
    mixed = await service.get_draft(200, records["both_oils"].id)
    assert mixed.version == 2 and mixed.content.service_oil_pending == []
    assert mixed.content.materials == [oil, records["both_oils"].content.materials[0]]
    await service.review_draft(200, mixed.id, mixed.version)


async def test_bot_start_refreshes_open_drafts_from_fleet_once(service):
    plate = "Р506УМ000"
    source = complete_draft().model_copy(update={"plate": plate, "plate_raw": plate, "model": "Geely Atlas"})
    source.works[0].name = "ТО ДВС"
    source.materials = [MaterialProposal(name="Фильтр", article="FA2966", quantity=1, unit="шт")]
    records = {}
    for label in ("photo", "stale_conflict", "pdf", "archived", "submitted"):
        attachment = "pdf" if label == "pdf" else "photo"
        original = source.model_copy(update={"materials": []}) if attachment == "pdf" else source
        batch, _, record = await store_vehicle_draft(service, original, attachment)
        async with service.sessions.begin() as session:
            row = await session.get(DraftRow, record.id)
            if label == "archived":
                (await session.get(Batch, batch.id)).state = "archived"
            if label == "submitted":
                now = datetime.now(timezone.utc)
                session.add(FillJobRow(owner_id=200, draft_id=record.id, version=1, state="uncertain", attempt=1,
                                       detail="Сверьте запись в 1С", pending_notice=False, queued_at=now,
                                       updated_at=now, prepared_plan={"original": True}))
            if label in {"photo", "stale_conflict"}:
                prior = row.source_draft()
                if label == "stale_conflict":
                    prior.model = "BELGEE X70"
                    prior.service_oil_vehicle = (plate, "", "BELGEE X70")
                prior.service_oil_card_model = "BELGEE X70"
                row.content = prior.model_dump(mode="json")
                row.state = "needs_clarification"
            records[label] = (record.id, row.content)

    await add_plate_cards(service, fleet=[("9 028", plate, "BELGEE X70")])
    async with service.sessions.begin() as session:
        session.add(VehicleOilAnswerRow(vehicle_key="card:9028", kind="engine", name="Моторное масло", litres="6",
                                        plate=plate, card="9028", model_key="BELGEE X70"))

    await service.initialize(recover_interrupted=True)
    await service.initialize(recover_interrupted=True)
    for label in ("photo", "stale_conflict", "pdf"):
        draft_id, before = records[label]
        loaded = await service.get_draft(200, draft_id)
        assert loaded.version == 2 and loaded.state == "ready_for_review"
        assert loaded.content.model == "BELGEE X70"
        assert loaded.content.service_oil_card_model is None
        assert loaded.content.service_oil_pending == []
        assert loaded.content.works == source.works and loaded.content.total == source.total
        if label == "pdf":
            assert loaded.content.materials == []
        else:
            assert loaded.content.materials[0] == source.materials[0]
            assert [(row.name, row.quantity) for row in loaded.content.materials[1:]] == [("Моторное масло", 6)]
        changes = [event for event in await service.audit_events(200, draft_id) if event["action"] == "draft_changed"]
        change, = changes
        assert change["details"]["before"] == before
        assert change["details"]["after"] == loaded.content.model_dump(mode="json")

    async with service.sessions() as session:
        for label in ("archived", "submitted"):
            draft_id, before = records[label]
            row = await session.get(DraftRow, draft_id)
            assert row.version == 1 and row.content == before
        job = (await session.scalars(select(FillJobRow))).one()
        assert (job.state, job.version, job.prepared_plan) == ("uncertain", 1, {"original": True})


async def test_bot_start_revises_only_unsubmitted_photo_drafts_with_engine_notes(service, caplog):
    warning = ("В строке ТО ДВС trailing «5050» после (FA2517) читается, "
               "но неясно, является ли это отдельным артикулом или частью записи.")
    plate_warning = "Сверьте госномер"
    snapshots = {}
    for label, owner, note in (
        ("active", 200, "5050"), ("other_worker", 300, "7777"), ("queued", 200, "5050"),
        ("reviewed", 200, "5050"), ("archived", 200, "5050"), ("pdf", 200, "5050"),
        ("conflicting", 300, "5050"),
    ):
        batch, page, record = await stored_draft(service, owner)
        previous = record.content.model_copy(deep=True)
        previous.works[0].name = f"ТО ДВС (FA2517){note}"
        previous.works[0].part_codes = ["FA2517", note]
        previous.materials = [
            MaterialProposal(name="Фильтр", article="FA2517", quantity=1, unit="шт", source_work=0),
            MaterialProposal(name=f"Материал ({note})", article=note, quantity=1, unit="шт",
                             source_work=0, source="document; default_quantity_1"),
        ]
        if label in {"active", "conflicting"}:
            previous.works[0].one_c_name = "ТО ДВС"
            previous.works[0].work_decision_revision = "original-revision"
        if label == "active":
            previous.uncertainties = [warning, plate_warning]
        snapshots[label] = (record.id, previous.model_dump(mode="json"))
        async with service.sessions.begin() as session:
            row = await session.get(DraftRow, record.id)
            row.content = snapshots[label][1]
            row.state = "needs_clarification"
            if label in {"active", "conflicting"}:
                session.add(WorkDecisionRow(owner_id=owner, page_sha256=page.sha256,
                                            work_sha256=work_key(previous.works[0]), canonical_name="ТО ДВС",
                                            included=False, revision="original-revision"))
            if label == "active":
                session.add(DraftWorkChoice(draft_id=record.id, version=1, line_index=0,
                                            catalog_sha="a" * 64, catalog_id="work:1", name="ТО ДВС", code=""))
                session.add(OilPromptRow(owner_id=owner, message_id=1, draft_id=record.id, version=1, kind="engine"))
                session.add(WorkSearchPrompt(draft_id=record.id, owner_id=owner, message_id=2, token="old"))
            elif label == "queued":
                now = datetime.now(timezone.utc)
                session.add(FillJobRow(owner_id=owner, draft_id=record.id, version=1, state="queued", attempt=1,
                                       detail="", pending_notice=False, queued_at=now, updated_at=now,
                                       prepared_plan={"original": True}))
            elif label == "reviewed":
                row.state = "reviewed_locally"
                row.reviewed_version = 1
            elif label == "archived":
                (await session.get(Batch, batch.id)).state = "archived"
            elif label == "pdf":
                (await session.get(Page, page.id)).media_type = "application/pdf"
            elif label == "conflicting":
                normalized = previous.works[0].model_copy(update={"part_codes": ["FA2517"]})
                session.add(WorkDecisionRow(owner_id=owner, page_sha256=page.sha256,
                                            work_sha256=work_key(normalized), canonical_name="Другое ТО",
                                            included=True, revision="different-revision"))

    active_id, before = snapshots["active"]
    worker_id, _ = snapshots["other_worker"]
    await service.initialize()
    assert (await service.get_draft(200, active_id)).version == 1

    await service.initialize(recover_interrupted=True)
    active = await service.get_draft(200, active_id)
    assert active.version == 2 and active.state == "needs_clarification"
    assert active.content.uncertainties == [plate_warning]
    assert active.content.works[0].name == before["works"][0]["name"]
    assert active.content.works[0].part_codes == ["FA2517"]
    assert active.content.works[0].one_c_name == "ТО ДВС"
    assert active.content.works[0].work_decision_revision == "original-revision"
    assert [row.article for row in active.content.materials] == ["FA2517"]
    worker = await service.get_draft(300, worker_id)
    assert worker.version == 2 and worker.state == "ready_for_review"
    assert [row.article for row in worker.content.materials] == ["FA2517"]
    with pytest.raises(ConflictError):
        await service.review_draft(200, active_id, 1, enqueue_preview=True)

    await service.initialize(recover_interrupted=True)
    async with service.sessions() as session:
        for label in ("queued", "reviewed", "archived", "pdf", "conflicting"):
            draft_id, snapshot = snapshots[label]
            current = await session.get(DraftRow, draft_id)
            assert current.version == 1 and current.content == snapshot
        assert (await session.get(DraftRow, active_id)).version == 2
        job = (await session.scalars(select(FillJobRow))).one()
        assert job.state == "queued" and job.version == 1 and job.prepared_plan == {"original": True}
        choices = (await session.scalars(select(DraftWorkChoice).where(DraftWorkChoice.draft_id == active_id))).all()
        assert sorted((c.version, c.line_index, c.catalog_id) for c in choices) == [(1, 0, "work:1"), (2, 0, "work:1")]
        decisions = (await session.scalars(select(WorkDecisionRow).where(WorkDecisionRow.owner_id == 200))).all()
        assert {rule.work_sha256 for rule in decisions} == {
            work_key(Draft.model_validate(before).works[0]), work_key(active.content.works[0]),
        }
        assert await session.get(OilPromptRow, (200, 1)) is None
        assert await session.get(WorkSearchPrompt, active_id) is None
    assert f"draft {snapshots['conflicting'][0]}: conflicting work decisions" in caplog.text
    changed = [event for event in await service.audit_events(200, active_id) if event["action"] == "draft_changed"]
    assert len(changed) == 1 and changed[0]["details"]["before"] == before


async def test_calendar_retention_deletes_files_but_keeps_history(service):
    assert six_months_later(datetime(2026, 8, 31, tzinfo=timezone.utc)) == datetime(
        2027, 2, 28, tzinfo=timezone.utc
    )
    batch, page, record = await stored_draft(service)
    expired = datetime(2026, 1, 1, tzinfo=timezone.utc)
    async with service.sessions.begin() as session:
        await session.execute(update(Page).where(Page.id == page.id).values(expires_at=expired))
    stats = await service.cleanup_expired(datetime(2026, 1, 2, tzinfo=timezone.utc))
    assert stats == {"deleted": 1, "failed": 0}
    assert not page.path.exists()
    assert (await service.list_pages(200, batch.id))[0].path is None
    assert (await service.get_draft(200, record.id)).id == record.id
    assert await service.audit_events(200, record.id)
    assert await service.cleanup_expired() == {"deleted": 0, "failed": 0}


async def test_cleanup_refuses_paths_outside_storage(service, tmp_path):
    _, page, _ = await stored_draft(service)
    outside = tmp_path / "keep.txt"
    outside.write_text("keep")
    async with service.sessions.begin() as session:
        await session.execute(
            update(Page)
            .where(Page.id == page.id)
            .values(
                expires_at=datetime(2020, 1, 1, tzinfo=timezone.utc),
                relative_path="../keep.txt",
            )
        )
    assert await service.cleanup_expired() == {"deleted": 0, "failed": 1}
    assert outside.read_text() == "keep"


async def test_page_cannot_be_saved_twice_or_taken_from_other_batch(service):
    batch, page, _ = await stored_draft(service)
    with pytest.raises(ConflictError):
        await service.save_draft(200, batch.id, complete_draft(), [page.id])
    another = await service.create_batch(200)
    with pytest.raises(ValueError, match="не принадлежит"):
        await service.save_draft(200, another.id, complete_draft(), [page.id])
    async with service.sessions() as session:
        assert len(list(await session.scalars(select(Page)))) == 1


async def test_changing_work_rebuilds_materials_without_stale_plugs(service):
    original = complete_draft()
    original.works[0].name = "Замена свечей (LDK7RAIU)"
    original.works[0].part_codes = ["LDK7RAIU"]
    original.materials = [
        MaterialProposal(
            name="Свечи",
            article="LDK7RAIU",
            quantity=Decimal("4"),
            unit="шт",
            source_work=0,
        )
    ]
    _, _, record = await stored_draft(service, content=original)
    changed = original.model_copy(deep=True)
    changed.ocr_engine = "pdf:demo_service"  # An edit cannot change the original photo's stock handling.
    changed.works[0].name = "Замена ремня (6PK1810)"
    changed.works[0].part_codes = ["6PK1810"]
    updated = await service.replace_draft(200, record.id, 1, changed)
    assert updated.content.ocr_engine == original.ocr_engine
    assert [row.article for row in updated.content.materials] == ["6PK1810"]
    assert updated.content.materials[0].quantity == Decimal("1")
    assert updated.content.materials[0].unit == "шт"
    assert any("материалы пересобраны" in note for note in updated.content.review_notes)
    # A subsequent material-only correction preserves the manual quantity.
    corrected = updated.content.model_copy(deep=True)
    corrected.materials[0].quantity = Decimal("1")
    corrected.materials[0].unit = "шт"
    saved = await service.replace_draft(200, record.id, 2, corrected)
    assert saved.content.materials[0].quantity == Decimal("1")
    removed = saved.content.model_copy(deep=True)
    removed.works[0].performed = False
    final = await service.replace_draft(200, record.id, 3, removed)
    assert final.content.materials == []


async def test_independent_material_survives_work_edit_and_obsolete_kit_is_removed(service):
    draft = complete_draft()
    independent = MaterialProposal(name="Фильтр", article="FA12", quantity=2, unit="шт")
    draft.materials = [
        independent,
        MaterialProposal(name="Комплект ТО ДВС: требуется история 1С", source="history_required:ДВС"),
    ]
    _, _, record = await stored_draft(service, content=draft)
    edited = record.content.model_copy(deep=True)
    edited.works[0].name = "Ремонт ремня"
    edited.works[0].part_codes = ["6PK1810"]
    updated = await service.replace_draft(200, record.id, record.version, edited)
    assert updated.content.materials[0] == independent
    assert [row.article for row in updated.content.materials] == ["FA12", "6PK1810"]


async def test_financial_work_corrections_preserve_reviewed_material_quantities(service):
    original = complete_draft()
    original.works[0].name = "Замена ремня (6PK1810)"
    original.works[0].part_codes = ["6PK1810"]
    original.materials = [
        MaterialProposal(
            name="Ремень",
            article="6PK1810",
            quantity=Decimal("1"),
            unit="шт",
            source_work=0,
        )
    ]
    _, _, record = await stored_draft(service, content=original)
    changed = original.model_copy(deep=True)
    changed.works[0].price = Decimal("6000")
    changed.works[0].quantity = Decimal("2")
    changed.works[0].amount = Decimal("12000")
    changed.total = Decimal("12000")
    updated = await service.replace_draft(200, record.id, 1, changed)
    assert updated.content.materials == original.materials
    assert updated.content.materials[0].quantity == Decimal("1")
    assert not any("материалы пересобраны" in note for note in updated.content.review_notes)


async def test_excluding_a_different_work_preserves_the_reviewed_quantity_price_and_amount_of_a_part(service):
    draft = complete_draft()
    draft.works[0].part_codes = ["OIL-1"]
    draft.works.append(WorkLine(name="Замена крышки", quantity=1, price=6000, amount=6000))
    material = MaterialProposal(name="Масло", article="OIL-1", quantity=Decimal("4.5"), unit="л",
                                source_work=0, price=200, amount=900)
    draft.materials = [material]
    draft.total += 6900
    _, _, original = await stored_draft(service, content=draft)
    edited = original.content.model_copy(deep=True)
    edited.works[1].performed = False
    updated = await service.replace_draft(200, original.id, original.version, edited)
    assert updated.content.materials == [material]
    assert updated.content.total == 11900 and updated.content.payable_total == 5900
