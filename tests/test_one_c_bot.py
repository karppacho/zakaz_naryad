"""Read-only 1C Telegram flow with synthetic documents and no network."""

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.methods import AnswerCallbackQuery, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, Update, User
from test_service import service as catalog_service  # noqa: F401

from zakaz.bot import (
    DENIED,
    BotController,
    draft_keyboard,
    format_one_c_comparison,
    run_bot,
)
from zakaz.catalog import CatalogItem, CatalogSnapshot, save_snapshot
from zakaz.catalog_store import CatalogStore
from zakaz.config import Settings
from zakaz.domain import Draft, MaterialProposal, WorkLine
from zakaz.one_c_worker import OneCReadError
from zakaz.onec_snapshot import (
    OneCSnapshot,
    SnapshotDocument,
    SnapshotLine,
    compare_one_c_snapshot,
)


def settings(**kwargs):
    return Settings(_env_file=None, test_mode=False, **kwargs)


def record():
    return SimpleNamespace(
        id="12345678-1234-1234-1234-123456789012", batch_id="private-batch", version=3,
        content=Draft(
            plate="А123ВС002", mileage=123456,
            works=[WorkLine(name="Ремонт", quantity=1, price=100, amount=100)],
            materials=[MaterialProposal(name="Материал (PART-123)", article="PART-123",
                                        quantity=1, unit="шт", source_work=0)],
        ),
    )


def snapshot():
    return OneCSnapshot(
        document=SnapshotDocument(number="26110180001", date="01.11.2026 12:00:00"),
        vehicle_display="А123ВС002 private-sensitive-suffix", plate="А123ВС002", mileage=123456,
        works=[SnapshotLine(name="Ремонт", quantity_planned=99, quantity_actual=1)],
        materials=[SnapshotLine(name="Фильтр PART-123", quantity=1, unit="шт")],
    )


class RecordingBot(Bot):
    def __init__(self):
        super().__init__("123456:" + "A" * 35)
        self.calls = []

    async def __call__(self, method, request_timeout=None):
        self.calls.append(method)
        return True


@pytest.fixture
async def flow(catalog_service, tmp_path):  # noqa: F811
    row = record()
    access = SimpleNamespace(role="worker", owner_id=42)
    service = SimpleNamespace(
        sessions=catalog_service.sessions,
        get_role=AsyncMock(side_effect=lambda user_id: access.role),
        get_draft=AsyncMock(side_effect=lambda *args: row),
        get_batch=AsyncMock(side_effect=lambda *args: access),
        replace_draft=AsyncMock(), review_draft=AsyncMock(),
    )
    worker = SimpleNamespace(read_current=AsyncMock(return_value=snapshot()))
    controller = BotController(service, settings(one_c_read_enabled=True, catalog_path=tmp_path / "catalog.json"),
                               one_c_reader=worker)
    dp, bot = Dispatcher(), RecordingBot()
    dp.include_router(controller.router)
    card = Message(
        message_id=1, date=datetime.now(timezone.utc), chat=Chat(id=42, type="private"),
        from_user=User(id=bot.id, is_bot=True, first_name="Bot"), text="Черновик",
    )
    sequence = 0

    async def click(*, data=None, user_id=42, message=card):
        nonlocal sequence
        sequence += 1
        await dp.feed_update(bot, Update(update_id=sequence, callback_query=CallbackQuery(
            id=str(sequence), from_user=User(id=user_id, is_bot=False, first_name="Manager"),
            chat_instance="private", message=message,
            data=data or f"onec:{row.id}:3",
        )))

    yield SimpleNamespace(
        record=row, access=access, service=service, worker=worker, controller=controller,
        bot=bot, click=click, card=card,
    )
    await controller.close()
    await dp.storage.close()
    await bot.session.close()


def messages(flow):
    return [call for call in flow.bot.calls if isinstance(call, SendMessage)]


@pytest.mark.parametrize(("live_price", "live_amount", "expected"), [
    (25, 25, "Материалы с совпадающими ценой и суммой — 1 из 1"),
    (None, 25, "Цена по PDF — 25 ₽, в 1С — нет данных"),
    (25, 24, "Сумма по PDF — 25 ₽, в 1С — 24 ₽"),
])
def test_supplier_comparison_reports_only_verified_material_costs(live_price, live_amount, expected):
    part = MaterialProposal(name="Фильтр", article="FILTER2", unit="шт", quantity=1, price=25, amount=25)
    draft = Draft(ocr_engine="pdf:demo_service", materials=[part])
    source = snapshot().model_copy(update={"materials": [
        SnapshotLine(name=part.name, article=part.article, unit=part.unit, quantity=1,
                     price=live_price, amount=live_amount)
    ]})
    text = format_one_c_comparison(source, draft, compare_one_c_snapshot(source, draft))
    assert expected in text
    if live_price is None or live_amount != 25:
        assert "Материалы с совпадающими ценой и суммой — 0 из 1" in text
    assert "Сверьте расход" not in text


@pytest.mark.parametrize("failure", [TelegramBadRequest, TelegramNetworkError])
async def test_callback_notification_failure_still_delivers_comparison(flow, monkeypatch, failure):
    original = RecordingBot.__call__

    async def delayed_notification(bot, method, request_timeout=None):
        if isinstance(method, AnswerCallbackQuery):
            raise failure(method=method, message="query is too old or response timeout expired")
        return await original(bot, method, request_timeout)

    monkeypatch.setattr(RecordingBot, "__call__", delayed_notification)
    await flow.click()
    flow.worker.read_current.assert_awaited_once_with(flow.record.content.plate)
    assert len(messages(flow)) == 1
    assert "Сверка с открытым документом 1С" in messages(flow)[0].text


async def test_stale_draft_and_expired_callback_delivers_only_error(flow, monkeypatch):
    original = RecordingBot.__call__

    async def expired(bot, method, request_timeout=None):
        if isinstance(method, AnswerCallbackQuery):
            raise TelegramBadRequest(method=method, message="query is too old")
        return await original(bot, method, request_timeout)

    monkeypatch.setattr(RecordingBot, "__call__", expired)
    await flow.click(data=f"onec:{flow.record.id}:2")
    flow.worker.read_current.assert_not_awaited()
    assert len(messages(flow)) == 1
    assert "Черновик уже изменён" in messages(flow)[0].text


def test_read_settings_default_off_and_write_requires_reader_and_form(monkeypatch):
    monkeypatch.delenv("ZAKAZ_ONE_C_READ_ENABLED", raising=False)
    assert not settings().one_c_read_enabled
    assert settings().one_c_profile_dir.as_posix() == ".private/chrome"
    with pytest.raises(ValueError, match="включите чтение и заполнение форм"):
        settings(one_c_write_enabled=True)


@pytest.mark.parametrize("enabled,injected", [(False, False), (False, True), (True, False), (True, True)])
def test_card_offers_only_confirm_and_correct(enabled, injected):
    # The 1C comparison is a pilot diagnostic; workers no longer see it on the card.
    controller = BotController(None, settings(one_c_read_enabled=enabled),
                               one_c_reader=object() if injected else None)
    buttons = [button for row in controller._draft_keyboard(record()).inline_keyboard for button in row]
    assert [button.text for button in buttons] == ["✅ Данные верны", "✏️ Исправить"]
    assert all(len(button.callback_data.encode()) <= 64 for button in buttons)
    assert len(draft_keyboard(record()).inline_keyboard) == 2


async def test_comparison_is_advisory_and_does_not_change_draft(flow):
    before = flow.record.content.model_dump()
    await flow.click()
    flow.worker.read_current.assert_awaited_once_with("А123ВС002")
    assert flow.service.get_draft.await_count == 2
    assert flow.service.get_batch.await_count == 2
    text = messages(flow)[0].text
    assert "Сверка с открытым документом 1С" in text and "требует проверки" in text
    assert "PART-123 → Фильтр PART-123 — 1 шт в черновике и 1С" in text
    assert "совпадает" in text and "Цены и суммы 1С: уточнить" in text
    assert "частичный" in text and "не подтверждает тот же" in text
    assert flow.record.id not in text and "private-sensitive-suffix" not in text
    assert "source_" not in text and "JSON" not in text and "0 ₽" not in text
    assert len(text) <= 3500 and messages(flow)[0].parse_mode is None
    assert flow.record.content.model_dump() == before and flow.record.version == 3
    flow.service.replace_draft.assert_not_awaited()
    flow.service.review_draft.assert_not_awaited()


@pytest.mark.parametrize("role", [None, "admin"])
async def test_nonworker_cannot_start_browser_read(flow, role):
    flow.access.role = role
    await flow.click()
    flow.worker.read_current.assert_not_awaited()
    flow.service.get_draft.assert_not_awaited()
    assert flow.bot.calls[0].text == DENIED


@pytest.mark.parametrize("change", ["owner", "version", "plate"])
async def test_precondition_failure_never_reads_1c(flow, change):
    if change == "owner":
        flow.access.owner_id = 43
    elif change == "version":
        flow.record.version = 4
    else:
        flow.record.content.plate = None
    await flow.click()
    flow.worker.read_current.assert_not_awaited()
    assert not any("26110180001" in call.text for call in messages(flow))


@pytest.mark.parametrize("change", ["role", "owner", "version"])
async def test_access_and_version_rechecked_after_browser_result(flow, change):
    async def delayed(plate):
        if change == "role":
            flow.access.role = None
        elif change == "owner":
            flow.access.owner_id = 43
        else:
            flow.record.version = 4
        return snapshot()

    flow.worker.read_current.side_effect = delayed
    await flow.click()
    flow.worker.read_current.assert_awaited_once()
    assert not any("26110180001" in call.text for call in messages(flow))
    if change == "role":
        assert not messages(flow)


@pytest.mark.parametrize("enabled,worker", [(False, True), (True, False)])
async def test_forged_callback_cannot_enable_reader(flow, enabled, worker):
    flow.controller.settings.one_c_read_enabled = enabled
    if not worker:
        flow.controller.one_c_reader = None
    await flow.click()
    flow.worker.read_current.assert_not_awaited()
    assert flow.bot.calls[0].show_alert
    assert "недоступна" in flow.bot.calls[0].text


async def test_sanitized_busy_error_and_unexpected_error(flow):
    flow.worker.read_current.side_effect = OneCReadError("1С уже выполняет проверку. Повторите позже.")
    await flow.click()
    assert "уже выполняет" in messages(flow)[0].text
    flow.bot.calls.clear()
    flow.worker.read_current.side_effect = RuntimeError("SECRET browser payload")
    await flow.click()
    assert "SECRET" not in " ".join(str(call) for call in flow.bot.calls)
    assert "Операция не завершена" in messages(flow)[0].text


async def test_group_cannot_read_1c(flow):
    await flow.click(message=flow.card.model_copy(update={"chat": Chat(id=-42, type="group")}))
    flow.worker.read_current.assert_not_awaited()
    flow.service.get_role.assert_not_awaited()
    assert isinstance(flow.bot.calls[0], AnswerCallbackQuery)


async def test_callback_cannot_reply_to_different_private_chat(flow):
    await flow.click(message=flow.card.model_copy(update={"chat": Chat(id=43, type="private")}))
    flow.worker.read_current.assert_not_awaited()
    flow.service.get_draft.assert_not_awaited()
    assert not messages(flow)


@pytest.mark.parametrize("actual,generic,planned,expected", [
    (4, 77, 99, "4 шт"), (None, 4, 99, "4 шт"), (None, None, 99, "расход уточнить"),
])
def test_candidate_shows_actual_quantity_and_never_planned_fallback(actual, generic, planned, expected):
    row, source = record(), snapshot()
    source = source.model_copy(update={"materials": [SnapshotLine(
        name="Фильтр PART-123", quantity_actual=actual, quantity=generic,
        quantity_planned=planned, unit="шт",
    )]})
    text = format_one_c_comparison(source, row.content, compare_one_c_snapshot(source, row.content))
    assert "PART-123 → Фильтр PART-123" in text and expected in text
    assert "99 шт" not in text and "77 шт" not in text


def test_formatter_preserves_footer_and_unknown_quantities_in_long_report():
    row, source = record(), snapshot()
    row.content.materials *= 50
    source = source.model_copy(update={"materials": [
        SnapshotLine(name="Очень длинное название " * 100 + f" PART-123-{index}",
                     quantity_planned=100)
        for index in range(50)
    ]})
    text = format_one_c_comparison(source, row.content, compare_one_c_snapshot(source, row.content))
    assert len(text) <= 3500
    assert "Черновик не изменён" in text and "Снимок частичный" in text
    assert "100 " not in text


@pytest.mark.parametrize("catalog_state", ["available", "database", "missing", "invalid", "ambiguous"])
async def test_order_material_report_from_button(flow, tmp_path, catalog_state):
    path = tmp_path / "catalog.json"
    flow.controller.settings.catalog_path = path
    if catalog_state in {"available", "database", "ambiguous"}:
        names = ["Фильтр салонный TSN 9738"]
        if catalog_state == "ambiguous":
            names.append("Другая деталь 9738")
        catalog = CatalogSnapshot(source_sha256="f" * 64, items=[
            CatalogItem(id=str(index), name=name) for index, name in enumerate(names)
        ])
        if catalog_state == "database":
            await CatalogStore(flow.service.sessions).replace("materials", catalog, expected_count=len(names))
        else:
            save_snapshot(catalog, path)
    elif catalog_state == "invalid":
        path.write_text("invalid", encoding="utf-8")
    articles = ["EL117", "LDK7RAIU", "BR.F.2.13", "N21-1311120", "FA258", "9.7.38."]
    flow.record.content.materials = [
        MaterialProposal(name=f"Материал ({article})", article=article,
                         quantity=4 if article == "LDK7RAIU" else 1, unit="шт")
        for article in articles
    ]
    source = snapshot().model_copy(update={"materials": [
        SnapshotLine(name="Клапан AMD EL117", quantity_actual=1, unit="шт"),
        SnapshotLine(name="Свеча TORCH LDK7RAIU", quantity_actual=4, unit="шт"),
        SnapshotLine(name="Фильтр масляный BRAVE BRF213", quantity_actual=1, unit="шт"),
        SnapshotLine(name="Крышка бачка T211311120", quantity_actual=1, unit="шт"),
        SnapshotLine(name="Фильтр воздушный ASIN.FA2518", quantity_actual=1, unit="шт"),
        SnapshotLine(name="Масло Sintec Platinum 7000 SAE 5W-40", quantity_actual="4.5", unit="л"),
    ]})
    flow.worker.read_current.return_value = source
    before = flow.record.content.model_dump()
    await flow.click()
    assert len(messages(flow)) == 1
    text = messages(flow)[0].text
    matches, differences = text.split("Артикулы различаются.")
    assert "EL117 → Клапан AMD EL117 — 1 шт" in matches
    assert "LDK7RAIU → Свеча TORCH LDK7RAIU — 4 шт" in matches
    assert "BR.F.2.13 → Фильтр масляный BRAVE BRF213 — 1 шт" in matches
    review, unmatched = differences.split("У подрядчика без пары")
    assert all(code in review for code in ("N21-1311120", "T211311120", "FA258", "FA2518"))
    assert all(code not in matches for code in ("N21-1311120", "T211311120", "FA258", "FA2518"))
    paper, order = unmatched.split("В 1С без пары у подрядчика")
    assert "9.7.38." in paper
    assert ("по справочнику Фильтр салонный TSN 9738" in paper) == (catalog_state in {"available", "database"})
    assert "Масло Sintec Platinum 7000 SAE 5W-40 — 4,5 л" in order
    assert "9.7.38." not in order and "Sintec" not in paper
    assert flow.record.content.model_dump() == before


def test_ambiguous_codes_are_not_reported_as_unique_matches():
    row, source = record(), snapshot()
    source = source.model_copy(update={"materials": [
        SnapshotLine(name="Фильтр PART123", quantity=1, unit="шт"),
        SnapshotLine(name="Картридж PART-123", quantity=2, unit="шт"),
    ]})
    text = format_one_c_comparison(source, row.content, compare_one_c_snapshot(source, row.content))
    assert "Совпадения в материалах заказа" not in text
    assert "Несколько строк" in text and "Фильтр PART123" in text and "Картридж PART-123" in text


async def test_bot_rejects_browser_export_without_its_1c_reader(tmp_path):
    config = settings(bot_token="123456:" + "A" * 35,
                      drivematics_database=tmp_path / "cars.db", one_c_read_enabled=False)
    with pytest.raises(ValueError, match="включите чтение 1С"):
        await run_bot(config)


@pytest.mark.parametrize("enabled,start_error,export_enabled,drivematics_enabled,due_enabled,catalog_mode", [
    (False, False, False, False, False, None), (True, False, False, False, False, None),
    (True, True, False, False, False, None), (True, False, True, False, False, None),
    (True, False, False, True, True, None), (False, False, False, False, True, None),
    (True, False, False, False, False, "probe"), (True, False, False, False, False, "import"),
])
async def test_run_bot_worker_lifecycle(monkeypatch, tmp_path, enabled, start_error, export_enabled,
                                        drivematics_enabled, due_enabled, catalog_mode):
    import zakaz.bot as bot_module
    import zakaz.contract_check_pilot as contract_module
    import zakaz.drivematics_sync as drivematics_module
    import zakaz.engine_due_daily as due_module
    import zakaz.fleet_probe as probe_module
    import zakaz.fleet_sync as fleet_module
    import zakaz.maintenance as maintenance_module
    import zakaz.one_c_worker as worker_module
    import zakaz.service as service_module
    from zakaz import base_export_requests as auxiliary_module
    from zakaz import catalog_import_once as catalog_import_module

    fake_bot = SimpleNamespace(session=SimpleNamespace(close=AsyncMock()), set_my_commands=AsyncMock())
    fake_service = SimpleNamespace(initialize=AsyncMock(), close=AsyncMock(), sessions=Mock())
    reader = SimpleNamespace(start=AsyncMock(), close=AsyncMock())
    if start_error:
        reader.start.side_effect = OneCReadError("Закройте другое окно теста 1С.")
    factory = Mock(return_value=reader)

    async def poll(*args, **kwargs):
        await asyncio.sleep(0)

    dispatcher = SimpleNamespace(include_router=Mock(), resolve_used_update_types=Mock(return_value=[]),
                                 start_polling=AsyncMock(side_effect=poll))
    monkeypatch.setattr(bot_module, "Bot", Mock(return_value=fake_bot))
    monkeypatch.setattr(bot_module, "Dispatcher", Mock(return_value=dispatcher))
    monkeypatch.setattr(service_module, "DraftService", Mock(return_value=fake_service))
    monkeypatch.setattr(worker_module, "OneCReadWorker", factory)
    monkeypatch.setattr(maintenance_module, "cleanup_loop", AsyncMock())
    scheduled = AsyncMock()
    monkeypatch.setattr(fleet_module, "run_scheduled_sync", scheduled)
    backfill = AsyncMock()
    monkeypatch.setattr(maintenance_module, "recent_pdf_loop", backfill)
    export = AsyncMock()
    monkeypatch.setattr(maintenance_module, "repair_export_loop", export)
    probe_loop = AsyncMock()
    monkeypatch.setattr(probe_module, "fleet_probe_loop", probe_loop)
    auxiliary_loop = AsyncMock()
    monkeypatch.setattr(auxiliary_module, "serve_exports", auxiliary_loop)
    import_once = AsyncMock()
    monkeypatch.setattr(catalog_import_module, "serve_import_once", import_once)
    contract_loop = AsyncMock()
    monkeypatch.setattr(contract_module, "contract_pilot_loop", contract_loop)
    cars_export = AsyncMock()
    monkeypatch.setattr(drivematics_module, "drivematics_sync_loop", cars_export)
    due_loop = AsyncMock()
    monkeypatch.setattr(due_module, "engine_due_loop", due_loop)
    sheet_options = {}
    if export_enabled:
        import zakaz.google_sheets as sheets_module

        sheet_options = {"google_sheets_id": "synthetic_sheet_id_35", "google_sheets_credentials": "dummy.json"}
        monkeypatch.setattr(sheets_module, "SheetsPublisher", Mock())
    import_options = {"one_c_catalog_import_once_dir": tmp_path / "import-once"} if catalog_mode == "import" else {}
    config = settings(bot_token="123456:" + "A" * 35, bot_username=None,
                      one_c_read_enabled=enabled, one_c_url="https://1c.example.test/Alpha/ru/",
                      one_c_fleet_probe_dir=tmp_path / "probe" if export_enabled or catalog_mode else None,
                      one_c_aux_export_dir=tmp_path / "auxiliary" if export_enabled else None,
                      one_c_pick_catalogs_enabled=catalog_mode is not None,
                      one_c_fleet_excel_enabled=export_enabled,
                      contract_check_pilot_dir=tmp_path / "contracts" if export_enabled else None,
                      drivematics_database=tmp_path / "pilot.db" if drivematics_enabled else None,
                      engine_due_chat_id=123 if due_enabled else None, **sheet_options, **import_options)
    await run_bot(config)
    fake_bot.set_my_commands.assert_awaited_once()
    assert [command.command for command in fake_bot.set_my_commands.await_args.args[0]] == ["start"]
    dispatcher.start_polling.assert_awaited_once()
    if enabled:
        scheduled.assert_called_once()
        backfill.assert_called_once_with(scheduled.call_args.args[0])
        reader.start.assert_awaited_once()
        reader.close.assert_awaited_once()
        assert factory.call_args.kwargs["profile_dir"] == config.one_c_profile_dir
        assert factory.call_args.kwargs["fleet_excel_enabled"] is export_enabled
    else:
        factory.assert_not_called()
        scheduled.assert_not_called()
        backfill.assert_not_called()
    assert export.call_count == int(export_enabled)
    if export_enabled:
        auxiliary_loop.assert_awaited_once_with(scheduled.call_args.args[0], tmp_path / "auxiliary")
    else:
        auxiliary_loop.assert_not_called()
    if config.one_c_fleet_probe_dir:
        cached_reader = scheduled.call_args.args[0]
        probe_loop.assert_any_call(cached_reader, config.one_c_fleet_probe_dir)
        if catalog_mode:
            probe_loop.assert_any_call(cached_reader, config.one_c_fleet_probe_dir / "pick-catalogs", pick_catalogs=True)
        assert probe_loop.call_count == (2 if catalog_mode else 1)
    else:
        probe_loop.assert_not_called()
    if catalog_mode == "import":
        import_once.assert_awaited_once_with(scheduled.call_args.args[0], config.one_c_catalog_import_once_dir)
    else:
        assert config.one_c_catalog_import_once_dir is None
        import_once.assert_not_called()
    if config.contract_check_pilot_dir:
        contract_loop.assert_called_once_with(reader, config.contract_check_pilot_dir)
    else:
        contract_loop.assert_not_called()
    if drivematics_enabled:
        cars_export.assert_called_once_with(
            reader, config.drivematics_database, start_date=config.telematics_start_date,
            deadline=config.engine_due_time_msk,
        )
    else:
        cars_export.assert_not_called()
    if due_enabled:
        due_loop.assert_called_once_with(fake_service, fake_bot, config)
    else:
        due_loop.assert_not_called()
    fake_bot.session.close.assert_awaited_once()
    fake_service.close.assert_awaited_once()


async def test_busy_browser_does_not_start_duplicate_reads(flow):
    entered, release = asyncio.Event(), asyncio.Event()
    busy = False

    async def read(plate):
        nonlocal busy
        if busy:
            raise OneCReadError("1С уже выполняет проверку.")
        busy = True
        entered.set()
        await release.wait()
        return snapshot()

    flow.worker.read_current.side_effect = read
    first = asyncio.create_task(flow.click())
    await entered.wait()
    await flow.click()
    assert any("уже выполняет" in call.text for call in messages(flow))
    release.set()
    await first
    assert sum("Сверка с открытым" in call.text for call in messages(flow)) == 1
