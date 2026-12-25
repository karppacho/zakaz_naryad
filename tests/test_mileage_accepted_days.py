from datetime import timedelta

import pytest
from sqlalchemy import update
from test_mileage_windows import CHECKED, DAY, EARLIER, END, HOUR, ONE_DAY, START, track
from test_mileage_windows import ledger as ledger

from zakaz.mileage_ledger import MileageDayRow, MileageSpan, StelsTrackVersion, TrackWindow


async def test_history_is_opt_in_and_version_replaces_one_day_without_touching_legacy(ledger):
    history = track((0, 24, 50), state="complete")
    next_day = DAY + ONE_DAY
    await ledger.save_day("car", "device", history, checked_at=CHECKED)
    await ledger.save_day(
        "car", "device", track((0, 24, 60), day=next_day, state="complete"), checked_at=CHECKED,
    )
    await ledger.save_day(
        "car", "device", track((0, 24, 70), day=next_day, state="complete"),
        checked_at=CHECKED, binding_since=EARLIER,
    )

    right = END + ONE_DAY
    accepted = [TrackWindow(START, right, EARLIER, accepted_history=True)]
    ordinary = [TrackWindow(START, right, EARLIER)]
    expected = MileageSpan(120, 2, 2 * 86400, 0, 0, right)

    assert await ledger.distance_windows("car", "device", START, right, accepted) == expected
    assert await ledger.distance_windows("car", "device", START, right, accepted) == expected
    assert await ledger.distance_windows("car", "device", START, right, ordinary) == MileageSpan(
        70, 1, 86400, 1, 0, right, ((START, END),),
    )
    assert (await ledger.distance("car", "device", START, right)).km == 110


@pytest.mark.parametrize("version", ["conflict", "inactive", "other_key", "no_data", "other_algorithm"])
async def test_any_version_for_the_same_pair_blocks_legacy_even_when_unusable(ledger, version):
    await ledger.save_day("car", "device", track((0, 24, 500), state="complete"), checked_at=CHECKED)
    data = track(state="no_data") if version == "no_data" else track((1, 2, 10))
    key = START if version == "other_key" else EARLIER
    await ledger.save_day("car", "device", data, checked_at=CHECKED, binding_since=key)
    if version == "conflict":
        await ledger.save_day(
            "car", "device", track((1, 2, 12)), checked_at=CHECKED + HOUR, binding_since=key,
        )
    if version in {"inactive", "other_algorithm"}:
        values = {"usable": False} if version == "inactive" else {"algorithm": 99}
        async with ledger.sessions.begin() as session:
            await session.execute(update(StelsTrackVersion).values(**values))

    windows = [TrackWindow(START, END, EARLIER, accepted_history=True)]

    assert await ledger.distance_windows("car", "device", START, END, windows) == MileageSpan(
        0, 0, 0, 1, 0, None, ((START, END),),
    )


async def test_partial_version_leaves_gaps_instead_of_combining_with_legacy(ledger):
    await ledger.save_day("car", "device", track((0, 24, 500), state="complete"), checked_at=CHECKED)
    await ledger.save_day(
        "car", "device", track((1, 2, 10)), checked_at=CHECKED, binding_since=EARLIER,
    )
    windows = [TrackWindow(START, END, EARLIER, accepted_history=True)]

    assert await ledger.distance_windows("car", "device", START, END, windows) == MileageSpan(
        10, 1, 3600, 0, 1, START + 2 * HOUR, ((START, START + HOUR), (START + 2 * HOUR, END)),
    )


async def test_accepted_legacy_can_be_read_without_a_versions_table(ledger):
    async with ledger.sessions.begin() as session:
        connection = await session.connection()
        await connection.run_sync(StelsTrackVersion.__table__.drop)
    await ledger.save_day("car", "device", track((0, 24, 50), state="complete"), checked_at=CHECKED)
    windows = [TrackWindow(START, END, EARLIER, accepted_history=True)]

    assert await ledger.distance_windows("car", "device", START, END, windows) == MileageSpan(
        50, 1, 86400, 0, 0, END,
    )


async def test_legacy_and_version_selection_are_scoped_to_plate_and_uid(ledger):
    await ledger.save_day("car", "device", track((0, 24, 50), state="complete"), checked_at=CHECKED)
    await ledger.save_day(
        "car", "other", track((0, 24, 60), state="complete"), checked_at=CHECKED, binding_since=START,
    )
    await ledger.save_day(
        "other", "device", track((0, 24, 70), state="complete"), checked_at=CHECKED, binding_since=START,
    )
    windows = [TrackWindow(START, END, EARLIER, accepted_history=True)]

    assert await ledger.distance_windows("car", "device", START, END, windows) == MileageSpan(
        50, 1, 86400, 0, 0, END,
    )
    missing = MileageSpan(0, 0, 0, 1, 0, None, ((START, END),))
    assert await ledger.distance_windows("car", "other", START, END, windows) == missing
    assert await ledger.distance_windows("other", "device", START, END, windows) == missing


async def test_legacy_segments_may_not_cross_into_an_unapproved_interval(ledger):
    cut = START + 2 * HOUR
    await ledger.save_day("car", "device", track((0, 1, 10), (1, 3, 100), (3, 4, 90)), checked_at=CHECKED)
    windows = [
        TrackWindow(cut, END, EARLIER),
        TrackWindow(START, cut, EARLIER, accepted_history=True),
    ]

    assert await ledger.distance_windows("car", "device", START, END, windows) == MileageSpan(
        10, 1, 3600, 0, 1, START + HOUR, ((START + HOUR, END),),
    )


@pytest.mark.parametrize("same_key", [False, True])
async def test_touching_approved_windows_count_a_legacy_segment_only_once(ledger, same_key):
    cut = START + 2 * HOUR
    await ledger.save_day("car", "device", track((1, 3, 40)), checked_at=CHECKED)
    windows = [
        TrackWindow(START, cut, EARLIER, accepted_history=True),
        TrackWindow(cut, END, EARLIER if same_key else cut, accepted_history=True),
    ]

    assert await ledger.distance_windows("car", "device", START, END, windows) == MileageSpan(
        40, 1, 7200, 0, 1, START + 3 * HOUR, ((START, START + HOUR), (START + 3 * HOUR, END)),
    )


async def test_permission_change_does_not_break_a_continuous_version_segment(ledger):
    cut = START + 2 * HOUR
    await ledger.save_day(
        "car", "device", track((1, 3, 40)), checked_at=CHECKED, binding_since=EARLIER,
    )
    windows = [
        TrackWindow(START, cut, EARLIER, strict_end=True, accepted_history=True),
        TrackWindow(cut, END, EARLIER, strict_start=True),
    ]

    assert await ledger.distance_windows("car", "device", START + HOUR, START + 3 * HOUR, windows) == MileageSpan(
        40, 1, 7200, 0, 0, START + 3 * HOUR,
    )


async def test_a_midnight_permission_change_with_continuous_ownership_is_not_a_strict_edge(ledger):
    await ledger.save_day("car", "device", track((0, 24, 50), state="complete"), checked_at=CHECKED)
    await ledger.save_day(
        "car", "device", track((0, 24, 70), day=DAY + ONE_DAY, state="complete"),
        checked_at=CHECKED, binding_since=END,
    )
    right = END + ONE_DAY
    windows = [
        TrackWindow(START, END, EARLIER, strict_end=True, accepted_history=True),
        TrackWindow(END, right, END, strict_start=True),
    ]

    assert await ledger.distance_windows("car", "device", START, right, windows) == MileageSpan(
        120, 2, 2 * 86400, 0, 0, right,
    )


async def test_legacy_respects_strict_midnights_query_clipping_and_stationary_segments(ledger):
    await ledger.save_day(
        "car", "device", track((0, 2, 50), (2, 4, 0), (4, 5, 20), (5, 24, 90), state="complete"),
        checked_at=CHECKED,
    )
    windows = [TrackWindow(START, END, EARLIER, strict_start=True, strict_end=True, accepted_history=True)]

    assert await ledger.distance_windows("car", "device", START, END, windows) == MileageSpan(
        20, 2, 10800, 0, 1, START + 5 * HOUR, ((START, START + 2 * HOUR), (START + 5 * HOUR, END)),
    )
    first = START + 3 * HOUR + timedelta(microseconds=500)
    last = START + 4.5 * HOUR
    assert await ledger.distance_windows("car", "device", first, last, windows) == MileageSpan(
        10, 2, 5399.9995, 0, 0, last,
    )


@pytest.mark.parametrize("broken", [{"packed_segments": b"not compressed"}, {"covered_ms": 86400000}])
async def test_legacy_with_damaged_evidence_does_not_hide_gaps(ledger, broken):
    await ledger.save_day(
        "car", "device", track((1, 23, 50), state="complete"), checked_at=CHECKED,
    )
    windows = [TrackWindow(START, END, EARLIER, accepted_history=True)]
    assert await ledger.distance_windows("car", "device", START, END, windows) == MileageSpan(
        50, 1, 22 * 3600, 0, 1, END - HOUR,
        ((START, START + HOUR), (END - HOUR, END)),
    )

    async with ledger.sessions.begin() as session:
        await session.execute(update(MileageDayRow).values(**broken))

    assert await ledger.distance_windows("car", "device", START, END, windows) == MileageSpan(
        0, 0, 0, 1, 0, None, ((START, END),),
    )


@pytest.mark.parametrize(("end_hour", "km", "segments"), [(9, 20, 2), (13, 60, 5)])
async def test_accepted_history_uses_the_one_full_version_after_a_continuous_key_change(
    ledger, end_hour, km, segments,
):
    former_end, current = START + 8 * HOUR, START + 10 * HOUR
    await ledger.save_day(
        "car", "device", track((0, 8, 80), (8, 9, 10), (9, 11, 20), (11, 12, 10), (12, 24, 120), state="complete"),
        checked_at=CHECKED, binding_since=current,
    )
    windows = [
        TrackWindow(START, former_end, EARLIER, accepted_history=True),
        TrackWindow(former_end, current, former_end, accepted_history=True),
        TrackWindow(current, END, current),
    ]
    first, last = START + 7 * HOUR, START + end_hour * HOUR

    assert await ledger.distance_windows("car", "device", first, last, windows) == MileageSpan(
        km, segments, (end_hour - 7) * 3600, 0, 0, last,
    )


async def test_an_actual_ownership_gap_keeps_the_new_key_out_of_accepted_history(ledger):
    paused, current, end = START + 8 * HOUR, START + 10 * HOUR, START + 12 * HOUR
    await ledger.save_day(
        "car", "device", track((0, 10, 100), (10, 24, 140), state="complete"),
        checked_at=CHECKED, binding_since=current,
    )
    windows = [
        TrackWindow(START, paused, EARLIER, accepted_history=True),
        TrackWindow(current, END, current),
    ]

    assert await ledger.distance_windows("car", "device", START, end, windows) == MileageSpan(
        20, 1, 7200, 0, 1, end, ((START, current),),
    )


@pytest.mark.parametrize(
    ("plate", "uid", "accepted_history"),
    [("car", "device", False), ("other", "device", True), ("car", "other", True)],
)
async def test_a_manual_window_or_other_identity_cannot_borrow_a_new_key(ledger, plate, uid, accepted_history):
    current = START + 10 * HOUR
    await ledger.save_day(
        "car", "device", track((0, 24, 240), state="complete"), checked_at=CHECKED, binding_since=current,
    )
    windows = [
        TrackWindow(START, current, EARLIER, accepted_history=accepted_history),
        TrackWindow(current, END, current),
    ]
    end = START + 9 * HOUR

    assert await ledger.distance_windows(plate, uid, START, end, windows) == MileageSpan(
        0, 0, 0, 1, 0, None, ((START, end),),
    )


@pytest.mark.parametrize(
    "reason", ["own_partial", "own_inactive", "two_keys", "conflict", "equal_totals", "not_full"],
)
async def test_accepted_history_does_not_borrow_when_records_are_present_or_unclear(ledger, reason):
    current = START + 8 * HOUR
    track_data = track((1, 23, 240), state="complete") if reason == "not_full" else track((0, 24, 240), state="complete")
    await ledger.save_day("car", "device", track_data, checked_at=CHECKED, binding_since=current)
    if reason in {"own_partial", "own_inactive"}:
        await ledger.save_day(
            "car", "device", track((0, 1, 7)), checked_at=CHECKED, binding_since=EARLIER,
        )
        if reason == "own_inactive":
            async with ledger.sessions.begin() as session:
                await session.execute(update(StelsTrackVersion).where(
                    StelsTrackVersion.binding_since == EARLIER,
                ).values(usable=False))
    if reason in {"two_keys", "conflict"}:
        key = current + HOUR if reason == "two_keys" else current
        await ledger.save_day(
            "car", "device", track((0, 24, 250), state="complete"),
            checked_at=CHECKED + HOUR, binding_since=key,
        )
    if reason == "equal_totals":
        await ledger.save_day(
            "car", "device", track((0, 12, 200), (12, 24, 40), state="complete"),
            checked_at=CHECKED + HOUR, binding_since=current,
        )
    windows = [
        TrackWindow(START, current, EARLIER, accepted_history=True),
        TrackWindow(current, current + HOUR, current),
        TrackWindow(current + HOUR, END, current + HOUR),
    ]
    end = START + 3 * HOUR
    expected = (
        MileageSpan(7, 1, 3600, 0, 1, START + HOUR, ((START + HOUR, end),))
        if reason == "own_partial" else MileageSpan(0, 0, 0, 1, 0, None, ((START, end),))
    )

    assert await ledger.distance_windows("car", "device", START, end, windows) == expected
