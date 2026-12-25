"""Local read-only export model. No application database, scheduler or implicit path."""

from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

from pydantic import TypeAdapter

from zakaz.contract_check_source import BASES
from zakaz.maintenance import _publication_owner
from zakaz.one_c_pdf import _verify_pdf
from zakaz.one_c_search import OrderCandidate, _order_date_key


class ExportError(RuntimeError):
    """Fixed stage codes only: never put a browser exception or document text in state."""


@dataclass(frozen=True)
class Period:
    first: date
    last: date

    def __post_init__(self):
        if self.first > self.last:
            raise ValueError("period")


@dataclass(frozen=True)
class OrderKey:
    base: str
    plate: str
    number: str
    date: str


@dataclass(frozen=True)
class PdfJob:
    key: OrderKey
    revision: str


@dataclass
class ReportPublication:
    """Prepared under the export lock, then committed by the owner of the attempt."""

    controls: dict | None = None
    workbook: bytes | None = None


_ORDER = TypeAdapter(OrderCandidate)


def _job(base: str, order: OrderCandidate) -> PdfJob:
    key = OrderKey(base, order.plate, order.number, _order_date_key(order.date))
    # OrderCandidate.__eq__ deliberately ignores reason and VIN. They still
    # invalidate a delayed download when an old register entry is corrected.
    canonical = _ORDER.dump_json(replace(order, date=key.date))
    revision = hashlib.sha256(base.encode() + b"\0" + canonical).hexdigest()
    return PdfJob(key, revision)


@dataclass(frozen=True)
class RegisterSnapshot:
    base: str
    period: Period
    attempt_id: str
    checked_at: datetime
    rows: tuple[OrderCandidate, ...]

    def __post_init__(self):
        if self.base not in BASES or self.checked_at.utcoffset() is None or not self.attempt_id:
            raise ExportError("source")
        keys = set()
        for row in self.rows:
            when, number = row.sort_key()
            key = row.plate, number, when
            if key in keys or not self.period.first <= when.date() <= self.period.last:
                raise ExportError("period_or_duplicate")
            keys.add(key)


_SNAPSHOT = TypeAdapter(RegisterSnapshot)
_JOB = TypeAdapter(PdfJob)


def atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = NamedTemporaryFile(dir=path.parent, delete=False)
    temporary = Path(stream.name)
    try:
        with stream:
            stream.write(data)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


@dataclass(frozen=True)
class ExportStore:
    """One explicit local sandbox per base. Only the last complete register is current."""

    root: Path
    base: str

    def __post_init__(self):
        if self.base not in BASES:
            raise ValueError("base")

    @property
    def directory(self) -> Path:
        return self.root / self.base

    @contextmanager
    def attempt(self, operation: str, *, job: PdfJob | None = None, report: ReportPublication | None = None):
        if operation not in {"register", "pdf", "report"}:
            raise ValueError("operation")
        with _publication_owner(self.directory / "export") as acquired:
            if not acquired:
                raise ExportError("busy")
            ident = uuid4().hex
            started = datetime.now(UTC)
            state = {"base": self.base, "attempt_id": ident, "started_at": started.isoformat()}
            if job:
                state["job"] = _JOB.dump_python(job, mode="json")

            def mark(status, stage=None):
                payload = dict(state, status=status, stage=stage)
                atomic_write(self.directory / f"{operation}.attempt.json", json.dumps(payload).encode())

            mark("running")
            try:
                yield ident, started
                if operation == "report" and report is not None:
                    if not report.controls or not report.workbook:
                        raise ExportError("report")
                    state["controls"] = report.controls
                    state["sha256"] = hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()
                    # The book is the commit point. If persisting its receipt fails,
                    # never replace the previous file. A receipt alone is not proof:
                    # even after a crash, readers require the exact matching book.
                    mark("complete")
                    atomic_write(self.directory / "repairs.xlsx", report.workbook)
                    return
            except ExportError as exc:
                mark("failed", str(exc))
                raise
            except Exception:
                mark("failed", "local")
                raise
            except BaseException:
                mark("stopped")
                raise
            else:
                if operation == "register":
                    data = (self.directory / "register.json").read_bytes()
                    state["sha256"] = hashlib.sha256(data).hexdigest()
                mark("complete")

    def snapshot(self, *, require_current: bool = False) -> RegisterSnapshot:
        """A last-good copy survives an outage, but cannot start new work as a fresh export."""
        data = (self.directory / "register.json").read_bytes()
        snapshot = _SNAPSHOT.validate_json(data)
        if snapshot.base != self.base:
            raise ExportError("source")
        if require_current:
            latest = json.loads((self.directory / "register.attempt.json").read_bytes())
            if (latest.get("status") != "complete" or latest.get("attempt_id") != snapshot.attempt_id
                    or latest.get("base") != self.base
                    or latest.get("sha256") != hashlib.sha256(data).hexdigest()):
                raise ExportError("register")
        return snapshot

    def _commit(self, snapshot: RegisterSnapshot) -> None:
        if snapshot.base != self.base:
            raise ExportError("source")
        path = self.directory / "register.json"
        if path.exists() and snapshot.checked_at <= self.snapshot().checked_at:
            raise ExportError("stale")
        atomic_write(path, _SNAPSHOT.dump_json(snapshot))

    def pending_pdfs(self) -> tuple[PdfJob, ...]:
        """Derived from the committed snapshot; unindexed cars require manual review."""
        jobs = []
        for order in self.snapshot(require_current=True).rows:
            if order.plate:
                job = _job(self.base, order)
                if self._verified_pdf(job, order) is None:
                    jobs.append(job)
        return tuple(jobs)

    def _current_order(self, job: PdfJob) -> OrderCandidate:
        if job.key.base == self.base and job.key.plate:
            for order in self.snapshot(require_current=True).rows:
                if order.number == job.key.number and _job(self.base, order) == job:
                    return order
        raise ExportError("obsolete_job")

    def _verified_pdf(self, job: PdfJob, order: OrderCandidate) -> Path | None:
        path = self.directory / "pdf" / f"{job.revision}.pdf"
        try:
            receipt = json.loads(path.with_suffix(".json").read_bytes())
            if receipt["job"] != _JOB.dump_python(job, mode="json"):
                return None
            data = path.read_bytes()
            if hashlib.sha256(data).hexdigest() != receipt["sha256"]:
                return None
            _verify_pdf(data, order)
        except (FileNotFoundError, ValueError, KeyError, TypeError):
            return None
        return path

    def _save_pdf(self, job: PdfJob, order: OrderCandidate, data: bytes) -> Path:
        if job != _job(self.base, order):
            raise ExportError("obsolete_job")
        try:
            _verify_pdf(data, order)
        except ValueError:
            raise ExportError("verify_pdf") from None
        path = self.directory / "pdf" / f"{job.revision}.pdf"
        receipt = {"job": _JOB.dump_python(job, mode="json"), "sha256": hashlib.sha256(data).hexdigest()}
        atomic_write(path, data)
        # Committing the receipt last also makes interrupted writes retryable.
        atomic_write(path.with_suffix(".json"), json.dumps(receipt).encode())
        return path
