"""The rules table "shop wording -> 1C work" (user's rules of 2026-12-04, plan section 3)."""

import logging

import pytest
from pydantic import ValidationError
from test_material_work_resolution import GEARBOX_OIL, GEARBOX_SERVICE, install_materials, photo
from test_order_preflight import choose, install, resolve, source
from test_service import service, stored_draft  # noqa: F401

from zakaz import work_rules
from zakaz.catalog import enrich_draft
from zakaz.config import Settings
from zakaz.domain import Draft, WorkLine
from zakaz.order_preflight import resolve_works
from zakaz.work_rules import (
    DEFAULT_RULES_PATH,
    WorkRulesError,
    line_wording,
    load_work_rules,
    parse_work_rules,
    work_rules_for,
)

HEADER = "формулировка;работа 1С;условие;режим;текст вопроса\n"


def line(name, *codes):
    return Draft(works=[WorkLine(name=name, part_codes=list(codes), quantity=1, price=100, amount=100)])


def match(name, *codes, filters=False, rules=None):
    draft = line(name, *codes)
    found = (rules or load_work_rules()).match(draft, 0, lambda words: filters)
    return (found.works, found.auto) if found else None


# --- the file -----------------------------------------------------------------------------

def test_packaged_rules_cover_every_wording_of_the_users_table():
    rules = load_work_rules()
    assert rules.source == str(DEFAULT_RULES_PATH) and DEFAULT_RULES_PATH.is_file()
    assert {rule.works[0] for rule in rules.rules} >= {
        "ТО АКПП", "Работы по замене масла АКПП", "ПРОМЫВКА ДВИГАТЕЛЯ", "РЕМОНТ ДВС", "Слесарные работы",
        "ОБСЛУЖИВАНИЕ СУПОРТОВ", "ЗАМЕНА РАДИАТОРА", "ЗАМЕНА РУЛЕВОЙ РЕЙКИ"}


@pytest.mark.parametrize(("printed", "work"), [
    ("промывка мотор", "ПРОМЫВКА ДВИГАТЕЛЯ"), ("промивка матор", "ПРОМЫВКА ДВИГАТЕЛЯ"),
    ("Промывка двигателя", "ПРОМЫВКА ДВИГАТЕЛЯ"), ("промивка двигатель", "ПРОМЫВКА ДВИГАТЕЛЯ"),
    ("замена масла датчик", "РЕМОНТ ДВС"), ("замена масла дачик", "РЕМОНТ ДВС"),
    ("замена датчик масла", "РЕМОНТ ДВС"), ("замена датчика масла", "РЕМОНТ ДВС"),
    ("замена дачик масла", "РЕМОНТ ДВС"),
    ("замена трубка шайба", "Слесарные работы"), ("замена штекер", "Слесарные работы"),
    ("печка шланг", "Слесарные работы"), ("печка шланк", "Слесарные работы"),
    ("заклинило супрт", "ОБСЛУЖИВАНИЕ СУПОРТОВ"), ("закинило супорт", "ОБСЛУЖИВАНИЕ СУПОРТОВ"),
    ("Заклинило суппорт", "ОБСЛУЖИВАНИЕ СУПОРТОВ"),
    ("ремонт гбц", "РЕМОНТ ДВС"), ("Ремонт ГБЦ", "РЕМОНТ ДВС"),
    ("замена радиатор", "ЗАМЕНА РАДИАТОРА"), ("замена радиатор ваш", "ЗАМЕНА РАДИАТОРА"),
    ("замена радиатор x50", "ЗАМЕНА РАДИАТОРА"), ("замена радиатор х50", "ЗАМЕНА РАДИАТОРА"),
    ("ЗАМЕНА РАДИАТОР Х50", "ЗАМЕНА РАДИАТОРА"),
])
def test_every_wording_of_the_table_is_automatic(printed, work):
    assert match(printed) == ((work,), True)


@pytest.mark.parametrize("printed", ["замена река", "замена рейка", "Замена РЕЙКА"])
def test_rack_is_asked_and_offers_the_steering_rack_first(printed):
    assert match(printed) == (("ЗАМЕНА РУЛЕВОЙ РЕЙКИ",), False)


@pytest.mark.parametrize("printed", [
    "замена радиатор печка", "замена радиатор отопителя", "замена радиатора печки", "замена радиатор x70",
    "замена радиатор ваш новый", "замена масла акпп и фильтров", "замена масла акпп +", "замена масла акпп 2 л",
    "замена масла акпп (с фильтром)", "ремонт гбц и замена прокладки", "печка шланг заменить",
    "замена штекер генератора", "промывка радиатора", "заклинило суппорт левый", "замена масла двигатель",
    "замена датчик", "замена", "",
])
def test_a_line_that_is_more_than_the_wording_matches_no_rule(printed):
    assert match(printed) is None


def test_part_codes_in_brackets_and_the_shop_note_do_not_change_the_wording():
    assert match("замена штекер (ABC123)", "ABC123") == (("Слесарные работы",), True)
    assert match("замена радиатор ваш (CT 1221 K1)") == (("ЗАМЕНА РАДИАТОРА",), True)
    assert match("замена радиатор (AB12)+(CD34)") == (("ЗАМЕНА РАДИАТОРА",), True)
    assert match("замена радиатор (AB12)+") is None
    assert match("ремонт гбц (SP100) (SP200)") == (("РЕМОНТ ДВС",), True)
    assert match("замена штекер (замена штекера)") is None


@pytest.mark.parametrize(("name", "codes", "words", "has_codes"), [
    ("замена масла акпп (DFT425)(QF11B00093)", [], ("замена", "масла", "акпп"), True),
    ("замена масла акпп (DFT425)+(QF11B00093)", [], ("замена", "масла", "акпп"), True),
    ("замена масла акпп (ATF)", ["ATF"], ("замена", "масла", "акпп"), True),
    ("замена масла акпп", [], ("замена", "масла", "акпп"), False),
    ("Замена  масла акпп.", [], ("замена", "масла", "акпп"), False),
    ("замена масла акпп (перед 2)", [], None, False),
])
def test_wording_of_a_line(name, codes, words, has_codes):
    result = line_wording(name, codes)
    assert (result and result[0]) == words
    assert (not result) or result[1] is has_codes


# --- the gearbox ----------------------------------------------------------------------------

def test_gearbox_oil_depends_on_the_codes_of_the_line():
    with_filters = match("замена масла акпп (DFT425)(QF11B00093)", "DFT425", "QF11B00093", filters=True)
    assert with_filters == ((GEARBOX_SERVICE,), True)
    assert match("замена масла акпп") == ((GEARBOX_OIL,), True)
    # Codes that no list knows as a gearbox filter are asked, the service is the first button.
    assert match("замена масла акпп (DFT425)", "DFT425") == ((GEARBOX_SERVICE, GEARBOX_OIL), False)
    # A filter found but no code on the line (not a gearbox line of the rule).
    assert match("замена масла акпп", filters=True) == ((GEARBOX_OIL,), True)


# --- reading the file ---------------------------------------------------------------------

def test_a_custom_file_is_a_table_with_comments_blank_lines_and_a_bom():
    text = ("﻿# comment; with; delimiters\n\n" + HEADER
            + "тест/тесты [быстро];Слесарные работы;нет;авто;\n"
            + "  # indented comment\n"
            + "проверка;А | Б;нет;подтвердить;Что именно?\n")
    rules = parse_work_rules(text)
    assert [rule.works for rule in rules] == [("Слесарные работы",), ("А", "Б")]
    table = work_rules.WorkRules(rules)
    assert match("тесты быстро", rules=table) == (("Слесарные работы",), True)
    assert match("тест", rules=table) == (("Слесарные работы",), True)
    assert match("проверка", rules=table) == (("А", "Б"), False)


@pytest.mark.parametrize(("text", "message"), [
    ("", "нет строк"),
    ("a;b;c\nx;y;z\n", "Первая строка"),
    (HEADER + "тест;Работа;нет;иногда;\n", "режим"),
    (HEADER + "тест;Работа 1 | Работа 2;нет;авто;\n", "ровно одна работа"),
    (HEADER + "тест;;нет;авто;\n", "ровно одна работа"),
    (HEADER + "тест;Работа;нет;подтвердить;\n", "текст вопроса"),
    (HEADER + "тест;Работа;иногда;авто;\n", "условие"),
    (HEADER + "тест;Работа;с фильтрами;авто;\n", "условие"),
    (HEADER + "тест+;Работа;нет;авто;\n", "формулировк"),
    (HEADER + "[тест];Работа;нет;авто;\n", "пустая формулировка"),
    (HEADER + "тест;Работа;нет;авто;;лишнее\n", "колонок"),
])
def test_a_broken_table_is_refused_with_the_reason(text, message):
    with pytest.raises(WorkRulesError, match=message):
        parse_work_rules(text)


def test_a_file_that_is_not_utf8_or_is_missing_is_refused(tmp_path):
    legacy = tmp_path / "rules.csv"
    legacy.write_bytes((HEADER + "тест;Работа;нет;авто;\n").encode("cp1251"))
    with pytest.raises(WorkRulesError, match="UTF-8"):
        load_work_rules(legacy)
    with pytest.raises(WorkRulesError, match="Не удалось прочитать"):
        load_work_rules(tmp_path / "absent.csv")


def test_the_file_is_reread_after_an_edit_and_a_broken_edit_keeps_the_last_good_table(tmp_path, caplog):
    path = tmp_path / "rules.csv"
    path.write_text(HEADER + "тест;Работа один;нет;авто;\n", encoding="utf-8")
    assert match("тест", rules=work_rules_for(path)) == (("Работа один",), True)
    path.write_text(HEADER + "тест;Работа два;нет;авто;\nещё;Работа;нет;авто;\n", encoding="utf-8")
    assert match("тест", rules=work_rules_for(path)) == (("Работа два",), True)
    with caplog.at_level(logging.ERROR):
        path.write_text(HEADER + "тест;Работа три;нет;иногда;\n", encoding="utf-8")
        assert match("тест", rules=work_rules_for(path)) == (("Работа два",), True)
        assert match("тест", rules=work_rules_for(path)) == (("Работа два",), True)
    assert len([record for record in caplog.records if "правил" in record.getMessage()]) == 1


def test_a_broken_file_that_never_worked_falls_back_to_the_packaged_rules(tmp_path, caplog):
    path = tmp_path / "rules.csv"
    path.write_text("мусор", encoding="utf-8")
    with caplog.at_level(logging.ERROR):
        for _ in range(3):
            assert match("ремонт гбц", rules=work_rules_for(path)) == (("РЕМОНТ ДВС",), True)
        assert len([r for r in caplog.records if "правил" in r.getMessage()]) == 1
        path.write_text("мусор два", encoding="utf-8")  # a new edit is reported again
        assert match("ремонт гбц", rules=work_rules_for(path)) == (("РЕМОНТ ДВС",), True)
        assert len([r for r in caplog.records if "правил" in r.getMessage()]) == 2


def test_settings_check_the_file_at_start(tmp_path):
    assert Settings(_env_file=None).work_rules_path is None
    assert Settings(_env_file=None, work_rules_path="").work_rules_path is None
    good = tmp_path / "rules.csv"
    good.write_text(HEADER + "тест;Работа;нет;авто;\n", encoding="utf-8")
    assert Settings(_env_file=None, work_rules_path=good).work_rules_path == good
    good.write_text(HEADER + "тест;Работа;нет;иногда;\n", encoding="utf-8")
    with pytest.raises(ValidationError, match="режим"):
        Settings(_env_file=None, work_rules_path=good)
    with pytest.raises(ValidationError, match="Не удалось прочитать"):
        Settings(_env_file=None, work_rules_path=tmp_path / "absent.csv")


def test_environment_variable_sets_the_path(tmp_path, monkeypatch):
    good = tmp_path / "rules.csv"
    good.write_text(HEADER + "тест;Работа;нет;авто;\n", encoding="utf-8")
    monkeypatch.setenv("ZAKAZ_WORK_RULES_PATH", str(good))
    assert Settings(_env_file=None).work_rules_path == good
    monkeypatch.setenv("ZAKAZ_WORK_RULES_PATH", "")
    assert Settings(_env_file=None).work_rules_path is None


# --- in the bot: above the memory, with the catalogue ----------------------------------------

NEIGHBOURS = ["ЗАМЕНА ПАТРУБКА", "ЗАМЕНА РАДИАТОРА", "ЗАМЕНА РУЛЕВОЙ РЕЙКИ", "ПРОМЫВКА РАДИАТОРА"]


async def test_an_automatic_rule_overrides_what_the_memory_says(service):  # noqa: F811
    # 26.11: the worker saved "печка шланг" as ЗАМЕНА ПАТРУБКА. The rule of 04.12 is above that memory.
    first = await install(service, NEIGHBOURS)
    _, _, old = await stored_draft(service, content=source("печка шланг"))
    question = (await resolve(service, old)).pending
    await choose(service, old, question, next(item for item in first.items if item.name == "ЗАМЕНА ПАТРУБКА"))
    _, _, again = await stored_draft(service, content=source("печка шланг"))
    # the catalogue has no "Слесарные работы" yet: the memory must not step in for it
    review = await resolve(service, again)
    assert review.draft.works[0].one_c_name is None
    assert review.pending.reason.startswith("В справочнике работ бота нет «Слесарные работы»")
    assert review.pending.suggested_ids == set()
    # the list is never empty: the likeliest works of the catalogue, none of them chosen by the memory
    assert review.pending.choices and "Слесарные работы" not in {item.name for item in review.pending.choices}

    await install(service, [*NEIGHBOURS, "Слесарные работы"], version="b")
    _, _, third = await stored_draft(service, content=source("печка шланг"))
    resolved = await resolve(service, third)
    assert resolved.pending is None
    assert resolved.draft.works[0].one_c_name == "Слесарные работы"


async def test_a_confirm_rule_asks_with_its_work_first_and_ignores_the_memory(service):  # noqa: F811
    # 20.11: "замена река" was saved as ЗАМЕНА РАДИАТОРА.
    snapshot = await install(service, NEIGHBOURS)
    radiator = next(item for item in snapshot.items if item.name == "ЗАМЕНА РАДИАТОРА")
    rack = next(item for item in snapshot.items if item.name == "ЗАМЕНА РУЛЕВОЙ РЕЙКИ")
    _, _, saved = await stored_draft(service, content=source("замена река"))
    await choose(service, saved, (await resolve(service, saved)).pending, radiator)

    _, _, record = await stored_draft(service, content=source("замена река"))
    review = await resolve(service, record)
    assert review.draft.works[0].one_c_name is None
    assert [item.id for item in review.pending.choices][0] == rack.id
    assert review.pending.suggested_ids == set()  # the radiator may be listed, but not as "ранее выбирали"
    assert review.pending.reason == "Уточните, имеется ли в виду замена рулевой рейки."

    # Confirmed once with the rule's own work, the line still asks: the rule says "подтвердить".
    _, _, fresh = await stored_draft(service, content=source("замена река"))
    await choose(service, fresh, (await resolve(service, fresh)).pending, rack)
    _, _, other = await stored_draft(service, content=source("замена река"))
    again = await resolve(service, other)
    assert again.draft.works[0].one_c_name is None
    assert [item.id for item in again.pending.choices][0] == rack.id
    assert again.pending.suggested_ids == {rack.id}


async def test_the_answer_of_the_worker_to_a_rule_question_is_kept_for_the_order(service):  # noqa: F811
    snapshot = await install(service, NEIGHBOURS)
    _, _, record = await stored_draft(service, content=source("замена река"))
    pending = (await resolve(service, record)).pending
    await choose(service, record, pending, snapshot.items[1], remember=False)
    resolved = await resolve(service, record)
    assert resolved.pending is None and resolved.draft.works[0].one_c_name == "ЗАМЕНА РАДИАТОРА"


async def test_custom_rule_applies_to_slash_separated_engine_articles_after_local_choice(service, tmp_path):  # noqa: F811
    name = "то двс (BR.F.2.13)/(FA258)7777"
    raw = source(name)
    raw.works[0].part_codes = ["BR.F.2.13", "FA258"]
    choices = await install(service, ["ТО ДВС", "Регламентное обслуживание двигателя"], complete=False)
    _, _, selected = await stored_draft(service, content=raw)
    await choose(service, selected, (await resolve(service, selected)).pending, choices.items[0])
    await install(service, [item.name for item in choices.items])
    _, _, fresh = await stored_draft(service, content=raw)
    path = tmp_path / "rules.csv"
    path.write_text(HEADER + "то двс;Регламентное обслуживание двигателя;нет;авто;\n", encoding="utf-8")

    async with service.sessions() as session:
        chosen = await resolve_works(session, selected.content, selected.id, selected.version, work_rules_path=path)
        result = await resolve_works(session, fresh.content, fresh.id, fresh.version, work_rules_path=path)

    assert chosen.pending is None and chosen.draft.works[0].one_c_name == "ТО ДВС"
    assert result.pending is None and result.draft.works[0].one_c_name == "Регламентное обслуживание двигателя"
    rules = work_rules_for(path)
    assert match(name + " / замена масла", rules=rules) is None
    assert match("ТО ДВС (BR.F.2.13) / (4WD)(FA258)", rules=rules) is None


async def test_work_missing_from_the_catalogue_is_reported_and_never_replaced(service):  # noqa: F811
    snapshot = await install(service, [*NEIGHBOURS, "Слесарные работы"])
    _, _, record = await stored_draft(service, content=source("промывка мотор"))
    result = await resolve(service, record)
    assert result.draft.works[0].one_c_name is None
    assert result.pending.reason == "В справочнике работ бота нет «ПРОМЫВКА ДВИГАТЕЛЯ». Обновите справочник работ."
    # The list is not empty, the rule's work is not replaced by another one, "Слесарные работы" closes the list.
    names = [item.name for item in result.pending.choices]
    assert names and names[0] == "ПРОМЫВКА РАДИАТОРА" and names[-1] == "Слесарные работы"
    assert "ПРОМЫВКА ДВИГАТЕЛЯ" not in names
    # Manual choice from the search is what the worker does next; it holds for this order.
    await choose(service, record, result.pending, snapshot.items[-1], remember=False)
    resolved = await resolve(service, record)
    assert resolved.pending is None and resolved.draft.works[0].one_c_name == "Слесарные работы"
    # After the catalogue is refreshed with the work, the same wording is automatic.
    await install(service, [*NEIGHBOURS, "ПРОМЫВКА ДВИГАТЕЛЯ"], version="b")
    _, _, later = await stored_draft(service, content=source("промывка мотор"))
    assert (await resolve(service, later)).draft.works[0].one_c_name == "ПРОМЫВКА ДВИГАТЕЛЯ"


async def test_a_partial_catalogue_does_not_claim_the_work_is_absent_and_is_not_auto(service):  # noqa: F811
    await install(service, ["ПРОМЫВКА ДВИГАТЕЛЯ", "ПРОМЫВКА РАДИАТОРА"], complete=False)
    _, _, record = await stored_draft(service, content=source("промывка мотор"))
    result = await resolve(service, record)
    assert result.draft.works[0].one_c_name is None
    assert result.pending.reason == "" and not result.pending.complete
    assert [item.name for item in result.pending.choices][0] == "ПРОМЫВКА ДВИГАТЕЛЯ"
    await install(service, ["ПРОМЫВКА РАДИАТОРА"], complete=False, version="b")
    _, _, other = await stored_draft(service, content=source("промывка мотор"))
    assert (await resolve(service, other)).pending.reason == ""


async def test_indistinguishable_cards_of_the_rule_work_are_asked(service):  # noqa: F811
    await install(service, ["РЕМОНТ ДВС", "Ремонт  двс"])
    _, _, record = await stored_draft(service, content=source("ремонт гбц"))
    result = await resolve(service, record)
    assert result.draft.works[0].one_c_name is None
    assert "несколько одинаковых позиций" in result.pending.reason
    assert len(result.pending.choices) == 2


def test_a_rule_never_applies_to_a_line_bound_to_a_one_c_card_or_not_performed():
    draft = line("ремонт гбц")
    assert load_work_rules().match(draft, 0, lambda words: False)
    draft.works[0].one_c_ref = "ref-1"
    assert load_work_rules().match(draft, 0, lambda words: False) is None
    draft.works[0].one_c_ref, draft.works[0].performed = None, False
    assert load_work_rules().match(draft, 0, lambda words: False) is None


async def test_the_table_of_the_settings_file_is_used_by_the_bot(service, tmp_path):  # noqa: F811
    from zakaz.order_preflight import resolve_works

    rules = tmp_path / "rules.csv"
    rules.write_text(HEADER + "замена масла гур;Слесарные работы;нет;авто;\n", encoding="utf-8")
    await install(service, ["Слесарные работы", "РЕМОНТ ДВС"])
    _, _, record = await stored_draft(service, content=source("замена масла гур"))
    async with service.sessions() as session:
        custom = await resolve_works(session, record.content, record.id, record.version, work_rules_path=rules)
    assert custom.pending is None and custom.draft.works[0].one_c_name == "Слесарные работы"
    assert (await resolve(service, record)).pending is not None  # the packaged table has no such rule


async def test_a_remembered_binding_still_works_for_a_line_without_a_rule(service):  # noqa: F811
    snapshot = await install(service, ["Замена воздушного фильтра", "Замена салонного фильтра"])
    _, _, first = await stored_draft(service, content=source())
    await choose(service, first, (await resolve(service, first)).pending, snapshot.items[1])
    _, _, second = await stored_draft(service, content=source())
    assert (await resolve(service, second)).draft.works[0].one_c_name == "Замена салонного фильтра"


# --- the gearbox with the materials list -------------------------------------------------------

GEARBOX_FILTERS = (
    ("DFT425CF", "Фильтр масляный тонкой очистки АКПП Chery/Exeed - DOUBLE FORCE DFT425CF"),
    ("QF11B00093", "Фильтр масляный АКПП (грубой очистки) Chery/Exeed - QUATTRO FRENI QF11B00093"),
    ("BR213", "Фильтр масляный Chery/Exeed - BRAVE BR213"),
)


def gearbox_photo(*codes):
    suffix = "".join(f"({code})" for code in codes)
    raw = photo("317", (f"замена масла акпп {suffix}".strip(), codes[0] if codes else None, 2500))
    raw.works[0].part_codes = list(codes)
    return raw


async def test_gearbox_oil_with_a_found_filter_is_the_gearbox_service(service):  # noqa: F811
    await install(service, [GEARBOX_OIL, GEARBOX_SERVICE])
    stock = await install_materials(service, *GEARBOX_FILTERS)
    _, _, record = await stored_draft(service, content=enrich_draft(gearbox_photo("DFT425", "QF11B00093"), stock))
    result = await resolve(service, record)
    assert result.pending is None and result.draft.works[0].one_c_name == GEARBOX_SERVICE


async def test_gearbox_oil_with_one_found_filter_and_one_unknown_code_is_still_the_service(service):  # noqa: F811
    await install(service, [GEARBOX_OIL, GEARBOX_SERVICE])
    stock = await install_materials(service, *GEARBOX_FILTERS)
    _, _, record = await stored_draft(service, content=enrich_draft(gearbox_photo("QF11B00093", "ZZ9999"), stock))
    result = await resolve(service, record)
    assert result.pending is None and result.draft.works[0].one_c_name == GEARBOX_SERVICE


async def test_gearbox_oil_without_codes_is_the_oil_work(service):  # noqa: F811
    await install(service, [GEARBOX_SERVICE, GEARBOX_OIL])
    _, _, record = await stored_draft(service, content=source("замена масла акпп"))
    result = await resolve(service, record)
    assert result.pending is None and result.draft.works[0].one_c_name == GEARBOX_OIL


@pytest.mark.parametrize("codes", [("ZZ9999",), ("BR213",)], ids=["unknown-code", "engine-filter"])
async def test_gearbox_oil_with_codes_but_no_gearbox_filter_is_asked(service, codes):  # noqa: F811
    await install(service, [GEARBOX_OIL, GEARBOX_SERVICE])
    stock = await install_materials(service, *GEARBOX_FILTERS)
    _, _, record = await stored_draft(service, content=enrich_draft(gearbox_photo(*codes), stock))
    result = await resolve(service, record)
    assert result.draft.works[0].one_c_name is None
    assert [item.name for item in result.pending.choices][:2] == [GEARBOX_SERVICE, GEARBOX_OIL]
    assert "фильтр АКПП" in result.pending.reason


async def test_gearbox_oil_with_codes_and_no_materials_list_is_asked(service):  # noqa: F811
    await install(service, [GEARBOX_OIL, GEARBOX_SERVICE])
    raw = gearbox_photo("DFT425")
    _, _, record = await stored_draft(service, content=raw)
    result = await resolve(service, record)
    assert result.pending is not None and result.draft.works[0].one_c_name is None


async def test_gearbox_service_missing_from_the_catalogue_is_reported(service):  # noqa: F811
    await install(service, [GEARBOX_OIL])
    stock = await install_materials(service, *GEARBOX_FILTERS)
    _, _, record = await stored_draft(service, content=enrich_draft(gearbox_photo("QF11B00093"), stock))
    result = await resolve(service, record)
    assert result.draft.works[0].one_c_name is None
    assert result.pending.reason == "В справочнике работ бота нет «ТО АКПП». Обновите справочник работ."
    assert [item.name for item in result.pending.choices] == [GEARBOX_OIL]
