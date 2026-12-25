"""Collect a single requested base inside the bot's browser owner thread."""

from collections.abc import Callable, Generator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from zakaz.contract_check import MOSCOW, publish_contract_package
from zakaz.contract_check_rules import reconcile_contracts
from zakaz.contract_check_source import (
    BASES,
    DIRECT_EXPORT_METHODS,
    ContractSourceError,
    parse_contract_lists,
)

if TYPE_CHECKING:
    from zakaz.contract_check_browser import BrowserContractLists


@dataclass(frozen=True)
class CollectedContracts:
    lists: "BrowserContractLists"
    cards: list[dict]


def _extension_candidates(lists: "BrowserContractLists", now: datetime) -> list[dict]:
    """Legacy grid diagnostics only; never called by the daily collector."""
    today = now.astimezone(MOSCOW).date()
    for source in (lists.statuses, lists.contracts):
        if (source.witness.method != "grid" or source.captured_at.utcoffset() is None
                or source.captured_at > now or source.captured_at.astimezone(MOSCOW).date() != today):
            raise ContractSourceError("Сбор требует сегодняшние списки с проверенными границами.")
    statuses, contracts = parse_contract_lists(lists.base, lists.statuses.raw, lists.contracts.raw)
    if len(statuses) != lists.statuses.witness.row_count or len(contracts) != lists.contracts.witness.row_count:
        raise ContractSourceError("Количество строк выгрузки расходится с формой 1С.")
    preview = reconcile_contracts(base=lists.base, as_of=today, status_rows=statuses, contract_rows=contracts)
    return [card for issue in preview["issues"] if issue["reason"] == "extension_unverified"
            for card in issue["contracts"]]


def _require_direct_pair(lists: "BrowserContractLists", base: str) -> None:
    if base not in BASES or lists.base != base:
        raise ContractSourceError("Получен снимок другой базы.")
    status, journal = lists.statuses.witness, lists.contracts.witness
    if {"statuses": status.method, "contracts": journal.method} != DIRECT_EXPORT_METHODS:
        raise ContractSourceError("Для сверки требуются две подтверждённые прямые выгрузки.")
    if (status.base != base or journal.base != base
            or not status.attempt_id or status.attempt_id != journal.attempt_id):
        raise ContractSourceError("Выгрузки относятся к разным базам или попыткам сбора.")


def collect_contract_base(page, base: str, *, with_drivers: bool = False) -> Generator[None, None, CollectedContracts]:
    from zakaz.contract_check_browser import collect_contract_lists

    if base not in BASES:
        raise ContractSourceError("Неизвестная база сверки договоров.")
    url = f"https://one-c.example.invalid:8443/{base}/ru/"
    lists = yield from collect_contract_lists(page, base=base, url=url, with_drivers=with_drivers)
    # Return the browser to the order worker immediately. Publication, re-reading
    # and reconciliation run outside its thread and never require a card lookup.
    _require_direct_pair(lists, base)
    if with_drivers and not lists.drivers:
        raise ContractSourceError("Справочник водителей не получен.")
    return CollectedContracts(lists, [])


def save_browser_package(
    directory: Path, capture: CollectedContracts, *, base: str, now: datetime,
    before_publish: Callable[[Path], None] | None = None,
) -> Path:
    _require_direct_pair(capture.lists, base)
    if capture.cards:
        raise ContractSourceError("Прямая выгрузка не может содержать наблюдения карточек.")
    entries = {
        kind: (source.captured_at, source.raw, source.witness)
        for kind, source in (("statuses", capture.lists.statuses), ("contracts", capture.lists.contracts))
    }
    return publish_contract_package(
        directory, base=base, entries=entries, observations=[], now=now, before_publish=before_publish,
        drivers=getattr(capture.lists, "drivers", None),
    )
