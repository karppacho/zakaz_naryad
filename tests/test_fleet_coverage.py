from __future__ import annotations

import json

import pytest

from zakaz.fleet_coverage import reconcile_fleet
from zakaz.stels import StelsObject

PLATE = "А123ВС797"
OTHER_PLATE = "М456НО777"
VIN = "XTA00000000123456"
OTHER_VIN = "XTA00000000987654"


def snapshot(base="Beta", *vehicles):
    return {"base": base, "captured_at": "2026-01-01T10:00:00+03:00", "vehicles": list(vehicles)}


def card(code="11", plate=PLATE, vin=VIN):
    return {"code": code, "plate": plate, "vin": vin}


def drive(plate=PLATE, vin=VIN):
    return {"plate": plate, "vin": vin}


def tracker(uid="example-1", plate=PLATE, name=PLATE, custom_name=""):
    return StelsObject(uid=uid, plate=plate, name=name, custom_name=custom_name)


def coverage(target, *, drivematics=(), stels=(), peers=(), allow_suffix=True):
    return reconcile_fleet(
        target,
        drivematics=drivematics,
        stels_objects=stels,
        fleet_snapshots=[target, *peers],
        allow_suffix=allow_suffix,
    )


def test_confirmed_sources_count_once_and_output_is_json_compatible():
    target = snapshot("Beta", card())
    result = coverage(target, drivematics=[drive("A123BC797")], stels=iter([tracker()]))

    assert result["base"] == "Beta"
    assert result["counts"]["cards"] == 1
    assert result["counts"]["covered"] == 1
    assert result["counts"]["both"] == 1
    assert result["counts"]["drivematics_exact"] == 1
    assert result["counts"]["stels_official"] == 1
    assert result["vehicles"][0]["drivematics"]["method"] == "vin_and_plate"
    assert result["vehicles"][0]["stels"]["method"] == "official"
    assert json.loads(json.dumps(result, ensure_ascii=False)) == result


def test_visual_spelling_has_its_own_methods_not_a_verified_match():
    visual = dict(card(vin=None), vin_visual=VIN)
    result = coverage(snapshot("Beta", visual), drivematics=[drive()], stels=[tracker(plate=VIN)])
    row, = result["vehicles"]
    assert row["identity"] is None and row["vin"] is None
    assert row["drivematics"]["method"] == "visual_vin_and_plate"
    assert row["stels"]["method"] == "visual_full_vin"
    assert row["status"] == "review" and result["counts"]["both"] == 0
    assert result["counts"]["drivematics_exact"] == result["counts"]["stels_full_vin"] == 0


def test_visual_same_plate_requires_one_matching_certificate_across_bases():
    strict = dict(card(), registration_certificate="1111111111")
    mixed = dict(card(vin=None), vin_visual=VIN, registration_certificate="2222222222")
    for certificate in ("2222222222", None, "1111111111"):
        mixed["registration_certificate"] = certificate
        result = coverage(snapshot("Beta", mixed), peers=[snapshot("Alpha", strict)], drivematics=[drive()])
        row, = result["vehicles"]
        assert row["status"] == "review"
        if certificate != "1111111111":
            assert row["reason"] == "cross_base_identity_conflict"
            assert not row["visual_peer"]
        else:
            assert row["drivematics"]["method"] == "visual_vin_and_plate"
            assert row["visual_peer"] and result["counts"]["visual_peer"] == 1


def test_two_visual_keys_alone_do_not_count_as_an_independent_peer():
    mixed = dict(card(vin=None), vin_visual=VIN, registration_certificate="1111111111")
    result = coverage(snapshot("Beta", mixed), peers=[snapshot("Alpha", mixed)])
    assert result["counts"]["visual_peer"] == 0
    assert result["vehicles"][0]["status"] == "review"


def test_a_peer_with_the_same_plate_and_invalid_vin_blocks_a_match():
    short = dict(card("77", PLATE, None), vin_issue="invalid_length")
    result = coverage(snapshot("Beta", card()), peers=[snapshot("Alpha", short)], stels=[tracker()])
    assert result["vehicles"][0]["reason"] == "cross_base_identity_conflict"


@pytest.mark.parametrize("plate", [None, OTHER_PLATE])
def test_visual_competitor_even_without_plate_vetoes_a_short_match(plate):
    peer = dict(card(plate=plate, vin=None), vin_visual="XTA10000000123456")
    result = coverage(snapshot("Beta", card()), peers=[snapshot("Gamma", peer)], stels=[tracker(plate="123456")])
    assert result["vehicles"][0]["stels"]["reason"] == "stels_vin_suffix_ambiguous"


@pytest.mark.parametrize("peers", [
    (card(plate=None),), (card(), card("12")), (card(plate=OTHER_PLATE),), (card(), card("11", OTHER_PLATE, OTHER_VIN)),
])
def test_same_vin_with_uncertain_owners_does_not_confirm_a_tracker(peers):
    result = coverage(snapshot("Beta", card()), peers=[snapshot("Gamma", *peers)], stels=[tracker(plate="123456")])
    assert result["counts"]["stels_vin_suffix"] == 0
    assert result["vehicles"][0]["status"] == "review"


def test_short_vin_never_matches_an_official_plate_or_proves_an_unrelated_suffix():
    short = dict(card("22", OTHER_PLATE, None), vin_issue="invalid_length")
    result = coverage(snapshot("Beta", card(), short), stels=[
        tracker(plate="123456"), tracker("second", OTHER_PLATE, OTHER_PLATE),
    ])
    first, second = result["vehicles"]
    assert second["reason"] == "card_vin_invalid_length" and second["status"] == "review"
    assert first["stels"]["method"] == "vin_suffix_candidate" and first["status"] == "incomplete"
    assert result["counts"]["stels_vin_suffix"] == result["counts"]["covered"] == 0


@pytest.mark.parametrize("source_plate", [None, "А123ВС", OTHER_PLATE])
def test_drivematics_vin_only_is_a_candidate(source_plate):
    result = coverage(snapshot("Beta", card()), drivematics=[drive(source_plate)])

    assert result["counts"]["covered"] == 0
    assert result["counts"]["drivematics_vin_only"] == 1
    assert result["counts"]["review"] == 1
    assert result["vehicles"][0]["drivematics"]["status"] == "vin_only"


@pytest.mark.parametrize(
    ("rows", "reason"),
    [
        ([drive(), drive()], "drivematics_duplicate_match"),
        ([drive(), drive(vin=OTHER_VIN)], "drivematics_duplicate_match"),
        ([drive(vin=OTHER_VIN)], "drivematics_vin_mismatch"),
    ],
)
def test_drivematics_needs_a_unique_agreeing_row(rows, reason):
    result = coverage(snapshot("Beta", card()), drivematics=rows)

    assert result["counts"]["covered"] == 0
    assert result["vehicles"][0]["drivematics"]["reason"] == reason


@pytest.mark.parametrize(
    "objects",
    [
        [tracker(name="vehicle")],
        [tracker(custom_name=OTHER_PLATE)],
        [tracker(), tracker(uid="example-2")],
        [tracker(), tracker()],
    ],
)
def test_stels_official_number_requires_agreeing_labels_and_one_object(objects):
    result = coverage(snapshot("Gamma", card()), stels=objects)

    assert result["counts"]["stels_official"] == 0
    assert result["vehicles"][0]["stels"]["status"] == "review"


def test_unique_vin_suffix_matches_direct_card_and_same_identity_across_bases():
    beta = snapshot("Beta", card(code="11"))
    alpha = snapshot("Alpha", card(code="22"))
    gamma = snapshot("Gamma", card(code="91"))
    objects = [tracker(plate="123456", name=f"vehicle {PLATE}")]

    beta_report = coverage(beta, stels=objects, peers=[alpha, gamma])
    gamma_report = coverage(gamma, stels=objects, peers=[alpha, beta])

    assert beta_report["counts"]["stels_vin_suffix"] == 1
    assert gamma_report["counts"]["stels_vin_suffix"] == 1
    assert beta_report["vehicles"][0]["identity"] == gamma_report["vehicles"][0]["identity"]
    assert beta_report["vehicles"][0]["code"] == "11"
    assert gamma_report["vehicles"][0]["code"] == "91"


@pytest.mark.parametrize("allow_suffix", [True, False])
def test_distinct_vins_with_the_same_suffix_make_the_tracker_uncertain(allow_suffix):
    target = snapshot("Beta", card())
    other = snapshot("Gamma", card(code="22", plate=OTHER_PLATE, vin="XTA10000000123456"))
    result = coverage(target, stels=[tracker(plate="123456")], peers=[other], allow_suffix=allow_suffix)

    assert result["counts"]["stels_vin_suffix"] == 0
    assert result["vehicles"][0]["stels"]["reason"] == "stels_vin_suffix_ambiguous"


def test_duplicate_cards_in_one_base_are_ineligible():
    target = snapshot("Beta", card(code="11"), card(code="22"))
    result = coverage(target, stels=[tracker()], drivematics=[drive()])

    assert result["counts"]["cards"] == 2
    assert result["counts"]["review"] == 2
    assert result["counts"]["covered"] == 0
    assert all(row["reason"] == "duplicate_card_identity" for row in result["vehicles"])


def test_disagreeing_cards_across_bases_need_review():
    target = snapshot("Beta", card())
    duplicate_plate = snapshot("Alpha", card(code="22", vin=OTHER_VIN))
    result = coverage(target, stels=[tracker()], drivematics=[drive()], peers=[duplicate_plate])

    assert result["counts"]["covered"] == 0
    assert result["vehicles"][0]["reason"] == "cross_base_identity_conflict"


def test_unavailable_source_is_distinct_from_a_completed_empty_source():
    result = coverage(snapshot("Gamma", card()), drivematics=None, stels=[])

    assert result["sources"] == {"drivematics": "unavailable", "stels": "available"}
    assert result["counts"]["drivematics_exact"] is None
    assert result["counts"]["stels_official"] == 0
    assert result["counts"]["both"] is None
    assert result["counts"]["incomplete"] == 1
    assert result["counts"]["no_match"] == 0
    assert result["vehicles"][0]["drivematics"]["status"] == "unavailable"
    assert result["vehicles"][0]["stels"]["status"] == "no_match"


def test_missing_card_vin_and_empty_result_do_not_become_a_positive_match():
    result = coverage(snapshot("Gamma", card(vin=None)))

    assert result["counts"]["covered"] == 0
    assert result["counts"]["incomplete"] == 1
    assert result["vehicles"][0]["drivematics"]["reason"] == "card_vin_missing"



def test_stels_vin_from_label_alone_is_not_suffix_evidence():
    result = coverage(snapshot("Beta", card()), stels=[tracker(plate="", name=f"{PLATE} VIN {VIN}")])

    assert result["counts"]["covered"] == 0
    assert result["vehicles"][0]["stels"]["reason"] == "stels_label_or_vin_unverified"


def test_incomplete_fleet_suppresses_only_the_suffix_match():
    target = snapshot("Beta", card(), card(code="22", plate=OTHER_PLATE, vin=OTHER_VIN))
    objects = [tracker(plate="123456"), tracker(uid="example-2", plate=OTHER_PLATE, name=OTHER_PLATE)]
    result = coverage(target, stels=objects, allow_suffix=False)

    assert result["counts"]["stels_vin_suffix"] == 0
    assert result["counts"]["stels_official"] == 1
    assert result["counts"]["covered"] == result["counts"]["incomplete"] == 1
    assert result["vehicles"][0]["stels"]["reason"] == "fleet_snapshots_incomplete"


def test_full_vin_in_its_own_stels_registration_field_needs_no_suffix_lookup():
    result = coverage(snapshot("Gamma", card()), stels=[tracker(plate=VIN)], allow_suffix=False)

    assert result["counts"]["stels_full_vin"] == 1
    assert result["counts"]["covered"] == 1


def test_blank_vehicle_identifiers_are_not_treated_as_shared_keys():
    target = snapshot("Gamma", card(plate=None, vin=None), card(code="22", plate=None, vin=None))
    result = coverage(target)

    assert result["counts"]["review"] == 0
    assert result["counts"]["incomplete"] == 2


def test_duplicate_card_codes_are_detected_when_vehicle_identifiers_are_blank():
    target = snapshot("Gamma", card(code="11", plate=None, vin=None), card("1 1"))
    result = coverage(target, drivematics=[drive()])

    assert result["counts"]["review"] == 2
    assert result["counts"]["covered"] == 0


def test_missing_card_plate_can_leave_a_vin_only_candidate_with_a_known_peer():
    target = snapshot("Gamma", card(plate=None))
    result = coverage(target, drivematics=[drive()], peers=[snapshot("Beta", card())])

    assert result["counts"]["drivematics_vin_only"] == 1
    assert result["vehicles"][0]["drivematics"]["reason"] == "card_plate_missing"


def test_unavailable_stels_does_not_remove_confirmed_drivematics_match():
    result = coverage(snapshot("Beta", card()), drivematics=[drive()], stels=None)

    assert result["counts"]["covered"] == 1
    assert result["counts"]["both"] is None
    assert result["counts"]["stels_official"] is None
