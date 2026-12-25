"""Append-only operator evidence for an odometer discrepancy."""

import json
import re
import sqlite3
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Annotated

import typer
from pydantic import ValidationError

from zakaz.drivematics_roster import _has_table, _read_state, _state_path
from zakaz.oil_store import card_code
from zakaz.one_c_search import validated_plate
from zakaz.onec_snapshot import OneCSnapshot
from zakaz.order_vin import document_vin_candidates, normalize_order_vin
from zakaz.telematics_schedule import MOSCOW


@dataclass(frozen=True)
class EvidenceInput:
    plate: str
    vin: str
    measured_at: datetime
    mileage_km: int
    source: str
    reference: str
    exported_at: datetime
    order_number: str
    order_date: str


@dataclass(frozen=True)
class OdometerEvidence:
    id: int
    vin: str
    plate: str
    vehicle_code: str
    measured_at: datetime
    odometer_km: int
    source: str
    reference: str
    exported_at: datetime
    export_sha256: str
    original_xlsx_km: int
    order_number: str
    order_date: str
    original_order_km: int | None
    original_snapshot_km: int | None
    order_summary_sha256: str
    recorded_at: datetime


def _utc(value: datetime) -> datetime:
    if value.utcoffset() is None:
        raise ValueError("Укажите часовой пояс, например +03:00.")
    return value.astimezone(UTC)


def _clock(value: datetime) -> str:
    return _utc(value).isoformat(timespec="microseconds")


def _order_time(value: str) -> datetime:
    try:
        fmt = "%d.%m.%Y %H:%M:%S" if " " in value else "%d.%m.%Y"
        return datetime.strptime(value, fmt).replace(tzinfo=MOSCOW)
    except ValueError:
        raise ValueError("Укажите дату заказа точно как в журнале 1С.") from None


def _read_only(database: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    return connection


def _source_export(database: Path, vin: str, plate: str, at: datetime) -> tuple[str, int]:
    day = datetime.combine(at.date(), datetime.min.time()).isoformat(" ")
    tomorrow = (datetime.fromisoformat(day) + timedelta(days=1)).isoformat(" ")
    with closing(_read_only(database)) as db:
        candidates = db.execute(
            """SELECT r.exported_at, r.content_sha256, v.number, v.mileage_km
               FROM drivematics_reports r JOIN drivematics_readings v ON r.id = v.report_id
               WHERE r.exported_at >= ? AND r.exported_at < ? AND v.vin = ?""",
            (day, tomorrow, vin),
        )
        exact = [
            row for row in candidates
            if (stamp := datetime.fromisoformat(row["exported_at"])).replace(tzinfo=stamp.tzinfo or UTC) == at
        ]
    if len(exact) != 1:
        raise ValueError("VIN отсутствует в однозначно выбранной выгрузке XLSX.")
    reading, = exact
    if validated_plate(reading["number"]) not in (None, plate):
        raise ValueError("Госномер из XLSX принадлежит другой машине.")
    return reading["content_sha256"], reading["mileage_km"]


def _source_order(
    database: Path, plate: str, vin: str, number: str, stamp: str,
) -> tuple[str, int | None, int | None, str]:
    with closing(_read_only(database)) as db:
        # Manual evidence refers to a Alpha order. The unfiltered legacy
        # directory cannot establish present ownership of a registration.
        roles = db.execute(
            """SELECT c.code, json_extract(v.value, '$.vins') AS vins
               FROM current_fleet_vehicles c
               JOIN service_meta s ON s.key = 'fleet.current_catalogue_at'
               LEFT JOIN service_meta v ON v.key = 'fleet.current_catalogue_at.vins'
                    AND json_extract(v.value, '$.captured_at') = s.value
               WHERE c.plate = ?""", (plate,),
        ).fetchall()
        if len(roles) == 1 and roles[0]["vins"]:
            active_vin = normalize_order_vin(json.loads(roles[0]["vins"]).get(roles[0]["code"]))
            if active_vin and active_vin != vin:
                raise ValueError("VIN не совпадает с текущей карточкой 1С.")
        order = db.execute(
            """SELECT summary, snapshot, vin, vin_conflict, vehicle_code FROM fleet_orders
               WHERE plate = ? AND number = ? AND order_date = ?""",
            (plate, number, stamp),
        ).fetchone()
    if order is None or order["vin_conflict"] or order["vin"] != vin:
        raise ValueError("Выбранный заказ 1С не подтверждает этот VIN и госномер.")
    if len(roles) != 1 or (order["vehicle_code"] and card_code(order["vehicle_code"]) != card_code(roles[0][0])):
        raise ValueError("Нужна однозначная действующая карточка 1С для этого госномера.")
    summary = json.loads(order["summary"])
    if (
        not isinstance(summary, dict) or summary.get("number") != number or summary.get("date") != stamp
        or validated_plate(summary.get("plate")) != plate
    ):
        raise ValueError("Реквизиты заказа расходятся с журналом 1С.")
    mileage = summary.get("mileage")
    if mileage is not None and type(mileage) is not int:
        raise ValueError("Исходный пробег заказа 1С имеет неподдерживаемый формат.")
    snapshot = json.loads(order["snapshot"]) if order["snapshot"] else None
    snapshot_mileage = None
    if isinstance(snapshot, dict) and snapshot.get("source_identity_verified"):
        try:
            document = OneCSnapshot.model_validate(snapshot)
        except ValidationError:
            raise ValueError("Не удалось проверить сохранённый оригинал заказа 1С.") from None
        if (
            validated_plate(document.plate) != plate or document.document.number != number
            or _order_time(document.document.date).date() != _order_time(stamp).date()
            or (" " in stamp and _order_time(document.document.date) != _order_time(stamp))
            or document_vin_candidates(document) - {vin}
        ):
            raise ValueError("Сохранённый оригинал 1С расходится с реквизитами заказа, машины или VIN.")
        snapshot_mileage = document.mileage
    return card_code(roles[0][0]), mileage, snapshot_mileage, sha256(order["summary"].encode()).hexdigest()


def _decode(row: tuple[int, str]) -> OdometerEvidence:
    evidence_id, body = row
    values = json.loads(body)
    for name in ("measured_at", "exported_at", "recorded_at"):
        values[name] = datetime.fromisoformat(values[name])
    return OdometerEvidence(id=evidence_id, **values)


def _existing(
    state: sqlite3.Connection | None, key: tuple[str, ...], identity: tuple,
) -> OdometerEvidence | None:
    if state is None or not _has_table(state, "odometer_evidence"):
        return None
    row = state.execute(
        """SELECT id, body FROM odometer_evidence
           WHERE vin = ? AND measured_at = ? AND source = ? AND reference = ?""",
        key,
    ).fetchone()
    if row is None:
        return None
    evidence = _decode(row)
    if (evidence.plate, evidence.odometer_km, evidence.exported_at, evidence.order_number, evidence.order_date) != identity:
        raise ValueError("Это доказательство уже записано с другими реквизитами. Исходная запись сохранена.")
    return evidence


def record_odometer_evidence(
    fleet_database: Path, reports_database: Path, data: EvidenceInput, *, now: datetime | None = None,
) -> OdometerEvidence:
    vin, plate = normalize_order_vin(data.vin), validated_plate(data.plate)
    if vin is None or plate is None:
        raise ValueError("Нужны полный VIN и госномер.")
    now = datetime.now(UTC) if now is None else _utc(now)
    measured_at, exported_at = _utc(data.measured_at), _utc(data.exported_at)
    order_time = _order_time(data.order_date)
    if measured_at > now or exported_at > now or order_time > now:
        raise ValueError("Замер, выгрузка и исходный заказ должны относиться к прошедшему времени.")
    if type(data.mileage_km) is not int or not 1 <= data.mileage_km <= 10_000_000:
        raise ValueError("Одометр должен быть указан целым положительным числом километров.")
    reference = data.reference.strip()
    if not reference or len(reference) > 1024 or any(ord(char) < 32 for char in reference):
        raise ValueError("Укажите источник, номер документа или ссылку на фото одной строкой.")
    if data.source == "dashboard":
        if measured_at < max(exported_at, order_time):
            raise ValueError("Замер с приборки должен быть не раньше выбранных исходных показаний.")
    elif data.source == "document":
        if measured_at.astimezone(MOSCOW).date() != order_time.date() or measured_at > exported_at:
            raise ValueError("По документу укажите дату исправляемого пробега заказа, предшествующего выгрузке.")
    else:
        raise ValueError("Источник должен быть dashboard или document.")

    key = (vin, _clock(measured_at), data.source, reference)
    identity = (plate, data.mileage_km, exported_at, data.order_number, data.order_date)
    with _read_state(reports_database) as state:
        previous = _existing(state, key, identity)
    if previous is not None:
        return previous

    xlsx_sha, xlsx_km = _source_export(reports_database, vin, plate, exported_at)
    code, order_km, snapshot_km, order_sha = _source_order(
        fleet_database, plate, vin, data.order_number, data.order_date,
    )
    body = {
        "vin": vin, "plate": plate, "vehicle_code": code, "measured_at": _clock(measured_at),
        "odometer_km": data.mileage_km, "source": data.source, "reference": reference,
        "exported_at": _clock(exported_at), "export_sha256": xlsx_sha, "original_xlsx_km": xlsx_km,
        "order_number": data.order_number, "order_date": data.order_date, "original_order_km": order_km,
        "original_snapshot_km": snapshot_km, "order_summary_sha256": order_sha, "recorded_at": _clock(now),
    }
    encoded = json.dumps(body, ensure_ascii=False)
    path = _state_path(reports_database)
    path.parent.mkdir(exist_ok=True)
    with closing(sqlite3.connect(path)) as state, state:
        state.execute("BEGIN IMMEDIATE")
        state.execute(
            """CREATE TABLE IF NOT EXISTS odometer_evidence (
                   id INTEGER PRIMARY KEY,
                   vin TEXT NOT NULL,
                   measured_at TEXT NOT NULL,
                   source TEXT NOT NULL,
                   reference TEXT NOT NULL,
                   recorded_at TEXT NOT NULL,
                   body TEXT NOT NULL,
                   UNIQUE (vin, measured_at, source, reference)
               )"""
        )
        previous = _existing(state, key, identity)
        if previous is not None:
            return previous
        result = state.execute(
            """INSERT INTO odometer_evidence (vin, measured_at, source, reference, recorded_at, body)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (*key, body["recorded_at"], encoded),
        )
        return _decode((result.lastrowid, encoded))


def list_odometer_evidence(
    database: Path, *, vin: str | None = None, plate: str | None = None, before: datetime | None = None,
) -> list[OdometerEvidence]:
    if vin is not None and (vin := normalize_order_vin(vin)) is None:
        raise ValueError("Для поиска нужен полный VIN.")
    if plate is not None and (plate := validated_plate(plate)) is None:
        raise ValueError("Для поиска нужен полный госномер.")
    stamp = _clock(before) if before is not None else None
    with _read_state(database) as state:
        if state is None or not _has_table(state, "odometer_evidence"):
            return []
        rows = state.execute(
            """SELECT id, body FROM odometer_evidence
               WHERE (? IS NULL OR vin = ?) AND (? IS NULL OR recorded_at <= ?)
               ORDER BY id""",
            (vin, vin, stamp, stamp),
        ).fetchall()
    entries = [_decode(row) for row in rows]
    return [entry for entry in entries if plate is None or entry.plate == plate]


def _parse_clock(value: str) -> datetime:
    if not re.fullmatch(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d(?::\d\d(?:\.\d{1,6})?)?(?:Z|[+-]\d\d:\d\d)", value):
        raise ValueError("Укажите точные дату и время ISO 8601 с часовым поясом.")
    return _utc(datetime.fromisoformat(value))


def odometer_evidence_record(
    database: Annotated[Path, typer.Option("--database", exists=True, dir_okay=False, help="База заказов 1С")],
    drivematics_database: Annotated[Path, typer.Option("--drivematics-database", exists=True, dir_okay=False)],
    plate: Annotated[str, typer.Option("--plate")],
    vin: Annotated[str, typer.Option("--vin")],
    measured_at: Annotated[str, typer.Option("--measured-at")],
    mileage_km: Annotated[int, typer.Option("--mileage-km")],
    source: Annotated[str, typer.Option("--source", help="dashboard, приборка, или document, исправление по документу")],
    reference: Annotated[str, typer.Option("--reference", help="Номер документа, источник или ссылка на фото")],
    exported_at: Annotated[str, typer.Option("--exported-at", help="Точное время выбранного XLSX с часовым поясом")],
    order_number: Annotated[str, typer.Option("--order-number")],
    order_date: Annotated[str, typer.Option("--order-date", help="Дата заказа в точности как в 1С")],
) -> None:
    """Сохранить проверенный одометр как отдельное доказательство."""
    try:
        entry = record_odometer_evidence(database, drivematics_database, EvidenceInput(
            plate, vin, _parse_clock(measured_at), mileage_km, source, reference,
            _parse_clock(exported_at), order_number, order_date,
        ))
    except (OSError, sqlite3.Error, ValueError) as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from error
    typer.echo(json.dumps(asdict(entry), default=datetime.isoformat, ensure_ascii=False))


def odometer_evidence_show(
    database: Annotated[Path, typer.Option("--drivematics-database", exists=True, dir_okay=False)],
    vin: Annotated[str | None, typer.Option("--vin")] = None,
    plate: Annotated[str | None, typer.Option("--plate")] = None,
) -> None:
    """Показать подтверждённые замеры и исходные расхождения из XLSX и 1С."""
    try:
        rows = list_odometer_evidence(database, vin=vin, plate=plate)
    except (OSError, sqlite3.Error, ValueError) as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from error
    typer.echo(json.dumps([asdict(entry) for entry in rows], default=datetime.isoformat, ensure_ascii=False))
