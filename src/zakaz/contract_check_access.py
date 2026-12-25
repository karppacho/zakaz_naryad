"""Confirmed private-chat permissions. No implicit routing by name or division."""

import hashlib
import json
from dataclasses import dataclass

from zakaz.contract_check_source import BASES


def _label(value: object) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip()


@dataclass(frozen=True, kw_only=True)
class ColumnGrant:
    """An explicitly approved mapping, not a division interpreted as a column."""

    base: str
    column: str
    divisions: frozenset[str]
    confirmed: bool = False

    def __post_init__(self):
        if (self.confirmed is not True or self.base not in BASES or not _label(self.column)
                or not isinstance(self.divisions, frozenset) or not self.divisions
                or not all(_label(value) for value in self.divisions)):
            raise ValueError("Нет подтверждённого соответствия колонны и подразделений этой базы.")


@dataclass(frozen=True, kw_only=True)
class ContractAccess:
    """One trusted configuration row per chat, merging overlapping grants by union."""

    chat_id: int
    version: str
    bases: frozenset[str] = frozenset()
    columns: frozenset[ColumnGrant] = frozenset()
    confirmed: bool = False
    include_work_conditions: bool = False
    include_debt_comment: bool = False

    def __post_init__(self):
        if (self.confirmed is not True or type(self.chat_id) is not int
                or not 0 < self.chat_id < 2**63 or not _label(self.version)
                or not isinstance(self.bases, frozenset) or not self.bases.issubset(BASES)
                or not isinstance(self.columns, frozenset)
                or any(not isinstance(grant, ColumnGrant) for grant in self.columns)
                or not (self.bases or self.columns)
                or type(self.include_work_conditions) is not bool
                or type(self.include_debt_comment) is not bool):
            raise ValueError("Не подтверждены личный чат или права на сверку договоров.")

    def allows(self, base: str, division: str) -> bool:
        return base in self.bases or any(
            grant.base == base and division in grant.divisions for grant in self.columns
        )

    @property
    def full_scope(self) -> bool:
        return self.bases == frozenset(BASES)

    @property
    def fingerprint(self) -> str:
        """Bind a prepared package to both the version and the actual permissions."""
        columns = sorted((g.base, g.column, sorted(g.divisions)) for g in self.columns)
        rights = [self.chat_id, self.version, sorted(self.bases), columns,
                  self.include_work_conditions, self.include_debt_comment]
        return hashlib.sha256(json.dumps(rights).encode()).hexdigest()
