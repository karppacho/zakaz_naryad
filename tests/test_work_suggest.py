"""The model's hint for a work question: request, answer, cache, use, failures.  No test reaches the network:
the model is a fake client."""

import json
import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.types import Chat, Message, User
from sqlalchemy import select
from test_material_clarification import ReplyBot
from test_material_work_resolution import install_materials, photo
from test_order_preflight import choose, install, source
from test_service import service, stored_draft  # noqa: F401

from zakaz.bot import BotController
from zakaz.catalog import CatalogItem, enrich_draft
from zakaz.config import Settings
from zakaz.domain import Draft, WorkLine
from zakaz.order_preflight import resolve_works
from zakaz.order_preflight_models import WorkSuggestion
from zakaz.work_clarification import WorkClarification
from zakaz.work_suggest import (
    HIGH,
    LOW,
    MEDIUM,
    LineQuery,
    WorkSuggester,
    build_request,
    history_pairs_from,
    line_query,
    parse_response,
    pick_examples,
    pick_history,
)

AIR, CABIN = "Замена воздушного фильтра", "Замена салонного фильтра"
FILTERS = [AIR, CABIN]


class FakeModel:
    """A scripted client: ``answer`` is a work name (or None for "no work"), ``confidence`` its confidence.
    ``by_line`` may map a lowercase wording of the line to (answer, confidence)."""

    def __init__(self, answer=CABIN, confidence=HIGH, by_line=None, error=None):
        self.answer, self.confidence, self.by_line, self.error = answer, confidence, by_line or {}, error
        self.payloads = []

    def __call__(self, payload):
        self.payloads.append(payload)
        if self.error:
            raise self.error
        data = json.loads(payload["input"][0]["content"][0]["text"])
        answer, confidence = self.by_line.get(data["строка"].casefold(), (self.answer, self.confidence))
        works = data["справочник работ"]
        number = next((w["номер"] for w in works if w["название"] == answer), None) if answer else None
        body = {"work_number": number if answer else None, "work_name": answer, "confidence": confidence}
        if answer and number is None:  # a work of nobody's list
            body["work_number"] = 999
        return {"status": "completed", "output": [{"type": "message", "content": [
            {"type": "output_text", "text": json.dumps(body, ensure_ascii=False)}]}]}

    @property
    def requests(self):
        return len(self.payloads)

    def asked(self):
        return [json.loads(p["input"][0]["content"][0]["text"])["строка"] for p in self.payloads]


async def resolve(svc, record, suggester):
    async with svc.sessions() as session:
        return await resolve_works(session, record.content, record.id, record.version, suggester=suggester)


def suggester_for(svc, model=None, name="test-model", **kwargs):
    suggester = WorkSuggester(model or FakeModel(), svc.sessions, model=name, **kwargs)
    svc.work_suggester = suggester
    return suggester


async def stored(svc, content):
    return (await stored_draft(svc, content=content))[2]


# --- the answer of the model ---------------------------------------------------------------------

ITEMS = [CatalogItem(id=f"w{i}", name=name, code=str(i)) for i, name in enumerate(["ТО ДВС", *FILTERS, "ремонт  двс"])]


def reply(**body):
    return {"status": "completed", "output": [{"type": "message", "content": [
        {"type": "output_text", "text": json.dumps(body, ensure_ascii=False)}]}]}


def test_an_answer_is_a_work_of_the_list_with_number_and_name_agreeing():
    answer = parse_response(reply(work_number=3, work_name=CABIN, confidence=HIGH), ITEMS)
    assert (answer.name, answer.code, answer.confidence) == (CABIN, "2", HIGH) and answer.certain
    assert parse_response(reply(work_number=3, work_name=CABIN, confidence=MEDIUM), ITEMS).usable
    low = parse_response(reply(work_number=3, work_name=CABIN, confidence=LOW), ITEMS)
    assert low.name == CABIN and not low.usable and not low.certain


@pytest.mark.parametrize("body", [
    dict(work_number=None, work_name=None, confidence=LOW),  # no work
    dict(work_number=3, work_name="Замена салонного фильтра и всего остального", confidence=HIGH),  # not in the list
    dict(work_number=2, work_name=CABIN, confidence=HIGH),  # the number points at another work
    dict(work_number=99, work_name=CABIN, confidence=HIGH),  # the number is outside the list
    dict(work_number=1, work_name="Замена масла", confidence=HIGH),
    dict(work_number=3, work_name=CABIN, confidence="certain"),
])
def test_an_answer_outside_the_works_list_is_dropped(body):
    answer = parse_response(reply(**body), ITEMS)
    assert answer.name is None and not answer.usable


def test_a_work_whose_name_is_not_unique_in_the_list_is_dropped():
    items = [*ITEMS, CatalogItem(id="w9", name=CABIN.upper(), code="9")]
    assert parse_response(reply(work_number=3, work_name=CABIN, confidence=HIGH), items).name is None


@pytest.mark.parametrize("response", [
    {"status": "incomplete", "output": []},
    {"status": "completed", "output": [{"type": "message", "content": [{"type": "refusal", "refusal": "no"}]}]},
    {"status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": "not json"}]}]},
    {"status": "completed"},
])
def test_a_reply_that_is_not_an_answer_is_an_error(response):
    with pytest.raises(ValueError):
        parse_response(response, ITEMS)


# --- what is sent --------------------------------------------------------------------------------

async def test_the_request_has_the_line_and_the_lists_and_nothing_private(service):  # noqa: F811
    await install(service, [*FILTERS, "ТО ДВС"])
    model = FakeModel()
    suggester = suggester_for(service, model)
    content = Draft(
        source_number="777", plate="А123ВС002", vin="XTA21099012345678", mileage=123456, model="Chery",
        source_customer="Заказчик Иванов Пётр", source_contractor="ИП Сидоров", total=1200,
        works=[WorkLine(name="замена фильтра 80000000000 XTA21099012345678 А123ВС002", quantity=1, price=1200,
                        amount=1200)])
    record = await stored(service, content)
    await resolve(service, record, suggester)

    assert model.requests == 1
    payload = model.payloads[0]
    wire = json.dumps(payload, ensure_ascii=False)
    for private in ("А123ВС002", "XTA21099012345678", "80000000000", "123456", "Иванов", "Сидоров", "777", "200",
                    str(record.id)):
        assert private not in wire, private
    assert "image" not in wire and payload["store"] is False
    data = json.loads(payload["input"][0]["content"][0]["text"])
    assert data["строка"] == "замена фильтра"
    assert [w["название"] for w in data["справочник работ"]] == [*FILTERS, "ТО ДВС"]
    assert data["правила"] and any("ремонт гбц" in rule for rule in data["правила"])
    assert set(data) == {"строка", "детали", "справочник работ", "правила", "примеры", "история"}


def test_a_line_loses_part_codes_shop_notes_and_private_numbers():
    query = line_query("замена колодки (SP1202) 80000000000 LAR", ["SP1202"], ["Колодки передние - Brave SP1202"])
    assert query.text == "замена колодки"
    assert query.parts == ("Колодки передние - Brave SP1202",)  # a warehouse name, as the 1C list has it


async def test_confirmed_choices_and_parts_reach_the_request(service):  # noqa: F811
    await install(service, [*FILTERS, "ТО ДВС"])
    stock = await install_materials(service, ("OF12345", "Фильтр масляный Chery Tiggo - Brave OF12345"))
    suggester = suggester_for(service)
    old = await stored(service, source("замена воздушный фильтр"))
    await choose(service, old, (await resolve(service, old, None)).pending,
                 CatalogItem(id="catalog-a-0", name=AIR, code="0"))
    record = await stored(service, enrich_draft(photo("1", ("замена фильтра (OF12345)", "OF12345", 900)), stock))
    await resolve(service, record, suggester)
    data = json.loads(suggester.client.payloads[-1]["input"][0]["content"][0]["text"])
    assert data["детали"] == ["Фильтр масляный Chery Tiggo"]
    assert data["примеры"] and data["примеры"][0]["работа"] == AIR


def test_history_gives_part_to_work_pairs_of_orders_with_one_work_only():
    def order(works, materials, verified=True, issues=()):
        return {"document": {"number": "1", "date": "2026-01-01"}, "vehicle_display": "x",
                "works": [{"name": name} for name in works], "materials": [{"name": name} for name in materials],
                "source_identity_verified": verified, "issues": list(issues)}

    pairs = history_pairs_from([
        order([CABIN], ["Фильтр салонный Chery Tiggo - Brave AF1"]),
        order([CABIN], ["Фильтр салонный Chery Exeed - Brave AF2"]),
        order([CABIN, AIR], ["Фильтр воздушный Chery - Brave AF3"]),  # two works: no pair
        order([AIR], ["Фильтр воздушный Chery - Brave AF3"], verified=False),
        order([AIR], ["Фильтр воздушный Chery - Brave AF3"], issues=["works.truncated"]),
        {"broken": True},
    ])
    assert pairs == [("Фильтр салонный Chery", CABIN, 2)]
    query = LineQuery("замена фильтра", ("Фильтр салонный Chery Tiggo",))
    assert pick_history(pairs, query, ITEMS) == (("Фильтр салонный Chery", CABIN, 2),)
    assert pick_history(pairs, LineQuery("замена колодки", ()), ITEMS) == ()
    other = [CatalogItem(id="x", name="ТО ДВС")]
    assert pick_history(pairs, query, other) == ()  # only works of the current list


def test_request_has_the_model_and_no_reasoning_for_other_models():
    query = LineQuery("замена фильтра", ())
    mini = build_request("gpt-5.4-mini", query, ITEMS, SimpleNamespace(rules=(), examples=(), history=()))
    other = build_request("gpt-x", query, ITEMS, SimpleNamespace(rules=(), examples=(), history=()))
    assert mini["reasoning"] == {"effort": "low"} and "reasoning" not in other and other["model"] == "gpt-x"
    assert mini["text"]["format"]["strict"] is True


def test_examples_are_the_latest_answer_per_wording_the_likeliest_first():
    from zakaz.work_memory import OwnerChoice

    def choice(meaning, name, minute):
        return OwnerChoice(meaning, None, None, name, "0", datetime(2026, 1, 1, 10, minute, tzinfo=UTC), f"e{minute}")

    choices = [choice("замен колодк", "ТО ДВС", 1), choice("замен колодк", CABIN, 2), choice("замен фильтр", AIR, 3),
               choice("замен масл", "Неизвестная работа", 4), choice(None, AIR, 5)]
    examples = pick_examples(choices, LineQuery("замена салонного фильтра", ()), ITEMS)
    assert examples == (("замен фильтр", AIR), ("замен колодк", CABIN))


# --- when the model is asked, and what the answer does -------------------------------------------

async def test_the_model_hint_is_the_first_button_and_is_asked_once_per_wording(service):  # noqa: F811
    snapshot = await install(service, FILTERS)
    model = FakeModel(CABIN, MEDIUM)
    suggester = suggester_for(service, model)
    record = await stored(service, source())

    first = await resolve(service, record, suggester)
    assert first.pending.choices[0].name == CABIN and first.pending.model_id == snapshot.items[1].id
    assert first.draft.works[0].one_c_name is None  # medium confidence: a hint, never a choice
    await resolve(service, record, suggester)
    await resolve(service, await stored(service, source(price=999)), suggester)  # another order, same wording
    assert model.requests == 1

    # The answer is kept: another process (a new suggester over the same database) does not ask again.
    again = WorkSuggester(model, service.sessions, model="test-model")
    reloaded = await resolve(service, record, again)
    assert model.requests == 1 and reloaded.pending.model_id == snapshot.items[1].id
    async with service.sessions() as session:
        rows = (await session.scalars(select(WorkSuggestion))).all()
    assert len(rows) == 1 and (rows[0].name, rows[0].confidence, rows[0].model) == (CABIN, MEDIUM, "test-model")

    # Another model, another version of the works list, another wording: a new question for the model.
    await resolve(service, record, WorkSuggester(model, service.sessions, model="other-model"))
    await install(service, FILTERS, version="b")
    await resolve(service, record, again)
    await resolve(service, await stored(service, source("ремонт фильтра")), again)
    assert model.requests == 4


async def test_no_answer_is_kept_too_and_the_question_stays_as_it_was(service):  # noqa: F811
    await install(service, FILTERS)
    model = FakeModel(None, LOW)
    suggester = suggester_for(service, model)
    record = await stored(service, source())
    result = await resolve(service, record, suggester)
    assert result.pending.model_id is None and result.pending.choices
    await resolve(service, record, suggester)
    await resolve(service, record, WorkSuggester(model, service.sessions, model="test-model"))
    assert model.requests == 1


async def test_a_low_or_foreign_answer_is_not_offered(service):  # noqa: F811
    await install(service, FILTERS)
    for number, model in enumerate((FakeModel(CABIN, LOW), FakeModel("Не из справочника", HIGH))):
        record = await stored(service, source())
        result = await resolve(service, record, suggester_for(service, model, f"model-{number}"))
        assert result.pending.model_id is None


async def test_the_model_is_asked_only_for_the_line_that_goes_to_a_question(service):  # noqa: F811
    await install(service, [*FILTERS, "РЕМОНТ ДВС", "Замена колодок"])
    model = FakeModel(CABIN, MEDIUM)
    suggester = suggester_for(service, model)
    content = Draft(source_number="1", mileage=1, plate="М511ОО000", total=0, model="А", works=[
        WorkLine(name=CABIN, quantity=1, price=100, amount=100),        # the name is in the list: no question
        WorkLine(name="ремонт гбц", quantity=1, price=100, amount=100),  # a rule of the table: no question
        WorkLine(name="замена фильтра", quantity=1, price=0, amount=0),  # not paid: never asked
        WorkLine(name="замена фильтра", quantity=1, price=100, amount=100),
        WorkLine(name="замена колодок", quantity=1, price=100, amount=100),  # the next question, not this one
    ])
    result = await resolve(service, await stored(service, content), suggester)
    assert result.pending.index == 3 and result.pending.model_id
    assert model.asked() == ["замена фильтра"]


async def test_a_rule_is_never_overridden_or_asked_about(service):  # noqa: F811
    snapshot = await install(service, ["ЗАМЕНА РАДИАТОРА", "ЗАМЕНА РУЛЕВОЙ РЕЙКИ", "Слесарные работы"])
    model = FakeModel("ЗАМЕНА РАДИАТОРА", HIGH)
    suggester = suggester_for(service, model)
    record = await stored(service, source("замена река"))  # the rule says: confirm, the rack first
    result = await resolve(service, record, suggester)
    assert model.requests == 0 and result.pending.model_id is None
    assert result.pending.choices[0].id == snapshot.items[1].id and result.draft.works[0].one_c_name is None


async def test_the_model_never_chooses_alone(service):  # noqa: F811
    await install(service, FILTERS)
    record = await stored(service, source())
    result = await resolve(service, record, suggester_for(service, FakeModel(CABIN, HIGH)))
    assert result.pending is not None and result.draft.works[0].one_c_name is None
    assert result.inferred_indices == ()


async def test_a_sure_model_and_the_workers_earlier_answer_choose_together(service):  # noqa: F811
    snapshot = await install(service, FILTERS)
    cabin = snapshot.items[1]

    def line(code):
        content = source()
        content.works[0].part_codes = [code]
        return content

    older = await stored(service, line("ABC1"))
    await choose(service, older, (await resolve(service, older, None)).pending, cabin)
    # One answer for another part list: not enough without the model, the answer is only offered.
    record = await stored(service, line("DEF2"))
    plain = await resolve(service, record, None)
    assert plain.pending is not None and plain.draft.works[0].one_c_name is None
    assert plain.pending.suggested_ids == {cabin.id}

    sure = await resolve(service, record, suggester_for(service, FakeModel(CABIN, HIGH)))
    assert sure.pending is None and sure.draft.works[0].one_c_name == CABIN and sure.inferred_indices == (0,)
    # Not sure enough, or not what the worker answered: a question, the model's work first.
    unsure = await resolve(service, record, suggester_for(service, FakeModel(CABIN, MEDIUM), "model-b"))
    assert unsure.pending.choices[0].name == CABIN and unsure.draft.works[0].one_c_name is None
    other = await resolve(service, record, suggester_for(service, FakeModel(AIR, HIGH), "model-c"))
    # The worker's own answer proves more than a guess: it stays first, the model's work follows it.
    assert [item.name for item in other.pending.choices][:2] == [CABIN, AIR]
    assert other.pending.model_id == snapshot.items[0].id and other.draft.works[0].one_c_name is None


BEARINGS = ["замена опорного подшипника", "ЗАМЕНА СТУПИЧНОГО ПОДШИПНИКА"]


async def test_a_sure_model_picks_among_works_the_part_leaves_open_only_if_it_fits_best(service):  # noqa: F811
    await install(service, [*BEARINGS, "Слесарные работы"])
    stock = await install_materials(service, ("HBS1093", "Подшипник ступицы передней Tiggo 4 - BRING HBS1093"))
    record = await stored(service, enrich_draft(photo("2", ("замена подшипник (HBS1093)", "HBS1093", 2500)), stock))
    plain = await resolve(service, record, None)
    assert plain.pending is not None and plain.pending.choices[0].name == BEARINGS[1]  # no model: asked, hub first

    right = await resolve(service, record, suggester_for(service, FakeModel(BEARINGS[1], HIGH)))
    assert right.pending is None and right.draft.works[0].one_c_name == BEARINGS[1]
    assert right.inferred_indices == (0,)
    # The model is wrong or unsure: never chosen, and the question is asked.
    wrong = await resolve(service, record, suggester_for(service, FakeModel(BEARINGS[0], HIGH), "model-b"))
    assert wrong.pending is not None and wrong.draft.works[0].one_c_name is None
    unsure = await resolve(service, record, suggester_for(service, FakeModel(BEARINGS[1], MEDIUM), "model-c"))
    assert unsure.pending.choices[0].name == BEARINGS[1] and unsure.draft.works[0].one_c_name is None


async def test_a_work_of_the_other_side_is_not_offered_by_the_model(service):  # noqa: F811
    await install(service, ["ЗАМЕНА ПЕРЕДНИХ КОЛОДОК К-Т", "ЗАМЕНА КОЛОДОК ЗАДНИЕ К-Т", "Слесарные работы"])
    record = await stored(service, source("замена колодки перед"))
    result = await resolve(service, record, suggester_for(service, FakeModel("ЗАМЕНА КОЛОДОК ЗАДНИЕ К-Т", HIGH)))
    assert result.pending.model_id is None and result.draft.works[0].one_c_name is None
    assert result.pending.choices[0].name == "ЗАМЕНА ПЕРЕДНИХ КОЛОДОК К-Т"


# --- failures ------------------------------------------------------------------------------------

@pytest.mark.parametrize("error", [TimeoutError("slow"), OSError("down"), ValueError("bad json")])
async def test_a_failing_model_leaves_the_question_as_it_was_and_is_not_asked_again_at_once(service, caplog, error):  # noqa: F811
    await install(service, FILTERS)
    now = [1000.0]
    model = FakeModel(error=error)
    suggester = suggester_for(service, model, clock=lambda: now[0])
    record = await stored(service, source())
    plain = await resolve(service, record, None)
    with caplog.at_level(logging.WARNING, logger="zakaz.work_suggest"):
        result = await resolve(service, record, suggester)
    assert [c.id for c in result.pending.choices] == [c.id for c in plain.pending.choices]
    assert result.pending.model_id is None and result.draft.works[0].one_c_name is None
    assert "Подсказка модели по работе не получена" in caplog.text
    async with service.sessions() as session:
        assert (await session.scalars(select(WorkSuggestion))).all() == []  # a failure is not an answer
    # The card is shown again and again: no new request, however many times.
    for _ in range(3):
        await resolve(service, record, suggester)
    assert model.requests == 1 and suggester.failures == 1
    # Later the model may be asked again.
    now[0] += 3600
    model.error = None
    later = await resolve(service, record, suggester)
    assert model.requests == 2 and later.pending.model_id is not None


async def test_a_failure_of_the_database_cache_does_not_block_the_order(service, caplog):  # noqa: F811
    await install(service, FILTERS)

    class Broken:
        def begin(self):
            raise RuntimeError("database is locked")

    suggester = suggester_for(service)
    suggester.sessions = Broken()
    record = await stored(service, source())
    with caplog.at_level(logging.ERROR, logger="zakaz.work_suggest"):
        result = await resolve(service, record, suggester)
    assert result.pending.model_id is not None and "не сохранена" in caplog.text


# --- switches ------------------------------------------------------------------------------------

def settings(**values):
    return Settings(_env_file=None, **values)


def test_the_hint_is_on_with_an_openai_key_and_has_a_switch():
    assert not WorkSuggester.from_settings(settings(), None).enabled
    keyed = WorkSuggester.from_settings(settings(openai_api_key="sk-test"), None)
    assert keyed.enabled and keyed.model == "gpt-5.4-mini"
    custom = WorkSuggester.from_settings(settings(openai_api_key="sk-test", work_suggest_model="gpt-x"), None)
    assert custom.model == "gpt-x"
    assert not WorkSuggester.from_settings(settings(openai_api_key="sk-test", work_suggest_enabled=False), None).enabled
    assert settings().work_suggest_timeout_seconds == 20
    with pytest.raises(ValueError):
        settings(work_suggest_timeout_seconds=0)
    with pytest.raises(ValueError):
        settings(work_suggest_model="https://example.org/model")


async def test_without_a_client_nothing_is_asked_and_the_question_is_the_same(service):  # noqa: F811
    await install(service, FILTERS)
    record = await stored(service, source())
    off = WorkSuggester(None, service.sessions)
    assert (await resolve(service, record, off)).pending.model_id is None
    assert [c.id for c in (await resolve(service, record, off)).pending.choices] == [
        c.id for c in (await resolve(service, record, None)).pending.choices]


# --- the buttons ---------------------------------------------------------------------------------

async def test_the_first_button_of_the_card_says_the_bot_suggests_it(service):  # noqa: F811
    await install(service, FILTERS)
    suggester_for(service, FakeModel(CABIN, MEDIUM))
    record = await stored(service, source())
    settings_ = service.settings.model_copy(update={"one_c_read_enabled": True, "one_c_fill_preview_enabled": True})
    controller = BotController(service, settings_, one_c_reader=SimpleNamespace(preview_fill=AsyncMock()))
    bot = ReplyBot()
    message = Message(message_id=12, date=datetime.now(UTC), chat=Chat(id=200, type="private"),
                      from_user=User(id=200, is_bot=False, first_name="Сотрудник"), text="").as_(bot)
    try:
        assert await WorkClarification(controller).show(message, 200, record)
        buttons = [b.text for row in bot.outbox[-1].reply_markup.inline_keyboard for b in row]
        assert buttons[0] == CABIN + " · предлагает бот"
        assert AIR in buttons and "Найти другую работу" in buttons
        assert [text for text in buttons if "предлагает бот" in text] == [buttons[0]]
    finally:
        await controller.close()
        await bot.session.close()


async def test_a_button_never_asks_the_model_and_several_questions_are_asked_in_one_pass(service):  # noqa: F811
    snapshot = await install(service, FILTERS)
    cabin = snapshot.items[1]

    def content(*lines):
        draft = source()
        draft.works = [WorkLine(name=name, quantity=1, price=100, amount=100, part_codes=codes)
                       for name, codes in lines]
        return draft

    older = await stored(service, content(("замена фильтра", ["ABC1"])))
    await choose(service, older, (await resolve(service, older, None)).pending, cabin)

    model = FakeModel(by_line={"замена фильтра": (CABIN, HIGH), "замена другого фильтра": (AIR, MEDIUM)})
    suggester = suggester_for(service, model)
    record = await stored(service, content(("замена фильтра", ["DEF2"]), ("замена другого фильтра", [])))
    # Answering a shown question uses what was kept and sends nothing.
    pending = (await resolve(service, record, None)).pending
    await choose(service, record, pending, cabin, remember=False)
    assert model.requests == 0

    other = await stored(service, content(("замена фильтра", ["DEF2"]), ("замена другого фильтра", [])))
    result = await resolve(service, other, suggester)
    assert result.draft.works[0].one_c_name == CABIN and result.inferred_indices == (0,)
    assert result.pending.index == 1 and result.pending.choices[0].name == AIR
    assert sorted(model.asked()) == ["замена другого фильтра", "замена фильтра"]


def test_a_list_of_buttons_is_never_empty_and_ends_with_the_service_work():
    from zakaz.work_choices import build_choices

    items = [CatalogItem(id=f"i{n}", name=name) for n, name in enumerate(
        ["ЗАМЕНА СТАРТЕРА", "Слесарные работы", "ЗАМЕНА ПЕРЕДНИХ КОЛОДОК К-Т", "ЗАМЕНА КОЛОДОК ЗАДНИЕ К-Т", "Колодки задние Поло",
         "ЗАМЕНА ТУРБИНЫ", "ЗАМЕНА ГРМ"])]
    names = [item.name for item in build_choices(items, [], "замена колодки перед")]
    assert names[0] == "ЗАМЕНА ПЕРЕДНИХ КОЛОДОК К-Т" and names[-1] == "Слесарные работы" and len(names) == 6
    assert names.index("ЗАМЕНА КОЛОДОК ЗАДНИЕ К-Т") > 1  # the opposite side never stands above a fitting work
    assert [i.name for i in build_choices(items, [items[3]], "замена колодки перед")][0] == "ЗАМЕНА КОЛОДОК ЗАДНИЕ К-Т"
    # unrelated text, a short catalogue, no service work: still a list
    assert len(build_choices(items, [], "абвгд")) == 6
    assert [i.name for i in build_choices(items[:1], [], "что-то")] == ["ЗАМЕНА СТАРТЕРА"]
    assert [i.name for i in build_choices([items[1]], [], "что-то")] == ["Слесарные работы"]
    assert build_choices([], [], "что-то") == []


def test_the_cache_table_is_created_removed_and_created_again_by_the_migration(tmp_path):
    from pathlib import Path

    import sqlalchemy as sa
    from alembic import command
    from alembic.config import Config

    path = tmp_path / "suggest.db"
    root = Path(__file__).resolve().parents[1]
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "migrations"))
    config.attributes.update(settings=Settings(_env_file=None, database_url=f"sqlite+aiosqlite:///{path}"),
                             configure_logger=False)
    engine = sa.create_engine(f"sqlite:///{path}")

    def columns():
        inspector = sa.inspect(engine)
        if "work_suggestions" not in inspector.get_table_names():
            return None
        return {column["name"] for column in inspector.get_columns("work_suggestions")}

    try:
        command.upgrade(config, "0026_photo_document_sources")
        assert columns() is None
        command.upgrade(config, "head")
        assert columns() == {"cache_key", "meaning_key", "catalog_sha", "model", "name", "code", "confidence", "created_at"}
        with engine.begin() as connection:
            connection.execute(sa.text(
                "INSERT INTO work_suggestions VALUES ('k', 'm', 's', 'model', NULL, NULL, 'none', '2026-12-04 10:00:00')"))
        command.downgrade(config, "0026_photo_document_sources")
        assert columns() is None
        command.upgrade(config, "head")
        assert columns() is not None
        with engine.connect() as connection:
            assert connection.execute(sa.text("SELECT count(*) FROM work_suggestions")).scalar() == 0
    finally:
        engine.dispose()


async def test_an_answer_given_in_this_order_still_counts_when_the_model_is_asked(service):  # noqa: F811
    snapshot = await install(service, FILTERS)
    draft = source()
    draft.works = [WorkLine(name="замена фильтра", quantity=1, price=100, amount=100),
                   WorkLine(name="замена другого фильтра", quantity=1, price=100, amount=100)]
    record = await stored(service, draft)
    pending = (await resolve(service, record, None)).pending
    await choose(service, record, pending, snapshot.items[0], remember=False)
    model = FakeModel(AIR, MEDIUM)
    result = await resolve(service, record, suggester_for(service, model))
    assert result.draft.works[0].one_c_name == AIR
    assert result.pending.index == 1 and result.pending.model_id and model.asked() == ["замена другого фильтра"]


def _owner_choice(meaning, name, minute=1):
    from zakaz.work_memory import OwnerChoice

    return OwnerChoice(meaning, None, None, name, "0", datetime(2026, 1, 1, 10, minute, tzinfo=UTC), f"e{minute}")


def test_examples_and_history_are_cleaned_like_the_line():
    secrets = ("а123вс002", "80000000000", "xta21099012345678")
    meaning = "замен фильтр " + " ".join(secrets)
    examples = pick_examples([_owner_choice(meaning, AIR), _owner_choice("80000000000", CABIN, 2)],
                             LineQuery("замена фильтра", ()), ITEMS)
    assert examples == (("замен фильтр", AIR),)  # an example that is empty after cleaning is not sent
    pairs = [("Фильтр салонный 80000000000 XTA21099012345678", CABIN, 3), ("80000000000", CABIN, 2)]
    picked = pick_history(pairs, LineQuery("замена фильтра", ()), ITEMS)
    assert picked == (("Фильтр салонный", CABIN, 3),)


async def test_an_earlier_answer_with_plate_phone_and_vin_never_reaches_the_model(service):  # noqa: F811
    await install(service, [*FILTERS, "ТО ДВС"])
    old = await stored(service, source("замена фильтра А123ВС002 80000000000 XTA21099012345678"))
    await choose(service, old, (await resolve(service, old, None)).pending,
                 CatalogItem(id="catalog-a-0", name=AIR, code="0"))
    model = FakeModel()
    record = await stored(service, source("замена воздушный фильтр салона"))
    await resolve(service, record, suggester_for(service, model))
    wire = json.dumps(model.payloads, ensure_ascii=False).casefold()
    assert model.requests == 1
    for private in ("а123вс002", "a123bc002", "80000000000", "xta21099012345678"):
        assert private not in wire, private
    examples = json.loads(model.payloads[0]["input"][0]["content"][0]["text"])["примеры"]
    assert len(examples) == 1 and examples[0]["работа"] == AIR and "фильтр" in examples[0]["строка"]


async def test_the_answer_depends_on_the_kind_of_the_part_not_on_its_code_or_brand(service):  # noqa: F811
    await install(service, ["замена опорного подшипника", "ЗАМЕНА СТУПИЧНОГО ПОДШИПНИКА", "Слесарные работы"])
    stock = await install_materials(
        service, ("HBS1093", "Подшипник ступицы передней Tiggo 4 - BRING HBS1093"),
        ("HBS2222", "Подшипник ступицы передней Exeed - MARSHALL HBS2222"),
        ("OP3333", "Подшипник натяжителя ремня Tiggo - Febest OP3333"))

    def order(code):
        return enrich_draft(photo("3", (f"замена подшипник ({code})", code, 2500)), stock)

    model = FakeModel("ЗАМЕНА СТУПИЧНОГО ПОДШИПНИКА", MEDIUM)
    suggester = suggester_for(service, model)
    await resolve(service, await stored(service, order("HBS1093")), suggester)
    assert model.requests == 1
    # the same kind of part of another brand and code: the kept answer is used
    await resolve(service, await stored(service, order("HBS2222")), suggester)
    await resolve(service, await stored(service, order("HBS1093")), WorkSuggester(model, service.sessions, model="test-model"))
    assert model.requests == 1
    # another kind of part under the same wording: asked again
    other = await resolve(service, await stored(service, order("OP3333")), suggester)
    assert model.requests == 2
    data = json.loads(model.payloads[-1]["input"][0]["content"][0]["text"])
    assert data["детали"] == ["Подшипник натяжителя ремня Tiggo"]
    assert other.pending is not None


async def test_the_shown_hint_is_the_one_a_button_and_confirm_use(service):  # noqa: F811
    snapshot = await install(service, FILTERS)
    stock = await install_materials(service, ("OF12345", "Фильтр масляный Chery Tiggo - Brave OF12345"))
    model = FakeModel(CABIN, MEDIUM)
    suggester = suggester_for(service, model)
    record = await stored(service, enrich_draft(photo("1", ("замена фильтра (OF12345)", "OF12345", 900)), stock))
    shown = (await resolve(service, record, suggester)).pending
    assert shown.model_id == snapshot.items[1].id and model.requests == 1
    async with service.sessions() as session:
        cached = await resolve_works(session, record.content, record.id, record.version,
                                     suggester=suggester, ask_model=False)
    assert cached.pending.model_id == shown.model_id and cached.pending.stamp == shown.stamp
    await choose(service, record, shown, snapshot.items[0], remember=False)  # a button answers without asking
    assert model.requests == 1


async def test_a_model_work_beyond_the_proven_ones_follows_them_and_leads_when_it_is_one_of_them(service):  # noqa: F811
    await install(service, BEARINGS)
    stock = await install_materials(service, ("HBS1093", "Подшипник ступицы передней Tiggo 4 - BRING HBS1093"))
    record = await stored(service, enrich_draft(photo("2", ("замена подшипник (HBS1093)", "HBS1093", 2500)), stock))
    # the part leaves both bearings open: the model's answer is one of them, so it leads
    led = await resolve(service, record, suggester_for(service, FakeModel(BEARINGS[0], MEDIUM), "m1"))
    assert [i.name for i in led.pending.choices][:2] == [BEARINGS[0], BEARINGS[1]]
    assert led.pending.model_id == led.pending.choices[0].id
    # the guess is a work the part does not point at: the works the part proves come first, the guess follows them
    await install(service, [*BEARINGS, "ЗАМЕНА ШАРОВОЙ ОПОРЫ"], version="b")
    other = await resolve(service, record, suggester_for(service, FakeModel("ЗАМЕНА ШАРОВОЙ ОПОРЫ", MEDIUM), "m2"))
    names = [i.name for i in other.pending.choices]
    assert names[:3] == [BEARINGS[1], BEARINGS[0], "ЗАМЕНА ШАРОВОЙ ОПОРЫ"]
    assert other.pending.model_id == other.pending.choices[2].id
