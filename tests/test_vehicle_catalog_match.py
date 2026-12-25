import pytest

from zakaz.vehicle_catalog_match import match_vehicle_catalog, visual_vin

PLATE = "К123ХТ777"
VIN = "ZZZAC2NHXLK000509"
MIXED = "ZZZAC2NHХLK000509"
DIFFERENT = "ZZZAC2NHXLK000510"
KEY = (PLATE, "00123", "01.12.2026 10:11:12")
IDENTITY = dict(zip(("plate", "number", "order_date"), KEY, strict=True))
STS = "0012345678"
OTHER_STS = "0012345679"


def order(vin=VIN, basis=None):
    source = None
    if basis is not None:
        source = IDENTITY if basis == "last_order_certificate" else dict(IDENTITY, number="00122")
    return dict(**IDENTITY, vin=vin, vin_conflict=False, card_code="012" if basis else None,
                sts=STS if basis else None, basis=basis, source_order=source)


def card(code="012", sts=STS, vin=VIN, plate=PLATE):
    return dict(code=code, sts=sts, vin=vin, plate=plate)


def match(row, cards, **kwargs):
    return match_vehicle_catalog([row], cards, expected_codes={PLATE: {"012", "013"}}, **kwargs)


def test_unique_exact_uses_complete_catalog_and_keeps_original_order_identity():
    row = order()
    result = match(row, [card(), card("013", OTHER_STS, DIFFERENT), card("014", OTHER_STS, VIN, "Х321ТК777")])
    assert not result.issues
    record, = result.records
    assert record["basis"] == "master_full_vin"
    assert record["source_order"] is None
    assert (record["number"], record["card_code"], record["sts"]) == ("00123", "012", STS)
    assert record["master_card"]["other_cards_missing_vin"] == []
    assert record["master_card"]["unique_vin_for_plate"] is True
    assert row["basis"] is None and "master_card" not in row


@pytest.mark.parametrize(("cards", "reason"), [
    ([card()], "incomplete_catalog_group"),
    ([card(), card("013", OTHER_STS, VIN)], "catalog_card_not_unique"),
    ([card(), card("013", OTHER_STS, MIXED)], "catalog_card_not_unique"),
    ([card(), card("013", OTHER_STS, DIFFERENT), card("013", OTHER_STS, DIFFERENT)], "incomplete_catalog_group"),
    ([card(vin=DIFFERENT), card("013", OTHER_STS, DIFFERENT)], "no_matching_catalog_card"),
])
def test_catalog_completeness_duplicates_and_conflicts(cards, reason):
    result = match(order(), cards)
    assert not result.records
    assert [issue["reason"] for issue in result.issues] == [reason]


@pytest.mark.parametrize("unknown", ["", None, "б/н", "A"*17])
def test_unknown_alternative_prevents_vin_only_matching_but_preserves_direct_certificate(unknown):
    cards = [card(), card("013", OTHER_STS, unknown)]
    result = match(order(), cards)
    assert not result.records and [i["reason"] for i in result.issues] == ["alternative_card_vin_unknown"]
    result = match(order(basis="last_order_certificate"), cards)
    assert not result.issues
    master = result.records[0]["master_card"]
    assert master["other_cards_missing_vin"] == ["013"] and master["unique_vin_for_plate"] is False


@pytest.mark.parametrize("basis", ["last_order_certificate", "other_order_same_vin"])
def test_preserves_documentary_basis_and_separate_source(basis):
    row = order(basis=basis)
    record, = match(row, [card(), card("013", OTHER_STS, DIFFERENT)]).records
    assert record["basis"] == basis and record["source_order"] == row["source_order"]
    assert record["master_card"]["vin_evidence"] == "exact"
    assert not match(row, [card(sts="0000000000"), card("013", OTHER_STS, DIFFERENT)]).records
    assert not match(row, [card(vin=DIFFERENT), card("013", OTHER_STS, DIFFERENT)]).records


@pytest.mark.parametrize(("siblings", "unique"), [
    ([], False),
    ([card("013", OTHER_STS, DIFFERENT)], True),
    ([card("013", OTHER_STS, "")], False),
    ([card("013", OTHER_STS, "б/н")], False),
    ([card("013", OTHER_STS, VIN)], False),
    ([card("013", OTHER_STS, MIXED)], False),
    ([card("013", OTHER_STS, DIFFERENT), card("013", OTHER_STS, DIFFERENT, "Х321ТК777")], False),
])
def test_own_certificate_and_other_order_certificate_prove_different_things(siblings, unique):
    cards = [card(), *siblings]
    own = match(order(basis="last_order_certificate"), cards)
    assert not own.issues
    record, = own.records
    assert record["basis"] == "last_order_certificate" and record["card_code"] == "012"
    assert record["master_card"]["unique_vin_for_plate"] is unique
    other = match(order(basis="other_order_same_vin"), cards)
    if unique:
        assert not other.issues and other.records[0]["master_card"]["unique_vin_for_plate"] is True
    else:
        assert not other.records and [i["reason"] for i in other.issues] == ["other_order_card_not_proved"]


@pytest.mark.parametrize("sibling_vin", [DIFFERENT, VIN])
def test_other_order_with_empty_master_vin_cannot_claim_any_card(sibling_vin):
    result = match(order(basis="other_order_same_vin"), [card(vin=""), card("013", OTHER_STS, sibling_vin)])
    assert not result.records and [i["reason"] for i in result.issues] == ["other_order_card_not_proved"]


@pytest.mark.parametrize(("raw", "printed", "proof"), [
    (VIN, MIXED, "printed_visual_matches_master"),
    (MIXED, MIXED, "matching_visual_vins"),
    (MIXED, VIN, "master_visual_matches_document"),
    (VIN, "", "master_only_order_blank"),
])
def test_reconciles_exact_certificate_and_distinguishes_printed_evidence(raw, printed, proof):
    result = match(order(None, "last_order_certificate"), [card(vin=raw)], printed_vins={KEY: printed})
    assert not result.issues
    record, = result.records
    assert record["basis"] == "reconciled_vehicle_card" and record["vin"] is None
    assert record["master_card"]["vin"] == VIN
    assert record["master_card"]["raw_vin"] == raw and record["master_card"]["printed_vin"] == printed
    assert record["master_card"]["vin_evidence"] == proof


@pytest.mark.parametrize(("raw", "printed", "reason"), [
    ("", "", "missing_master_vin"),
    (MIXED, "", "missing_corroborating_document"),
    (VIN, None, "missing_corroborating_document"),
])
def test_empty_or_unconfirmed_keeps_certificate_only(raw, printed, reason):
    row = order(None, "last_order_certificate")
    result = match(row, [card(vin=raw)], printed_vins={} if printed is None else {KEY: printed})
    assert result.records == [row] and result.issues[0]["reason"] == reason


def test_conflicting_order_and_master_or_another_verified_source_is_not_applied():
    row = order(None, "last_order_certificate")
    for printed, other in [(DIFFERENT, []), (MIXED, [DIFFERENT])]:
        result = match(row, [card()], printed_vins={KEY: printed}, conflicting_vins={KEY: other})
        assert not result.records and result.issues[0]["reason"] == "conflicting_or_invalid_master_vin"
    assert not match(dict(row, vin_conflict=True), [card()]).records
    assert not match(row, [card(), card("013", STS, DIFFERENT)]).records


@pytest.mark.parametrize("raw", ["ZZZAC2NHЖLK000509", "ZZZAC2NHОLK000509", "ZZZAC2NHХLK12618", "A"*17])
def test_visual_conversion_only_accepts_exact_unambiguous_spelling(raw):
    assert visual_vin(raw) is None
