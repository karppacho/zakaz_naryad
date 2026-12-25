from datetime import date, timedelta

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from zakaz import mileage_ledger
from zakaz.mileage_day import DayTrack, day_bounds
from zakaz.mileage_ledger import MileageLedger, MileageSpan, StelsTrackVersion
from zakaz.storage import Base

DAY = date(2026, 12, 21)
START, END = day_bounds(DAY)
HOUR = timedelta(hours=1)
ONE_DAY = timedelta(days=1)
CHECKED = END + 2 * ONE_DAY
EARLIER = START - ONE_DAY


@pytest.fixture
async def ledger(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'ledger.db'}")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        yield MileageLedger(async_sessionmaker(engine))
    finally:
        await engine.dispose()


def track(*legs, day=DAY, state="partial"):
    start, _ = day_bounds(day)
    segments = tuple(
        (int((start + begin * HOUR).timestamp()) * 1000, int((start + end * HOUR).timestamp()) * 1000, km)
        for begin, end, km in legs
    )
    fixes = {start + offset * HOUR for begin, end, _ in legs for offset in (begin, end)}
    return DayTrack(day, segments, len(fixes), min(fixes, default=None), max(fixes, default=None), state)


async def test_touching_windows_use_only_their_versions_and_keep_the_path_at_the_cut(ledger):
    cut = START + 2 * HOUR
    await ledger.save_day(
        "car", "device", track((0, 1, 10), (1, 3, 40)),
        checked_at=CHECKED, binding_since=EARLIER,
    )
    await ledger.save_day(
        "car", "device", track((1, 3, 60), (3, 4, 10)),
        checked_at=CHECKED, binding_since=cut,
    )
    windows = [
        mileage_ledger.TrackWindow(cut, END, cut),
        mileage_ledger.TrackWindow(START, cut, EARLIER),
    ]
    first, last = START + HOUR / 2, START + 3.5 * HOUR
    result = await ledger.distance_windows("car", "device", first, last, windows)

    assert result == MileageSpan(60, 4, 3 * 3600, 0, 0, last)


async def test_paused_windows_discard_segments_crossing_either_side_of_the_gap(ledger):
    paused, resumed = START + 2 * HOUR, START + 3 * HOUR
    await ledger.save_day(
        "car", "device", track((0, 1, 10), (1, 4, 900), (4, 5, 20)),
        checked_at=CHECKED, binding_since=EARLIER,
    )
    windows = [
        mileage_ledger.TrackWindow(START, paused, EARLIER),
        mileage_ledger.TrackWindow(resumed, END, EARLIER),
    ]
    result = await ledger.distance_windows("car", "device", EARLIER, END + ONE_DAY, windows)

    assert result == MileageSpan(
        30, 2, 7200, 2, 1, START + 5 * HOUR,
        ((EARLIER, START), (START + HOUR, START + 4 * HOUR), (START + 5 * HOUR, END + ONE_DAY)),
    )


async def test_outer_installation_limit_rejects_a_segment_that_already_started(ledger):
    installed = START + HOUR + timedelta(microseconds=500)
    await ledger.save_day(
        "car", "device", track((1, 2, 100), (2, 3, 0)),
        checked_at=CHECKED, binding_since=installed,
    )
    windows = [mileage_ledger.TrackWindow(installed, END, installed)]
    result = await ledger.distance_windows("car", "device", installed, START + 3 * HOUR, windows)

    assert result == MileageSpan(
        0, 1, 3600, 0, 1, START + 3 * HOUR, ((installed, START + 2 * HOUR),),
    )


async def test_full_stationary_day_fast_path_and_unavailable_day(ledger, monkeypatch):
    await ledger.save_day(
        "car", "device", track((0, 24, 0), state="complete"),
        checked_at=CHECKED, binding_since=EARLIER,
    )
    await ledger.save_day(
        "car", "device", track(day=DAY + ONE_DAY, state="no_data"),
        checked_at=CHECKED, binding_since=EARLIER,
    )
    windows = [mileage_ledger.TrackWindow(START, END + ONE_DAY, EARLIER)]

    def unexpected_unpack(*_args):
        pytest.fail("A complete Moscow day should use the saved aggregate")

    monkeypatch.setattr(mileage_ledger, "_unpack", unexpected_unpack)
    result = await ledger.distance_windows("car", "device", START, END + ONE_DAY, windows)

    assert result == MileageSpan(0, 1, 86400, 1, 0, END, ((END, END + ONE_DAY),))


async def test_whole_versions_are_not_overlaid_and_a_conflict_clears_its_day(ledger):
    await ledger.save_day(
        "car", "device", track((0, 1, 11), (3, 4, 13)),
        checked_at=CHECKED, binding_since=EARLIER,
    )
    await ledger.save_day(
        "car", "device", track((0, 2, 20), (2, 3, 30)),
        checked_at=CHECKED + HOUR, binding_since=EARLIER,
    )
    windows = [mileage_ledger.TrackWindow(START, END, EARLIER)]
    best = await ledger.distance_windows("car", "device", START, END, windows)
    assert best == MileageSpan(50, 2, 10800, 0, 1, START + 3 * HOUR, ((START + 3 * HOUR, END),))

    await ledger.save_day(
        "car", "device", track((0, 2, 21), (2, 3, 39)),
        checked_at=CHECKED + 2 * HOUR, binding_since=EARLIER,
    )
    conflict = await ledger.distance_windows("car", "device", START, END, windows)
    assert conflict == MileageSpan(0, 0, 0, 1, 0, None, ((START, END),))


@pytest.mark.parametrize("old_schema", [False, True])
async def test_missing_exact_key_never_uses_legacy_track(ledger, old_schema):
    if old_schema:
        async with ledger.sessions.begin() as session:
            connection = await session.connection()
            await connection.run_sync(StelsTrackVersion.__table__.drop)
    else:
        await ledger.save_day(
            "car", "device", track((0, 1, 300)), checked_at=CHECKED, binding_since=START - HOUR,
        )
    await ledger.save_day("car", "device", track((0, 1, 600)), checked_at=CHECKED)
    windows = [mileage_ledger.TrackWindow(START, END, EARLIER)]

    result = await ledger.distance_windows("car", "device", START, END, windows)

    assert result == MileageSpan(0, 0, 0, 1, 0, None, ((START, END),))


async def test_no_windows_and_empty_query_cover_the_requested_axis(ledger):
    start = END - timedelta(microseconds=500)
    finish = END + timedelta(microseconds=500)

    assert await ledger.distance_windows("car", "device", start, finish, []) == MileageSpan(
        0, 0, 0, 2, 0, None, ((start, finish),),
    )
    assert await ledger.distance_windows("car", "device", END, END, []) == MileageSpan(0, 0, 0, 0, 0, None)


@pytest.mark.parametrize("problem", ["overlap", "late-key", "empty-window", "naive-window"])
async def test_invalid_windows_are_rejected(ledger, problem):
    windows = [mileage_ledger.TrackWindow(START, START + HOUR, EARLIER)]
    if problem == "overlap":
        windows.append(mileage_ledger.TrackWindow(START + HOUR / 2, END, START))
    elif problem == "late-key":
        windows.append(mileage_ledger.TrackWindow(START + HOUR, END, START + 2 * HOUR))
    elif problem == "empty-window":
        windows.append(mileage_ledger.TrackWindow(END, END, EARLIER))
    elif problem == "naive-window":
        windows.append(mileage_ledger.TrackWindow((START + HOUR).replace(tzinfo=None), END, EARLIER))
    with pytest.raises(ValueError):
        await ledger.distance_windows("car", "device", START, END, windows)


async def test_adjacent_windows_with_same_key_count_one_segment_and_keep_subsecond_bounds(ledger):
    await ledger.save_day(
        "car", "device", track((0, 3, 30)), checked_at=CHECKED, binding_since=EARLIER,
    )
    cut = START + 2 * HOUR
    windows = [
        mileage_ledger.TrackWindow(START, cut, EARLIER),
        mileage_ledger.TrackWindow(cut, END, EARLIER),
    ]
    first = START + timedelta(microseconds=500)
    last_observation = START + 3 * HOUR
    last = last_observation + timedelta(microseconds=500)
    result = await ledger.distance_windows("car", "device", first, last, windows)

    assert result.km == pytest.approx(30 * ((last_observation - first) / (3 * HOUR)))
    assert (result.segments, result.covered_seconds, result.missing_days, result.partial_days) == (
        1, 10799.9995, 0, 1,
    )
    assert result.last_at == last_observation
    assert result.gaps == ((last_observation, last),)


async def test_a_complete_label_without_full_coverage_does_not_hide_gaps(ledger):
    await ledger.save_day(
        "car", "device", track((1, 23, 12), state="complete"),
        checked_at=CHECKED, binding_since=EARLIER,
    )
    windows = [mileage_ledger.TrackWindow(START, END, EARLIER)]
    result = await ledger.distance_windows("car", "device", START, END, windows)

    assert result == MileageSpan(
        12, 1, 22 * 3600, 0, 1, END - HOUR,
        ((START, START + HOUR), (END - HOUR, END)),
    )


@pytest.mark.parametrize(
    ("strict_start", "strict_end", "km", "segments", "hours", "last", "gaps"),
    [
        (True, False, 120, 2, 22, END, ((START, START + 2 * HOUR),)),
        (False, True, 110, 2, 22, END - 2 * HOUR, ((END - 2 * HOUR, END),)),
        (True, True, 100, 1, 20, END - 2 * HOUR, ((START, START + 2 * HOUR), (END - 2 * HOUR, END))),
    ],
)
async def test_strict_midnights_exclude_unverifiable_edges_of_complete_days(
    ledger, strict_start, strict_end, km, segments, hours, last, gaps,
):
    await ledger.save_day(
        "car", "device", track((0, 2, 10), (2, 22, 100), (22, 24, 20), state="complete"),
        checked_at=CHECKED, binding_since=EARLIER,
    )
    cut = START + 12 * HOUR
    windows = [
        mileage_ledger.TrackWindow(START, cut, EARLIER, strict_start=strict_start),
        mileage_ledger.TrackWindow(cut, END, EARLIER, strict_end=strict_end),
    ]

    result = await ledger.distance_windows("car", "device", START, END, windows)
    original = await ledger.distance("car", "device", START, END, binding_since=EARLIER)

    assert result == MileageSpan(km, segments, hours * 3600, 0, 1, last, gaps)
    assert original == MileageSpan(130, 3, 86400, 0, 0, END)


async def test_strict_midnights_at_continuous_key_change_do_not_remove_covered_path(ledger, monkeypatch):
    await ledger.save_day(
        "car", "device", track((0, 24, 10), state="complete"),
        checked_at=CHECKED, binding_since=EARLIER,
    )
    await ledger.save_day(
        "car", "device", track((0, 24, 20), day=DAY + ONE_DAY, state="complete"),
        checked_at=CHECKED, binding_since=END,
    )
    right = END + ONE_DAY
    windows = [
        mileage_ledger.TrackWindow(START, END, EARLIER, strict_end=True),
        mileage_ledger.TrackWindow(END, right, END, strict_start=True),
    ]

    def unexpected_unpack(*_args):
        pytest.fail("A key change at midnight is not a physical boundary in a continuous run")

    monkeypatch.setattr(mileage_ledger, "_unpack", unexpected_unpack)
    result = await ledger.distance_windows("car", "device", START, right, windows)

    assert result == MileageSpan(30, 2, 2 * 86400, 0, 0, right)


async def test_strict_midnight_rejects_unverifiable_segment_even_when_query_only_overlaps_its_middle(ledger):
    await ledger.save_day(
        "car", "device", track((0, 2, 10)), checked_at=CHECKED, binding_since=EARLIER,
    )
    first, last = START + HOUR / 2, START + HOUR
    windows = [mileage_ledger.TrackWindow(START, END, EARLIER, strict_start=True)]

    result = await ledger.distance_windows("car", "device", first, last, windows)

    assert result == MileageSpan(0, 0, 0, 1, 0, None, ((first, last),))
