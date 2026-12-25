"""Read the serviced vehicle's VIN from a Alpha order and its verified print form."""

import re

from zakaz.domain import source_vin
from zakaz.one_c_pdf import _REGISTRATION
from zakaz.one_c_search import validated_plate
from zakaz.onec_snapshot import OneCSnapshot

_LABEL = (
    r"(?<!\w)(?:VIN|ВИН)(?:[ \t‐‑–—-]*(?:номер|код))?(?:[ \t]+(?:автомобиля|ТС))?"
    r"(?:[ \t]*[:№][ \t]*|[ \t]+)"
)
_VALUE = r"(?P<value>[A-Za-z0-9]{17})(?![\w?‐‑–—-])"
_VIN_FIELD = re.compile(_LABEL + _VALUE, re.IGNORECASE)
_ANOTHER_VALUE = re.compile(rf"(?:[ \t]*[,;/|][ \t]*(?:{_LABEL})?|[ \t]+{_LABEL}){_VALUE}", re.IGNORECASE)
_SECTION_END = re.compile(
    r"^(?:перечень\b|(?:выполненные\s+)?работы\b|материалы\b|запасные части\b|"
    r"(?:дополнительное\s+)?оборудование\b|комментарий\b|примечание\b|"
    r"сведения о (?:клиенте|заказчике)\b|(?:клиент|заказчик)\s*:)",
    re.IGNORECASE,
)
_OTHER_SUBJECT = re.compile(
    r"\b(?:оборудовани[еяию]|устройств[оаеу]|(?:клиент|заказчик|трекер)(?:а|у|е|ом)?|"
    r"примечание|комментарий)\b",
    re.IGNORECASE,
)


def normalize_order_vin(value: object) -> str | None:
    """Normalize an explicitly identified VIN and exclude single-character placeholders."""
    if not isinstance(value, str) or not value.strip().isascii():
        return None
    vin = source_vin(value)
    return vin if vin and len(set(vin)) > 1 else None


def _field_values(line: str):
    match = _VIN_FIELD.match(line)
    while match:
        yield match["value"]
        match = _ANOTHER_VALUE.match(line, match.end())


def _display_vins(snapshot: OneCSnapshot):
    # Old snapshots normally contain just "plate - STS". Neither value is a VIN.
    vehicle_description = _OTHER_SUBJECT.split(snapshot.vehicle_display, maxsplit=1)[0]
    for line in vehicle_description.splitlines():
        for match in _VIN_FIELD.finditer(line):
            prefix = re.split(r"[,;|()]", line[:match.start()])[-1].strip(" \t:/‐‑–—-")
            plate = re.sub(r"\s+[-–—]\s+[0-9]{10}$", "", prefix)
            if not prefix or (snapshot.plate and validated_plate(plate) == snapshot.plate):
                yield from _field_values(line[match.start():])


def _printed_vins(snapshot: OneCSnapshot, text: str):
    registration = _REGISTRATION.search(text)
    if not registration or validated_plate(registration[1]) != snapshot.plate:
        return
    for line in text[registration.end():].splitlines():
        line = line.strip()
        if _SECTION_END.match(line) or (line.endswith(":") and _OTHER_SUBJECT.search(line)):
            break
        # Customer and vehicle data share rows in this form. Only a dedicated VIN field qualifies.
        yield from _field_values(line)


def document_vin_candidates(snapshot: OneCSnapshot, verified_text: str | None = None) -> set[str]:
    """Collect distinct explicit VINs from the vehicle and its identity-verified first PDF page.

    The caller verifies the document number, date and vehicle before passing the PDF text.
    More than one distinct reading indicates a conflict.
    """
    values = [snapshot.vin, *_display_vins(snapshot)]
    if verified_text:
        values.extend(_printed_vins(snapshot, verified_text))
    return {vin for value in values if (vin := normalize_order_vin(value))}


def order_document_vin_from_text(snapshot: OneCSnapshot, verified_text: str | None = None) -> str | None:
    """Return a VIN only when all usable readings for this document agree."""
    vins = document_vin_candidates(snapshot, verified_text)
    return next(iter(vins)) if len(vins) == 1 else None
