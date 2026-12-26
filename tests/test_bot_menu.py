import asyncio
from dataclasses import replace

from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendMessage
from aiogram.types import InlineKeyboardMarkup, ReplyKeyboardMarkup, User
from test_bot_editing import editing, png_bytes, prepared_card, preview, review_button  # noqa: F401
from test_test_order_save import DOCUMENT_NUMBER, save_reader, wait_job  # noqa: F401

from zakaz.bot import edit_draft
from zakaz.bot_menu import draft_actions_button, job_keyboard
from zakaz.catalog import enrich_draft
from zakaz.domain import Draft, MaterialProposal, WorkLine
from zakaz.fill_jobs import FillJob, FillJobStore
from zakaz.material_aliases import draft_articles
from zakaz.one_c_fill_form import FillResult
from zakaz.one_c_worker import OneCReadError


def card_button(bot, label):
    for method, result in reversed(bot.responses):
        markup = getattr(method, "reply_markup", None)
        if isinstance(markup, InlineKeyboardMarkup):
            for row in markup.inline_keyboard:
                for button in row:
                    if button.text == label:
                        return button.callback_data, result
    raise AssertionError(label)


async def click(flow, label, **kwargs):
    data, message = card_button(flow.bot, label)
    await flow.callback(data, message=message, **kwargs)


async def test_clear_queue_confirmation_can_go_back_and_clears_only_from_the_original_message(editing):  # noqa: F811
    store = FillJobStore(editing.service.sessions)
    record = editing.record
    job = await store.enqueue(42, record.id, record.version)
    await editing.text("Очередь 1С")
    open_token, queue = card_button(editing.bot, "Очистить очередь")
    assert queue.reply_markup.inline_keyboard[-1][0].callback_data == open_token
    await editing.callback(open_token, message=queue)
    confirm, prompt = card_button(editing.bot, "Очистить")
    assert prompt.message_id == queue.message_id
    assert [[b.text for b in row] for row in prompt.reply_markup.inline_keyboard] == [["Очистить", "Назад"]]
    other = User(id=33, is_bot=False, first_name="Другой")
    await editing.callback(confirm, message=prompt, sender=other)
    assert isinstance(editing.bot.calls[-1], AnswerCallbackQuery) and editing.bot.calls[-1].show_alert
    await click(editing, "Назад")
    await editing.callback(confirm, message=prompt)
    assert isinstance(editing.bot.calls[-1], AnswerCallbackQuery) and editing.bot.calls[-1].show_alert
    assert (await store.list_for_owner(42))[0].row_id == job.row_id

    await click(editing, "Очистить очередь")
    await click(editing, "Очистить")
    changed = editing.bot.calls[-1]
    assert isinstance(changed, EditMessageText) and changed.message_id == queue.message_id
    assert changed.text == "У вас пока нет заданий на заполнение 1С." and changed.reply_markup is None
    assert await store.list_for_owner(42) == []
    assert (await store.get(42, record.id, record.version)).state == "cancelled"


async def test_clear_queue_leaves_job_claimed_while_confirmation_is_open(editing):  # noqa: F811
    store = FillJobStore(editing.service.sessions)
    record = editing.record
    await store.enqueue(42, record.id, record.version)
    await editing.text("Очередь 1С")
    await click(editing, "Очистить очередь")
    await store.claim("browser")
    await click(editing, "Очистить")
    assert any(isinstance(call, AnswerCallbackQuery) and call.show_alert and "изменилась" in call.text
               for call in editing.bot.calls)
    assert (await store.list_for_owner(42))[0].state == "preparing"


async def test_role_keyboard_and_open_draft_without_commands(editing):  # noqa: F811
    await editing.text("/start")
    reply = editing.bot.calls[-1]
    assert isinstance(reply.reply_markup, ReplyKeyboardMarkup)
    assert [[b.text for b in row] for row in reply.reply_markup.keyboard] == [
        ["Новая пачка", "Черновики"], ["История по авто", "Очередь 1С"], ["Помощь"]]
    assert "/" not in reply.text
    await editing.text("Черновики")
    await click(editing, "№324 · М123ВС00")
    assert "324" in editing.bot.calls[-1].text
    await editing.text("Очередь 1С")
    assert "нет заданий" in editing.bot.calls[-1].text
    await editing.text("История по авто")
    assert "недоступна" in editing.bot.calls[-1].text


async def test_drafts_keyboard_sends_one_menu_for_multiple_batches(editing):  # noqa: F811
    await editing.service.create_batch(42)

    await editing.text("Черновики")

    menu, = [method for method in editing.bot.calls if isinstance(method, SendMessage)]
    assert menu.text == "Документы · сбор файлов\nЧерновиков пока нет."
    assert [[button.text for button in row] for row in menu.reply_markup.inline_keyboard] == [
        ["Начать обработку"], ["Ещё пачки"],
    ]
    _, first_page = editing.bot.responses[-1]
    await click(editing, "Ещё пачки")
    older_page = editing.bot.calls[-1]
    assert isinstance(older_page, EditMessageText) and older_page.message_id == first_page.message_id
    await click(editing, "№324 · М123ВС00")
    assert "324" in editing.bot.calls[-1].text
    assert sum(isinstance(method, SendMessage) for method in editing.bot.calls) == 1


async def test_drafts_keyboard_sends_one_empty_menu_to_a_new_worker(editing):  # noqa: F811
    user = User(id=43, is_bot=False, first_name="Новый сотрудник")
    await editing.service.add_worker(1, user.id)

    await editing.text("Черновики", sender=user)

    menu, = editing.bot.calls
    assert isinstance(menu, SendMessage) and menu.reply_markup is None
    assert menu.text == "Открытых черновиков пока нет. Отправьте фото, PDF или нажмите «Новая пачка»."


async def test_drafts_navigation_edits_one_message_through_six_batches(editing):  # noqa: F811
    for _ in range(5):
        await editing.service.create_batch(42)
    batches = await editing.service.list_batches(42)
    await editing.text("Черновики")
    _, first_page = editing.bot.responses[-1]

    for position, batch in enumerate(batches):
        method, current = editing.bot.responses[-1]
        assert current.message_id == first_page.message_id
        assert isinstance(method, EditMessageText if position else SendMessage)
        buttons = {button.text: button.callback_data for row in current.reply_markup.inline_keyboard
                   for button in row}
        if position < len(batches) - 1:
            assert buttons["Начать обработку"] == f"process:{batch.id}"
            await editing.callback(buttons["Ещё пачки"], message=current)
    assert "Ещё пачки" not in buttons
    assert buttons["№324 · М123ВС00"] == f"done:{editing.record.id}"

    await editing.callback(buttons["В начало списка"], message=current)
    assert editing.bot.calls[-1].text == first_page.text
    assert editing.bot.calls[-1].message_id == first_page.message_id
    assert sum(isinstance(method, SendMessage) for method in editing.bot.calls) == 1


async def test_drafts_navigation_keeps_batch_buttons_on_second_draft_page(editing, monkeypatch):  # noqa: F811
    await editing.service.create_batch(42)
    drafts = [editing.record] * 15 + [replace(editing.record, id="another-draft")]
    list_drafts = editing.service.list_drafts

    async def many_drafts(user_id, batch_id, **kwargs):
        return drafts if batch_id == editing.batch.id else await list_drafts(user_id, batch_id, **kwargs)

    monkeypatch.setattr(editing.service, "list_drafts", many_drafts)
    await editing.text("Черновики")
    _, first_page = editing.bot.responses[-1]
    await click(editing, "Ещё пачки")
    await click(editing, "Ещё черновики")
    second_draft_page, page = editing.bot.responses[-1]
    assert isinstance(second_draft_page, EditMessageText)
    assert page.message_id == first_page.message_id
    assert [button.callback_data for row in page.reply_markup.inline_keyboard for button in row
            if button.callback_data.startswith("done:")] == ["done:another-draft"]
    await click(editing, "В начало пачки")
    assert editing.bot.calls[-1].message_id == first_page.message_id
    await click(editing, "Назад")
    assert editing.bot.calls[-1].text == first_page.text
    assert sum(isinstance(method, SendMessage) for method in editing.bot.calls) == 1


async def test_old_batches_callback_with_stale_offset_opens_available_batch(editing):  # noqa: F811
    await editing.callback("batches:5")

    assert len(editing.bot.calls) == 2
    assert isinstance(editing.bot.calls[0], AnswerCallbackQuery)
    assert isinstance(editing.bot.calls[1], EditMessageText)
    assert editing.bot.last_button("№324") == f"done:{editing.record.id}"


async def test_standalone_batch_callback_still_sends_a_batch_card(editing):  # noqa: F811
    await editing.callback(f"batch:{editing.batch.id}:0")

    assert len(editing.bot.calls) == 2
    assert isinstance(editing.bot.calls[0], AnswerCallbackQuery)
    assert isinstance(editing.bot.calls[1], SendMessage)
    assert editing.bot.last_button("№324") == f"done:{editing.record.id}"


async def test_admin_controls_bound_to_confirmation_and_identity(editing):  # noqa: F811
    admin = User(id=1, first_name="A", is_bot=False)
    await editing.text("/start", sender=admin)
    assert [[b.text for b in row] for row in editing.bot.calls[-1].reply_markup.keyboard] == [
        ["Выдать доступ", "Отозвать доступ"], ["Помощь"]]
    await editing.text("Выдать доступ", sender=admin)
    await editing.text("129", sender=admin)
    first_data, first_message = card_button(editing.bot, "Подтвердить")
    await editing.callback(first_data, message=first_message)
    assert await editing.service.get_role(129) != "worker"
    await click(editing, "Отмена", sender=admin)
    await editing.callback(first_data, message=first_message, sender=admin)
    assert await editing.service.get_role(129) != "worker"
    await editing.text("Выдать доступ", sender=admin)
    await editing.text("129", sender=admin)
    await click(editing, "Подтвердить", sender=admin)
    assert await editing.service.get_role(129) == "worker"
    await editing.text("Отозвать доступ", sender=admin)
    await editing.text("129", sender=admin)
    await click(editing, "Подтвердить", sender=admin)
    assert await editing.service.get_role(129) != "worker"


async def test_only_marking_does_not_enqueue_and_modified_callback_denied(editing):  # noqa: F811
    record = editing.record
    btn = draft_actions_button(record)
    card = editing.card.model_copy(update={"reply_markup": InlineKeyboardMarkup(inline_keyboard=[[btn]])})
    await editing.callback(btn.callback_data, message=card)
    await click(editing, "Журнал")
    assert "Журнал черновика" in editing.bot.calls[-1].text
    await editing.callback(f"dv:c:{record.id}:{record.version}", message=card)
    assert isinstance(editing.bot.calls[-1], AnswerCallbackQuery) and editing.bot.calls[-1].show_alert
    await click(editing, "Только отметить проверку")
    assert (await editing.service.get_draft(42, record.id)).reviewed_version == record.version
    assert not await FillJobStore(editing.service.sessions).list_for_owner(42)


async def test_fixed_values_and_menu_navigation_cannot_write_another_field(editing):  # noqa: F811
    record = editing.record
    await editing.callback(f"ef:{record.id}:{record.version}:w0d")
    old_yes = editing.bot.last_button("Да")
    await editing.callback(f"ef:{record.id}:{record.version}:km")
    await editing.callback(old_yes)
    assert isinstance(editing.bot.calls[-1], AnswerCallbackQuery) and editing.bot.calls[-1].show_alert
    prompt = editing.bot.last_prompt()
    await editing.text("Черновики", reply_to=prompt)
    await editing.text("210000", reply_to=prompt)
    current = await editing.service.get_draft(42, record.id)
    assert current.version == record.version
    await editing.callback(f"ef:{current.id}:{current.version}:w0d")
    await editing.callback(editing.bot.last_button("Нет"))
    current = await editing.service.get_draft(42, record.id)
    assert not current.content.works[0].performed
    assert current.version == record.version + 1


def test_edit_article_on_independent_material_clears_old_catalog_binding():
    source = Draft(materials=[MaterialProposal(name="Фильтр", one_c_ref="old", candidates=["old"])])
    updated = edit_draft(source, "material.1.article", "FA12")
    material, = updated.materials
    assert material.article == "FA12" and material.one_c_ref is None and not material.candidates
    assert source.materials[0].one_c_ref == "old"


async def test_remove_and_replace_bracketed_service_articles_survive_edits_and_fill(editing):  # noqa: F811
    initial = editing.record.content.model_copy(deep=True, update={
        "works": [WorkLine(name="ТО ДВС (OLD123)", quantity=1, price=100, amount=100)],
        "materials": [],
    })
    record = await editing.service.replace_draft(42, editing.record.id, editing.record.version, initial)
    assert record.content.works[0].part_codes == ["OLD123"]
    await editing.callback(f"ef:{record.id}:{record.version}:w0c")
    await editing.callback(editing.bot.last_button("Убрать артикулы"))
    record = await editing.service.get_draft(42, record.id)
    assert record.content.works[0].part_codes_reviewed and not draft_articles(record.content)
    assert not any(m.article for m in enrich_draft(record.content, None).materials)
    same_name = edit_draft(record.content, "work.1.name", "ТО ДВС (OLD123)")
    assert same_name.works[0].part_codes_reviewed and not draft_articles(same_name)
    replacement = edit_draft(same_name, "work.1.part_codes", '["NEW456"]')
    replacement = await editing.service.replace_draft(42, record.id, record.version, replacement)
    assert draft_articles(replacement.content) == ["NEW456"]
    assert [m.article for m in enrich_draft(replacement.content, None).materials] == ["NEW456"]
    another = edit_draft(replacement.content, "work.1.name", "ТО ДВС (NEXT789)")
    assert not another.works[0].part_codes_reviewed and another.works[0].part_codes == ["NEXT789"]


async def test_uncertain_test_save_has_no_retry_button_and_stale_preview_has_no_retry(editing):  # noqa: F811
    r = editing.record
    save = FillJob(42, r.id, r.version, "uncertain", 1, mode="test_save", commit_started=True)
    preview_job = FillJob(42, r.id, r.version, "uncertain", 1)
    assert job_keyboard(save, r).inline_keyboard[0][0].text == "Указать номер из 1С"
    assert not any("Повтор" in b.text for row in job_keyboard(save, r).inline_keyboard for b in row)
    assert any("Повтор" in b.text for row in job_keyboard(preview_job, r).inline_keyboard for b in row)
    new_version = await editing.service.replace_draft(42, r.id, r.version, r.content)
    assert not any("Повтор" in b.text for row in job_keyboard(preview_job, new_version).inline_keyboard for b in row)


async def test_reopened_queue_can_retry_preview_once_with_buttons(editing, preview):  # noqa: F811
    preview.side_effect = [OneCReadError("Проверьте форму"), FillResult(("Пробег",), ())]
    card = await prepared_card(editing, editing.record)
    await editing.callback(review_button(card), message=card)
    first = await wait_job(editing, "preview", "uncertain")
    await editing.text("Очередь 1С")
    await click(editing, "№ 324 · в. 1 · предпросмотр")
    data, old_card = card_button(editing.bot, "Повторить предпросмотр")
    await editing.callback(data, message=old_card)
    second = await wait_job(editing, "preview", "done")
    await editing.callback(data, message=old_card)
    assert second.attempt == first.attempt + 1 and preview.await_count == 2
    assert await editing.service.list_batches(42, pending_only=True)
    assert (await editing.service.list_drafts(42, editing.batch.id, pending_only=True))[0].id == editing.record.id


async def test_manual_reconciliation_stores_candidate_without_confirming_save(editing, save_reader):  # noqa: F811
    async def lost_response(plan, authorize_save):
        assert await authorize_save()
        raise OneCReadError("Ответ после записи потерян")

    save_reader.save_test_order.side_effect = lost_response
    card = editing.save_card
    await editing.callback(review_button(card), message=card)
    await wait_job(editing, "test_save", "uncertain")
    await editing.text("Черновики")
    assert card_button(editing.bot, "№324 · М123ВС00")[1] == editing.bot.responses[-1][1]
    await editing.text("Очередь 1С")
    await click(editing, "№ 324 · в. 1 · тестовая запись")
    await click(editing, "Указать номер из 1С")
    await editing.text(DOCUMENT_NUMBER)
    await click(editing, "Подтвердить")
    candidate = await wait_job(editing, "test_save", "uncertain")
    assert candidate.saved_number is None and candidate.save_evidence.candidate_number == DOCUMENT_NUMBER
    assert not candidate.pdf_receipt and save_reader.save_test_order.await_count == 1
    assert (await editing.service.get_draft(42, editing.record.id)).id == editing.record.id


async def test_saved_order_hidden_in_mixed_and_repeated_batches(editing, save_reader):  # noqa: F811
    async def save(plan, authorize_save):
        assert await authorize_save()
        return FillResult(("Пробег",), (), saved_number=DOCUMENT_NUMBER)

    save_reader.save_test_order.side_effect = save
    service = editing.service
    batch = await service.create_batch(42)
    repeated = await service.add_page(42, batch.id, png_bytes())
    linked = await service.reuse_photo_draft(42, batch.id, repeated.id)
    assert linked.id == editing.record.id
    await service.set_batch_state(42, batch.id, "drafts_available")
    assert {row.id for row in await service.list_batches(42, pending_only=True)} == {batch.id, editing.batch.id}
    await editing.callback(review_button(editing.save_card), message=editing.save_card)
    await wait_job(editing, "test_save", "done")
    assert await service.list_batches(42, pending_only=True) == []
    assert await service.list_drafts(42, batch.id, pending_only=True) == []
    assert (await service.list_drafts(42, batch.id))[0].id == linked.id

    batch = await service.create_batch(42)
    repeated = await service.add_page(42, batch.id, png_bytes())
    next_page = await service.add_page(42, batch.id, png_bytes("red"))
    await service.reuse_photo_draft(42, batch.id, repeated.id)
    await service.set_batch_state(42, batch.id, "drafts_available")
    assert [b.id for b in await service.list_batches(42, pending_only=True)] == [batch.id]
    open_order = await service.save_draft(42, batch.id, Draft(source_number="325"), [next_page.id])
    await editing.text("Черновики")
    menu = editing.bot.responses[-1][1]
    buttons = [button.callback_data for row in menu.reply_markup.inline_keyboard for button in row]
    assert buttons == [f"done:{open_order.id}", f"process:{batch.id}"]


async def test_retry_photo_after_form_verification_fails_before_save(editing, save_reader):  # noqa: F811
    permits = []

    async def verify_then_save(plan, authorize_save):
        if save_reader.save_test_order.await_count == 1:
            return FillResult((), ("Не удалось подтвердить заполнение новой формы",))
        permits.append(await authorize_save())
        return FillResult(("Пробег",), (), saved_number=DOCUMENT_NUMBER)

    save_reader.save_test_order.side_effect = verify_then_save
    await editing.callback(review_button(editing.save_card), message=editing.save_card)
    failed = await wait_job(editing, "test_save", "failed")
    assert not failed.commit_started
    await editing.text("Очередь 1С")
    await click(editing, "№ 324 · в. 1 · тестовая запись")
    data, message = card_button(editing.bot, "Повторить тестовую запись")
    await asyncio.gather(*(editing.callback(data, message=message) for _ in range(2)))
    saved = await wait_job(editing, "test_save", "done")
    await editing.callback(data, message=message)
    assert saved.row_id == failed.row_id and saved.attempt == failed.attempt + 1
    assert permits == [True] and saved.saved_number == DOCUMENT_NUMBER
    assert save_reader.save_test_order.await_count == 2
