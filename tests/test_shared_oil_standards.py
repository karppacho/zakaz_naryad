"""Share confirmed maintenance oil only across the matching vehicle configuration."""

import json
from datetime import date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select
from test_oil_clarification import (  # noqa: F401
    engine_choice,
    maintenance,
    oil_button,
    oil_chat,
    question,
    volume_question,
)
from test_service import stored_draft

from zakaz.catalog import CatalogItem, CatalogSnapshot
from zakaz.catalog_store import CatalogStore
from zakaz.domain import MaterialProposal
from zakaz.fill_preflight import require_current_oils
from zakaz.fleet_store import HistoryStore
from zakaz.oil_store import (
    OilSpec,
    oil_confirmation_context,
    oil_standard_confirmation_key,
    oil_standard_date_key,
    order_oil_options,
    order_oil_scope,
    remember_model_oil,
    remember_oil,
    remember_stock_oil,
)
from zakaz.one_c_search import FleetVehicle
from zakaz.one_c_worker import OneCReadError
from zakaz.service_oils import apply_oil_answer, apply_service_oils, pending_oils
from zakaz.storage import FleetVehicleRow, OilStandardRow, OilVehicleRow, ServiceMeta

SOURCE = "А123ВС797"
MATCH = "А124ВС797"
MANUAL = "А125ВС797"
UNKNOWN = "А126ВС797"
OTHER_MODEL = "А127ВС797"
OTHER_MAKE = "А128ВС797"
MODEL = "EXEED LX"
ENGINE = "Масло моторное Sintec Platinum 7000 SAE 5W-40"
OLD_ENGINE = "Масло моторное Sintec Platinum 7000 SAE 5W-30"
GEARBOX = "Масло трансмиссионное Rolf DCT"


@pytest.mark.parametrize("case", [
    "no-link", "different-certificate", "same-rules", "different-litres", "missing-rule",
    "other-make", "manual-on-form", "newer-rule", "ambiguous-stock", "different-product",
    "cvt-on-form", "robot-on-form", "stale-gearbox",
])
async def test_order_uses_model_standard_without_learning_a_gearbox(oil_chat, case):  # noqa: F811
    _, service, _, _, _ = oil_chat
    model = "Example Model 8"
    unit = {"manual-on-form": "МКПП", "cvt-on-form": "вариатора", "robot-on-form": "DSG"}.get(case, "КПП")
    draft = maintenance(f"ТО ДВС и {unit}").model_copy(update={
        "plate": UNKNOWN, "model": model, "source_number": "101", "source_date": date(2026, 12, 12),
        "ocr_engine": "openai:test",
    })
    items = [CatalogItem(id="e", name=ENGINE), CatalogItem(id="g", name=GEARBOX)]
    if case == "ambiguous-stock":
        items.append(CatalogItem(id="g2", name=GEARBOX))
    if case == "different-product":
        items.append(CatalogItem(id="g2", name="Масло АКПП Rolf Dexron VI"))
    catalog = CatalogSnapshot(source_sha256="b" * 64, items=items)
    await CatalogStore(service.sessions).replace("materials", catalog, expected_count=len(items))
    await HistoryStore(service.sessions).replace_current_fleet(
        (FleetVehicle("1", UNKNOWN, model, "1234567890"),), started_at=datetime.now(ZoneInfo("Europe/Moscow")),
    )
    async with service.sessions.begin() as session:
        if case in {"different-certificate", "stale-gearbox"}:
            session.add(OilVehicleRow(code="1", plate=UNKNOWN, registration_certificate="2234567890",
                                      model=model, gearbox="АКПП" if case == "stale-gearbox" else ""))
        key = "Other Model 8" if case == "other-make" else model
        session.add(OilStandardRow(model_key=key, make=key.split()[0], model="Model 8", gearbox="АКПП",
                                   engine_oil=ENGINE, engine_litres="6", gearbox_oil=GEARBOX, gearbox_litres="7"))
        session.add(ServiceMeta(key=oil_standard_date_key(key, "АКПП", "engine"), value="2026-12-04"))
        session.add(ServiceMeta(key=oil_standard_confirmation_key(key, "АКПП", "engine"), value=json.dumps({
            "source": "owner_confirmed", "name": ENGINE, "litres": "6", "catalog_id": "old",
            "repair_date": "2026-12-04", "confirmed_at": "2026-12-04T12:00:00+00:00",
        })))
        if case == "newer-rule":
            session.add(ServiceMeta(key=oil_standard_date_key(key, "АКПП", "gearbox"), value="2026-12-13"))
        if case in {"missing-rule", "same-rules", "different-litres", "different-product"}:
            session.add(OilVehicleRow(code="2", plate=MATCH, registration_certificate="1234567891",
                                      model=model, gearbox="МКПП"))
            if case != "missing-rule":
                session.add(OilStandardRow(
                    model_key=model, make="Example", model="Model 8", gearbox="МКПП",
                    engine_oil=ENGINE, engine_litres="6",
                    gearbox_oil=items[-1].name if case == "different-product" else GEARBOX,
                    gearbox_litres="5" if case == "different-litres" else "7",
                ))
    _, _, stored = await stored_draft(service, content=draft)
    engine = case not in {"other-make", "missing-rule"}
    gearbox = case in {"no-link", "different-certificate", "same-rules", "stale-gearbox"}
    assert [(m.catalog_id, m.quantity) for m in stored.content.materials] == (
        ([("e", 6)] if engine else []) + ([("g", 7)] if gearbox else [])
    )
    assert pending_oils(stored.content) == tuple(k for k, ok in (("engine", engine), ("gearbox", gearbox)) if not ok)
    async with service.sessions.begin() as session:
        assert (await oil_confirmation_context(session, stored.content, "gearbox"))[1] == ""
        if gearbox:
            await require_current_oils(session, stored.content, catalog)
            row = await session.get(OilStandardRow, (model, "АКПП"))
            row.gearbox_litres = "8"
            await session.flush()
            with pytest.raises(OneCReadError, match="масле"):
                await require_current_oils(session, stored.content, catalog)


async def test_loss_of_gearbox_does_not_replace_an_explicit_order_volume(oil_chat):  # noqa: F811
    _, service, _, _, _ = oil_chat
    draft = maintenance("ТО КПП").model_copy(update={
        "plate": UNKNOWN, "model": MODEL, "source_number": "102", "source_date": date(2026, 12, 12),
        "ocr_engine": "openai:test",
    })
    catalog = CatalogSnapshot(source_sha256="b" * 64, items=[CatalogItem(id="g", name=GEARBOX)])
    async with service.sessions.begin() as session:
        card = OilVehicleRow(code="1", plate=UNKNOWN, registration_certificate="1234567890",
                             model=MODEL, gearbox="АКПП")
        session.add_all([card, FleetVehicleRow(code="1", plate=UNKNOWN, model=MODEL,
                                               registration=f"{UNKNOWN} — 1234567890")])
        await session.flush()
        await apply_service_oils(session, draft, catalog=catalog)
        scope = await order_oil_scope(session, draft, "gearbox")
        apply_oil_answer(draft, "gearbox", OilSpec(GEARBOX, Decimal(4), "g", vehicle_scope=scope))
        card.gearbox = ""
        session.add(OilStandardRow(model_key=MODEL, make="EXEED", model="LX", gearbox="АКПП",
                                   gearbox_oil=GEARBOX, gearbox_litres="7"))
        await session.flush()
        for _ in range(2):
            await apply_service_oils(session, draft, catalog=catalog)
            assert pending_oils(draft) == ("gearbox",)
            assert draft.service_oil_answers["gearbox"].litres == 4
            assert not draft.materials


async def add_cards(service):
    vehicles = [
        (SOURCE, MODEL, "Автоматическая (АКПП)"),
        (MATCH, MODEL, "АКПП"),
        (MANUAL, MODEL, "МКПП"),
        (UNKNOWN, MODEL, "Нет данных"),
        (OTHER_MODEL, "EXEED TXL", "АКПП"),
        (OTHER_MAKE, "CHERY LX", "АКПП"),
    ]
    async with service.sessions.begin() as session:
        session.add_all(
            [
                OilVehicleRow(
                    code=str(index),
                    plate=plate,
                    model=model,
                    gearbox=gearbox,
                    registration_certificate=str(1234567800 + index),
                )
                for index, (plate, model, gearbox) in enumerate(vehicles, 1)
            ]
        )


async def test_first_engine_standard_reuses_dated_evidence_without_backdating_gearbox(oil_chat):  # noqa: F811
    restart, service, bot, msg, send = oil_chat
    ctrl = restart()
    await add_cards(service)
    await CatalogStore(service.sessions).replace(
        "materials",
        CatalogSnapshot(
            source_sha256="c" * 64,
            items=[
                CatalogItem(id="engine-bulk", name=ENGINE, article="ENGINE-BULK"),
                CatalogItem(id="old-engine-bulk", name=OLD_ENGINE, article="OLD-ENGINE-BULK"),
                CatalogItem(id="gearbox-bulk", name=GEARBOX, article="GEARBOX-BULK"),
            ],
        ),
        expected_count=3,
    )
    today = datetime.now(ZoneInfo("Europe/Moscow")).date()

    async def intake(number, plate, model=MODEL, *, offset=1):
        draft = maintenance().model_copy(
            update={
                "plate": plate,
                "model": model,
                "ocr_engine": "openai:test",
                "source_date": today + timedelta(days=offset) if offset is not None else None,
                "source_number": str(number),
            }
        )
        return (await stored_draft(service, content=draft))[2]

    source = await intake(101, SOURCE, offset=-2)
    assert pending_oils(source.content) == ("engine", "gearbox")
    await ctrl._show_draft(msg(), 200, source.id)
    engine_menu = engine_choice(bot)
    await send(reply=engine_menu, callback=oil_button(engine_menu, "Sintec Platinum 7000 5W-40"))
    await send("4,5 л", volume_question(bot))
    source_after_engine = await service.get_draft(200, source.id)
    assert pending_oils(source_after_engine.content) == ("gearbox",)

    gearbox_prompt = question(bot, "КПП")
    after_engine = await intake(102, MATCH)
    assert pending_oils(after_engine.content) == ("gearbox",)
    assert [(row.name, row.quantity, row.catalog_id) for row in after_engine.content.materials] == [
        (ENGINE, Decimal("4.5"), "engine-bulk"),
    ]

    await send("GEARBOX-BULK; 7 л", gearbox_prompt)
    confirmed = await service.get_draft(200, source.id)
    assert pending_oils(confirmed.content) == ()
    await send("GEARBOX-BULK; 7 л", gearbox_prompt)
    await send("GEARBOX-BULK; 9 л", gearbox_prompt)
    repeated = await service.get_draft(200, source.id)
    assert repeated.version == confirmed.version
    ctrl = restart()

    expected_materials = [
        (ENGINE, Decimal("4.5"), "л", "engine-bulk", "ENGINE-BULK"),
        (GEARBOX, Decimal(7), "л", "gearbox-bulk", "GEARBOX-BULK"),
    ]

    def assert_both_oils(order):
        assert pending_oils(order.content) == ()
        assert [
            (row.name, row.quantity, row.unit, row.catalog_id, row.article)
            for row in order.content.materials
        ] == expected_materials

    today_order = await intake(103, MATCH, offset=0)
    assert_both_oils(today_order)

    earlier = await intake(113, MATCH, offset=-1)
    assert pending_oils(earlier.content) == ("gearbox",)
    assert [(row.name, row.quantity, row.catalog_id) for row in earlier.content.materials] == [
        (ENGINE, Decimal("4.5"), "engine-bulk"),
    ]

    for number, (plate, model, offset) in enumerate(
        [
            (MANUAL, MODEL, 1),
            (UNKNOWN, MODEL, 1),
            (OTHER_MODEL, "EXEED TXL", 1),
            (OTHER_MAKE, "CHERY LX", 1),
            (MATCH, MODEL, -3),
            (MATCH, MODEL, None),
        ],
        104,
    ):
        order = await intake(number, plate, model, offset=offset)
        assert pending_oils(order.content) == ("engine", "gearbox"), (plate, model, offset)
        assert order.content.materials == [], (plate, model, offset)

    # Completing a historical repair must preserve its own answer without changing newer rules.
    past = await intake(111, MATCH, offset=-4)
    await ctrl._show_draft(msg(), 200, past.id)
    engine_menu = engine_choice(bot)
    await send(reply=engine_menu, callback=oil_button(engine_menu, "Sintec Platinum 7000 5W-30"))
    await send("6 л", volume_question(bot))
    past_answered = await service.get_draft(200, past.id)
    assert pending_oils(past_answered.content) == ("gearbox",)
    assert [(row.name, row.quantity) for row in past_answered.content.materials] == [
        (OLD_ENGINE, 6)
    ]
    async with service.sessions() as session:
        (standard,) = (await session.scalars(select(OilStandardRow))).all()
        assert (standard.gearbox, standard.engine_oil, standard.gearbox_oil) == (
            "АКПП",
            ENGINE,
            GEARBOX,
        )
        assert (Decimal(standard.engine_litres), Decimal(standard.gearbox_litres)) == (
            Decimal("4.5"),
            7,
        )

    # Undated vehicle-specific answers must also yield to the applicable shared rule.
    async with service.sessions.begin() as session:
        assert await remember_oil(
            session, today_order.content, "gearbox", OilSpec("ATF", Decimal(9))
        )
    later = await intake(112, MATCH)
    assert_both_oils(later)


@pytest.mark.parametrize("scenario", [
    "matching-pdf", "explicit-initial", "active-change", "legacy-no-history", "legacy-later-stock",
    "legacy-same-day-stock", "legacy-unknown-gearbox-stock", "other-gearbox", "changed-rule", "other-volume",
    "other-product", "prior-stock", "prior-pdf", "photo-volume", "duplicate-stock", "duplicate-plate",
])
async def test_engine_service_uses_owner_baseline_only_when_evidence_agrees(oil_chat, monkeypatch, scenario):  # noqa: F811
    _, service, _, _, _ = oil_chat
    model = "BELGEE X50"
    confirmed_at = date(2026, 12, 4)
    repair_date = confirmed_at if scenario == "active-change" else date(2026, 12, 2)
    draft = maintenance().model_copy(update={
        "plate": UNKNOWN, "model": model, "ocr_engine": "openai:test", "source_number": "313",
        "source_date": repair_date,
    })
    oils = [CatalogItem(id="engine", name=ENGINE), CatalogItem(id="old-engine", name=OLD_ENGINE)]
    if scenario == "duplicate-stock":
        oils.append(CatalogItem(id="other-id", name=ENGINE))
    catalog = CatalogSnapshot(source_sha256="c" * 64, items=oils)
    await CatalogStore(service.sessions).replace("materials", catalog, expected_count=len(oils))
    if scenario == "photo-volume":
        draft.materials = [MaterialProposal(name=ENGINE, quantity=Decimal(5), unit="л", source="photo_oil")]

    async def verify_history(session, vehicle, kind, when, stock):
        assert kind == "engine" and when == repair_date
        if scenario in {"explicit-initial", "active-change", "legacy-no-history", "legacy-later-stock",
                        "legacy-same-day-stock", "legacy-unknown-gearbox-stock"}:
            return None
        return OilSpec(ENGINE, Decimal(5 if scenario == "prior-pdf" else 6), "engine",
                       evidence_date=date(2026, 10, 30))

    monkeypatch.setattr("zakaz.oil_store._previous_oil_document", verify_history)
    async with service.sessions.begin() as session:
        session.add_all([
            OilVehicleRow(code="1", plate=UNKNOWN, model=model, gearbox="", registration_certificate="1234567890"),
            FleetVehicleRow(code="1", plate=UNKNOWN, model=model, registration=f"{UNKNOWN} — 1234567890"),
            OilVehicleRow(code="2", plate=MATCH, model=model, gearbox="АКПП", registration_certificate="1234567891"),
        ])
        if scenario == "duplicate-plate":
            session.add(FleetVehicleRow(code="9", plate=UNKNOWN, model=model, registration=UNKNOWN))
        if scenario == "legacy-unknown-gearbox-stock":
            session.add(OilVehicleRow(code="3", plate=OTHER_MODEL, model=model, gearbox="",
                                      registration_certificate="1234567893"))
        variants = [("АКПП", ENGINE, "6")]
        if scenario in {"other-gearbox", "other-volume", "other-product"}:
            session.add(OilVehicleRow(code="3", plate=MANUAL, model=model, gearbox="МКПП",
                                      registration_certificate="1234567892"))
        if scenario == "other-volume":
            variants.append(("МКПП", ENGINE, "5"))
        if scenario == "other-product":
            variants.append(("МКПП", OLD_ENGINE, "6"))
        for gearbox, oil, quantity in variants:
            session.add(OilStandardRow(model_key=model, make="BELGEE", model="X50", gearbox=gearbox,
                                       engine_oil=oil, engine_litres=quantity))
            session.add(ServiceMeta(key=oil_standard_date_key(model, gearbox, "engine"),
                                    value=confirmed_at.isoformat()))
            marker = {"source": "owner_confirmed", "name": oil, "litres": quantity, "catalog_id": "recorded",
                      "repair_date": confirmed_at.isoformat(), "confirmed_at": "2026-12-04T12:00:00+00:00"}
            if scenario in {"changed-rule", "active-change"}:
                marker["initial_standard"] = False
            if scenario == "explicit-initial":
                marker["initial_standard"] = True
            session.add(ServiceMeta(key=oil_standard_confirmation_key(model, gearbox, "engine"),
                                    value=json.dumps(marker)))
        if scenario in {"prior-stock", "legacy-later-stock", "legacy-same-day-stock", "legacy-unknown-gearbox-stock"}:
            await session.flush()
            offset = {"prior-stock": -1, "legacy-later-stock": 1}.get(scenario, 0)
            earlier_plate = OTHER_MODEL if scenario == "legacy-unknown-gearbox-stock" else MATCH
            historical = draft.model_copy(update={"plate": earlier_plate,
                                                  "source_date": repair_date + timedelta(days=offset)})
            scope = await order_oil_scope(session, historical, "engine")
            assert scope
            litres = Decimal(5 if scenario == "prior-stock" else 6)
            await remember_stock_oil(session, historical, "engine", OilSpec(ENGINE, litres, "engine", vehicle_scope=scope),
                                     owner=200, draft_id="historical-draft")

    _, _, stored = await stored_draft(service, content=draft)
    selected = scenario in {"matching-pdf", "explicit-initial", "active-change", "legacy-same-day-stock"}
    expected = ("gearbox",) if selected else ("engine", "gearbox")
    assert pending_oils(stored.content) == expected
    materials = [(Decimal(6), "service_oil:engine")] if selected else []
    if scenario == "photo-volume":
        materials = [(Decimal(5), "photo_oil")]
    assert [(row.quantity, row.source) for row in stored.content.materials] == materials


async def test_later_confirmation_cannot_backdate_a_changed_engine_rule(oil_chat):  # noqa: F811
    _, service, _, _, _ = oil_chat
    await add_cards(service)
    today = datetime.now(ZoneInfo("Europe/Moscow")).date()
    baseline = maintenance().model_copy(update={"plate": SOURCE, "model": MODEL, "ocr_engine": "openai:test",
                                                "source_date": today - timedelta(days=2)})
    catalog = CatalogSnapshot(source_sha256="c" * 64, items=[CatalogItem(id="engine", name=ENGINE),
                                                            CatalogItem(id="old-engine", name=OLD_ENGINE)])
    async with service.sessions.begin() as session:
        assert await remember_model_oil(session, baseline, "engine", OilSpec(OLD_ENGINE, Decimal(6), "old-engine"))
        updated = baseline.model_copy(update={"source_date": today + timedelta(days=1)})
        assert await remember_model_oil(session, updated, "engine", OilSpec(ENGINE, Decimal(6), "engine"))
        matching = baseline.model_copy(update={"plate": MATCH})
        assert await order_oil_options(session, matching, "engine", catalog) == (None, None)
        future = matching.model_copy(update={"source_date": updated.source_date})
        selected, _ = await order_oil_options(session, future, "engine", catalog)
        assert selected and (selected.name, selected.litres) == (ENGINE, Decimal(6))


@pytest.mark.parametrize(
    "plate,shared", [(SOURCE, True), (UNKNOWN, False)], ids=["known", "unknown"]
)
async def test_legacy_answer_requires_known_gearbox_to_be_shared(oil_chat, plate, shared):  # noqa: F811
    restart, service, bot, msg, send = oil_chat
    ctrl = restart()
    await add_cards(service)
    draft = maintenance("ТО ДВС").model_copy(update={"plate": plate, "model": MODEL})
    _, _, source = await stored_draft(service, content=draft)
    await ctrl._show_draft(msg(), 200, source.id)
    await send(f"{ENGINE}; 4,5 л", question(bot, "ДВС"))
    confirmed = await service.get_draft(200, source.id)
    assert pending_oils(confirmed.content) == ()
    assert [(row.name, row.quantity) for row in confirmed.content.materials] == [
        (ENGINE, Decimal("4.5"))
    ]

    _, _, same_car = await stored_draft(service, content=draft)
    assert pending_oils(same_car.content) == ()
    _, _, other_car = await stored_draft(service, content=draft.model_copy(update={"plate": MATCH}))
    assert pending_oils(other_car.content) == (() if shared else ("engine",))
    assert [(row.name, row.quantity) for row in other_car.content.materials] == (
        [(ENGINE, Decimal("4.5"))] if shared else []
    )
    async with service.sessions() as session:
        standards = (await session.scalars(select(OilStandardRow))).all()
        assert len(standards) == int(shared)
