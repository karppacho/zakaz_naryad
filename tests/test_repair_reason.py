from types import SimpleNamespace

import pytest

from zakaz.domain import WorkLine
from zakaz.repair_reason import demo_service_service_name, format_1c_reason


@pytest.mark.parametrize(("name", "reason"), [
    ("ТО Джили", "ТО ДВС"),
    (" т.о.   Geely ", "ТО ДВС"),
    ("ТО ДВС", "ТО ДВС"),
    ("ТО АКПП", "ТО КПП"),
    ("ТО МКПП", "ТО КПП"),
    ("ТО КПП", "ТО КПП"),
    ("Замена масла акпп", "ТО КПП"),
    ("Замена масла МКПП", "ТО КПП"),
    ("Замена масла КПП", "ТО КПП"),
    ("Работы по замене трансмиссионного масла в АКПП", "ТО КПП"),
    ("Поддон АКПП с/у", None),
    ("Долив масла АКПП", None),
    ("Замена масла ДВС", None),
    ("Замена масла АКПП отменена", None),
    ("ТО Джили не выполнено", None),
    ("Проверка после ТО Джили", None),
    ("Диагностика ДВС + замена масла АКПП отменена", None),
    ("Замена масла АКППП", None),
    ("ТО", None),
    ("Работы по ТО", None),
    ("Техническое обслуживание", None),
])
def test_demo_service_service_name_matches_whole_performed_operation_name(name, reason):
    assert demo_service_service_name(name) == reason


def test_reason_formats_performed_works_without_modifying_details():
    head = WorkLine(name="замена термостат крышка", price=6000, amount=6000)
    valve = WorkLine(name="замена електромагнитных клапанов (EL117)", price=0, part_codes=["EL117"])
    thermostat = WorkLine(name="кришка бочока (N21-1311120)", part_codes=["N21-1311120"])
    work = [head, valve, WorkLine(name="не делали", performed=False), thermostat,
            WorkLine(name="Т.О. ДВС (FA258)", part_codes=["FA258"])]
    before = [row.model_dump() for row in work]

    assert format_1c_reason(iter(work)) == (
        "ЗАМЕНА КРЫШКИ ТЕРМОСТАТА + ЗАМЕНА ЭЛЕКТРОМАГНИТНЫХ КЛАПАНОВ + КРЫШКА БАЧКА + ТО ДВС"
    )
    assert [row.model_dump() for row in work] == before


def test_reason_keeps_longer_articles_unknown_tokens_and_meaningful_numbers():
    assert format_1c_reason([
        WorkLine(name="долив масла (5W-30) (4.5) EL117-1 (EL117)", part_codes=["EL117", "5W-30", "4.5"]),
    ]) == "ДОЛИВ МАСЛА (5W-30) (4.5) EL117-1"
    assert format_1c_reason([WorkLine(name="то двс (9.7.38.) 7P.M", part_codes=["9.7.38."])]) == "ТО ДВС"


def test_reason_skips_trailing_lar_on_engine_service_and_preserves_the_other_work():
    service = WorkLine(name="то двс (OF-102M)(FA2416) LAR", part_codes=["OF-102M", "FA2416"])
    brakes = WorkLine(name="Замена тормозных колодок")
    assert format_1c_reason([service, brakes]) == "ТО ДВС + ЗАМЕНА ТОРМОЗНЫХ КОЛОДОК"


@pytest.mark.parametrize("note", ["5050", "7777", "LAR", "TNT", "7P.M"])
def test_reason_skips_every_trailing_shop_note_but_keeps_the_source_name(note):
    name = f"то двс (BR.F.2.13)(FA258){note}"
    work = WorkLine(name=name, part_codes=["BR.F.2.13", "FA258"])
    assert format_1c_reason([work]) == "ТО ДВС"
    assert work.name == name


@pytest.mark.parametrize(("name", "reason"), [
    ("то двс (BR.F.2.13)/(FA258)7777", "ТО ДВС"),
    ("то двс (BR.F.2.13) / (FA258) / замена масла", "ТО ДВС / / ЗАМЕНА МАСЛА"),
    ("то двс (BR.F.2.13)/(FA258) 7777 км", "ТО ДВС / 7777 КМ"),
])
def test_reason_keeps_slashes_outside_a_pure_engine_service_article_list(name, reason):
    work = WorkLine(name=name, part_codes=["BR.F.2.13", "FA258"])
    assert format_1c_reason([work]) == reason
    assert work.name == name


@pytest.mark.parametrize(("source", "hint"), [
    ("Диогностика ДВС", "Диагностика ДВС"),
    ("Диагностикка ДВС", "Диагностика ДВС"),
    ("Диганостика ДВС", "Диагностика ДВС"),
    ("Дигностика ДВС", "Диагностика ДВС"),
    ("Проверка колес", "Проверка колёс"),
])
def test_reason_accepts_single_typo_or_restored_yo(source, hint):
    work = SimpleNamespace(performed=True, name=source, part_codes=[], reason_name=hint)
    assert format_1c_reason([work]) == hint.upper()


@pytest.mark.parametrize(("source", "hint"), [
    ("Ремонт ДВС", "Ремонт ГБЦ"),
    ("Замена левой фары", "Замена правой фары"),
    ("Замена клапана EL117", "Замена клапана EL118"),
    ("Долив масла 4,5 л", "Долив масла 5,5 л"),
    ("Ремонт стартера", "Демонт стартера"),
    ("Ремонт крышки стартера", "Ремонт корпуса стартера"),
    ("Замена масла, проверка двигателя", "Проверка масла, замена двигателя"),
    ("Диогностика вантилятора", "Диагностика вентилятора"),
    ("Замена клапана", "Замена клапанов"),
])
def test_reason_rejects_changed_operations_parts_sides_numbers_and_multiple_typos(source, hint):
    work = SimpleNamespace(performed=True, name=source, part_codes=[], reason_name=hint)
    assert format_1c_reason([work]) == source.upper()
