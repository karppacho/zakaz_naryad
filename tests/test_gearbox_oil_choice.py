"""Photo orders: choose a gearbox oil from stock, then answer the volume question."""

from decimal import Decimal

import pytest
from aiogram.methods import SendMessage
from aiogram.types import ForceReply
from sqlalchemy import select
from test_oil_clarification import (
    engine_choice,
    oil_button,
    oil_chat,  # noqa: F401
    question,
    unknown_engine,
    volume_question,
)

from zakaz.bot import edit_draft
from zakaz.catalog import CatalogItem, CatalogSnapshot
from zakaz.catalog_store import CatalogStore
from zakaz.oil_store import OilSpec, remember_oil
from zakaz.service_oils import pending_oils
from zakaz.storage import OilPromptRow, OilStandardRow, OilVehicleRow

TITLE = "Уточните масло КПП\nКакое трансмиссионное масло залили?"
OILS = (
    ("Rolf Professional DSG/DCT", "Масло трансмисионное синтетическое Rolf Professional DSG/DCT"),
    ("Rolf Professional CVTF Multi", "Масло АКПП Rolf professional CVTF Multi"),
    ("Rolf Professional Dexron VI", "Масло АКПП Rolf Professional Dexron VI"),
)
OTHER = "Масло АКПП Test ATF Multi"
ENGINE = "Масло моторное Sintec Platinum 7000 SAE 5W-40"


async def stock(service, *, remove=None):
    items = [CatalogItem(id=f"gear-{i}", name=name) for i, (_, name) in enumerate(OILS) if name != remove]
    items.extend([CatalogItem(id="other", name=OTHER), CatalogItem(id="engine", name=ENGINE)])
    await CatalogStore(service.sessions).replace(
        "materials", CatalogSnapshot(source_sha256=("a" if remove is None else "c") * 64, items=items),
        expected_count=len(items),
    )


def gearbox_choice(bot):
    menus = [m for m in bot.outbox if m.text == TITLE and m.reply_markup]
    assert len(menus) == 1, "Ожидается отдельная клавиатура выбора масла КПП"
    menu, = menus
    assert [[b.text for b in row] for row in menu.reply_markup.inline_keyboard] == [
        *[[label] for label, _ in OILS], ["Другое масло"], ["Отмена"],
    ]
    return menu


async def open_photo(chat, *, mixed=False):
    restart, service, bot, msg, _ = chat
    ctrl = restart()
    record = await unknown_engine(service, service_name="ТО ДВС и КПП" if mixed else "ТО АКПП")
    await stock(service)
    await ctrl._show_draft(msg(), 200, record.id)
    menu = engine_choice(bot) if mixed else gearbox_choice(bot)
    card = ctrl.order_chat.card(200, record.id)
    assert card is not None and card < menu.message_id
    return record, menu


@pytest.mark.parametrize(("index", "reply"), [(0, "6,5 л"), (1, "6.5"), (2, "6,5")])
async def test_gearbox_stock_and_volume_survive_restart_and_repeat(oil_chat, index, reply):  # noqa: F811
    restart, service, bot, _, send = oil_chat
    record, menu = await open_photo(oil_chat)
    label, name = OILS[index]
    callback = oil_button(menu, label)
    restart()
    await send(reply=menu, callback=callback)
    selected = next(m for m in reversed(bot.outbox) if m.message_id == menu.message_id)
    assert selected.text == name
    assert [[b.text for b in row] for row in selected.reply_markup.inline_keyboard] == [["Отмена"]]
    volume = volume_question(bot)
    assert volume.message_id != menu.message_id
    method = next(c for c in bot.calls if isinstance(c, SendMessage) and c.text == volume.text)
    assert isinstance(method.reply_markup, ForceReply) and method.reply_markup.force_reply
    assert method.reply_markup.input_field_placeholder == "Например, 5,5 л"
    await send(reply=menu, callback=callback)
    await send(reply=menu, callback=oil_button(menu, OILS[(index + 1) % len(OILS)][0]))
    assert [m.message_id for m in bot.outbox if m.text == volume.text] == [volume.message_id]
    assert await service.get_draft(200, record.id) == record
    restart()
    await send("0 л", volume)
    assert "Введите объём в литрах" in bot.outbox[-1].text
    await send(reply, volume)
    saved = await service.get_draft(200, record.id)
    answer = saved.content.service_oil_answers["gearbox"]
    assert (answer.name, answer.catalog_id, answer.litres) == (name, f"gear-{index}", Decimal("6.5"))
    assert not pending_oils(saved.content)
    assert [(m.name, m.quantity, m.unit) for m in saved.content.materials] == [(name, Decimal("6.5"), "л")]
    await send("7 л", volume)
    assert await service.get_draft(200, record.id) == saved


@pytest.mark.parametrize("after_choice", [False, True])
async def test_cancel_gearbox_does_not_save_a_late_answer(oil_chat, after_choice):  # noqa: F811
    restart, service, bot, _, send = oil_chat
    record, menu = await open_photo(oil_chat)
    if after_choice:
        await send(reply=menu, callback=oil_button(menu, OILS[0][0]))
        volume = volume_question(bot)
        menu = next(m for m in reversed(bot.outbox) if m.message_id == menu.message_id)
    restart()
    await send(reply=menu, callback=oil_button(menu, "Отмена"))
    if after_choice:
        await send("5,5 л", volume)
    assert await service.get_draft(200, record.id) == record
    async with service.sessions() as session:
        assert await session.get(OilPromptRow, (200, menu.message_id)) is None
        assert await session.scalar(select(OilStandardRow)) is None


async def test_other_gearbox_oil_uses_the_manual_stock_question(oil_chat):  # noqa: F811
    restart, service, bot, _, send = oil_chat
    record, menu = await open_photo(oil_chat)
    await send(reply=menu, callback=oil_button(menu, "Другое масло"))
    manual = question(bot, "КПП")
    await send(reply=menu, callback=oil_button(menu, "Другое масло"))
    await send(reply=menu, callback=oil_button(menu, OILS[0][0]))
    assert [m.message_id for m in bot.outbox if m.text == manual.text] == [manual.message_id]
    assert f"Заказ № {record.content.source_number}" in manual.text
    assert "Название масла; 4,5 л." in manual.text
    assert not any(m.text.startswith("Сколько литров") for m in bot.outbox)
    restart()
    await send(f"{OTHER}; 4,5 л", manual)
    saved = await service.get_draft(200, record.id)
    answer = saved.content.service_oil_answers["gearbox"]
    assert (answer.name, answer.catalog_id, answer.litres) == (OTHER, "other", Decimal("4.5"))
    assert not pending_oils(saved.content)


async def test_reopened_keyboard_closes_old_manual_reply_even_if_version_unchanged(oil_chat):  # noqa: F811
    restart, service, bot, msg, send = oil_chat
    record, menu = await open_photo(oil_chat)
    await send(reply=menu, callback=oil_button(menu, "Другое масло"))
    old = question(bot, "КПП")
    await restart()._show_draft(msg(), 200, record.id)
    new = next(m for m in reversed(bot.outbox) if m.text == TITLE)
    assert new.message_id != menu.message_id
    await send(reply=new, callback=oil_button(new, OILS[0][0]))
    volume = volume_question(bot)
    await send(f"{OTHER}; 4 л", old)
    assert await service.get_draft(200, record.id) == record
    await send("6 л", volume)
    saved = await service.get_draft(200, record.id)
    assert saved.content.service_oil_answers["gearbox"].name == OILS[0][1]


@pytest.mark.parametrize(("gearbox", "work"), [
    ("МКПП", "ТО КПП"), ("", "ТО КПП"), ("АКПП", "ТО МКПП"),
])
async def test_no_automatic_transmission_oils_for_manual_or_uncertain_box(oil_chat, gearbox, work):  # noqa: F811
    restart, service, bot, msg, _ = oil_chat
    record = await unknown_engine(service, service_name=work)
    await stock(service)
    async with service.sessions.begin() as session:
        vehicle = await session.scalar(select(OilVehicleRow))
        vehicle.gearbox = gearbox
    await restart()._show_draft(msg(), 200, record.id)
    assert "Название масла; 4,5 л." in question(bot, "КПП").text
    assert not any(m.text == TITLE for m in bot.outbox)


@pytest.mark.parametrize(("gearbox", "index"), [("ВАРИАТОР", 1), ("РОБОТ", 0)])
async def test_specific_gearbox_shows_only_its_product(oil_chat, gearbox, index):  # noqa: F811
    restart, service, bot, msg, _ = oil_chat
    record = await unknown_engine(service, service_name="ТО КПП")
    await stock(service)
    async with service.sessions.begin() as session:
        vehicle = await session.scalar(select(OilVehicleRow))
        vehicle.gearbox = gearbox
    await restart()._show_draft(msg(), 200, record.id)
    menu = next(m for m in bot.outbox if m.text == TITLE)
    assert [b.text for row in menu.reply_markup.inline_keyboard for b in row] == [
        OILS[index][0], "Другое масло", "Отмена",
    ]


async def test_previous_vehicle_gearbox_answer_still_accepts_yes(oil_chat):  # noqa: F811
    restart, service, bot, msg, send = oil_chat
    record = await unknown_engine(service, service_name="ТО КПП")
    await stock(service)
    async with service.sessions.begin() as session:
        assert await remember_oil(session, record.content, "gearbox", OilSpec(OILS[1][1], Decimal("6")))
    await restart()._show_draft(msg(), 200, record.id)
    prompt = question(bot, "КПП")
    assert OILS[1][1] in prompt.text and "ответьте «да»" in prompt.text
    assert not any(m.text == TITLE for m in bot.outbox)
    await send("да", prompt)
    saved = await service.get_draft(200, record.id)
    assert saved.content.service_oil_answers["gearbox"].litres == 6


async def test_changed_gearbox_invalidates_choice_before_volume(oil_chat):  # noqa: F811
    _, service, bot, _, send = oil_chat
    record, menu = await open_photo(oil_chat)
    async with service.sessions.begin() as session:
        vehicle = await session.scalar(select(OilVehicleRow))
        vehicle.gearbox = "МКПП"
    await send(reply=menu, callback=oil_button(menu, OILS[0][0]))
    assert not any(m.text.startswith("Сколько литров") for m in bot.outbox)
    assert await service.get_draft(200, record.id) == record


@pytest.mark.parametrize("with_one", [False, True])
async def test_only_unique_stock_cards_are_offered_or_fall_back_to_manual(oil_chat, with_one):  # noqa: F811
    restart, service, bot, msg, _ = oil_chat
    record = await unknown_engine(service, service_name="ТО АКПП")
    names = [OILS[0][1], OILS[0][1], OILS[1][1] + " (4л)"]
    if with_one:
        names.append(OILS[2][1])
    items = [CatalogItem(id=str(i), name=n) for i, n in enumerate(names)]
    await CatalogStore(service.sessions).replace(
        "materials", CatalogSnapshot(source_sha256="a" * 64, items=items), expected_count=len(items),
    )
    await restart()._show_draft(msg(), 200, record.id)
    menus = [m for m in bot.outbox if m.text == TITLE]
    if with_one:
        assert [row[0].text for row in menus[0].reply_markup.inline_keyboard] == [
            OILS[2][0], "Другое масло", "Отмена",
        ]
    else:
        assert not menus
        assert "Название масла; 4,5 л." in question(bot, "КПП").text


async def test_mixed_photo_keeps_the_engine_answer_when_gearbox_is_chosen(oil_chat):  # noqa: F811
    _, service, bot, _, send = oil_chat
    record, engine = await open_photo(oil_chat, mixed=True)
    assert not any(m.text == TITLE for m in bot.outbox)
    await send(reply=engine, callback=oil_button(engine, "Sintec Platinum 7000 5W-40"))
    motor_volume = volume_question(bot)
    await send("5,5 л", motor_volume)
    menu = gearbox_choice(bot)
    first = await service.get_draft(200, record.id)
    assert pending_oils(first.content) == ("gearbox",)
    motor = first.content.service_oil_answers["engine"]
    assert (motor.name, motor.litres) == (ENGINE, Decimal("5.5"))
    await send(reply=menu, callback=oil_button(menu, OILS[1][0]))
    transmission_volume = volume_question(bot)
    assert transmission_volume.message_id != motor_volume.message_id
    await send("9 л", motor_volume)
    assert await service.get_draft(200, record.id) == first
    await send("7 л", transmission_volume)
    saved = await service.get_draft(200, record.id)
    assert not pending_oils(saved.content)
    assert saved.content.service_oil_answers["engine"] == motor
    gearbox = saved.content.service_oil_answers["gearbox"]
    assert (gearbox.name, gearbox.litres) == (OILS[1][1], Decimal(7))


async def test_foreign_and_outdated_gearbox_buttons_cannot_select_oil(oil_chat):  # noqa: F811
    _, service, bot, _, send = oil_chat
    record, menu = await open_photo(oil_chat)
    choice = oil_button(menu, OILS[2][0])
    await send(reply=menu, callback=choice, user=300)
    assert await service.get_draft(200, record.id) == record
    changed = await service.replace_draft(
        200, record.id, record.version, edit_draft(record.content, "mileage", "103312"),
    )
    await send(reply=menu, callback=choice)
    await send(reply=menu, callback=oil_button(menu, "Другое масло"))
    assert not any(m.text.startswith(("Сколько литров", "Уточните масло для ТО КПП")) for m in bot.outbox)
    assert await service.get_draft(200, record.id) == changed


async def test_gearbox_product_removed_before_volume_cannot_be_saved(oil_chat):  # noqa: F811
    _, service, bot, _, send = oil_chat
    record, menu = await open_photo(oil_chat)
    await send(reply=menu, callback=oil_button(menu, OILS[2][0]))
    volume = volume_question(bot)
    await stock(service, remove=OILS[2][1])
    await send("5 л", volume)
    assert "больше не найдена однозначно" in bot.outbox[-1].text
    assert await service.get_draft(200, record.id) == record
    async with service.sessions() as session:
        assert await session.scalar(select(OilStandardRow)) is None
