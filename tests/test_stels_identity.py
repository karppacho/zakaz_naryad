from dataclasses import replace

import pytest

from zakaz.stels import StelsObject
from zakaz.stels_identity import (
    IdentityCatalogCard,
    IdentityOrder,
    StelsIdentityMatch,
    build_catalog_index,
    build_identity_profiles,
    cached_identity_is_current,
    official_identity_agrees,
    propose_identity_matches,
)

PLATE = "А123ВС777"
OTHER_PLATE = "Х456УР799"
VIN = "XTA219010N1234567"
OTHER_VIN = "XTA219010N2234567"
TRACKER = StelsObject("tracker-1", "VIN234567", f"Автомобиль {PLATE}")
CARD = IdentityCatalogCard(PLATE, "001")
ORDER = IdentityOrder(PLATE, VIN)
MATCH = StelsIdentityMatch(TRACKER.uid, PLATE, CARD.car_code, VIN, "stels_vin_suffix")


def propose(objects=(TRACKER,), catalog=(CARD,), orders=(ORDER,)):
    return propose_identity_matches(build_identity_profiles(objects), catalog, orders)


@pytest.mark.parametrize("gosnumber, source", [
    ("VIN234567", "stels_vin_suffix"),
    ("ВИН1234567", "stels_vin_suffix"),
    ("VIN N 1234567", "stels_vin_suffix"),
    ("A123BC777, vin: 1234567", "stels_vin_suffix"),
    ("vinXTA219010N1234567", "stels_full_vin"),
])
def test_matches_unique_historical_vin_without_standalone_plate(gosnumber, source):
    trackers = (replace(TRACKER, plate=gosnumber, custom_name="A-123-B C-777"),)
    assert propose(trackers, orders=(replace(ORDER, vin=VIN.lower()), ORDER)) == {
        TRACKER.uid: replace(MATCH, source=source)
    }


@pytest.mark.parametrize("object_value", [
    replace(TRACKER, plate=PLATE),
    replace(TRACKER, name="Машина"),
    replace(TRACKER, custom_name=OTHER_PLATE),
    replace(TRACKER, plate=f"{OTHER_PLATE} VIN234567"),
    replace(TRACKER, plate="VIN1234567, VIN234567"),
    replace(TRACKER, plate=f"{VIN} VIN987654"),
    replace(TRACKER, plate="VIN991234567"),
    replace(TRACKER, plate="IMEI990000001234567"),
    replace(TRACKER, plate="X234567"),
    replace(TRACKER, plate="VIN X 1234567"),
    replace(TRACKER, plate="XTA219010N2234567"),
    replace(TRACKER, plate="", name=f"{PLATE} VIN234567"),
])
def test_holds_tracker_with_missing_or_conflicting_fields(object_value):
    assert propose((object_value,)) == {}


@pytest.mark.parametrize("other", [
    StelsObject("tracker-2", PLATE),
    StelsObject("tracker-2", f"{PLATE}, VIN000000"),
    StelsObject("tracker-2", "", f"{PLATE} такси"),
    StelsObject("tracker-2", "", "", PLATE),
    StelsObject(TRACKER.uid, "", "", OTHER_PLATE),
])
def test_all_registry_objects_contribute_ownership_and_conflicts(other):
    assert propose((TRACKER, other)) == {}


@pytest.mark.parametrize("catalog, orders", [
    ((), (ORDER,)),
    ((CARD, IdentityCatalogCard(PLATE, "002")), (ORDER,)),
    ((replace(CARD, vin=OTHER_VIN),), (ORDER,)),
    ((CARD,), ()),
    ((CARD,), (replace(ORDER, vin=None),)),
    ((CARD,), (ORDER, replace(ORDER, vin_conflict=True))),
    ((CARD,), (ORDER, replace(ORDER, vin=OTHER_VIN))),
    ((CARD,), (ORDER, replace(ORDER, car_code="002", vin=None))),
    ((CARD,), (ORDER, replace(ORDER, evidence={"status": "revoked"}))),
    ((CARD,), (ORDER, replace(ORDER, evidence={"unique_vin_for_plate": False}))),
    ((CARD,), (ORDER, replace(ORDER, evidence={"master_vin": OTHER_VIN}))),
    ((CARD,), (ORDER, IdentityOrder(OTHER_PLATE, VIN, car_code="002"))),
    ((CARD,), (ORDER, IdentityOrder(OTHER_PLATE, OTHER_VIN))),
    ((CARD,), (ORDER, IdentityOrder(OTHER_PLATE, OTHER_VIN, vin_conflict=True))),
    ((CARD, IdentityCatalogCard(None, "002", OTHER_VIN)), (ORDER,)),
])
def test_holds_ambiguous_catalog_history_or_global_suffix(catalog, orders):
    assert propose(catalog=catalog, orders=orders) == {}


def test_accepts_an_eight_digit_vin_suffix():
    vin = "XTA21901001234567"
    trackers = (replace(TRACKER, plate="VIN01234567"),)
    assert propose(trackers, orders=(replace(ORDER, vin=vin),)) == {
        TRACKER.uid: replace(MATCH, vin=vin)
    }


def test_accepts_letters_attached_to_the_vin_suffix_only_if_they_also_match():
    vin = "XTA219010AB234567"
    matching = replace(TRACKER, plate="VIN AB234567")
    conflicting = replace(TRACKER, plate="VIN BA234567")
    orders = (replace(ORDER, vin=vin),)
    assert propose((matching,), orders=orders) == {TRACKER.uid: replace(MATCH, vin=vin)}
    assert propose((conflicting,), orders=orders) == {}

    other_vin = IdentityOrder(OTHER_PLATE, "XTA219010CD234567")
    assert propose((matching,), orders=(*orders, other_vin)) == {}


def test_full_vin_does_not_depend_on_uniqueness_of_its_suffix():
    trackers = (replace(TRACKER, plate=VIN),)
    other = IdentityOrder(OTHER_PLATE, OTHER_VIN)
    assert propose(trackers, orders=(ORDER, other)) == {
        TRACKER.uid: replace(MATCH, source="stels_full_vin")
    }


def test_one_vin_cannot_create_links_for_two_different_trackers():
    trackers = (TRACKER, StelsObject("tracker-2", VIN, OTHER_PLATE))
    cards = (CARD, IdentityCatalogCard(OTHER_PLATE, "002"))
    assert propose(trackers, cards, (ORDER, IdentityOrder(OTHER_PLATE, VIN))) == {}


def test_profile_is_deterministic_and_current_cache_checks_current_identity():
    objects = (
        TRACKER,
        replace(TRACKER, custom_name=f"  {PLATE} "),
        StelsObject("other", OTHER_PLATE),
    )
    profiles = build_identity_profiles(objects)
    profile = profiles[TRACKER.uid]
    external_profile = build_identity_profiles(reversed(objects))[TRACKER.uid]
    assert profile.fingerprint == external_profile.fingerprint
    reformatted = (replace(TRACKER, plate="вин: 234567", name="A 123 B C 777", custom_name=PLATE),)
    same_profile = build_identity_profiles(reformatted)[TRACKER.uid]
    assert same_profile.fingerprint == profile.fingerprint
    assert same_profile.direct_plates == frozenset()
    assert same_profile.all_plates == {PLATE}
    assert same_profile.owners[PLATE] == {TRACKER.uid}
    index = build_catalog_index((CARD,))
    assert cached_identity_is_current(MATCH, same_profile, profile.fingerprint, index)
    assert not cached_identity_is_current(MATCH, same_profile, "stale", index)
    assert not cached_identity_is_current(MATCH, None, profile.fingerprint, index)
    assert not cached_identity_is_current(MATCH, same_profile, profile.fingerprint,
                                          build_catalog_index((replace(CARD, car_code="002"),)))
    collision = build_identity_profiles((*objects, StelsObject("other", f"{PLATE} VIN222222")))
    assert not cached_identity_is_current(MATCH, collision[TRACKER.uid], profile.fingerprint, index)


def test_same_tracker_can_transition_to_agreeing_official_plate():
    official, contradictory, duplicate = (
        (replace(TRACKER, plate=PLATE),),
        (replace(TRACKER, plate=PLATE), replace(TRACKER, plate="VIN987654")),
        (replace(TRACKER, plate=PLATE), StelsObject("tracker-2", f"{PLATE} VIN234567")),
    )
    assert official_identity_agrees(MATCH, build_identity_profiles(official)[TRACKER.uid])
    for objects in (contradictory, duplicate):
        assert not official_identity_agrees(MATCH, build_identity_profiles(objects)[TRACKER.uid])

@pytest.mark.parametrize("field", ["name", "custom_name"])
def test_full_vin_in_tracker_labels_must_agree_with_the_gosnumber_evidence(field):
    conflict = replace(TRACKER, **{field: f"{PLATE} VIN {OTHER_VIN}"})
    baseline = build_identity_profiles((TRACKER,))[TRACKER.uid]
    profile = build_identity_profiles((conflict,))[TRACKER.uid]
    assert propose((conflict,)) == {}
    assert baseline.fingerprint != profile.fingerprint
    assert not cached_identity_is_current(MATCH, profile, baseline.fingerprint,
                                          build_catalog_index((CARD,)))

    official = replace(conflict, plate=PLATE)
    assert not official_identity_agrees(MATCH, build_identity_profiles((official,))[TRACKER.uid])
    label_only = replace(conflict, plate="", **{field: f"{PLATE} VIN {VIN}"})
    assert propose((label_only,)) == {}


@pytest.mark.parametrize("other", [
    StelsObject("tracker-2", "VIN234567"),
    StelsObject("tracker-2", "VIN1234567"),
    StelsObject("tracker-2", VIN),
    StelsObject("tracker-2", "", "", f"car {VIN}"),
])
def test_global_vin_owners_include_objects_without_a_plate_or_proposal(other):
    baseline = build_identity_profiles((TRACKER,))[TRACKER.uid]
    profiles = build_identity_profiles((TRACKER, other))
    profile = profiles[TRACKER.uid]
    assert profiles[other.uid].candidate_plate is None
    assert baseline.fingerprint != profile.fingerprint
    assert propose((TRACKER, other)) == {}
    assert not cached_identity_is_current(MATCH, profile, baseline.fingerprint,
                                          build_catalog_index((CARD,)))
    official = replace(TRACKER, plate=PLATE)
    assert not official_identity_agrees(
        MATCH, build_identity_profiles((official, other))[TRACKER.uid]
    )


def test_different_vin_tail_and_technical_numbers_in_labels_do_not_claim_vin():
    other = StelsObject("tracker-2", "VIN9234567", "device 234567", "inventory 1234567")
    assert propose((TRACKER, other)) == {TRACKER.uid: MATCH}
    technical_label = StelsObject("tracker-3", "device 234567", "device 234567")
    baseline = build_identity_profiles((TRACKER,))[TRACKER.uid]
    assert build_identity_profiles((TRACKER, technical_label))[TRACKER.uid].fingerprint == (
        baseline.fingerprint
    )


def test_vin_seen_under_two_current_plates_requires_explicit_code_evidence():
    other_order = IdentityOrder(OTHER_PLATE, VIN)
    assert propose(orders=(ORDER, other_order)) == {TRACKER.uid: MATCH}
    cards = (CARD, IdentityCatalogCard(OTHER_PLATE, "002"))
    assert propose(catalog=cards, orders=(ORDER, other_order)) == {}
    assert propose(catalog=cards, orders=(replace(ORDER, car_code="001"), other_order)) == {
        TRACKER.uid: MATCH
    }
    assert propose(catalog=cards, orders=(ORDER, replace(other_order, car_code="002"))) == {}