"""One contract digest per Moscow day and private chat, regardless of trigger."""

import json
import os
import sqlite3
from collections.abc import Callable
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from zakaz.contract_check_pilot import _write

_APP = 0x43434431  # CCD1, never the order or the contract history database
_UNCONFIRMED = "Предыдущая доставка не подтверждена. Сначала проверьте личный чат."


def _validated_ids(ids: list[int], count: int) -> tuple[int, ...]:
    if (not isinstance(ids, list) or not count or len(ids) != count
            or any(type(i) is not int or i <= 0 for i in ids) or len(set(ids)) != count):
        raise ValueError(_UNCONFIRMED)
    return tuple(ids)


@dataclass(frozen=True)
class Delivery:
    day: date
    chat_id: int
    fingerprint: str
    runs: dict[str, str]
    parts: tuple[str, ...]
    digest: str

    @property
    def key(self):
        # Both pilot and schedule have the same purpose: the daily contract digest.
        return self.day.isoformat(), self.chat_id, "contracts"

    @property
    def manifest(self):
        return json.dumps([self.fingerprint, self.runs, self.parts, self.digest], sort_keys=True)


class DeliveryLog:
    def __init__(self, directory: Path):
        self.path = directory.resolve() / "contract-deliveries.sqlite3"

    @contextmanager
    def _transaction(self, *, read_only=False):
        uri = self.path.as_uri() + ("?mode=ro" if read_only else "")
        with closing(sqlite3.connect(uri, uri=True)) as db, db:
            db.execute("BEGIN" if read_only else "BEGIN IMMEDIATE")
            app = db.execute("PRAGMA application_id").fetchone()[0]
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if not read_only and not app and not version and not db.execute(
                "SELECT 1 FROM sqlite_master LIMIT 1"
            ).fetchone():
                db.execute(f"PRAGMA application_id = {_APP}")
                db.execute("PRAGMA user_version = 1")
                db.execute("""CREATE TABLE deliveries (
                    day TEXT NOT NULL, chat INTEGER NOT NULL, purpose TEXT NOT NULL,
                    manifest TEXT NOT NULL, state TEXT NOT NULL, retry_at REAL,
                    message_ids TEXT, baseline TEXT, PRIMARY KEY(day, chat, purpose)
                )""")
                # Persist only the empty schema first. A revoked grant can
                # roll back the very first claim without leaving a zero-byte
                # file that is indistinguishable from a damaged receipt log.
                db.commit()
                db.execute("BEGIN IMMEDIATE")
            elif (app, version) != (_APP, 1):
                raise ValueError("Неверное хранилище квитанций сверки.")
            yield db

    def previous(self, chat_id: int, day: date) -> str | None:
        if not self.path.exists():
            return None
        with self._transaction(read_only=True) as db:
            row = db.execute(
                """SELECT baseline, manifest, message_ids FROM deliveries
                   WHERE chat=? AND day<? AND purpose='contracts'
                   AND state='sent' ORDER BY day DESC LIMIT 1""", (chat_id, day.isoformat())
            ).fetchone()
            if row is None:
                return None
            try:
                parts = json.loads(row[1])[2]
                _validated_ids(json.loads(row[2]), len(parts))
                if parts != ["legacy"] and not row[0]:
                    raise ValueError
            except (TypeError, ValueError, IndexError, KeyError):
                raise ValueError(_UNCONFIRMED) from None
            return row[0]

    def _legacy_path(self, item: Delivery) -> Path:
        return self.path.parent / item.day.isoformat() / "delivery.json"

    def _legacy_status(self, item: Delivery) -> tuple[str, tuple[int, ...] | None]:
        try:
            old = json.loads(self._legacy_path(item).read_text(encoding="utf-8"))
        except (ValueError, FileNotFoundError):
            raise ValueError(_UNCONFIRMED) from None
        if not isinstance(old, dict) or type(old.get("chat_id")) is not int or old["chat_id"] <= 0:
            raise ValueError(_UNCONFIRMED)
        if old["chat_id"] != item.chat_id:
            if item.parts == ("legacy",):
                raise ValueError("Отправка уже зарегистрирована для другого получателя.")
            return "ready", None
        if old.get("status") == "sent":
            return "sent", _validated_ids([old.get("message_id")], 1)
        return "pending", None

    def _guard_legacy(self, item: Delivery) -> tuple[int, ...] | None:
        # Fence earlier releases *inside* the write transaction, never at preflight.
        receipt = self._legacy_path(item)
        receipt.parent.mkdir(mode=0o700, exist_ok=True)
        try:
            with receipt.open("x", encoding="utf-8") as file:
                status = "pending" if item.parts == ("legacy",) else "protected_by_delivery_log"
                json.dump({"chat_id": item.chat_id, "status": status}, file)
                file.flush()
                os.fsync(file.fileno())
        except FileExistsError:
            status, ids = self._legacy_status(item)
            if status == "pending":
                raise ValueError(_UNCONFIRMED)
            if status == "sent" and item.parts != ("legacy",):
                raise ValueError("За этот день уже есть квитанция. Повторный комплект не отправлен.")
            return ids
        return None

    @staticmethod
    def _status(db, item: Delivery, now: float) -> tuple[str, tuple[int, ...] | None]:
        row = db.execute(
            """SELECT manifest, state, retry_at, message_ids, baseline IS NOT NULL FROM deliveries
               WHERE day=? AND chat=? AND purpose=?""", item.key
        ).fetchone()
        if row is None:
            return "absent", None
        manifest, state, retry_at, ids, has_baseline = row
        if manifest != item.manifest:
            return "conflict", None
        if state == "sent":
            try:
                return "sent", _validated_ids(json.loads(ids), len(item.parts))
            except (ValueError, TypeError):
                raise ValueError(_UNCONFIRMED) from None
        if state == "pending":
            return "pending", None
        if state == "retry" and isinstance(retry_at, (int, float)) and retry_at >= 0:
            # A rate-limit rejection cannot have any evidence of a completed send.
            if ids is not None or has_baseline:
                raise ValueError(_UNCONFIRMED)
            return ("ready" if now >= retry_at else "retry"), None
        raise ValueError(_UNCONFIRMED)

    @staticmethod
    def _validate_item(item: Delivery) -> None:
        if type(item.chat_id) is not int or not 0 < item.chat_id < 2**63 or not item.parts:
            raise ValueError("Нужен подтверждённый личный чат и непустой комплект.")

    def inspect(self, item: Delivery, *, now: float) -> str:
        """Read-only advisory check. A later reserve always rechecks under the write lock."""
        return self._inspect(item, now)[0]

    def prior_confirmation(self, item: Delivery, *, now: float) -> tuple[int, ...] | None:
        """A terminal receipt must not require even a second Telegram handshake."""
        status, ids = self._inspect(item, now)
        if status == "ready":
            return None
        if status == "sent" and ids is not None:
            return ids
        raise ValueError("Повтор заблокирован. Проверьте прежнюю квитанцию и состояние доставки.")

    def _inspect(self, item: Delivery, now: float) -> tuple[str, tuple[int, ...] | None]:
        self._validate_item(item)
        if self.path.exists():
            with self._transaction(read_only=True) as db:
                status, ids = self._status(db, item, now)
            if status != "absent":
                return status, ids
        if self._legacy_path(item).exists():
            status, ids = self._legacy_status(item)
            # A historical text receipt blocks a bundle, but is not evidence
            # that either of the new attachments was delivered.
            return status, ids if item.parts == ("legacy",) else None
        return "ready", None

    def reserve(
        self, item: Delivery, *, now: float, validate: Callable[[], None] | None = None,
    ) -> tuple[int, ...] | None:
        """Return confirmed IDs or commit a single pending claim before any send."""
        self._validate_item(item)
        with self._transaction() as db:
            status, confirmed = self._status(db, item, now)
            if validate is not None:
                # The writer lock may have waited. Check rights before changing
                # either the legacy receipt or the SQLite row.
                validate()
            if status == "conflict":
                raise ValueError("Доставка за день уже зарегистрирована с другим составом или правами.")
            if status == "sent":
                return confirmed
            if status == "ready":
                db.execute(
                    """UPDATE deliveries SET state='pending', retry_at=NULL
                       WHERE day=? AND chat=? AND purpose=?""", item.key
                )
            elif status == "absent":
                previous = self._guard_legacy(item)
                if previous is not None:
                    return previous
                db.execute(
                    "INSERT INTO deliveries(day, chat, purpose, manifest, state) VALUES(?,?,?,?,'pending')",
                    (*item.key, item.manifest),
                )
            else:
                raise ValueError(_UNCONFIRMED)
        return None

    def retry_after(self, item: Delivery, *, until: float) -> None:
        """Only for an explicit rate-limit rejection, never for a timeout."""
        self._complete(item, "retry", until=until)

    def finish(self, item: Delivery, ids: list[int], baseline: str | None) -> None:
        _validated_ids(ids, len(item.parts))
        self._complete(item, "sent", ids=json.dumps(ids), baseline=baseline)
        if item.parts == ("legacy",):
            _write(self._legacy_path(item), {
                "chat_id": item.chat_id, "status": "sent", "message_id": ids[0],
            })

    def _complete(self, item, state, *, until=None, ids=None, baseline=None):
        with self._transaction() as db:
            result = db.execute(
                """UPDATE deliveries SET state=?, retry_at=?, message_ids=?, baseline=?
                   WHERE day=? AND chat=? AND purpose=? AND manifest=? AND state='pending'""",
                (state, until, ids, baseline, *item.key, item.manifest),
            )
            if result.rowcount != 1:
                raise ValueError(_UNCONFIRMED)
