"""Verify a complete pass over the guarded 1C drivers directory."""

import csv
import hashlib
import io
import re
from datetime import datetime

from .contract_check_source import ContractSourceError, _clean, _direct_attempt
from .contract_drivers import _DEBT, _NAMES, _TERMS, DriverExport, _header

_INVALID_TEXT = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff]")
_CLOSED = "Водители: проход справочника уже прерван или завершён."


class DriverGridAccumulator:
    """Accumulate pages from one verified, unfiltered form and attempt."""

    def __init__(self, base: str, attempt_id: str) -> None:
        _direct_attempt("drivers", base, attempt_id)
        self._base = base
        self._attempt_id = attempt_id
        self._columns: tuple[str, ...] = ()
        self._expected_count: int | None = None
        self._rows: dict[str, tuple[str, ...]] = {}
        self._previous_codes: tuple[str, ...] = ()
        self._at_end = False
        self._closed = False

    def add(
        self, columns: tuple[str, ...], rows: tuple[tuple[str, ...], ...], expected_count: int | None,
        *, at_start: bool, at_end: bool,
    ) -> None:
        if self._closed:
            raise ContractSourceError(_CLOSED)
        # A failed page invalidates the whole proof. Do not retry it on this instance.
        self._closed = True
        first = not self._columns
        if self._at_end or type(at_start) is not bool or type(at_end) is not bool or at_start != first:
            raise ContractSourceError("Водители: не подтверждены границы прохода справочника.")
        if first:
            if not isinstance(columns, tuple) or len(columns) != 4 or any(
                not isinstance(label, str) or _INVALID_TEXT.search(label) for label in columns
            ):
                raise ContractSourceError("Водители: не подтверждены столбцы справочника.")
            name, code, terms, debt = map(_header, columns)
            if name not in _NAMES or (code, terms, debt) != ("код", _TERMS, _DEBT):
                raise ContractSourceError("Водители: не подтверждены столбцы справочника.")
        elif columns != self._columns:
            raise ContractSourceError("Водители: столбцы справочника изменились во время прохода.")
        if expected_count is not None and (type(expected_count) is not int or expected_count <= 0):
            raise ContractSourceError("Водители: не подтверждён итог справочника.")
        if not first and expected_count != self._expected_count:
            raise ContractSourceError("Водители: итог справочника изменился во время прохода.")
        if not isinstance(rows, tuple) or not rows or any(
            not isinstance(row, tuple) or len(row) != 4 or row == columns or any(
                not isinstance(value, str) or _INVALID_TEXT.search(value) for value in row
            ) or not row[0].strip()
            for row in rows
        ):
            raise ContractSourceError("Водители: не подтверждена структура строк справочника.")
        codes = tuple("".join(row[1].split()).casefold() for row in rows)
        if "" in codes or len(set(codes)) != len(codes):
            raise ContractSourceError("Водители: не подтверждены уникальные коды строк справочника.")

        overlap = 0
        if not first:
            # Unique codes make at most one suffix of the previous viewport possible.
            if codes[0] not in self._previous_codes:
                raise ContractSourceError("Водители: не подтверждено перекрытие страниц справочника.")
            seam = self._previous_codes[self._previous_codes.index(codes[0]):]
            overlap = len(seam)
            if overlap >= len(codes) or seam != codes[:overlap] or any(
                self._rows[code] != row for code, row in zip(seam, rows[:overlap], strict=True)
            ):
                raise ContractSourceError("Водители: страницы справочника изменились или повторились.")
        new_codes = codes[overlap:]
        if any(code in self._rows for code in new_codes):
            raise ContractSourceError("Водители: не подтверждены уникальные коды строк справочника.")
        count = len(self._rows) + len(new_codes)
        if expected_count is not None and (count > expected_count or (at_end and count != expected_count)):
            raise ContractSourceError("Водители: количество строк не совпало со справочником.")

        self._columns = columns
        self._expected_count = expected_count
        self._rows.update(zip(new_codes, rows[overlap:], strict=True))
        self._previous_codes = codes
        self._at_end = at_end
        self._closed = False

    def finish(
        self, captured_at: datetime, *, witness: tuple[tuple[str, ...], ...] | None = None,
    ) -> DriverExport:
        if self._closed:
            raise ContractSourceError(_CLOSED)
        self._closed = True
        if not self._at_end or not isinstance(captured_at, datetime) or captured_at.utcoffset() is None:
            raise ContractSourceError("Водители: не подтверждены окончание прохода и время справочника.")
        if witness is not None:
            # A user can leave the viewport halfway between two page boundaries.
            rows = tuple(self._rows.values())
            if not witness or not any(
                rows[i:i + len(witness)] == witness for i, row in enumerate(rows) if row == witness[0]
            ):
                raise ContractSourceError("В полном справочнике не подтверждено исходное окно водителей")

        # The digest covers the source columns and complete, unprojected rows;
        # only the three report fields may leave the accumulator in DriverExport.
        source = io.StringIO(newline="")
        writer = csv.writer(source, delimiter="\t", lineterminator="\r\n")
        writer.writerow(self._columns)
        writer.writerows(self._rows.values())
        digest = hashlib.sha256(source.getvalue().encode("utf-8")).hexdigest()
        rows = tuple((_clean(name), terms, debt) for name, _, terms, debt in self._rows.values())
        return DriverExport(self._base, self._attempt_id, captured_at, rows, digest, self._expected_count)
