"""Resolve the exact bulk oil card, keeping viscosity-only answers as hints."""

import re
from dataclasses import dataclass, replace

from zakaz.catalog import CatalogSnapshot
from zakaz.oil_store import OilKind, OilSpec
from zakaz.repair_reason import GEARBOX_UNIT

_VISCOSITY = re.compile(r"\b\d{1,2}\s*w\s*[-– ]?\s*\d{2}\b", re.I)
_ENGINE_VISCOSITY = re.compile(r"\b(?:[012]?\d)\s*w\s*[-–‑ ]?\s*\d{2}\b", re.I)
_ENGINE = re.compile(r"\b(?:моторн\w*|двс|двигател\w*|engine|motor\s+oil)\b", re.I)
_GEARBOX = re.compile(rf"\b(?:{GEARBOX_UNIT}|трансмис+ионн\w*|atf|cvtf|dexron|gear)\b", re.I)
_PACKAGED = re.compile(r"\b(?:канистр\w*|упаковк\w*)\b|\d+(?:[.,]\d+)?\s*(?:л|l)\b", re.I)
_PREFIX = re.compile(r"^(?:(?:масло|моторное|трансмиссионное|oil)\s+)+", re.I)
OIL_CHOICE_PENDING = "choose"


@dataclass(frozen=True)
class OilChoice:
    label: str
    name: str


# Keys persist in oil_question_prompts (8 characters), including across restarts.
# Keep the original engine keys and the exact stock spellings, not the button text.
OIL_CHOICES: dict[OilKind, dict[str, OilChoice]] = {
    "engine": {
        key: OilChoice(f"Sintec Platinum 7000 {grade}", f"Масло моторное Sintec Platinum 7000 SAE {grade}")
        for key, grade in (("40", "5W-40"), ("30", "5W-30"))
    },
    "gearbox": {
        "dct": OilChoice("Rolf Professional DSG/DCT", "Масло трансмисионное синтетическое Rolf Professional DSG/DCT"),
        "cvt": OilChoice("Rolf Professional CVTF Multi", "Масло АКПП Rolf professional CVTF Multi"),
        "dex6": OilChoice("Rolf Professional Dexron VI", "Масло АКПП Rolf Professional Dexron VI"),
    },
}


def _key(value: str) -> str:
    value = " ".join(value.casefold().replace("ё", "е").split())
    return re.sub(r"\bsae\b\s*", "", _PREFIX.sub("", value))


def _viscosity(value: str) -> str:
    match = _VISCOSITY.search(value)
    return re.sub(r"[^a-z0-9]", "", match[0].lower()) if match else ""


def oil_kind_conflicts(kind: OilKind, name: str) -> bool:
    """Detect an explicit designation for the other oil kind."""
    if kind == "gearbox":
        return bool(_ENGINE.search(name) or _ENGINE_VISCOSITY.search(name))
    return bool(_GEARBOX.search(name))


def resolve_oil_product(catalog: CatalogSnapshot | None, kind: OilKind, spec: OilSpec) -> OilSpec | None:
    if not catalog:
        return None
    expected = _ENGINE if kind == "engine" else _GEARBOX
    by_name = _key(spec.name)
    # A viscosity alone is a class of products, even if only one is currently listed.
    by_designation = bool(by_name) and not _VISCOSITY.fullmatch(by_name)
    if oil_kind_conflicts(kind, spec.name):
        return None
    matched = [
        item for item in catalog.items
        if expected.search(item.name) and not oil_kind_conflicts(kind, item.name) and not _PACKAGED.search(item.name)
        and ((by_designation and _key(item.name) == by_name)
             or (by_name and by_name in (item.article.casefold(), item.code.casefold())))
        and (not spec.article or spec.article in (item.article, item.code))
    ]
    if len(matched) != 1:
        return None
    item = matched[0]
    return replace(spec, name=item.name, catalog_id=item.id, article=item.article or item.code or None)


def same_oil_class(first: OilSpec, second: OilSpec) -> bool:
    viscosity = _viscosity(first.name)
    return bool(viscosity and viscosity == _viscosity(second.name))
