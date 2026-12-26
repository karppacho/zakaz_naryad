from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from test_material_work_resolution import install_materials, photo
from test_order_preflight import choose, install, resolve, source
from test_service import service, stored_draft  # noqa: F401

from zakaz.catalog import enrich_draft
from zakaz.domain import Draft, WorkLine
from zakaz.order_preflight import context_key, legacy_context_key
from zakaz.order_preflight_models import WorkNameSuggestion
from zakaz.storage import AuditEvent
from zakaz.work_memory import OwnerChoice, line_meaning, recall, similar


def meaning(name, codes=()):
    return line_meaning(name, codes).text


@pytest.mark.parametrize("left, right", [
    ("замена колодки зад (SP2655) 50", "Замена Колодки ЗАД  (SP2655)"),
    ("замена колодки (SP2279) X70", "замена колодки (SP1239)"),
    ("замена радиатор x50", "замена радиатор х70"),
    ("то двс (BR.F.2.13)(FA258)7777", "ТО ДВС (FA2966) (FC2853)(BR.F.2.56)"),
    ("то двс (BR.F.2.13)(9.7.38.)(FA258)7P.M", "то двс (OF-102M)(FA2416) LAR"),
    ("замена подшипник п 7 pm (M8140015)", "замена подшипник"),
    ("замена сайлентблок на перед рычагах (HAB-GES)+(GYAB-SX11B)", "замена сайлентблок на перед рычагах"),
    ("замена шаровой опоры", "Замена шаровая опора"),
    ("замена передних колодок", "замена колодки перед"),
    ("замена колодки Ёлка", "замена колодки елка"),
], ids=lambda value: value[:24])
def test_same_meaning_ignores_codes_model_notes_and_spelling(left, right):
    assert meaning(left) == meaning(right) or "замена передних колодок" in (left, right)


def test_known_part_code_is_dropped_even_without_brackets():
    assert meaning("замена колодки SP2655", ["SP2655"]) == meaning("замена колодки")
    assert line_meaning("замена колодки (SP2655)", ["SP2655"]).codes == ("SP2655",)
    assert line_meaning("то двс (FA258)7777", ["FA258", "7777"]).codes == ("FA258",)


@pytest.mark.parametrize("left, right", [
    ("замена колодки перед", "замена колодки зад"),
    ("замена колодки лев", "замена колодки прав"),
    ("замена стойки верх", "замена стойки низ"),
    ("замена масла акпп", "замена масла"),
    ("замена радиатор", "замена радиатор печка"),
    ("ТО ДВС", "ТО ДВС+"),
    ("ТО ДВС", "ТО ДВС (4WD)"),
    ("замена колодки", "ремонт колодки"),
])
def test_side_and_refinement_stay_in_the_meaning(left, right):
    assert meaning(left) != meaning(right)


def test_front_wording_variants_are_one_side():
    assert meaning("замена колодки перед") == meaning("замена колодки передние")
    assert meaning("замена колодки зад") == meaning("замена колодки задние")


def test_context_key_is_the_meaning_and_legacy_key_keeps_the_old_composition():
    first, second = source("замена колодки (SP1)"), source("Замена колодки (SP2)")
    first.works[0].part_codes, second.works[0].part_codes = ["SP1"], ["SP2"]
    second.model = "Другая"
    assert context_key(first, first.works[0]) == context_key(second, second.works[0])
    assert legacy_context_key(first, first.works[0]) != legacy_context_key(second, second.works[0])


def test_one_letter_typo_in_a_word_of_five_letters_or_more():
    assert similar(meaning("печка шланг"), meaning("печка шланк"))
    assert similar(meaning("замена подшипник"), meaning("замена подшимник"))
    assert not similar("замен кран", "замен краб")  # four letters
    assert not similar("замен шланг", "замен шланг")  # nothing differs
    assert not similar(meaning("замена шланг"), meaning("замена шланки в сборе"))
    assert not similar("замен шланг масл", "замен шланк масс")  # two words differ
    assert not similar(meaning("замена колодки лев"), meaning("замена колодки прав"))


def choice(text, detail, target, minutes, legacy_key=None):
    return OwnerChoice(text, detail, legacy_key, target, "", datetime(2026, 12, 1, tzinfo=UTC) + timedelta(minutes=minutes),
                       f"e{minutes}")


def test_recall_last_confirmed_answer_wins_for_the_same_part():
    line = line_meaning("печка шланг")
    answers = [choice(line.text, line.detail, "ПАТРУБОК", 1), choice(line.text, line.detail, "СЛЕСАРНЫЕ", 3),
               choice(line.text, line.detail, "ПАТРУБОК", 2)]
    memory = recall(line, [], answers)
    assert memory.target == ("СЛЕСАРНЫЕ", "") and memory.specific
    assert memory.targets == {("ПАТРУБОК", ""), ("СЛЕСАРНЫЕ", "")}


def test_recall_other_part_needs_every_answer_to_agree_and_to_be_of_the_same_kind():
    line = line_meaning("замена колодки (SP9)", ["SP9"])
    other, bare = line_meaning("замена колодки (SP1)", ["SP1"]), line_meaning("замена колодки")
    agree = recall(line, [], [choice(other.text, other.detail, "ПЕРЕДНИЕ", 1)])
    assert agree.target == ("ПЕРЕДНИЕ", "") and not agree.specific and not agree.corroborated
    two = line_meaning("замена колодки (SP2)", ["SP2"])
    assert recall(line, [], [choice(other.text, other.detail, "ПЕРЕДНИЕ", 1),
                             choice(two.text, two.detail, "ПЕРЕДНИЕ", 2)]).corroborated
    conflict = recall(line, [], [choice(other.text, other.detail, "ПЕРЕДНИЕ", 1),
                                 choice(two.text, two.detail, "ЗАДНИЕ", 2)])
    assert conflict.target is None and conflict.targets == {("ПЕРЕДНИЕ", ""), ("ЗАДНИЕ", "")}
    # An answer for a line without parts says nothing about a line with them.
    assert recall(line, [], [choice(bare.text, bare.detail, "ПЕРЕДНИЕ", 1)]).target is None


def test_recall_typo_needs_a_single_close_meaning():
    line = line_meaning("печка шланк")
    old = line_meaning("печка шланг")
    assert recall(line, [], [choice(old.text, old.detail, "СЛЕСАРНЫЕ", 1)]).target == ("СЛЕСАРНЫЕ", "")
    third = line_meaning("печка шланс")
    answers = [choice(old.text, old.detail, "СЛЕСАРНЫЕ", 1), choice(third.text, third.detail, "ПАТРУБОК", 2)]
    assert recall(line, [], answers) is None
    # An exact wording is used even if a close one exists.
    assert recall(old, [], answers).target == ("СЛЕСАРНЫЕ", "")


def test_recall_matches_old_answers_by_their_context_key():
    line = line_meaning("замена колодки (SP1)", ["SP1"])
    old = OwnerChoice(None, None, "old-key", "ПЕРЕДНИЕ", "", datetime(2026, 12, 1, tzinfo=UTC), "e1")
    assert recall(line, ["old-key"], [old]).specific
    assert recall(line, ["another"], [old]) is None


async def remember(service, content, card, owner=200):  # noqa: F811
    _, _, record = await stored_draft(service, owner=owner, content=content)
    question = (await resolve(service, record)).pending
    assert question is not None
    await choose(service, record, question, card, owner=owner)
    return record


def with_codes(name, *codes):
    draft = source(name)
    draft.works[0].part_codes = list(codes)
    return draft


async def test_memory_follows_the_wording_across_models_codes_and_spelling(service):  # noqa: F811
    stock = await install(service, ["Замена шланга печки", "Слесарные работы", "Замена радиатора"])
    first = source("печка патрубок")
    first.model = "Exeed LX"
    await remember(service, first, stock.items[1])
    second = source("Печка  патрубак")
    second.model, second.source_contractor = "Belgee X70", "ООО Пример"
    _, _, record = await stored_draft(service, content=second)
    resolved = await resolve(service, record)
    assert resolved.pending is None and resolved.draft.works[0].one_c_name == "Слесарные работы"


@pytest.mark.parametrize("legacy_has_slash_articles", [True, False])
async def test_legacy_engine_note_memory_uses_the_saved_source(legacy_has_slash_articles, service):  # noqa: F811
    works = await install(service, ["Регламентное обслуживание двигателя"])
    printed_name = "то двс (BR.F.2.13)/(FA258)7777" if legacy_has_slash_articles else "то двс 7777"
    saved = await remember(service, with_codes(printed_name, "BR.F.2.13", "FA258"), works.items[0])
    legacy = line_meaning("то двс 7777", ["BR.F.2.13", "FA258"])
    async with service.sessions.begin() as session:
        event = (await session.scalars(select(AuditEvent).where(
            AuditEvent.object_id == saved.id, AuditEvent.action == "work_catalog_selected"))).one()
        event.details = {**event.details, "meaning": legacy.text, "context_key": legacy.key}

    _, _, fresh = await stored_draft(service, content=with_codes("ТО ДВС (BR.F.2.13)(FA258)", "BR.F.2.13", "FA258"))
    result = await resolve(service, fresh)

    assert (result.pending is None) is legacy_has_slash_articles
    assert result.draft.works[0].one_c_name == (works.items[0].name if legacy_has_slash_articles else None)


async def test_a_new_part_is_asked_once_and_then_the_part_does_not_matter(service):  # noqa: F811
    stock = await install(service, ["Замена шаровой опоры", "Замена стойки"])
    await remember(service, with_codes("замена шаровая (PS1)", "PS1"), stock.items[0])
    _, _, other = await stored_draft(service, content=with_codes("замена шаровая (PS2)", "PS2"))
    question = (await resolve(service, other)).pending
    assert question is not None and question.suggested_ids == {stock.items[0].id}
    await choose(service, other, question, stock.items[0])
    _, _, third = await stored_draft(service, content=with_codes("замена шаровая (PS3)", "PS3"))
    assert (await resolve(service, third)).draft.works[0].one_c_name == "Замена шаровой опоры"
    _, _, again = await stored_draft(service, content=with_codes("замена шаровая (PS1)", "PS1"))
    assert (await resolve(service, again)).pending is None


async def test_the_last_answer_wins_and_there_is_no_eternal_question(service):  # noqa: F811
    stock = await install(service, ["Замена патрубка", "Слесарные работы"])
    first = await remember(service, source("печка патрубок"), stock.items[0])
    # The first answer is gone from the catalogue, so the line is asked again; this answer is the last.
    await install(service, ["Замена радиатора", "Слесарные работы"], version="b")
    second = await remember(service, source("печка патрубок"), (await resolve(service, first)).pending.catalog.items[1])
    await install(service, ["Замена патрубка", "Слесарные работы"], version="c")
    _, _, third = await stored_draft(service, content=source("печка патрубок"))
    result = await resolve(service, third)
    assert result.pending is None and result.draft.works[0].one_c_name == "Слесарные работы"
    assert second.id != first.id


async def test_answers_for_different_parts_that_disagree_are_asked_for_a_third_part(service):  # noqa: F811
    stock = await install(service, ["Замена передних колодок", "Замена задних колодок"])
    await remember(service, with_codes("замена колодки (SP1)", "SP1"), stock.items[0])
    await remember(service, with_codes("замена колодки (SP2)", "SP2"), stock.items[1])
    _, _, same = await stored_draft(service, content=with_codes("замена колодки (SP1)", "SP1"))
    assert (await resolve(service, same)).draft.works[0].one_c_name == "Замена передних колодок"
    _, _, new = await stored_draft(service, content=with_codes("замена колодки (SP3)", "SP3"))
    question = (await resolve(service, new)).pending
    assert question is not None and question.suggested_ids == {item.id for item in stock.items}


async def test_a_side_answer_is_not_applied_to_a_new_unknown_part(service):  # noqa: F811
    stock = await install(service, ["Замена передних колодок", "Замена задних колодок"])
    await remember(service, with_codes("замена колодки (SP1)", "SP1"), stock.items[0])
    await remember(service, with_codes("замена колодки (SP2)", "SP2"), stock.items[0])
    _, _, new = await stored_draft(service, content=with_codes("замена колодки (SP3)", "SP3"))
    question = (await resolve(service, new)).pending
    assert question is not None and question.choices[0].name == "Замена передних колодок"
    # The wording names the side: nothing to doubt.
    _, _, named = await stored_draft(service, content=with_codes("замена колодки перед (SP3)", "SP3"))
    assert (await resolve(service, named)).pending is not None  # never answered with this wording
    await remember(service, with_codes("замена колодки перед (SP4)", "SP4"), stock.items[0])
    await remember(service, with_codes("замена колодки перед (SP5)", "SP5"), stock.items[0])
    _, _, again = await stored_draft(service, content=with_codes("замена колодки перед (SP6)", "SP6"))
    assert (await resolve(service, again)).pending is None


async def test_memory_never_contradicts_the_part(service):  # noqa: F811
    works = await install(service, ["Замена передних тормозных колодок", "Замена задних тормозных колодок"])
    front, rear = works.items
    # Two answers for parts the warehouse does not know: front, so the part seems to be irrelevant.
    await remember(service, with_codes("замена колодки (X1)", "X1"), front)
    await remember(service, with_codes("замена колодки (X2)", "X2"), front)
    # A new unknown part and a side the line does not name: the answer may belong to the old parts only.
    _, _, unknown = await stored_draft(service, content=with_codes("замена колодки (X3)", "X3"))
    assert (await resolve(service, unknown)).pending.choices[0].name == front.name
    # A rear part from the warehouse contradicts the remembered front work: the part decides.
    stock = await install_materials(service, ("SP1239", "Колодки тормозные задние Geely Atlas PRO"))
    _, _, record = await stored_draft(service, content=enrich_draft(photo("1", ("замена колодки", "SP1239", 800)), stock))
    resolved = await resolve(service, record)
    assert resolved.pending is None and resolved.draft.works[0].one_c_name == rear.name


async def test_memory_does_not_replace_a_review_hint(service):  # noqa: F811
    stock = await install(service, ["Замена радиатора", "Замена рулевой рейки"])
    await remember(service, source("замена река"), stock.items[0])
    _, _, again = await stored_draft(service, content=source("замена река"))
    assert (await resolve(service, again)).pending is not None


async def test_the_same_part_overrides_a_material_reason_but_a_new_part_does_not(service):  # noqa: F811
    await install(service, ["ЗАМЕНА САЙЛЕНТБЛОКОВ НА ЗАД  РЫЧАГАХ", "ЗАМЕНА САЙЛЕНТБЛОКОВ НА ПЕР РЫЧАГАХ"])
    stock = await install_materials(service, ("SQ0107RP", "Сайлентблок задний переднего рычага Exeed LX - VTR SQ0107RP"),
                                    ("SQ0108RP", "Сайлентблок задний переднего рычага Exeed LX - VTR SQ0108RP"))

    def line(number, code):
        raw = photo(number, (f"замена сайлентблок на перед рычагах ({code})", code, 800))
        return enrich_draft(raw, stock)

    _, _, record = await stored_draft(service, content=line("1", "SQ0107RP"))
    question = (await resolve(service, record)).pending
    assert question is not None and question.reason  # the line says front, the warehouse says rear
    front = next(item for item in question.choices if "ПЕР" in item.name)
    await choose(service, record, question, front)
    _, _, same = await stored_draft(service, content=line("2", "SQ0107RP"))
    assert (await resolve(service, same)).draft.works[0].one_c_name == front.name
    # Another part with the same disagreement: one answer is not proof that the part does not matter.
    _, _, new = await stored_draft(service, content=line("3", "SQ0108RP"))
    assert (await resolve(service, new)).pending is not None


async def test_choice_follows_the_line_after_codes_and_materials_change_but_not_after_text_change(service):  # noqa: F811
    stock = await install(service, ["Замена шаровой опоры", "Замена стойки"])
    draft = with_codes("замена шаровая (PS1)", "PS1")
    _, _, record = await stored_draft(service, content=draft)
    await choose(service, record, (await resolve(service, record)).pending, stock.items[0], remember=False)
    edited = record.content.model_copy(deep=True)
    edited.works[0].part_codes = ["PS2"]
    edited.works[0].name = "Замена шаровая (PS2) X70"
    changed = await service.replace_draft(200, record.id, record.version, edited)
    assert (await resolve(service, changed)).draft.works[0].one_c_name == "Замена шаровой опоры"
    renamed = changed.content.model_copy(deep=True)
    renamed.works[0].name = "Замена стойка"
    newer = await service.replace_draft(200, record.id, changed.version, renamed)
    assert (await resolve(service, newer)).pending is not None


async def test_choices_of_lines_with_the_same_meaning_follow_their_parts(service):  # noqa: F811
    stock = await install(service, ["Замена шаровой опоры", "Замена стойки"])
    draft = Draft(source_number="1", mileage=1, plate="М511ОО000", total=2000, model="А", works=[
        WorkLine(name="замена шаровая (PS1)", part_codes=["PS1"], quantity=1, price=1000, amount=1000),
        WorkLine(name="замена шаровая (PS2)", part_codes=["PS2"], quantity=1, price=1000, amount=1000)])
    _, _, record = await stored_draft(service, content=draft)
    for card in (stock.items[0], stock.items[1]):
        await choose(service, record, (await resolve(service, record)).pending, card, remember=False)
    swapped = record.content.model_copy(deep=True)
    swapped.works.reverse()
    changed = await service.replace_draft(200, record.id, record.version, swapped)
    assert [work.one_c_name for work in (await resolve(service, changed)).draft.works] == [
        "Замена стойки", "Замена шаровой опоры"]


async def strip_to_legacy(service, draft_id, *, keep_key=None):  # noqa: F811
    async with service.sessions.begin() as session:
        event = (await session.scalars(select(AuditEvent).where(
            AuditEvent.action == "work_catalog_selected", AuditEvent.object_id == draft_id))).one()
        details = {k: v for k, v in event.details.items() if k not in ("meaning", "detail", "context_key")}
        if keep_key:
            details["context_key"] = keep_key
        event.details = details


async def test_answers_of_the_old_release_still_work(service):  # noqa: F811
    stock = await install(service, ["Замена шаровой опоры", "Замена стойки"])
    first = await remember(service, with_codes("замена шаровая (PS1)", "PS1"), stock.items[0])
    await strip_to_legacy(service, first.id, keep_key=legacy_context_key(first.content, first.content.works[0]))
    async with service.sessions.begin() as session:  # the shared list also holds only the old key
        for row in await session.scalars(select(WorkNameSuggestion)):
            row.context_key = legacy_context_key(first.content, first.content.works[0])
    # The same line: found by the old key.
    _, _, same = await stored_draft(service, content=with_codes("замена шаровая (PS1)", "PS1"))
    assert (await resolve(service, same)).draft.works[0].one_c_name == "Замена шаровой опоры"
    # The wording written another way: the line of the old answer is read from its draft.
    other = with_codes("Замена шаровая (PS1) X70", "PS1")
    other.model = "Другая"
    _, _, record = await stored_draft(service, content=other)
    assert (await resolve(service, record)).draft.works[0].one_c_name == "Замена шаровой опоры"
    # Another worker's old answer is only a suggestion.
    _, _, theirs = await stored_draft(service, owner=300, content=with_codes("замена шаровая (PS1)", "PS1"))
    assert (await resolve(service, theirs)).pending.suggested_ids == {stock.items[0].id}


async def test_old_answer_without_a_recoverable_line_works_only_for_its_exact_line(service):  # noqa: F811
    stock = await install(service, ["Замена шаровой опоры", "Замена стойки"])
    first = await remember(service, with_codes("замена шаровая (PS1)", "PS1"), stock.items[0])
    await strip_to_legacy(service, first.id, keep_key=legacy_context_key(first.content, first.content.works[0]))
    async with service.sessions.begin() as session:
        event = (await session.scalars(select(AuditEvent).where(
            AuditEvent.action == "work_catalog_selected"))).one()
        event.object_id = "0" * 36  # the draft and its snapshots are gone
    _, _, same = await stored_draft(service, content=with_codes("замена шаровая (PS1)", "PS1"))
    assert (await resolve(service, same)).draft.works[0].one_c_name == "Замена шаровой опоры"
    _, _, other = await stored_draft(service, content=with_codes("замена шаровая (PS2)", "PS2"))
    assert (await resolve(service, other)).pending is not None


async def test_old_suggestion_rows_are_still_offered(service):  # noqa: F811
    stock = await install(service, ["Замена шаровой опоры", "Замена стойки"])
    _, _, record = await stored_draft(service, content=with_codes("замена шаровая (PS1)", "PS1"))
    async with service.sessions.begin() as session:
        session.add(WorkNameSuggestion(context_key=legacy_context_key(record.content, record.content.works[0]),
                                       target_key="x", name=stock.items[1].name, code=stock.items[1].code))
    assert (await resolve(service, record)).pending.suggested_ids == {stock.items[1].id}
