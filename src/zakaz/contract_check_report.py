"""Plain-text report for the operator verifying a single database."""

_REASONS = {
    "driver_missing": "В статусах не указан водитель",
    "driver_name_incomplete": "ФИО в статусах неполное",
    "contract_driver_name_incomplete": "В договоре неполное ФИО",
    "multiple_current_contracts": "Подходят несколько договоров",
    "active_status_expired": "У действующего по статусу договора истёк срок",
    "other_driver_current_contract": "Действующий договор оформлен на другого водителя",
    "no_current_contract": "Подходящий договор не найден",
    "supplement_without_unique_parent": "Не установлен основной договор допсоглашения",
    "extension_unverified": "Требуется проверить «Продлён до» в карточке",
    "invalid_extension": "Не удалось прочитать продление",
    "invalid_contract_dates": "Требуется уточнить даты договора",
    "contract_status_unknown": "Требуется уточнить статус договора",
    "contract_kind_unknown": "Требуется уточнить вид договора",
    "contract_number_missing": "Отсутствует номер договора",
    "unlinked_vehicle": "Не удалось определить машину по реквизитам договора",
}


def reason_text(reason: str) -> str:
    return _REASONS.get(reason, str(reason))


def _contract(row: dict) -> str:
    document = f"Договор № {row['number'] or '—'}"
    if row["document_date"]:
        document += f" от {row['document_date'].replace('T', ' ')}"
    parts = [
        document, row["driver"] or "ФИО не указано", row["status"],
        f"с {row['starts_on'] or '—'} по {row['ends_on'] or '—'}",
    ]
    if row["extended_to"]:
        parts.append(f"продлён до {row['extended_to']}")
    return " · ".join(parts)


def _unlinked_lines(report: dict) -> list[str]:
    rows = report.get("unlinked_contracts", [])
    if not rows:
        return []
    lines = ["", f"Ошибки данных · Договоры без распознанного госномера: {len(rows)}."]
    for row in rows:
        vehicle = row["vehicle"] or row["plate_raw"] or "не указано"
        lines.append(f"{_contract(row)} · ТС: {vehicle}")
    return lines


def format_case_lines(label: str, row: dict) -> list[str]:
    """Only the deciding evidence; registry and unlinked documents stay local."""
    lines = [f"{label} · {row['plate']} · {row['division'] or 'подразделение не указано'}",
             f"Водитель на линии: {row['driver'] or 'не указан'}"]
    for finding in row["findings"]:
        lines.extend(reason_text(reason) for reason in finding["reasons"])
        lines.extend(_contract(contract) for contract in finding["contracts"])
    return lines


def format_contract_report(report: dict) -> str:
    if not report["complete"]:
        lines = [f"{report['base']} · сверка не завершена"]
        for issue in report["issues"]:
            lines.append(f"{issue.get('plate') or 'ГРЗ не определён'} · {reason_text(issue['reason'])}")
            lines.extend(_contract(row) for row in issue["contracts"])
        lines.extend(_unlinked_lines(report))
        return "\n".join(lines)

    changes = report["changes"]
    lines = [
        f"{report['base']} · {report['as_of']}",
        f"Проверено машин: {report['vehicles_checked']}. Строк журнала договоров: {report['contracts_read']}.",
        f"Открытых случаев: {changes['open_count']}. Прежних без изменений: {changes['unchanged_open_count']}. "
        f"Закрыто: {len(changes['closed'])}.",
    ]
    for label, rows in (("Новый случай", changes["new"]),
                        ("Изменился", [change["current"] for change in changes["changed"]])):
        for row in rows:
            lines.extend(["", *format_case_lines(label, row)])
    registry = changes["registry"]
    if registry["open_count"] or registry["closed"]:
        lines.extend(["", f"Договоры для проверки реестра · машин: {registry['open_count']}. "
                          f"Без изменений: {registry['unchanged_open_count']}. Закрыто: {len(registry['closed'])}."])
        for row in [*registry["new"], *(change["current"] for change in registry["changed"])]:
            lines.append(f"{row['plate']} · {row['division']} · на линии {row['driver'] or 'ФИО не указано'}")
            for contract in row["registry_contracts"]:
                reason = ("Истёк срок" if contract["state"] == "expired"
                          else "Связь допсоглашения с основным договором не подтверждена")
                lines.append(f"{reason} · {_contract(contract)}")
    lines.extend(_unlinked_lines(report))
    return "\n".join(lines)
