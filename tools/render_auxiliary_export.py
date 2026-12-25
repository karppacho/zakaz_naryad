"""One-off local Beta/Gamma workbooks. Never creates a report or archive receipt."""

import argparse
import hashlib
import json
import sys
from collections import Counter
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from openpyxl import Workbook, load_workbook

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from zakaz.base_export import ExportError, ExportStore, Period
from zakaz.base_export_report import _build, _check_register_projection
from zakaz.google_sheets import _HEADERS, _TITLE
from zakaz.oil_store import card_code
from zakaz.one_c_search import FleetVehicle, validated_plate

_BASES = ("Beta", "Gamma")
_JOURNAL = ("Дата", "Номер", "Гос номер", "Код автомобиля", "Марка/модель",
            "VIN из журнала", "Пробег", "Причина обращения", "Сумма ремонта итого")


def _fleet(path: Path, base: str):
    source = json.loads(path.read_bytes())
    stamp = datetime.fromisoformat(source["captured_at"])
    if source["base"] != base or stamp.utcoffset() is None:
        raise ExportError("fleet")
    raw = source["source_rows"]
    digest = hashlib.sha256(json.dumps(raw, ensure_ascii=False).encode("utf-8")).hexdigest()
    cars = tuple(FleetVehicle(**row) for row in source["vehicles"])
    if source["count"] != len(cars) or len(raw) != len(cars) or digest != source["source_rows_sha256"]:
        raise ExportError("fleet_integrity")
    for row, car in zip(raw, cars, strict=True):
        if car != FleetVehicle(row["code"], row["registration"], row["model"],
                               row.get("registration_certificate"), row.get("vin"),
                               row.get("division"), row.get("vehicle_status")):
            raise ExportError("fleet_projection")
    cars = tuple(replace(car, model=car.model or "") for car in cars)
    codes = {card_code(car.code) for car in cars}
    if not codes or "" in codes or len(codes) != len(cars):
        raise ExportError("fleet")
    return stamp, cars


def _write_checked(path, title, headers, rows, metadata):
    book = Workbook()
    book.properties.subject = metadata["base"]
    book.properties.identifier = metadata["register_id"]
    book.properties.description = json.dumps(metadata, ensure_ascii=False)
    sheet = book.active
    sheet.title = title
    sheet.append(headers)
    for index, row in enumerate(rows, 2):
        for column, value in enumerate(row, 1):
            cell = sheet.cell(index, column, value)
            if isinstance(value, str):
                cell.data_type = "s"  # 1C text, including leading '=' and Excel error literals.
    book.save(path)

    check = load_workbook(path, read_only=True, data_only=False)
    try:
        sheet = check.active
        if (check.sheetnames != [title] or sheet.max_column != len(headers)
                or sheet.max_row != len(rows) + 1 or json.loads(check.properties.description) != metadata):
            raise ExportError("workbook")
        cells = sheet.iter_rows()
        if tuple(c.value for c in next(cells)) != headers:
            raise ExportError("headers")
        for actual, expected in zip(cells, rows, strict=True):
            for cell, target in zip(actual, expected, strict=True):
                if type(target) is date:
                    target = datetime.combine(target, datetime.min.time())
                if target == "":
                    target = None
                value = cell.value
                if isinstance(target, Decimal) and type(value) in (float, int):
                    value = Decimal(str(value))
                if cell.data_type in {"f", "e"} or value != target:
                    raise ExportError("cell")
    finally:
        check.close()


def render(store: ExportStore, fleet: Path, output: Path, period: Period) -> dict:
    """Render a verified journal only; no archive was supplied or certified."""
    if store.base not in _BASES:
        raise ExportError("base")
    if output.exists():
        raise FileExistsError(output)
    snapshot = store.snapshot(require_current=True)
    if snapshot.period != period:
        raise ExportError("period")
    captured, cars = _fleet(fleet, store.base)
    counts = Counter(validated_plate(car.registration) for car in cars)
    codes = {plate: car.code for car in cars
             if (plate := validated_plate(car.registration)) and counts[plate] == 1}

    # Reuse the standard 1C projection, not the publication path: no ReportSource
    # is fabricated and no missing total may be supplied by an attachment.
    report = _build(snapshot, cars, ())
    _check_register_projection(snapshot, report)
    orders = sorted(snapshot.rows, key=lambda row: (*row.sort_key(), row.plate), reverse=True)
    journal = []
    for order, entry, row in zip(orders, report.register, report.rows, strict=True):
        if row != entry.row or order.total != row[-1]:
            raise ExportError("coverage")
        journal.append((entry.when, order.number, order.plate, codes.get(order.plate), entry.model,
                        order.vin, order.mileage, order.reason, order.total))
    amounts = [order.total for order in orders if order.total is not None]
    controls = {
        "base": store.base, "period": [period.first.isoformat(), period.last.isoformat()],
        "register_id": snapshot.attempt_id, "register": snapshot.checked_at.isoformat(),
        "fleet": captured.isoformat(), "archive": None, "source": "register_only",
        "cars": len(cars), "rows": len(orders), "unindexed": sum(not o.plate for o in orders),
        "unmatched": sum(r.plate not in codes or not r.model for r in report.register),
        "zero": amounts.count(0), "blank": len(orders) - len(amounts),
        "amount": str(sum(amounts, Decimal(0))),
    }
    suffix = f"{store.base} {period.first:%d.%m.%Y}–{period.last:%d.%m.%Y}.xlsx"
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as tmp:
        stage = Path(tmp) / "books"
        stage.mkdir()
        _write_checked(stage / f"Журнал заказ-нарядов {suffix}", "Заказ-наряды", _JOURNAL,
                       journal, controls)
        _write_checked(stage / f"Ремонты 1С (без архива) {suffix}", _TITLE, _HEADERS,
                       report.rows, controls)
        if store.snapshot(require_current=True).attempt_id != snapshot.attempt_id:
            raise ExportError("register")
        stage.rename(output)
    return controls


def main() -> int:
    parser = argparse.ArgumentParser(description="Сохранить журнал и «Ремонты 1С» без архива.")
    parser.add_argument("root", type=Path, help="Корень ExportStore с папками баз")
    parser.add_argument("--base", required=True, choices=_BASES)
    parser.add_argument("--fleet", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path, help="Новая папка для двух XLSX")
    parser.add_argument("--since", type=date.fromisoformat, default=date(2026, 12, 1))
    parser.add_argument("--through", type=date.fromisoformat, default=date(2026, 12, 22))
    args = parser.parse_args()
    try:
        result = render(ExportStore(args.root, args.base), args.fleet, args.output,
                        Period(args.since, args.through))
    except Exception as exc:
        # Validation errors can include raw document text and vehicle identifiers.
        print(f"Выгрузка не создана: {exc if isinstance(exc, ExportError) else type(exc).__name__}.",
              file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
