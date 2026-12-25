"""History through Telegram updates, with synthetic 1C and no network."""

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.methods import (
    AnswerCallbackQuery,
    DeleteMessage,
    EditMessageCaption,
    EditMessageMedia,
    EditMessageText,
    SendMessage,
)
from aiogram.types import CallbackQuery, Chat, Message, Update, User

from zakaz.bot import BotController, _history_detail, _HistoryView
from zakaz.config import Settings
from zakaz.one_c_search import OrderCandidate
from zakaz.onec_snapshot import OneCSnapshot, SnapshotDocument, SnapshotLine, parse_one_c_snapshot


def rows(count):
    return tuple(OrderCandidate(number=f"TEST-{n:02}", date=f"{n:02}.11.2026", plate="А123ВС77")
                 for n in range(count, 0, -1))


def details(row):
    return OneCSnapshot(document=SnapshotDocument(number=row.number, date=row.date), plate=row.plate,
                        vehicle_display=row.plate, mileage=120400,
                        works=[SnapshotLine(name="Замена масла", quantity_actual=1, unit="шт.", amount=1200)],
                        materials=[SnapshotLine(name="Масло моторное", quantity_actual="4.5", unit="л")])


PDF_BYTES = b"%PDF-1.7\nsynthetic export for transport test\n%%EOF"


def order_document(row):
    return SimpleNamespace(snapshot=details(row), pdf=PDF_BYTES)


@pytest.fixture
async def history_flow():
    access = SimpleNamespace(role="worker")
    service = SimpleNamespace(get_role=AsyncMock(side_effect=lambda _: access.role))
    reader = SimpleNamespace(history=AsyncMock(return_value=rows(7)),
                             history_order_with_pdf=AsyncMock(side_effect=order_document),
                             search_plates=AsyncMock(return_value=()))
    controller = BotController(service, Settings(_env_file=None, test_mode=False, one_c_read_enabled=True),
                               one_c_reader=reader)
    dp = Dispatcher(events_isolation=SimpleEventIsolation())
    dp.include_router(controller.router)
    calls = []
    now = datetime.now(timezone.utc)
    sequence = 0
    sent_messages = 0

    class LocalBot(Bot):
        async def __call__(self, method, request_timeout=None):
            nonlocal sent_messages
            calls.append(method)
            if isinstance(method, SendMessage):
                sent_messages += 1
                return Message(message_id=49 + sent_messages, date=now, chat=Chat(id=method.chat_id, type="private"),
                               from_user=User(id=self.id, is_bot=True, first_name="Бот"), text=method.text)
            return True

    bot = LocalBot("123456:" + "A" * 35)

    async def update(text=None, *, data=None, user_id=42, chat_id=None, group=False, message_id=50):
        nonlocal sequence
        sequence += 1
        user = User(id=user_id, is_bot=False, first_name="Тест")
        chat = Chat(id=chat_id or user_id, type="group" if group else "private")
        msg = Message(message_id=message_id, date=now, chat=chat, from_user=user, text=text or "История заказов")
        event = (Update(update_id=sequence, message=msg) if data is None else
                 Update(update_id=sequence, callback_query=CallbackQuery(
                     id=str(sequence), chat_instance="test", from_user=user, message=msg, data=data)))
        await dp.feed_update(bot, event)

    yield SimpleNamespace(update=update, reader=reader, calls=calls, access=access,
                          controller=controller, dp=dp, bot=bot)
    await controller.close()
    await dp.fsm.close()
    await bot.session.close()


def delivery(f):
    return [c for c in f.calls if isinstance(c, (EditMessageText, SendMessage))]


def documents(f):
    return [c for c in f.calls if isinstance(c, EditMessageMedia)]


async def test_cached_menu_and_pdf_use_their_own_verification_times(history_flow):
    from zakaz.fleet_sync import CachedHistoryReader
    from zakaz.one_c_worker import HistoryOrderDocument

    f = history_flow
    orders = rows(5)
    header_at = datetime(2026, 11, 18, 0, 12, tzinfo=timezone.utc)
    pdf_at = datetime(2026, 11, 17, 22, 5, tzinfo=timezone.utc)
    store = SimpleNamespace(
        history_with_time=AsyncMock(return_value=(orders, header_at)),
        document=AsyncMock(return_value=HistoryOrderDocument(details(orders[0]), PDF_BYTES, pdf_at)),
    )
    f.controller.one_c_reader = CachedHistoryReader(store, f.reader)
    await f.update(orders[0].plate)
    menu, = delivery(f)
    assert "Сверено с 1С 18.11.2026 в 03:12 МСК" in menu.text
    await f.update(data=buttons(menu)[0].callback_data)
    card, = documents(f)
    assert "Сверено с 1С 18.11.2026 в 01:05 МСК" in card.media.caption
    assert card.media.media.data == PDF_BYTES
    f.reader.history.assert_not_awaited()
    f.reader.history_order_with_pdf.assert_not_awaited()


def buttons(msg):
    return [row[0] for row in msg.reply_markup.inline_keyboard]


def test_history_button_shows_reason_from_1c_and_formats_missing_values():
    plate = "А123ВС77"
    page = _HistoryView(plate, (
        OrderCandidate("1", "17.11.2026 12:50:01", plate, 124500, ("Другая работа",), reason=" Замена\n масла 🛠 "),
        OrderCandidate("2", "08.10.2026", plate, 0, reason="   "),
        OrderCandidate("3", "25.09.2026", plate, reason=None),
        OrderCandidate("4", "31.08.2026", plate, reason="Диагностика двигателя при постороннем шуме на холостом ходу"),
    ))
    labels = [row[0].text for row in page.page()[1].inline_keyboard]
    assert labels == [
        "17.11.26 · 124 500 км · Замена масла 🛠", "08.10.26 · 0 км · Не указана",
        "25.09.26 · — км · Причина недоступна", "31.08.26 · — км · Диагностика двигателя при…", "Ещё",
    ]


def test_colliding_history_buttons_keep_visible_identity_and_original_callbacks():
    plate = "А123ВС77"
    reason = "Плановое техническое обслуживание и замена "
    orders = tuple(OrderCandidate(number, f"17.11.2026 {time}", plate, 114000, reason=reason + item)
                   for number, time, item in (("01", "12:10:21", "масла"), ("01", "09:15:00", "свечей"),
                                              ("02", "07:00:01", "фильтра")))
    view = _HistoryView(plate, orders)
    buttons = [row[0] for row in view.page()[1].inline_keyboard[:-1]]
    assert len({button.text for button in buttons}) == len(orders)
    assert [button.text.split(" · ")[0] for button in buttons] == [
        "17.11.26 12:10:21 №01", "17.11.26 09:15:00 №01", "17.11.26 №02",
    ]
    assert [button.callback_data for button in buttons] == [f"hist:{view.token}:{i}" for i in range(3)]


PLATES = ("А501ВС77", "В501ЕК197", "Е501КН50", "М501ОТ797", "Р501УХ777", "С501КО77", "Т501МА97")


@pytest.mark.parametrize(("request_text", "searched"), [
    ("м501от", "М501ОТ"), ("m 501", "М501"), ("501", "501"), ("М501ОТ797", None),
])
async def test_unique_plate_opens_history_without_an_intermediate_choice(history_flow, request_text, searched):
    f = history_flow
    f.reader.search_plates.return_value = ("М501ОТ797",)
    f.reader.history.side_effect = lambda plate: tuple(OrderCandidate(o.number, o.date, plate) for o in rows(7))
    await f.update(request_text)
    if searched:
        f.reader.search_plates.assert_awaited_once_with(searched)
    else:
        f.reader.search_plates.assert_not_awaited()
    f.reader.history.assert_awaited_once_with("М501ОТ797")
    first, = delivery(f)
    assert first.text.startswith("История заказов · М501ОТ797") and len(buttons(first)) == 6


async def test_fragment_choice_paging_select_and_history_share_one_message(history_flow):
    f = history_flow
    f.reader.search_plates.return_value = PLATES
    f.reader.history.side_effect = lambda plate: tuple(OrderCandidate(o.number, o.date, plate) for o in rows(7))
    await f.update("501")
    first, = delivery(f)
    assert "Выберите госномер" in first.text
    assert [button.text for button in buttons(first)] == [*PLATES[:5], "Ещё"]
    f.reader.history.assert_not_awaited()
    await f.update(data=buttons(first)[-1].callback_data)
    last = delivery(f)[-1]
    assert [button.text for button in buttons(last)] == [*PLATES[5:], "Назад"]
    await f.update(data=buttons(last)[-1].callback_data)
    current = delivery(f)[-1]
    assert current.text == first.text
    await f.update(data=buttons(first)[0].callback_data)
    f.reader.history.assert_not_awaited()
    await f.update(data=buttons(current)[3].callback_data)
    f.reader.history.assert_awaited_once_with("М501ОТ797")
    history = delivery(f)[-1]
    assert history.text.startswith("История заказов · М501ОТ797") and len(buttons(history)) == 6
    await f.update(data=buttons(history)[-1].callback_data)
    assert "6–7 из 7" in delivery(f)[-1].text
    assert sum(isinstance(m, SendMessage) for m in delivery(f)) == 1
    assert all(isinstance(m, EditMessageText) and m.message_id == 50 for m in delivery(f)[1:])


@pytest.mark.parametrize("condition", ["foreign", "other_message", "group", "role", "expired", "superseded"])
async def test_plate_choice_rejects_stale_and_foreign_press(history_flow, monkeypatch, condition):
    f = history_flow
    f.reader.search_plates.return_value = PLATES
    await f.update("501")
    choose = buttons(delivery(f)[0])[0].callback_data
    if condition == "role":
        f.access.role = "admin"
    if condition == "expired":
        from zakaz import bot as module
        monkeypatch.setattr(module, "monotonic", lambda: float("inf"))
    if condition == "superseded":
        await f.update("501")
    f.calls.clear()
    await f.update(data=choose, user_id=43 if condition == "foreign" else 42,
                   message_id=51 if condition == "other_message" else 50, group=condition == "group")
    f.reader.history.assert_not_awaited()
    assert not delivery(f)


async def test_empty_and_wrong_fragment_matches_never_open_history(history_flow):
    f = history_flow
    await f.update("м501")
    assert "не найден" in delivery(f)[-1].text and delivery(f)[-1].reply_markup is None
    f.reader.search_plates.return_value = ("М501ОТ797", "А321ВС77")
    await f.update("м501")
    assert not delivery(f)[-1].reply_markup and "А321ВС77" not in delivery(f)[-1].text
    f.reader.history.assert_not_awaited()


async def test_access_rechecked_between_unique_lookup_and_history(history_flow):
    f = history_flow

    async def revoke(query):
        f.access.role = None
        return ("М501ОТ797",)

    f.reader.search_plates.side_effect = revoke
    await f.update("501")
    f.reader.search_plates.assert_awaited_once()
    f.reader.history.assert_not_awaited()
    assert not delivery(f)


async def test_unsuccessful_choice_can_retry_in_the_same_message(history_flow):
    f = history_flow
    f.reader.search_plates.return_value = PLATES
    await f.update("501")
    first, = delivery(f)
    selected = buttons(first)[3].callback_data
    f.reader.history.return_value = ()
    await f.update(data=selected)
    error = delivery(f)[-1]
    assert isinstance(error, EditMessageText) and "Заказов для М501ОТ797 в 1С не найдено" in error.text
    f.reader.history.return_value = tuple(OrderCandidate(o.number, o.date, "М501ОТ797") for o in rows(7))
    await f.update(data=buttons(error)[3].callback_data)
    restored = delivery(f)[-1]
    assert restored.text.startswith("История заказов · М501ОТ797") and restored.message_id == error.message_id == 50
    assert sum(isinstance(m, SendMessage) for m in delivery(f)) == 1


async def test_refused_edit_keeps_one_history_message_and_the_same_button_can_retry(history_flow, monkeypatch):
    f = history_flow
    await f.update("А123ВС77")
    first, = delivery(f)
    more = buttons(first)[-1].callback_data
    send = type(f.bot).__call__
    refused = False

    async def reject_first_edit(bot, method, request_timeout=None):
        nonlocal refused
        if isinstance(method, EditMessageText) and not refused:
            refused = True
            raise TelegramBadRequest(method=method, message="message can't be edited")
        return await send(bot, method, request_timeout)

    monkeypatch.setattr(type(f.bot), "__call__", reject_first_edit)
    await f.update(data=more)
    assert refused and delivery(f) == [first]
    await f.update(data=more)
    first, second = delivery(f)
    assert isinstance(second, EditMessageText) and second.message_id == 50 and "6–7 из 7" in second.text
    assert f.reader.history.await_count == 1


async def test_plate_history_pages_and_detail_edit_the_same_message(history_flow):
    f = history_flow
    await f.update("a123bc77")
    f.reader.history.assert_awaited_once_with("А123ВС77")
    first, = delivery(f)
    initial = buttons(first)
    assert isinstance(first, SendMessage) and "1–5 из 7" in first.text
    assert [b.text for b in initial[:-1]] == [
        f"{day:02}.11.26 · — км · Причина недоступна" for day in range(7, 2, -1)
    ]
    assert initial[-1].text == "Ещё" and all(len(b.callback_data.encode()) <= 64 for b in initial)
    await f.update(data=initial[-1].callback_data)
    second = delivery(f)[-1]
    assert isinstance(second, EditMessageText) and "6–7 из 7" in second.text
    tail = buttons(second)
    assert [b.text for b in tail] == [
        "02.11.26 · — км · Причина недоступна", "01.11.26 · — км · Причина недоступна", "Ещё",
    ]
    await f.update(data=tail[-1].callback_data)
    assert isinstance(f.calls[-1], AnswerCallbackQuery) and "Больше заказов нет" in f.calls[-1].text
    assert len(delivery(f)) == 2
    await f.update(data=tail[0].callback_data)
    detail, = documents(f)
    f.reader.history_order_with_pdf.assert_awaited_once_with(rows(7)[5])
    assert "TEST-02" in detail.media.caption and "Замена масла" in detail.media.caption and "4,5 л" in detail.media.caption
    back, = buttons(detail)
    assert back.text == "Назад к истории"
    assert detail.chat_id == 42 and detail.message_id == 50
    file = detail.media.media
    assert file.data == PDF_BYTES and file.filename == "Заказ-наряд_TEST-02_А123ВС77.pdf"
    await f.update(data=back.callback_data)
    menu = delivery(f)[-1]
    assert isinstance(menu, SendMessage) and menu.text == second.text
    deleted, = [method for method in f.calls if isinstance(method, DeleteMessage)]
    assert f.calls.index(menu) < f.calls.index(deleted) and deleted.message_id == 50 and deleted.chat_id == 42
    await f.update(data=back.callback_data)
    assert delivery(f)[-1] is menu
    await f.update(data=buttons(menu)[1].callback_data, message_id=51)
    assert documents(f)[-1].message_id == 51 and "TEST-01" in documents(f)[-1].media.caption
    assert f.reader.history.await_count == 1


async def test_repeated_press_uploads_the_selected_order_only_once(history_flow):
    f = history_flow
    await f.update("А123ВС77")
    action = buttons(delivery(f)[0])[0].callback_data
    await asyncio.gather(f.update(data=action), f.update(data=action))
    f.reader.history_order_with_pdf.assert_awaited_once_with(rows(7)[0])
    assert len(documents(f)) == 1


@pytest.mark.parametrize("failure", ["export", "upload"])
async def test_missing_pdf_keeps_details_and_the_return_button(history_flow, monkeypatch, failure):
    f = history_flow
    if failure == "export":
        f.reader.history_order_with_pdf.side_effect = lambda row: SimpleNamespace(snapshot=details(row), pdf=None)
    else:
        send = type(f.bot).__call__

        async def refuse_upload(bot, method, request_timeout=None):
            if isinstance(method, EditMessageMedia):
                raise TelegramBadRequest(method=method, message="document failed")
            return await send(bot, method, request_timeout)

        monkeypatch.setattr(type(f.bot), "__call__", refuse_upload)
    await f.update("А123ВС77")
    first, = delivery(f)
    await f.update(data=buttons(first)[0].callback_data)
    detail = delivery(f)[-1]
    assert not documents(f)
    assert "PDF" in detail.text and "Замена масла" in detail.text and "Масло моторное" in detail.text
    back, = buttons(detail)
    await f.update(data=back.callback_data)
    assert delivery(f)[-1].text == first.text


async def test_failed_return_to_list_keeps_the_same_pdf_navigation(history_flow, monkeypatch):
    f = history_flow
    await f.update("А123ВС77")
    first, = delivery(f)
    await f.update(data=buttons(first)[0].callback_data)
    card, = documents(f)
    back, = buttons(card)
    send = type(f.bot).__call__

    async def refuse_new_menu(bot, method, request_timeout=None):
        if isinstance(method, SendMessage):
            raise TelegramBadRequest(method=method, message="delivery failed")
        return await send(bot, method, request_timeout)

    monkeypatch.setattr(type(f.bot), "__call__", refuse_new_menu)
    await f.update(data=back.callback_data)
    assert delivery(f) == [first]
    assert not any(isinstance(call, DeleteMessage) for call in f.calls)
    monkeypatch.setattr(type(f.bot), "__call__", send)
    await f.update(data=back.callback_data)
    assert len(delivery(f)) == 2 and delivery(f)[-1].text == first.text


async def test_failed_deletion_preserves_new_menu_and_old_card_cannot_issue_another(history_flow, monkeypatch):
    f = history_flow
    await f.update("А123ВС77")
    first, = delivery(f)
    await f.update(data=buttons(first)[0].callback_data)
    back, = buttons(documents(f)[0])
    send = type(f.bot).__call__

    async def refuse_delete(bot, method, request_timeout=None):
        if isinstance(method, DeleteMessage):
            raise TimeoutError
        return await send(bot, method, request_timeout)

    monkeypatch.setattr(type(f.bot), "__call__", refuse_delete)
    await f.update(data=back.callback_data)
    menu = delivery(f)[-1]
    assert menu.text == first.text and menu is not first
    await f.update(data=back.callback_data)
    assert delivery(f) == [first, menu]
    await f.update(data=buttons(menu)[1].callback_data, message_id=51)
    assert documents(f)[-1].message_id == 51


async def test_confirm_uncertain_pdf_edit_without_reuploading(history_flow, monkeypatch):
    f = history_flow
    await f.update("А123ВС77")
    first, = delivery(f)
    send = type(f.bot).__call__
    confirmed = []

    async def lose_acknowledgment(bot, method, request_timeout=None):
        if isinstance(method, EditMessageMedia):
            await send(bot, method, request_timeout)
            raise TimeoutError
        if isinstance(method, EditMessageCaption):
            confirmed.append(method)
            raise TelegramBadRequest(method=method, message="Bad Request: message is not modified")
        return await send(bot, method, request_timeout)

    monkeypatch.setattr(type(f.bot), "__call__", lose_acknowledgment)
    await f.update(data=buttons(first)[0].callback_data)
    card, = documents(f)
    check, = confirmed
    assert check.message_id == card.message_id and check.caption == card.media.caption
    assert check.reply_markup == card.reply_markup and delivery(f) == [first]
    await f.update(data=buttons(card)[-1].callback_data)
    assert delivery(f)[-1].text == first.text and len(delivery(f)) == 2


async def test_confirm_uncertain_caption_page_and_keep_navigation(history_flow, monkeypatch):
    f = history_flow
    row, = rows(1)
    line = SnapshotLine(name="Длинная строка " * 10)
    f.reader.history_order_with_pdf.side_effect = lambda _: SimpleNamespace(
        snapshot=details(row).model_copy(update={"works": [line] * 10}), pdf=PDF_BYTES)
    f.reader.history.return_value = (row,)
    await f.update(row.plate)
    await f.update(data=buttons(delivery(f)[0])[0].callback_data)
    card, = documents(f)
    send = type(f.bot).__call__
    pages = []

    async def lose_page_ack(bot, method, request_timeout=None):
        if isinstance(method, EditMessageCaption):
            pages.append(method)
            if len(pages) == 1:
                raise TimeoutError
            raise TelegramBadRequest(method=method, message="Bad Request: message is not modified")
        return await send(bot, method, request_timeout)

    monkeypatch.setattr(type(f.bot), "__call__", lose_page_ack)
    await f.update(data=buttons(card)[0].callback_data)
    assert len(pages) == 2 and pages[0].caption == pages[1].caption and pages[0].reply_markup == pages[1].reply_markup
    await f.update(data=buttons(pages[-1])[-1].callback_data)
    assert len(delivery(f)) == 2 and len(documents(f)) == 1


@pytest.mark.parametrize("condition", ["foreign", "other_message", "group", "role", "superseded", "old_page", "expired"])
async def test_history_rejects_stale_and_foreign_callbacks_without_reads(history_flow, condition, monkeypatch):
    f = history_flow
    await f.update("А123ВС77")
    page = buttons(delivery(f)[-1])
    action = page[0].callback_data
    if condition == "role":
        f.access.role = "admin"
    elif condition == "superseded":
        await f.update("А123ВС77")
    elif condition == "old_page":
        await f.update(data=page[-1].callback_data)
    elif condition == "expired":
        from zakaz import bot as module
        monkeypatch.setattr(module, "monotonic", lambda: float("inf"))
    f.calls.clear()
    await f.update(data=action, user_id=43 if condition == "foreign" else 42,
                   message_id=51 if condition == "other_message" else 50, group=condition == "group")
    f.reader.history_order_with_pdf.assert_not_awaited()
    assert not documents(f)
    assert not delivery(f)


@pytest.mark.parametrize("condition", ["group", "admin", "disabled", "not_plate", "extra_text"])
async def test_history_requires_worker_in_private_chat_and_standalone_plate(history_flow, condition):
    f = history_flow
    if condition == "admin":
        f.access.role = "admin"
    if condition == "disabled":
        f.controller.settings.one_c_read_enabled = False
    await f.update({"not_plate": "текст", "extra_text": "заказ А123ВС77"}.get(condition, "А123ВС77"),
                   group=condition == "group")
    f.reader.history.assert_not_awaited()


async def test_history_empty_and_revoked_access_do_not_disclose_order(history_flow):
    f = history_flow
    f.reader.history.return_value = ()
    await f.update("А123ВС77")
    assert "не найд" in delivery(f)[0].text.lower() and delivery(f)[0].reply_markup is None
    f.calls.clear()

    async def revoke(_):
        f.access.role = None
        return rows(1)

    f.reader.history.side_effect = revoke
    await f.update("А123ВС77")
    assert not any("TEST-" in msg.text for msg in delivery(f))


@pytest.mark.parametrize("text", ["А123ВС77", "м501", "501"])
async def test_active_editor_keeps_plate_message(history_flow, text):
    from zakaz.bot_editing import DraftEdit

    f = history_flow
    state = f.dp.fsm.get_context(bot=f.bot, user_id=42, chat_id=42)
    await state.set_state(DraftEdit.value)
    await state.update_data(prompt_message_id=999)
    await f.update(text)
    assert "Ответьте на вопрос о поле" in delivery(f)[-1].text
    f.reader.search_plates.assert_not_awaited()
    f.reader.history.assert_not_awaited()


@pytest.mark.parametrize("changed", ["plate", "document", "role"])
async def test_selected_history_details_must_match_and_access_must_persist(history_flow, changed):
    f = history_flow
    await f.update("А123ВС77")
    action = buttons(delivery(f)[-1])[0].callback_data
    f.calls.clear()

    def invalidated(row):
        result = order_document(row)
        if changed == "role":
            f.access.role = None
        else:
            result.snapshot = result.snapshot.model_copy(update=(
                {"plate": "В321ХХ77"} if changed == "plate" else
                {"document": SnapshotDocument(number="OTHER", date=row.date)}))
        return result

    f.reader.history_order_with_pdf.side_effect = invalidated
    await f.update(data=action)
    assert not documents(f)
    assert not any("Масло моторное" in m.text or "OTHER" in m.text for m in delivery(f))


async def test_long_order_pages_all_rows_of_the_same_pdf_without_uploading_again(history_flow):
    f = history_flow
    record, = rows(1)
    f.reader.history.return_value = (record,)
    lines = [SnapshotLine(name=f"Деталь-{n:03} " + "полное название " * 5, quantity_actual=2, unit="шт.")
             for n in range(40)]
    f.reader.history_order_with_pdf.side_effect = lambda _: SimpleNamespace(
        snapshot=details(record).model_copy(update={"works": lines[:20], "materials": lines[20:]}),
        pdf=PDF_BYTES)
    await f.update(record.plate)
    await f.update(data=buttons(delivery(f)[0])[0].callback_data)
    detail, = documents(f)
    captions = [detail.media.caption]
    for _ in range(len(lines)):
        navigation = [b for row in detail.reply_markup.inline_keyboard for b in row]
        assert "Назад к истории" in [b.text for b in navigation]
        following = next((b for b in navigation if b.text == "Далее"), None)
        if following is None:
            break
        await f.update(data=following.callback_data)
        detail = f.calls[-1]
        assert isinstance(detail, EditMessageCaption) and detail.message_id == 50
        captions.append(detail.caption)
    all_text = "\n".join(captions)
    assert len(captions) > 1 and all(len(c.encode("utf-16-le")) // 2 <= 1024 for c in captions)
    assert all(all_text.count(f"Деталь-{n:03}") == 1 for n in range(len(lines)))
    assert len(documents(f)) == 1
    previous = next(b for b in navigation if b.text == "Назад")
    await f.update(data=previous.callback_data)
    assert f.calls[-1].caption == captions[-2]
    f.reader.history_order_with_pdf.assert_awaited_once()


@pytest.mark.parametrize("kind", ["works", "materials"])
@pytest.mark.parametrize("expected,visible,truncated", [(None, False, False), (2, True, False), (1, True, True)])
def test_history_reports_completeness_per_table(kind, expected, visible, truncated):
    order, = rows(1)
    sections = {"general": {"fields": {"vehicle": order.plate}}}
    for section, caption in (("works", "Работа"), ("materials", "Номенклатура")):
        sections[section] = {
            "columns": [{"index": 0, "text": caption, "visible": True}],
            "rows": [{"index": 0, "cells": ["Видимая строка"], "truncated": truncated}]
            if section == kind and visible else [],
            "counter": {"expected": expected if section == kind else 0},
        }
    snapshot = parse_one_c_snapshot({
        "schema": "zakaz.local-document.v1", "document": {"number": order.number, "date": order.date},
        "sections": sections, "status": {"row_counts_verified": False},
    })
    text = _history_detail(order, snapshot)
    works, materials = text.split("\nРаботы\n")[1].split("\n\nМатериалы\n")
    partial, complete = (works, materials) if kind == "works" else (materials, works)
    assert complete == "Строк нет."
    if visible:
        assert "Видимая строка" in partial and "Полнота не подтверждена." in partial
    else:
        assert partial == "Количество строк в 1С не подтверждено."
