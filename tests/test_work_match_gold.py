"""Ratchet over the gold table "work-order line -> 1C work" (tools/eval_work_match.py).

``auto_wrong`` must always be 0; ``auto_correct`` (cold), and the number of repeated
questions (warm) may only improve.  When an improvement lands, raise the values in
tests/fixtures/work_match_gold.json -> "ratchet" in the same commit.
"""

import json
import re

from tools.eval_work_match import FIXTURE, evaluate, load_fixture, summarize

_cache = {}


async def report():
    if "report" not in _cache:
        _cache["report"] = await evaluate(load_fixture())
    return _cache["report"]


def failing_lines(results, outcome):
    return [f"{r.case}/{r.line} {r.text!r} -> {r.chosen!r}, ожидалось {r.expected!r}"
            for r in results if r.outcome == outcome]


async def test_bot_never_picks_a_wrong_work_by_itself():
    run = await report()
    assert not failing_lines(run.cold, "auto_wrong"), failing_lines(run.cold, "auto_wrong")
    assert not failing_lines(run.warm, "auto_wrong"), failing_lines(run.warm, "auto_wrong")
    assert summarize(run.cold)["auto_wrong"] == summarize(run.warm)["auto_wrong"] == 0


async def test_work_missing_from_catalogue_is_asked_and_never_replaced():
    run = await report()
    for results in (run.cold, run.warm):
        absent = [r for r in results if r.absent]
        assert absent, "в эталоне есть работа, которой нет в справочнике (ПРОМЫВКА ДВИГАТЕЛЯ)"
        assert all(r.outcome == "asked" for r in absent), [r for r in absent if r.outcome != "asked"]


async def test_cold_auto_correct_does_not_drop_below_ratchet():
    run = await report()
    ratchet = load_fixture()["ratchet"]
    cold = summarize(run.cold)
    assert cold["auto_correct"] >= ratchet["cold_auto_correct"], (
        f"auto_correct {cold['auto_correct']} < {ratchet['cold_auto_correct']}")
    assert cold["unresolved"] == 0


async def test_warm_repeat_questions_do_not_grow():
    run = await report()
    ratchet = load_fixture()["ratchet"]
    warm = summarize(run.warm)
    repeated = sorted({r.formulation for r in run.warm if r.repeat})
    assert warm["repeat_asks"] <= ratchet["warm_repeat_asks"], repeated


async def test_cold_questions_always_offer_the_right_work_and_put_it_first():
    run = await report()
    ratchet = load_fixture()["ratchet"]
    cold = summarize(run.cold)
    wrong = [f"{r.case}/{r.line} {r.text!r}: {r.list_names}" for r in run.cold
             if r.outcome == "asked" and not r.absent and not r.gold_first]
    assert cold["empty_or_wrong_list"] <= ratchet["cold_empty_or_wrong_list"], wrong
    assert cold["asked_not_first"] <= ratchet["cold_asked_not_first"], wrong
    # Whatever the question, the list is never empty and "Слесарные работы" is always offered.
    asked = [r for r in run.cold + run.warm if r.outcome == "asked"]
    assert all(r.list_names and "Слесарные работы" in r.list_names for r in asked)


async def test_unpaid_lines_are_never_asked():
    run = await report()
    assert run.cold_unpaid == [] and run.warm_unpaid == []
    assert run.unpaid_lines > 0


def test_fixture_has_no_personal_data():
    text = FIXTURE.read_text(encoding="utf-8")
    letters = "АВЕКМНОРСТУХABEKMHOPCTYX"
    patterns = {
        "plate": rf"(?<![0-9A-Za-zА-Яа-я])[{letters}{letters.lower()}]\d{{3}}[{letters}{letters.lower()}]{{2}}\d{{2,3}}(?![0-9A-Za-zА-Яа-я])",
        "vin": r"(?<![0-9A-Za-z])[A-HJ-NPR-Z0-9]{17}(?![0-9A-Za-z])",
        "phone": r"(?<!\d)(?:\+7|8)[\s(-]*\d{3}[\s)-]*\d{3}[\s-]*\d{2}[\s-]*\d{2}(?!\d)",
        "telegram": r"(?:\"(?:telegram_id|user_id|chat_id|owner_id|actor_id|confirmed_by)\")|@[A-Za-z0-9_]{5,}",
    }
    for name, pattern in patterns.items():
        assert not re.search(pattern, text), name
    data = json.loads(text)
    forbidden = {"plate", "plate_raw", "vin", "mileage", "source_customer", "pages", "source_page"}
    for case in data["cases"]:
        assert not forbidden & set(case["draft"]), case["id"]
        assert case["draft"]["source_contractor"] is None, case["id"]
        assert all(not forbidden & set(work) for work in case["draft"]["works"])


def test_fixture_covers_the_plan_table():
    data = load_fixture()
    works = {item["name"] for item in data["works_catalog"]["items"]}
    assert len(works) == 55
    expected = {gold["expected"] for case in data["cases"] for gold in case["gold"]}
    assert "ЗАМЕНА   АМОРТИЗАТОРА    С/У" in works
    assert len(expected) == 25
    assert {case["order"] for case in data["cases"]} >= {"203", "206", "218", "222", "226", "237"}
