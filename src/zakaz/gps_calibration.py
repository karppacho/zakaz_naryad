"""Compare saved GPS intervals with 1C checkpoints, without setting a tolerance."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import groupby, pairwise
from math import isfinite
from statistics import median
from zoneinfo import ZoneInfo

from sqlalchemy import func, inspect, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from zakaz.active_fleet import load_active_fleet
from zakaz.maintenance_source import load_mileage_readings
from zakaz.mileage_day import day_bounds
from zakaz.mileage_fleet import (
    FULL_VIN_BASIS,
    SUFFIX_BASIS,
    StelsBindingEvidence,
    StelsBindingPeriod,
    has_stels_binding_evidence,
)
from zakaz.mileage_ledger import MileageLedger, MileageSpan, StelsTrackVersion
from zakaz.mileage_trust import suspicious_growth
from zakaz.oil_store import card_code
from zakaz.stels_binding_trust import VIN_SUFFIX_ISSUE, binding_identities, binding_identity_issue
from zakaz.stels_observation import last_observations, observed_proof

_MOSCOW = ZoneInfo("Europe/Moscow")


@dataclass(frozen=True)
class GPSCalibrationPair:
    plate: str
    start: datetime
    end: datetime
    odometer_km: int
    gps_km: float | None
    covered_seconds: float | None
    missing_days: int | None
    partial_days: int | None
    reasons: tuple[str, ...]

    @property
    def difference_km(self) -> float | None:
        if self.reasons or self.gps_km is None or self.odometer_km <= 0:
            return None
        return self.gps_km - self.odometer_km

    @property
    def difference_pct(self) -> float | None:
        difference = self.difference_km
        return None if difference is None else 100 * difference / self.odometer_km


@dataclass(frozen=True)
class GPSCalibration:
    window: tuple[datetime, datetime] | None = None
    pairs: tuple[GPSCalibrationPair, ...] = ()


def _utc(value: datetime) -> datetime:
    # SQLite stores the UTC timestamps without an offset.
    return value.replace(tzinfo=UTC) if value.utcoffset() is None else value.astimezone(UTC)


@dataclass(frozen=True)
class _Binding:
    plate: str
    uid: str
    code: str
    start: datetime
    end: datetime | None
    identity_issue: str | None
    confirmed_until: datetime | None
    inferred: bool

    def overlaps(self, start: datetime, end: datetime) -> bool:
        return self.start < end and (self.end is None or start < self.end)


async def _saved_window(session: AsyncSession, now: datetime) -> tuple[datetime, datetime] | None:
    connection = await session.connection()
    names = (StelsTrackVersion.__tablename__, StelsBindingPeriod.__tablename__)
    available = await connection.run_sync(lambda conn: set(inspect(conn).get_table_names()))
    if not available.issuperset(names):
        return None
    track = StelsTrackVersion
    first, last = (await session.execute(select(func.min(track.day), func.max(track.day)).where(
        track.usable.is_(True), track.day <= now.astimezone(_MOSCOW).date(),
    ))).one()
    if first is None:
        return None
    start, end = day_bounds(first)[0], min(now, day_bounds(last)[1])
    return (start, end) if start < end else None


def _binding_for_pair(
    periods: list[_Binding], by_uid: dict[str, list[_Binding]], by_code: dict[str, list[_Binding]], code: str,
    start: datetime, end: datetime,
) -> tuple[_Binding | None, str | None]:
    overlapping = [period for period in periods if period.overlaps(start, end)]
    if len(overlapping) > 1:
        return None, "смена или пересечение периодов привязки"
    if not overlapping:
        return None, "нет подтверждённой привязки на весь интервал"
    period = overlapping[0]
    if (period.code != code or not period.uid or period.start > start
            or (period.end is not None and period.end < end)):
        return None, "нет подтверждённой привязки этой карточки на весь интервал"
    if any(other.plate != period.plate and other.overlaps(start, end)
           for other in by_uid[period.uid]):
        return None, "трекер одновременно привязан к другой машине"
    if any(other.plate != period.plate and other.overlaps(start, end) for other in by_code[code]):
        return None, "у карточки 1С одновременно несколько привязок"
    return period, None


async def load_gps_calibration(
    sessions: async_sessionmaker[AsyncSession], *, now: datetime,
) -> GPSCalibration:
    """Use only saved GPS data and the current 1C catalogue and history, up to now."""
    if now.utcoffset() is None:
        raise ValueError("Укажите дату и время с часовым поясом")
    now = _utc(now)
    by_plate: dict[str, list[_Binding]] = defaultdict(list)
    by_uid: dict[str, list[_Binding]] = defaultdict(list)
    by_code: dict[str, list[_Binding]] = defaultdict(list)
    async with sessions() as session:
        window = await _saved_window(session, now)
        if window is None:
            return GPSCalibration()
        start, end = window
        fleet = await load_active_fleet(session, suffix_at=now)
        identities = await binding_identities(session)
        observations = await last_observations(session)
        evidence = {}
        if await has_stels_binding_evidence(session):
            evidence = {row.plate: row for row in await session.scalars(select(StelsBindingEvidence))}
        table = StelsBindingPeriod
        periods = await session.scalars(select(table).where(
            table.valid_from < end, or_(table.valid_to.is_(None), table.valid_to > start),
        ))
        for item in periods:
            left = _utc(item.valid_from)
            right = _utc(item.valid_to) if item.valid_to is not None else None
            if right is not None and right <= left:
                continue
            code = card_code(item.vehicle_code)
            matches = identities.get((item.plate, item.uid, code), ())
            car = fleet.unique(item.plate)
            # Keep measurable tracks in the diagnostics, but never train an
            # error allowance on a fallback that cannot be substantiated.
            proof = evidence.get(item.plate)
            checked = proof.verified_at if proof and proof.verified_at else now
            method = observed_proof(item, observations.get(item.plate), car, checked)
            disputed = "не подтверждена идентификация трекера" if car is None or method is None else binding_identity_issue(
                method, matches, car, fleet, now, now, historical=True,
            )
            inferred = (method or item).basis.strip() in {SUFFIX_BASIS, FULL_VIN_BASIS}
            confirmed_until = right
            if inferred and right is None:
                # Do not extend the interval past its last positive check,
                # even if an interrupted collection left an open period.
                proof = evidence.get(item.plate)
                confirmed_until = left
                if (proof and proof.verified_since and _utc(proof.verified_since) == left
                        and proof.verified_at and _utc(proof.verified_at) <= now):
                    confirmed_until = _utc(proof.verified_at)
            period = _Binding(item.plate, item.uid, code, left, right, disputed, confirmed_until, inferred)
            by_plate[period.plate].append(period)
            by_uid[period.uid].append(period)
            by_code[period.code].append(period)

    codes = {plate: card_code(car.code) for plate in by_plate
             if (car := fleet.unique(plate)) is not None and card_code(car.code)}
    if not codes:
        return GPSCalibration(window)
    histories = await load_mileage_readings(sessions, plates=codes.keys(), vehicle_codes=codes, now=end)
    ledger = MileageLedger(sessions)
    pairs = []
    for plate, history in sorted(histories.items()):
        distinct = [min(group, key=lambda reading: reading.day_only)
                    for moment, group in groupby(history.readings, key=lambda reading: reading.gps_from)
                    if start <= moment <= end]
        for previous, current in pairwise(distinct):
            left, right = previous.gps_from, current.gps_from
            odometer = current.mileage - previous.mileage
            reasons = []
            if previous.day_only or current.day_only:
                reasons.append("у отметки 1С нет точного времени")
            if history.review:
                reasons.append("есть неразрешённые замечания к истории 1С")
            if odometer <= 0:
                reasons.append("одометр 1С не вырос")
            elif suspicious_growth(previous.measured_at, previous.mileage, right, current.mileage):
                reasons.append("необъяснимый скачок пробега в 1С")
            binding, issue = _binding_for_pair(by_plate[plate], by_uid, by_code, codes[plate], left, right)
            if issue:
                reasons.append(issue)
            span: MileageSpan | None = None
            if binding is not None:
                if binding.confirmed_until is not None and binding.confirmed_until < right:
                    reasons.append("нет проверки трекера до конца интервала")
                if binding.inferred and not (previous.vehicle_verified and current.vehicle_verified):
                    reasons.append("не подтверждена принадлежность отметок 1С машине")
                if binding.identity_issue:
                    reasons.append(VIN_SUFFIX_ISSUE if binding.identity_issue == VIN_SUFFIX_ISSUE
                                   else "не подтверждена идентификация трекера")
                span = await ledger.distance(
                    plate, binding.uid, left, right, binding_since=binding.start,
                    binding_until=binding.end,
                )
                if (not span.segments or not isfinite(span.km) or span.km < 0
                        or span.missing_days or span.partial_days):
                    reasons.append("неполное или спорное покрытие GPS")
            pairs.append(GPSCalibrationPair(
                plate, left, right, odometer, span.km if span and span.segments else None,
                span.covered_seconds if span else None, span.missing_days if span else None,
                span.partial_days if span else None, tuple(reasons),
            ))
    return GPSCalibration(window, tuple(pairs))


def _stamp(value: datetime) -> str:
    return value.astimezone(_MOSCOW).strftime("%d.%m.%Y %H:%M:%S")


def format_gps_calibration(result: GPSCalibration) -> str:
    if result.window is None:
        return "Сверка GPS СТЕЛС и одометра 1С: нет сохранённых подтверждённых GPS-периодов."
    start, end = result.window
    used = [pair for pair in result.pairs if not pair.reasons]
    lines = [
        "Сверка GPS СТЕЛС и одометра 1С (сохранённые данные)",
        f"Окно GPS: {_stamp(start)} — {_stamp(end)} МСК.",
        "Учитываются действующие однозначные карточки с историей привязки СТЕЛС.",
        f"Пар: {len(result.pairs)}; пригодны для оценки: {len(used)}; "
        f"машин с пригодными парами: {len({pair.plate for pair in used})}.",
        "Пробег из заказа 1С — контрольная отметка, не независимый эталон. "
        "Время заказа не гарантирует время замера одометра.",
        "Рабочий допуск по этим данным не установлен.",
    ]
    if len(used) == 1:
        pair = used[0]
        lines.append(f"Единственная пригодная пара: GPS минус 1С {pair.difference_km:+.2f} км "
                     f"({pair.difference_pct:+.2f}%). Одного наблюдения недостаточно для допуска.")
    elif used:
        km = [pair.difference_km for pair in used]
        pct = [pair.difference_pct for pair in used]
        lines.append(f"GPS минус 1С: медиана {median(km):+.2f} км ({median(pct):+.2f}%); "
                     f"диапазон {min(km):+.2f}…{max(km):+.2f} км "
                     f"({min(pct):+.2f}…{max(pct):+.2f}%).")
    reasons = Counter(reason for pair in result.pairs for reason in pair.reasons)
    if VIN_SUFFIX_ISSUE in reasons:
        suffix_only = sum(pair.reasons == (VIN_SUFFIX_ISSUE,) for pair in result.pairs)
        lines.append(f"Только проверка окончания VIN: {suffix_only} пар. Не включены в оценку GPS.")
    if reasons:
        lines.append("Причины исключения (у пары может быть несколько): "
                     + "; ".join(f"{reason}: {count}" for reason, count in sorted(reasons.items())) + ".")
    for pair in result.pairs:
        parts = [f"{pair.plate}: {_stamp(pair.start)} — {_stamp(pair.end)}; 1С {pair.odometer_km:+d} км"]
        if pair.covered_seconds is not None:
            gps = "GPS нет" if pair.gps_km is None else f"GPS {pair.gps_km:.2f} км"
            duration = (pair.end - pair.start).total_seconds()
            parts.extend((gps, f"покрытие {pair.covered_seconds / 3600:.2f}/{duration / 3600:.2f} ч",
                          f"дней без GPS: {pair.missing_days}, частичных: {pair.partial_days}"))
        if pair.reasons:
            parts.append("исключена: " + "; ".join(pair.reasons))
        else:
            parts.append(f"GPS минус 1С: {pair.difference_km:+.2f} км ({pair.difference_pct:+.2f}%)")
        lines.append("; ".join(parts) + ".")
    return "\n".join(lines)
