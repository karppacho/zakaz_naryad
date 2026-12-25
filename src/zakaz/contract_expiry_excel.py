"""Build a local workbook of expired contracts, without writing or delivering it."""

from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime
from textwrap import TextWrapper

from openpyxl import Workbook
from openpyxl.cell import Cell
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.hyperlink import Hyperlink
from openpyxl.worksheet.worksheet import Worksheet

from zakaz.contract_check_report import reason_text
from zakaz.contract_check_source import ContractSourceError, _document_date

_BASE_COLORS = {"Alpha": "006C68", "Beta": "215C96", "Gamma": "685394"}
_NAVY = "142E47"
_BLUE = "204461"
_INK = "193953"
_STRIPE = "F0F5F9"
_WHITE = "FFFFFF"
_TEAL = "E0F3EE"
_GOLD = "FFF1D8"
_VIOLET = "EFEAFB"
_RULE = Border(bottom=Side(style="hair", color="CBD9E3"))
_DATE_FORMAT = "dd.mm.yyyy"
_HEADERS = (
    "Госномер", "№ договора", "Окончание", "Дней просрочки", "Водитель на линии",
    "Статус в 1С", "Причина включения", "Связанные №", "Подразделение",
    "Водитель в договоре", "Дата договора", "Начало действия", "ТС в договоре",
    "Условия работы", "Работа с задолженностью → Комментарий",
)
_WIDTHS = (16, 19, 16, 15, 33, 19, 35, 20, 20, 33, 18, 17, 26, 34, 55)
_MATCH_MESSAGES = {
    "not_found": "Водитель не найден в справочнике",
    "ambiguous": "Найдено несколько водителей",
    "missing_name": "Не указано ФИО водителя",
}


@dataclass(frozen=True)
class _ExpiredContract:
    vehicle: dict
    contract: dict
    ending: date
    overdue: int
    other_expired: tuple[dict, ...]
    current: tuple[dict, ...]

    @property
    def mismatches(self) -> int:
        # Current contracts are also shown as context for ambiguous findings.
        # Only the reconciliation can confirm a different driver.
        return sum(
            contract["state"] == "current"
            for finding in self.vehicle["findings"]
            if finding["outcome"] == "driver_mismatch"
            and "other_driver_current_contract" in finding["reasons"]
            for contract in finding["contracts"]
        )

    @property
    def situation(self) -> int:
        if self.other_expired:
            return 3
        return min(self.mismatches, 2)


@dataclass(frozen=True)
class _BaseReport:
    as_of: date
    journal: bool
    cases: int
    entries: list[_ExpiredContract]


def _read_report(base: str, result: dict, as_of: date) -> _BaseReport:
    entries = []
    cases = 0
    for vehicle in result["vehicles"]:
        findings = vehicle["findings"]
        if vehicle["outcome"] != "expired":
            continue
        expired = [
            contract for finding in findings if finding["outcome"] == "expired"
            for contract in finding["contracts"] if contract["state"] == "expired"
        ]
        if not expired:
            raise ValueError(f"{base}: случай с истёкшим сроком не содержит истёкших договоров")
        current = tuple(
            contract for finding in findings if finding["outcome"] != "expired"
            for contract in finding["contracts"] if contract["state"] == "current"
        )
        cases += 1
        for index, contract in enumerate(expired):
            details = contract.get("driver_details")
            if (
                not isinstance(details, dict)
                or details.get("match") not in (*_MATCH_MESSAGES, "matched")
                or not isinstance(details.get("work_conditions"), str)
                or not isinstance(details.get("debt_comment"), str)
            ):
                raise ValueError(f"{base}: отсутствует или некорректен driver_details")
            ending = date.fromisoformat(contract["effective_ends_on"] or contract["ends_on"])
            overdue = (as_of - ending).days
            if overdue < 1:
                raise ValueError(f"{base}: у истёкшего договора срок не раньше даты сверки")
            other_expired = tuple(expired[:index] + expired[index + 1:])
            entries.append(_ExpiredContract(vehicle, contract, ending, overdue, other_expired, current))
    entries.sort(key=lambda row: (
        not (row.other_expired or row.current), -row.overdue,
        row.vehicle["plate"], row.contract["number"], row.contract["document_date"] or "",
    ))
    return _BaseReport(as_of, result.get("deadline_source") == "journal", cases, entries)


def _cell(
    cell: Cell, value: str | int | date | None, *, fill: str, color: str = _INK,
    size: int = 11, bold: bool = False, center: bool = False,
    wrap: bool = True, underline: bool = False,
) -> None:
    if isinstance(value, str):
        # Excel uses LF for in-cell line breaks; raw CRLF can round-trip as two LFs.
        value = value.replace("\r\n", "\n").replace("\r", "\n")
        if len(value.encode("utf-16-le")) // 2 > 32767:
            raise ValueError(f"{cell.coordinate}: текст превышает предел Excel в 32767 символов")
        cell.value = value or None
        if value:
            cell.data_type = "s"
            cell.number_format = "@"
    else:
        cell.value = value
        if isinstance(value, date):
            cell.number_format = _DATE_FORMAT
    cell.fill = PatternFill("solid", fgColor=fill)
    cell.font = Font(name="Calibri", size=size, bold=bold, color=color,
                     underline="single" if underline else None)
    cell.alignment = Alignment(horizontal="center" if center else "left",
                               vertical="center", wrap_text=wrap, indent=0 if center else 1)


def _band(sheet: Worksheet, address: str, text: str | int, **style) -> Cell:
    sheet.merge_cells(address)
    cell = sheet[address.split(":")[0]]
    _cell(cell, text, **style)
    return cell


def _internal_link(cell: Cell, sheet: str) -> None:
    cell.hyperlink = Hyperlink(ref=cell.coordinate, location=f"'{sheet}'!A1",
                               display=str(cell.value), tooltip="Перейти к разделу")


def _overview(sheet: Worksheet, reports: dict[str, _BaseReport]) -> None:
    sheet.sheet_view.showGridLines = False
    for index, width in enumerate((24, 14, 16, 19, 19, 19, 18), 1):
        sheet.column_dimensions[get_column_letter(index)].width = width
    for row, height in {1: 37, 2: 24, 3: 7, 4: 21, 5: 32, 6: 9, 13: 9, 21: 9}.items():
        sheet.row_dimensions[row].height = height

    report_date = reports["Alpha"].as_of.strftime("%d.%m.%Y")
    journal = all(report.journal for report in reports.values())
    source = "Сверка по журналам 1С" if journal else "Сверка по договорам 1С"
    _band(sheet, "A1:G1", "Договоры с истёкшим сроком", fill=_NAVY, color=_WHITE, size=20, bold=True)
    _band(sheet, "A2:G2", f"{report_date}   /   Машины на линии   •   {source}",
          fill=_BLUE, color="D2E8F4")
    cards = (
        ("A", "B", "ДОГОВОРОВ", sum(len(report.entries) for report in reports.values()), "E7F1FA", "215C96", 19),
        ("C", "D", "МАШИН НА ЛИНИИ", sum(report.cases for report in reports.values()), _TEAL, "006C68", 19),
        ("E", "G", "ПРИЧИНА ВКЛЮЧЕНИЯ", "Срок истёк, в 1С — «Действующий»", _GOLD, "975008", 13),
    )
    for first, last, label, value, fill, color, size in cards:
        _band(sheet, f"{first}4:{last}4", label, fill=fill, color=color, size=10, center=True, bold=True)
        _band(sheet, f"{first}5:{last}5", value, fill=fill, color=color, size=size, center=True, bold=True)

    _band(sheet, "A7:G7", "По базам и длительности просрочки  /  Нажмите на название базы",
          fill=_NAVY, color=_WHITE, bold=True)
    _summary_row(sheet, 8, ("База 1С", "Машин", "Договоров", "1–30 дней",
                             "31–90 дней", "91–365 дней", "Более года"), fill=_BLUE, dark=True)
    totals = [0] * 6
    for row, (base, report) in enumerate(reports.items(), 9):
        days = Counter(
            sum(entry.overdue > threshold for threshold in (30, 90, 365)) for entry in report.entries
        )
        counts = [report.cases, len(report.entries), *(days[index] for index in range(4))]
        totals = [total + count for total, count in zip(totals, counts, strict=True)]
        fill = _STRIPE if row % 2 else _WHITE
        _summary_row(sheet, row, (base, *counts), fill=fill)
        _cell(sheet[f"A{row}"], base, fill=fill, color=_BASE_COLORS[base], bold=True, underline=True)
        _internal_link(sheet[f"A{row}"], base)
    _summary_row(sheet, 12, ("Итого", *totals), fill=_TEAL, bold=True)

    _band(sheet, "A14:G14", "Что ещё обнаружено по машине  /  Количество договоров, не машин",
          fill=_NAVY, color=_WHITE, bold=True)
    situations = tuple(Counter(entry.situation for entry in report.entries) for report in reports.values())
    entries = [entry for report in reports.values() for entry in report.entries]
    labels = (
        "Только истечение срока",
        "Есть один договор в срок на другого водителя",
        ("Есть два и более договора в срок на других водителей"
         if any(entry.mismatches > 2 for entry in entries) else
         "Есть два договора в срок на других водителей"),
        ("Несколько истёкших договоров у одного водителя на одну машину"
         if any(len(entry.other_expired) > 1 for entry in entries) else
         "Два истёкших договора у одного водителя на одну машину"),
    )
    for row, label in enumerate(("Ситуация на дату проверки", *labels, "Итого"), 15):
        fill = _BLUE if row == 15 else _TEAL if row == 20 else _STRIPE if row % 2 == 0 else _WHITE
        sheet.merge_cells(start_row=row, start_column=1, end_row=row, end_column=3)
        if row == 15:
            values = (*reports, "Итого")
        else:
            counts = [sum(count.values()) if row == 20 else count[row - 16] for count in situations]
            values = (*counts, sum(counts))
        _summary_row(sheet, row, (label, *values), fill=fill, dark=row == 15,
                     bold=row == 20, columns=(1, 4, 5, 6, 7))
        sheet.row_dimensions[row].height = 30

    _band(sheet, "A22:G22", "Как читать отчёт", fill=_NAVY, color=_WHITE, bold=True)
    balance = (
        f"Договоров с истёкшим сроком: {totals[1]}. Машин на линии: {totals[0]}. "
        f"Окончание срока — до {report_date}. Расторгнутые договоры исключены."
    )
    notes = [balance]
    if any(entry.other_expired for entry in entries):
        notes.append("Если у одного водителя на одну машину несколько истёкших договоров, "
                     "каждый показан отдельной строкой, машина посчитана один раз.")
    if any(entry.current for entry in entries):
        notes.append("Договоры на ту же машину, которые ещё действуют по датам, "
                     "приведены в «Связанных №» для справки и не входят в итог.")
    if journal:
        notes.append("Источник: статус «На линии» и журнал договоров 1С. "
                     f"Продления в карточках не проверялись. Дни просрочки рассчитаны на {report_date}.")
    notes.append("Пустая ячейка в двух последних столбцах означает, что поле найденного водителя не заполнено. "
                 "Если сопоставить водителя не удалось, указана причина.")
    for row, note in enumerate(notes, 23):
        _band(sheet, f"A{row}:G{row}", note, fill=_STRIPE if row % 2 else _WHITE, size=10)
        sheet.row_dimensions[row].height = 28


def _summary_row(
    sheet: Worksheet, row: int, values: tuple, *, fill: str, dark: bool = False,
    bold: bool = False, columns: tuple[int, ...] = (1, 2, 3, 4, 5, 6, 7),
) -> None:
    for column, value in zip(columns, values, strict=True):
        cell = sheet.cell(row, column)
        _cell(cell, value, fill=fill, color=_WHITE if dark else _INK,
              bold=bold or dark, center=column != 1)
        cell.border = _RULE
    sheet.row_dimensions[row].height = 23


def _date_label(raw: str | None) -> date | str | None:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(_document_date(raw)).date()
    except ContractSourceError:
        return raw


def _entry_values(entry: _ExpiredContract) -> tuple:
    vehicle, contract = entry.vehicle, entry.contract
    reasons = ["Срок истёк"]
    if entry.other_expired:
        reasons.append("Несколько истёкших договоров у одного водителя")
    mismatches = entry.mismatches
    if mismatches == 1:
        reasons.append("Есть договор в срок на другого водителя")
    elif mismatches:
        reasons.append(f"Есть договоры в срок на других водителей: {mismatches}")
    for finding in vehicle["findings"]:
        if finding["outcome"] == "ambiguous":
            reasons.extend(reason_text(reason) for reason in finding["reasons"])
    related = "\n".join(row["number"] for row in (*entry.other_expired, *entry.current))
    details = contract["driver_details"]
    note = _MATCH_MESSAGES.get(details["match"])
    return (
        vehicle["plate"], contract["number"], entry.ending, entry.overdue,
        vehicle["driver"], contract["status"], "\n".join(reasons), related or "—", vehicle["division"],
        contract["driver"], _date_label(contract["document_date"]), _date_label(contract["starts_on"]),
        contract["vehicle"], note or details["work_conditions"], note or details["debt_comment"],
    )


def _base_sheet(
    sheet: Worksheet, base: str, report: _BaseReport, *, omit_columns: set[int],
) -> None:
    accent = _BASE_COLORS[base]
    sheet.sheet_properties.tabColor = accent
    sheet.sheet_view.showGridLines = False
    sheet.sheet_view.zoomScale = 85
    sheet.freeze_panes = "C6"
    sheet.auto_filter.ref = f"A5:O{5 + len(report.entries)}"
    for column, width in enumerate(_WIDTHS, 1):
        sheet.column_dimensions[get_column_letter(column)].width = width
    for row, height in enumerate((32, 25, 30, 6, 36), 1):
        sheet.row_dimensions[row].height = height

    back = _band(sheet, "A1:B1", "←  К сводке", fill=accent, color=_WHITE, center=True,
                 bold=True, underline=True)
    _internal_link(back, "Сводка")
    _band(sheet, "C1:G1", f"{base}   /   Договоры с истёкшим сроком", fill=_NAVY,
          color=_WHITE, size=16, bold=True)
    source = "Данные журнала 1С" if report.journal else "Данные сверки по договорам 1С"
    _band(sheet, "H1:O1", source, fill=_NAVY, color=_WHITE, bold=True)
    _band(sheet, "A2:B2", f"Договоров: {len(report.entries)}   •   Машин: {report.cases}",
          fill=_TEAL, center=True, bold=True)
    _band(sheet, "C2:G2", f"Дата проверки: {report.as_of:%d.%m.%Y}   /   Статус «Действующий», срок истёк",
          fill="E7F1FA")
    note = ("Номера договоров приведены как в журнале. Даты продления в карточках не проверялись."
            if report.journal else "Номера договоров приведены как в 1С.")
    _band(sheet, "H2:O2", note, fill="E7F1FA")
    related_notes = []
    if any(entry.current for entry in report.entries):
        related_notes.append("договоры, действующие по срокам")
    if any(entry.other_expired for entry in report.entries):
        related_notes.append("другие истёкшие договоры того же водителя")
    if related_notes:
        context = "«Связанные №» — " + " и ".join(related_notes) + "."
    elif report.entries:
        context = "Сопутствующих договоров для этих машин нет."
    else:
        context = "На дату проверки таких договоров нет."
    _band(sheet, "A3:G3", context, fill=_STRIPE, size=10)
    _band(sheet, "H3:O3", "Водители на линии и в договорах приведены как в 1С. "
          "Условия работы и комментарий — из справочника водителей.", fill=_STRIPE, size=10)
    for column, label in enumerate(_HEADERS, 1):
        _cell(sheet.cell(5, column), label, fill=accent if column in (3, 4, 6, 7, 14, 15) else _BLUE,
              color=_WHITE, bold=True, center=column not in (7, 14, 15))

    wrappers = [TextWrapper(width=int(width * 0.85)) for width in _WIDTHS]
    for row, entry in enumerate(report.entries, 6):
        fill = _STRIPE if row % 2 == 0 else _WHITE
        related_fill = _VIOLET if entry.other_expired else _GOLD if entry.current else fill
        max_lines = 1
        for column, (value, wrapper) in enumerate(zip(_entry_values(entry), wrappers, strict=True), 1):
            if column in omit_columns:
                value = None
            cell = sheet.cell(row, column)
            cell_fill = fill
            if column == 4:
                cell_fill = "FCE6DF"
            elif column in (7, 8) or (column == 1 and entry.other_expired):
                cell_fill = related_fill
            _cell(cell, value, fill=cell_fill, bold=column in (1, 2, 4, 7),
                  center=column in (1, 2, 3, 4, 6, 8, 9, 11, 12))
            cell.border = _RULE
            if isinstance(cell.value, str):
                lines = cell.value.split("\n")
                max_lines = max(max_lines, sum(max(1, len(wrapper.wrap(line))) for line in lines))
        sheet.row_dimensions[row].height = min(409, max(37, max_lines * 15 + 8))


def build_expiry_workbook(
    results: dict[str, dict], *, include_work_conditions: bool = True, include_debt_comment: bool = True,
) -> Workbook:
    """Return one workbook built from three complete, enriched same-day results."""
    if results.keys() != _BASE_COLORS.keys():
        raise ValueError("Для отчёта нужны результаты Alpha, Beta и Gamma")
    for base, result in results.items():
        if result.get("base") != base or result.get("complete") is not True:
            raise ValueError(f"{base}: отсутствует полный результат сверки этой базы")
    dates = {date.fromisoformat(result["as_of"]) for result in results.values()}
    if len(dates) != 1:
        raise ValueError("Результаты сверки должны быть на одну дату")
    as_of, = dates
    reports = {base: _read_report(base, results[base], as_of) for base in _BASE_COLORS}

    workbook = Workbook()
    summary = workbook.active
    summary.title = "Сводка"
    _overview(summary, reports)
    omit_columns = {column for column, allowed in ((14, include_work_conditions), (15, include_debt_comment))
                    if allowed is not True}
    for base, report in reports.items():
        _base_sheet(workbook.create_sheet(base), base, report, omit_columns=omit_columns)
    return workbook
