"""Fill only the three missing Alpha intervals confirmed on 23 December 2026."""

import argparse
import sqlite3
from contextlib import closing
from pathlib import Path

# These are service intervals, not a confirmation of the oil specification or volume.
INTERVALS = {
    ("LADA GRANTA", "МКПП"): 50_000,
    ("LADA LARGUS", "МКПП"): 70_000,
    ("LADA LARGUS", "АКПП"): 50_000,
}


def confirm_intervals(database: Path, *, apply: bool = False) -> int:
    """Preview by default. Never create a database, add a model or replace an interval."""
    uri = database.resolve(strict=True).as_uri() + ("?mode=rw" if apply else "?mode=ro")
    with closing(sqlite3.connect(uri, uri=True)) as db, db:
        db.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
        pending = []
        for key, km in INTERVALS.items():
            rows = db.execute(
                "SELECT gearbox_interval_km FROM oil_model_standards WHERE model_key=? AND gearbox=?",
                key,
            ).fetchall()
            if rows == [(None,)]:
                pending.append((km, *key))
            elif rows != [(km,)]:
                raise ValueError(f"{key[0]} {key[1]}: нет однозначной комплектации или интервал отличается.")
        if apply and pending:
            changed = db.executemany(
                "UPDATE oil_model_standards SET gearbox_interval_km=? "
                "WHERE model_key=? AND gearbox=? AND gearbox_interval_km IS NULL",
                pending,
            )
            if changed.rowcount != len(pending) or db.total_changes != len(pending):
                raise ValueError("Изменения не совпали с проверенными интервалами.")
        return len(pending)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True, help="Существующая база заказов SQLite")
    parser.add_argument("--apply", action="store_true", help="Заполнить пустые интервалы после проверки")
    args = parser.parse_args()
    try:
        count = confirm_intervals(args.database, apply=args.apply)
    except (OSError, sqlite3.Error, ValueError) as exc:
        parser.error(str(exc))
    print("Заполнено интервалов КПП:" if args.apply else "К заполнению интервалов КПП:", count)
