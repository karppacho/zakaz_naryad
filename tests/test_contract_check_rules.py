import json
from datetime import date

import pytest

from zakaz.contract_check_rules import (
    ContractCheckInputError,
    journal_case_comparison,
    reconcile_contracts,
)

DAY = date(2026, 12, 4)
PLATE = "С504ОЕ797"
DRIVER = "Петрова Алёна Олеговна"
OTHER_DRIVER = "Другая Анна Сергеевна"


def status(**changes):
    return {"plate": PLATE, "driver": DRIVER, "status": "На линии", "division": "Бизнес",
            **changes}


def contract(**changes):
    return {"plate": PLATE, "driver": DRIVER, "status": "Действующий", "number": "03-12-504",
            "starts_on": "2025-12-03", "ends_on": "2026-12-04", **changes}


def snapshot(*contracts, statuses=None, as_of=DAY, base="Alpha", source="fixture", **options):
    return reconcile_contracts(
        base=base, as_of=as_of, status_rows=[status()] if statuses is None else statuses,
        contract_rows=contracts, source=source, limitations=("fixture",), **options,
    )


def test_source_headers_full_name_typography_and_last_day():
    result = snapshot(
        {"ТС": "С504ОЕ797 - 9999999999", "Водитель": "ПЕТРОВА  АЛЕНА Олеговна",
         "Статус": "Действующий", "Номер": "03-12-504", "Начало действия": "03.12.2025",
         "Окончание действия": "04.12.2026 00:00:00", "source": "register"},
        statuses=[{"Гос. номер": "c 504 oe-797", "Водитель": DRIVER,
                   "Статус": "На линии", "На линии": "Нет", "Подразделение": "Бизнес"}],
    )
    vehicle, = result["vehicles"]
    assert result["complete"] is True
    assert result["limitations"] == ["fixture"]
    assert vehicle["outcome"] == "ok"
    assert vehicle["plate"] == PLATE
    assert vehicle["selected_contract"]["number"] == "03-12-504"
    assert vehicle["selected_contract"]["source"] == "register"
    assert vehicle["selected_contract"]["effective_ends_on"] == "2026-12-04"
    json.dumps(result, ensure_ascii=False)


@pytest.mark.parametrize(("line_tag", "journal_tag"), [
    (" А123ВС", " А123ВС"),
    (" А123ВС777", " А123ВС"),
    (" A123BC77", " Х456СТ99"),
    ("", " м456но"),
    (" 123", " 123"),
    (" К1", " К1"),
    (" А123ВС-77", ""),
])
def test_driver_tags_do_not_change_the_person_or_replace_the_original_fields(line_tag, journal_tag):
    line = DRIVER + line_tag
    written = "ПЕТРОВА  АЛЕНА Олеговна" + journal_tag
    row, = snapshot(
        contract(driver=written), statuses=[status(driver=line)], deadline_source="journal",
    )["vehicles"]
    assert row["outcome"] == "ok" and row["driver"] == line
    assert row["selected_contract"]["driver"] == " ".join(written.split())


@pytest.mark.parametrize("invalid", [
    "А123ВС777", "Петрова А123ВС", "Петрова А. О. А123ВС", "Петрова А О 123",
    "Петрова Алёна1 Олеговна", DRIVER + " 123456789", DRIVER + " отдел12",
])
def test_matching_garbage_or_initials_are_not_a_full_name(invalid):
    row, = snapshot(contract(driver=invalid), statuses=[status(driver=invalid)])["vehicles"]
    assert row["outcome"] == "ambiguous" and row["reasons"] == ["driver_name_incomplete"]
    assert row["selected_contract"] is None


def test_tag_does_not_override_vehicle_person_or_competing_contracts():
    line = status(driver=DRIVER + " С504ОЕ797")
    own = contract(driver=DRIVER + " С504ОЕ")
    other = contract(driver=OTHER_DRIVER + " С504ОЕ797", number="other")
    wrong_plate = contract(driver=line["driver"], plate="С504ОЕ177", number="wrong")
    assert snapshot(wrong_plate, statuses=[line])["vehicles"][0]["outcome"] == "no_contract"
    assert snapshot(other, statuses=[line])["vehicles"][0]["outcome"] == "driver_mismatch"
    matched, = snapshot(own, other, wrong_plate, statuses=[line])["vehicles"]
    assert matched["outcome"] == "ok" and matched["selected_contract"]["number"] == own["number"]
    duplicate = contract(driver=line["driver"], number="second")
    conflict, = snapshot(own, duplicate, statuses=[line])["vehicles"]
    assert conflict["reasons"] == ["multiple_current_contracts"]
    assert conflict["selected_contract"] is None


def test_two_full_name_parts_are_valid_but_a_missing_patronymic_is_not_a_wildcard():
    line = status(driver="Петрова Алёна А123ВС")
    same = contract(driver="Петрова Алёна")
    assert snapshot(same, statuses=[line])["vehicles"][0]["outcome"] == "ok"
    assert snapshot(contract(), statuses=[line])["vehicles"][0]["outcome"] == "driver_mismatch"


def test_driver_tags_respect_expiry_supplements_and_business_history():
    expired = contract(ends_on="2026-12-03", driver=DRIVER + " А123ВС")
    line = status(driver=DRIVER + " А123ВС77")
    checked, = snapshot(expired, statuses=[line], deadline_source="journal")["vehicles"]
    assert checked["outcome"] == "expired"
    assert snapshot(expired, statuses=[line])["issues"][0]["reason"] == "extension_unverified"

    primary = contract(number="new", driver=DRIVER + " А123ВС77")
    addon = contract(number="extra", kind="supplemental", parent_contract_number="new", driver=DRIVER)
    tagged, = snapshot(expired, primary, addon, statuses=[line], deadline_source="journal")["vehicles"]
    assert tagged["outcome"] == "ok" and tagged["registry_contracts"][0]["number"] == expired["number"]
    assert next(c for c in tagged["contracts"] if c["number"] == "extra")["state"] == "supplement_linked"
    clean, = snapshot(*({**c, "driver": DRIVER} for c in (expired, primary, addon)),
                      deadline_source="journal")["vehicles"]
    for key in ("fingerprint", "registry_fingerprint"):
        assert tagged[key] == clean[key]
    for registry in (True, False):
        assert journal_case_comparison(tagged, registry=registry) == journal_case_comparison(clean, registry=registry)


def test_yesterday_expired_after_verified_empty_card():
    report = snapshot(contract(ends_on="2026-12-03", card_checked=True))
    vehicle, = report["vehicles"]
    assert report["complete"] is True
    assert vehicle["outcome"] == "expired"
    assert vehicle["selected_contract"]["card_checked"] is True
    assert vehicle["selected_contract"]["ends_on"] == "2026-12-03"


@pytest.mark.parametrize("extension", [None, "2027-01-02", "invalid"])
def test_expired_active_contract_needs_verified_card(extension):
    report = snapshot(contract(ends_on="2026-12-03", extended_to=extension))
    vehicle, = report["vehicles"]
    issue, = report["issues"]
    assert report["complete"] is False
    assert vehicle["outcome"] == "unverified"
    assert issue["reason"] == "extension_unverified"
    assert issue["contracts"][0]["number"] == "03-12-504"


def test_verified_extension_reaches_today_and_is_retained():
    vehicle, = snapshot(contract(
        ends_on="2026-12-03", extended_to="04.12.2026", card_checked=True,
    ))["vehicles"]
    assert vehicle["outcome"] == "ok"
    assert vehicle["selected_contract"]["ends_on"] == "2026-12-03"
    assert vehicle["selected_contract"]["effective_ends_on"] == "2026-12-04"


def test_another_driver_expired_contract_could_change_outcome():
    old_other = contract(driver=OTHER_DRIVER, ends_on="2026-12-03")
    pending = snapshot(old_other)
    assert pending["vehicles"][0]["outcome"] == "unverified"
    assert pending["issues"][0]["reason"] == "extension_unverified"
    verified = snapshot({**old_other, "card_checked": True, "extended_to": "2026-12-12"})
    assert verified["vehicles"][0]["outcome"] == "driver_mismatch"
    assert verified["vehicles"][0]["selected_contract"]["driver"] == OTHER_DRIVER
    assert snapshot(old_other, contract())["vehicles"][0]["outcome"] == "ok"


def test_expired_record_alongside_current_goes_to_registry():
    old = contract(number="old", ends_on="2026-12-01", card_checked=True)
    vehicle, = snapshot(old, contract())["vehicles"]
    assert vehicle["outcome"] == "ok"
    assert [row["number"] for row in vehicle["registry_contracts"]] == ["old"]
    assert vehicle["selected_contract"]["number"] == "03-12-504"


def test_unchecked_old_contract_on_same_driver_could_be_second_current():
    old = contract(number="old", ends_on="2026-12-01")
    vehicle, = snapshot(old, contract())["vehicles"]
    assert vehicle["outcome"] == "unverified"
    extended = {**old, "card_checked": True, "extended_to": "2026-12-08"}
    assert snapshot(extended, contract())["vehicles"][0]["outcome"] == "ambiguous"


def test_vehicle_can_have_confirmed_expiry_and_driver_mismatch():
    own = contract(number="expired", ends_on="2026-12-03", card_checked=True)
    other = contract(driver=OTHER_DRIVER)
    vehicle, = snapshot(own, other)["vehicles"]
    assert vehicle["outcome"] == "expired"
    assert [(entry["outcome"], entry["contracts"][0]["number"]) for entry in vehicle["findings"]] == [
        ("expired", "expired"), ("driver_mismatch", "03-12-504"),
    ]
    assert vehicle["selected_contract"] is None

    pending = snapshot(own, {**other, "ends_on": "2026-12-03"})
    assert pending["complete"] is False
    assert pending["issues"][0]["reason"] == "extension_unverified"


def test_current_contract_without_full_name_can_contest_unique_matching_contract():
    vehicle, = snapshot(contract(), contract(number="unknown", driver="Петрова А. О."))["vehicles"]
    assert vehicle["outcome"] == "ambiguous"
    assert vehicle["selected_contract"] is None


@pytest.mark.parametrize("deadline_source", ["journal", "cards"])
def test_unlinked_documents_are_separate_from_vehicle_findings(deadline_source):
    current = contract(plate="", vehicle="НЕТ - НЕТ", number="unlinked")
    historical = contract(plate=None, vehicle="", number="old", status="Расторгнут")
    expected = snapshot(contract(), deadline_source=deadline_source)
    result = snapshot(historical, contract(), current, deadline_source=deadline_source)
    assert result["complete"] and not result["issues"]
    assert result["vehicles"] == expected["vehicles"]
    assert {row["number"] for row in result["unlinked_contracts"]} == {"unlinked", "old"}
    assert result == snapshot(current, contract(), historical, deadline_source=deadline_source)

    # A name alone must never attach a contract to a vehicle.
    alone = snapshot(current, deadline_source=deadline_source)
    assert alone["complete"] and alone["vehicles"][0]["outcome"] == "no_contract"
    assert not alone["vehicles"][0]["contracts"]


def test_unlinked_contract_does_not_hide_unverified_linked_contract():
    pending = contract(ends_on="2026-12-03")
    unlinked = contract(plate="", vehicle="", number="other")
    result = snapshot(unlinked, pending)
    assert not result["complete"]
    assert [issue["reason"] for issue in result["issues"]] == ["extension_unverified"]
    assert result["unlinked_contracts"][0]["number"] == "other"


def test_issue_keeps_exact_timestamp_needed_to_reread_card():
    vehicle_contract = contract(ends_on="2026-12-03", document_date="2025-12-03T10:52:01")
    pending = snapshot(vehicle_contract)["issues"][0]["contracts"][0]
    assert pending["document_date"] == "2025-12-03T10:52:01"


def test_multiple_current_contracts_on_other_drivers_are_ambiguous():
    vehicle, = snapshot(
        contract(driver=OTHER_DRIVER),
        contract(driver="Сидоров Иван Петрович", number="2"),
    )["vehicles"]
    assert vehicle["outcome"] == "ambiguous"
    assert vehicle["selected_contract"] is None
    assert {row["driver"] for row in vehicle["contracts"]} == {OTHER_DRIVER, "Сидоров Иван Петрович"}


def test_supplemental_status_preserved_without_counting_as_primary():
    addon = contract(number="addon", status="Дополнительное соглашение")
    vehicle, = snapshot(addon)["vehicles"]
    assert vehicle["outcome"] == "ambiguous"
    assert vehicle["selected_contract"] is None
    vehicle, = snapshot(addon, contract())["vehicles"]
    assert vehicle["outcome"] == "ok"
    assert vehicle["selected_contract"]["number"] == "03-12-504"
    assert [row["number"] for row in vehicle["registry_contracts"]] == ["addon"]
    assert vehicle["registry_contracts"][0]["state"] == "supplement_unlinked"


def test_supplement_must_match_unique_explicit_parent():
    main = contract(contract_id="primary")
    addon = contract(number="addon", kind="supplemental", parent_contract_id="primary")
    vehicle, = snapshot(addon, main)["vehicles"]
    assert vehicle["outcome"] == "ok"
    assert vehicle["registry_contracts"] == []
    assert [row["state"] for row in vehicle["contracts"] if row["number"] == "addon"] == [
        "supplement_linked"
    ]
    bad_reference = {**addon, "parent_contract_id": "other"}
    assert snapshot(bad_reference, main)["vehicles"][0]["outcome"] == "ambiguous"


def test_supplement_number_and_document_time_must_both_match():
    main = contract(document_date="2025-12-03T10:52:01")
    addon = contract(
        number="addon", kind="supplemental", parent_contract_reference="1C document presentation",
        parent_contract_number="03-12-504", parent_contract_date="2025-12-03T10:52:01",
    )
    assert snapshot(addon, main)["vehicles"][0]["outcome"] == "ok"
    incorrect_time = {**addon, "parent_contract_date": "2025-12-03T10:52:02"}
    assert snapshot(incorrect_time, main)["vehicles"][0]["outcome"] == "ambiguous"
    unresolved_reference = {**addon, "parent_contract_number": None, "parent_contract_date": None}
    assert snapshot(unresolved_reference, main)["vehicles"][0]["outcome"] == "ambiguous"


@pytest.mark.parametrize("plate", ["AB12345", "1234AB12"])
def test_alternate_complete_vehicle_registration_matches_exactly(plate):
    report = snapshot(
        contract(plate=None, vehicle=f"{plate} - 9999999999"),
        statuses=[status(plate=plate)],
    )
    assert report["complete"] is True
    assert report["vehicles"][0]["outcome"] == "ok"


@pytest.mark.parametrize(("driver", "outcome"), [(None, "missing_driver"), ("Петрова А. О.", "ambiguous")])
@pytest.mark.parametrize("current_count", [0, 1, 2])
def test_missing_or_unproven_full_name_preserves_current_contracts(driver, outcome, current_count):
    current = [contract(number=f"current-{number}") for number in range(current_count)]
    vehicle, = snapshot(
        *current,
        contract(number="expired", ends_on="2026-12-03", card_checked=True),
        contract(number="unverified", ends_on="2026-12-03"),
        statuses=[status(driver=driver)],
    )["vehicles"]
    assert vehicle["outcome"] == outcome
    assert vehicle["selected_contract"] is None
    finding, = vehicle["findings"]
    assert [row["number"] for row in finding["contracts"]] == [row["number"] for row in current]
    assert all(row["driver"] == DRIVER and row["state"] == "current" for row in finding["contracts"])


def test_no_contract_when_only_terminated_future_or_finished_are_present():
    vehicle, = snapshot(
        contract(status="Расторгнут", number="terminated"),
        contract(starts_on="2026-12-05", ends_on="2026-12-20", number="future"),
        contract(status="Окончание срока действия", number="finished"),
    )["vehicles"]
    assert vehicle["outcome"] == "no_contract"
    assert len(vehicle["contracts"]) == 3


def test_active_contract_with_invalid_dates_is_unverified():
    result = snapshot(contract(ends_on="31.11.2026"))
    assert result["complete"] is False
    assert result["issues"][0]["reason"] == "invalid_contract_dates"


def test_same_plate_in_different_bases_does_not_collide():
    alpha, = snapshot(contract())["vehicles"]
    beta, = snapshot(contract(driver=OTHER_DRIVER), base="Beta")["vehicles"]
    assert alpha["plate"] == beta["plate"]
    assert alpha["case_key"] != beta["case_key"]
    assert alpha["outcome"] == "ok"
    assert beta["outcome"] == "driver_mismatch"


def test_duplicate_status_and_foreign_base_are_input_errors():
    with pytest.raises(ContractCheckInputError):
        snapshot(contract(), statuses=[status(), status(plate="c504oe797")])
    with pytest.raises(ContractCheckInputError):
        snapshot(contract(base="Beta"))
    with pytest.raises(ContractCheckInputError):
        snapshot(contract(), statuses=[status(plate="504")])


def test_fingerprint_ignores_row_order_source_date_and_unrelated_inactive_changes():
    current = contract(driver=OTHER_DRIVER, ends_on="2026-12-20", source="first")
    inactive = contract(number="old", status="Расторгнут")
    original, = snapshot(current, inactive)["vehicles"]
    same, = snapshot(
        {**inactive, "number": "another"},
        {**current, "driver": OTHER_DRIVER.upper(), "source": "second"},
        as_of=date(2026, 12, 5),
        source="second",
    )["vehicles"]
    changed, = snapshot({**current, "ends_on": "2026-12-21"}, inactive)["vehicles"]
    assert original["fingerprint"] == same["fingerprint"]
    assert original["fingerprint"] != changed["fingerprint"]


@pytest.mark.parametrize(
    ("starts", "ends", "outcome", "reason"),
    [
        ("2025-12-03", "03.12.2026", "expired", "active_status_expired"),
        ("2026-12-04", "04.12.2026", "ok", None),
        ("2025-12-03", "05.12.2026", "ok", None),
        ("2026-12-05", "10.12.2026", "no_contract", "no_current_contract"),
        ("2026-12-05", "03.12.2026", "ambiguous", "invalid_contract_dates"),
        ("2025-12-03", "31.11.2026", "ambiguous", "invalid_contract_dates"),
        ("2025-12-03", "03.12.2026 повреждённое поле", "ambiguous", "invalid_contract_dates"),
        ("2025-12-03", "", "ambiguous", "invalid_contract_dates"),
    ],
)
def test_journal_dates_are_authoritative_and_inclusive(starts, ends, outcome, reason):
    report = snapshot(contract(starts_on=starts, ends_on=ends), deadline_source="journal")
    vehicle, = report["vehicles"]
    row, = vehicle["contracts"]
    assert report["complete"] is True
    assert report["issues"] == []
    assert report["deadline_source"] == "journal"
    assert vehicle["outcome"] == outcome
    assert vehicle["reasons"] == ([reason] if reason else [])
    assert row["card_checked"] is False
    if outcome == "expired":
        assert row["number"] == "03-12-504"
        assert row["effective_ends_on"] == "2026-12-03"
        assert [finding["reasons"] for finding in vehicle["findings"]] == [["active_status_expired"]]


def test_journal_does_not_apply_legacy_card_extension():
    row = contract(ends_on="2026-12-03", extended_to="04.12.2026", card_checked=True)
    legacy, = snapshot(row)["vehicles"]
    direct, = snapshot(row, deadline_source="journal")["vehicles"]
    assert legacy["outcome"] == "ok"
    assert direct["outcome"] == "expired"
    assert direct["selected_contract"]["effective_ends_on"] == "2026-12-03"


def test_journal_separates_old_contract_registry_and_keeps_mismatch_reasons():
    old = contract(number="OLD", ends_on="2026-12-03")
    new = contract(starts_on="2026-12-04", ends_on="2027-12-03")
    vehicle, = snapshot(old, new, deadline_source="journal")["vehicles"]
    assert vehicle["outcome"] == "ok"
    assert [row["number"] for row in vehicle["registry_contracts"]] == ["OLD"]
    updated, = snapshot({**old, "ends_on": "2026-12-02"}, new, deadline_source="journal")["vehicles"]
    assert vehicle["fingerprint"] == updated["fingerprint"]
    assert vehicle["registry_fingerprint"] != updated["registry_fingerprint"]

    vehicle, = snapshot(old, {**new, "driver": OTHER_DRIVER}, deadline_source="journal")["vehicles"]
    assert vehicle["reasons"] == ["active_status_expired", "other_driver_current_contract"]
    assert [row["outcome"] for row in vehicle["findings"]] == ["expired", "driver_mismatch"]
    assert vehicle["registry_contracts"] == []


@pytest.mark.parametrize(
    ("driver", "contracts", "reason"),
    [
        ("", [contract()], "driver_missing"),
        ("Петрова А. О.", [contract()], "driver_name_incomplete"),
        (DRIVER, [contract(driver="Неизвестный В.")], "contract_driver_name_incomplete"),
        (DRIVER, [contract(), contract(number="second")], "multiple_current_contracts"),
        (DRIVER, [contract(status="Расторгнут")], "no_current_contract"),
    ],
)
def test_journal_business_review_is_not_an_incomplete_export(driver, contracts, reason):
    report = snapshot(*contracts, statuses=[status(driver=driver)], deadline_source="journal")
    vehicle, = report["vehicles"]
    assert report["complete"] is True
    assert report["issues"] == []
    assert vehicle["reasons"] == [reason]


def test_journal_matches_full_plate_and_explicit_supplement_parent_within_base():
    main = contract(document_date="2026-12-03T10:52:01", base="Alpha")
    addon = contract(
        number="extra", kind="supplemental", parent_contract_number="03-12-504",
        parent_contract_date="2026-12-03T10:52:01", base="Alpha",
    )
    vehicle, = snapshot(main, addon, deadline_source="journal")["vehicles"]
    assert vehicle["outcome"] == "ok"
    assert vehicle["selected_contract"]["number"] == main["number"]
    assert next(row for row in vehicle["contracts"] if row["number"] == "extra")["state"] == "supplement_linked"
    with pytest.raises(ContractCheckInputError):
        snapshot(main, {**addon, "base": "Beta"}, deadline_source="journal")

    other, = snapshot(
        contract(driver=OTHER_DRIVER), contract(plate="С504ОЕ177"),
        base="Beta", deadline_source="journal",
    )["vehicles"]
    assert other["case_key"] != vehicle["case_key"]
    assert other["plate"] == vehicle["plate"]
    assert other["reasons"] == ["other_driver_current_contract"]


def test_journal_preserves_changes_to_an_unresolved_explicit_supplement_parent():
    addon = contract(number="extra", kind="supplemental", parent_contract_reference="Основание A")
    original, = snapshot(contract(), addon, deadline_source="journal")["vehicles"]
    corrected = {**addon, "parent_contract_reference": "Основание Б"}
    updated, = snapshot(contract(), corrected, deadline_source="journal")["vehicles"]
    assert original["reasons"] == updated["reasons"] == ["supplement_without_unique_parent"]
    assert original["fingerprint"] != updated["fingerprint"]


def test_journal_unknown_status_blocks_only_if_it_can_affect_the_decision():
    old = contract(number="old", ends_on="2026-12-03", status="Незнакомый статус")
    report = snapshot(contract(), old, deadline_source="journal")
    assert report["complete"] is False
    assert report["issues"][0]["reason"] == "contract_status_unknown"

    unrelated = {**old, "driver": OTHER_DRIVER}
    expired = {**old, "number": "finished", "status": "Окончание срока действия"}
    report = snapshot(contract(), unrelated, expired, deadline_source="journal")
    assert report["complete"] is True
    assert report["vehicles"][0]["outcome"] == "ok"


def test_unknown_deadline_source_never_defaults_to_cards():
    with pytest.raises(ContractCheckInputError):
        snapshot(contract(), deadline_source="unknown")
