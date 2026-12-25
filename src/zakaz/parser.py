"""Conservative text parser for the supplied Splus repair-order layout.

The parser is not an OCR quality claim. Ambiguous/missing values stay unknown. Original
text remains available to the caller; provenance is attached to every parsed work row.
"""
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation

from zakaz.domain import Draft, WorkLine, recognized_plate, source_vin

_DATE = r"\d{2}\.\d{2}\.\d{4}"
# Monetary columns must have visible two-place decimals, preventing article digits from
# being silently read as prices. Integer-only values are supported with explicit pipes.
_MONEY = r"-?(?:\d{1,3}(?:[ \u00a0]\d{3})+|\d+)[,.]\d{2}"
_NUMBER = r"-?\d+(?:[,.]\d+)?"
_WORK_TAIL = re.compile(
    rf"^(?P<name>.+?)\s+(?P<qty>{_NUMBER})\s+(?P<price>{_MONEY})\s+(?P<amount>{_MONEY})\s*$"
)
_INCOMPLETE_TAIL = re.compile(
    # With missing prices, a lone trailing number can be part of a work name/article.
    # Only an explicit column gap identifies it as quantity; pipes are handled below.
    rf"^(?P<name>.+?)(?:\t+| {{2,}})(?P<qty>{_NUMBER})(?:\s+(?P<value>{_MONEY}))?\s*$"
)
_WORKS_START = re.compile(r"(?:наименовани[ея]\s+работ|автоработы)", re.IGNORECASE)
_WORKS_STOP = re.compile(
    r"(?:итого\s+работ|расходные\s+материалы|материалы\s+заказчика|рекомендации|итого\s+по\s+заказ)",
    re.IGNORECASE,
)
_NOT_PERFORMED = re.compile(
    r"(?:не\s+(?:выполнен|выполнял|завершен|завершён)|\bрекоменд|^требуется|^планируется|отмен[её]н)",
    re.IGNORECASE,
)


def _decimal(value: str) -> Decimal | None:
    try:
        return Decimal(value.replace("\u00a0", "").replace(" ", "").replace(",", "."))
    except InvalidOperation:
        return None


# A comma printed or read in place of a dot inside a dotted catalogue code,
# e.g. "BR,F.2.13". Only a code made of at least three short segments with a
# letter and a digit qualifies; "1,5", "9,7,38" and "SP2545,SP2546" stay as they are.
_DOTTED_CODE = re.compile(r"(?=.*[A-Za-zА-Яа-я])(?=.*\d)[A-Za-zА-Яа-я0-9]{1,4}(?:[.,][A-Za-zА-Яа-я0-9]{1,4}){2,}\.?")
_BRACKET_GROUP = re.compile(r"\(([^()]*)\)")


def normalize_code_punctuation(code: str) -> str:
    """Turn a comma inside a dotted part code into a dot. Other text is returned unchanged."""
    value = code.strip()
    if "," in value and _DOTTED_CODE.fullmatch(value):
        return code.replace(",", ".")
    return code


def normalize_bracket_codes(name: str) -> str:
    """Apply `normalize_code_punctuation` to each parenthesised group, leaving the rest of the name."""
    def fix(match: re.Match[str]) -> str:
        return f"({normalize_code_punctuation(match[1])})"

    return _BRACKET_GROUP.sub(fix, name)


def extract_part_codes(name: str) -> list[str]:
    """Keep literal bracketed designations; never repair a guessed article character."""
    codes: list[str] = []
    for value in _BRACKET_GROUP.findall(name):
        value = normalize_code_punctuation(value.strip())
        if (
            re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9. /\-]*", value)
            and re.search(r"\d", value)
            and (re.search(r"[A-Za-z]", value) or re.search(r"[.\-]", value))
            and value not in codes
        ):
            codes.append(value)
    return codes


def _strip_index(name: str) -> str:
    return normalize_bracket_codes(re.sub(r"^\d{1,3}\s+", "", name.strip(), count=1).strip(" |\t"))


def _parse_work(line: str, page_id: str | None) -> WorkLine | None:
    line = line.strip()
    # A trailing separator can represent an unreadable amount, not decoration.
    # Remove an outer table border only when it is present on both ends.
    if line.startswith("|") and line.endswith("|"):
        line = line[1:-1].strip()
    else:
        line = line.lstrip(" |\t")
    if not line or re.search(r"(?:кол\.?\s*оп|наименование|цена|всего)", line, re.I):
        return None
    if re.fullmatch(r"(?:№|N)?\s*код", line, re.I):
        return None
    # Ignore table column-number headers and borders.
    if not re.search(r"[A-Za-zА-Яа-я]", line):
        return None
    if _NOT_PERFORMED.search(_strip_index(line)):
        return None

    # Pipe-separated manual transcriptions preserve empty numeric cells.
    columns = [part.strip() for part in line.split("|")]
    if len(columns) >= 4:
        name = " ".join(columns[:-3]).strip()
        quantity, price, amount = (_decimal(part) if part else None for part in columns[-3:])
        name = _strip_index(name)
        # Optional row number and code are columns, not part of the work name.
        name = re.sub(r"^\d+\s+(?=[А-Яа-яA-Za-z])", "", name).strip()
        return WorkLine(
            name=name,
            quantity=quantity,
            price=price,
            amount=amount,
            part_codes=extract_part_codes(name),
            source_page=page_id,
        )

    match = _WORK_TAIL.fullmatch(line)
    if match:
        name = _strip_index(match.group("name"))
        return WorkLine(
            name=name,
            quantity=_decimal(match.group("qty")),
            price=_decimal(match.group("price")),
            amount=_decimal(match.group("amount")),
            part_codes=extract_part_codes(name),
            source_page=page_id,
        )
    match = _INCOMPLETE_TAIL.fullmatch(line)
    if match:
        name = _strip_index(match.group("name"))
        return WorkLine(
            name=name,
            quantity=_decimal(match.group("qty")),
            # One monetary column cannot be identified reliably as price or amount.
            price=None,
            amount=None,
            part_codes=extract_part_codes(name),
            source_page=page_id,
        )
    name = _strip_index(line)
    return WorkLine(
        name=name,
        quantity=None,
        price=None,
        amount=None,
        part_codes=extract_part_codes(name),
        source_page=page_id,
    )


def parse_order(text: str, *, page_id: str | None = None) -> Draft:
    text = text.replace("\u00a0", " ").replace("\r\n", "\n")
    draft = Draft(pages=[page_id] if page_id else [], ocr_engine="text-parser")
    lines = text.splitlines()

    header = re.search(
        rf"заказ[\s-]*наряд\s*(?:№|N[oо]?\.?|#)\s*([\w./-]+)\s+от\s+({_DATE})",
        text,
        re.IGNORECASE,
    )
    if header:
        draft.source_number = header.group(1)
        try:
            draft.source_date = datetime.strptime(header.group(2), "%d.%m.%Y").date()
        except ValueError:
            draft.uncertainties.append("Не удалось прочитать дату исходного документа")
    else:
        draft.review_notes.append("Уточните исходный номер и дату заказ-наряда")

    plate_match = re.search(r"гос\.?\s*номер\s*:\s*([^,;\n]+)", text, re.I)
    if plate_match:
        draft.plate_raw = plate_match.group(1).strip()
        if plate := recognized_plate(draft.plate_raw):
            draft.plate = plate
        else:
            draft.review_notes.append("Госномер распознан неоднозначно; требуется исправление")
    else:
        draft.review_notes.append("Госномер не найден")

    vin_match = re.search(r"\bVIN\s*:\s*([^,;\n]+)", text, re.I)
    if vin_match:
        draft.vin = source_vin(vin_match.group(1))

    model_match = re.search(
        r"марка\s+и\s+модель\s+ТС\s*:\s*(.+?)(?=,?\s*гос\.?\s*номер|,?\s*VIN|\n|$)",
        text,
        re.I,
    )
    if model_match:
        draft.model = model_match.group(1).strip(" ,;") or None

    mileage_match = re.search(r"пробег\s*:\s*([^\n,;]*?)\s*км\b", text, re.I)
    if mileage_match:
        raw_mileage = mileage_match.group(1).strip()
        if re.fullmatch(r"\d+(?:\s+\d+)*", raw_mileage):
            mileage = int(re.sub(r"\s", "", raw_mileage))
            if mileage > 0:
                draft.mileage = mileage
        if draft.mileage is None:
            draft.review_notes.append("Пробег отсутствует или не читается; требуется достоверное значение")
    else:
        draft.review_notes.append("Пробег не найден")

    in_works = False
    found_section = False
    for line in lines:
        if _WORKS_START.search(line):
            in_works = True
            found_section = True
            continue
        if in_works and _WORKS_STOP.search(line):
            in_works = False
        if in_works:
            if _NOT_PERFORMED.search(_strip_index(line)):
                draft.uncertainties.append("Проверьте исключённую рекомендованную или невыполненную строку")
            row = _parse_work(line, page_id)
            if row:
                draft.works.append(row)
                uncertain_codes = [
                    value.strip()
                    for value in re.findall(r"\(([^()]*)\)", row.name)
                    if re.search(r"\d", value)
                    and value.strip() not in row.part_codes
                    and not re.fullmatch(r"\s*\d+(?:[,.]\d+)?\s*(?:шт\.?|л\.?)?\s*", value, re.I)
                ]
                if uncertain_codes:
                    draft.uncertainties.append(
                        "Уточните обозначения в скобках: " + ", ".join(uncertain_codes)
                    )
    if not found_section:
        draft.review_notes.append("Таблица выполненных работ не найдена; требуется ручной разбор")
    if any(row.quantity is None or row.price is None or row.amount is None for row in draft.works):
        draft.review_notes.append("Не все количества, цены или суммы строк прочитаны однозначно")

    total_match = re.search(
        rf"итого\s+по\s+заказ[\s-]*наряду\s*:?\s*({_MONEY})(?!\d)", text, re.I
    )
    if total_match:
        draft.total = _decimal(total_match.group(1))
    else:
        draft.review_notes.append("Итоговая сумма не прочитана")
    return draft
