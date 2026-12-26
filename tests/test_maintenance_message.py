from dataclasses import replace
from datetime import date

from zakaz.engine_due import (
    EngineAlert,
    EngineDigest,
    EngineReading,
    evaluate,
    format_maintenance_message,
)

DAY = date(2026, 12, 22)
INVITE = EngineAlert("drivematics", "1c:a", "А123ВС00", "1c:2026:1", 10_000, 20_480, 480, "invite")
CHECK = EngineAlert("stels", "1c:b", "М789ОР00", "1c:2026:2", 20_000, 30_550, 550, "verify")


def message(*alerts):
    digest = EngineDigest(alerts, {}, {})
    return format_maintenance_message(DAY, alerts, digest)


def test_approved_message_is_grouped_by_action_then_car():
    second = replace(INVITE, plate="В456ЕК00", vehicle_key="1c:c", overrun_km=320)
    gearbox = replace(second, unit="gearbox", overrun_km=210)
    assert message(CHECK, gearbox, second, INVITE) == (
        "ТО · 22 декабря\n\n"
        "Пригласить на ТО\n"
        "А123ВС00 — ДВС, перепробег 480 км\n"
        "В456ЕК00 — ДВС, перепробег 320 км; КПП, 210 км\n\n"
        "Уточнить у водителя показания одометра\n"
        "М789ОР00 — запросить текущий пробег. По GPS возможен перепробег ДВС."
    )


def test_two_estimates_are_one_question_not_a_confirmed_mileage():
    body = message(replace(CHECK, unit="gearbox"), CHECK)
    assert "Пригласить на ТО\nНет\n" in body
    assert body.count(CHECK.plate) == 1
    assert "По GPS возможен перепробег ДВС и КПП." in body
    assert "550" not in body and "км" not in body


def test_mixed_car_does_not_promote_the_estimate_to_an_invitation():
    body = message(replace(CHECK, action="invite", unit="gearbox", overrun_km=1_270), CHECK)
    assert body.count(CHECK.plate) == 1
    assert "КПП, перепробег 1 270 км" in body
    assert "ДВС — только уточнить одометр у водителя" in body
    assert "550" not in body
    assert body.endswith("Уточнить у водителя показания одометра\nНет")


def test_show_only_new_actions_and_never_publish_internal_review_rows():
    issue = EngineReading("stels", "1c:c", "Т500АТ00", issue="Проверить привязку трекера")
    digest = evaluate([issue], {})
    digest.alerts = (CHECK, INVITE)
    body = format_maintenance_message(date(2027, 1, 1), [INVITE], digest)
    assert body.startswith("ТО · 1 января\n")
    assert INVITE.plate in body and CHECK.plate not in body
    assert issue.plate not in body and issue.issue not in body
