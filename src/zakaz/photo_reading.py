"""Source evidence attached to a photo draft and its work rows."""

import re
from datetime import date
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

_Text = Annotated[str, StringConstraints(max_length=500)]
PLATE_CONFIDENCE_NOTICE = "Госномер прочитан неуверенно."
PLATE_WARNING = re.compile(
    r"\b(?:гос\.?\s*номер\w*|регион(?:а|е|ом|у)?|номер\w* (?:машины|автомобиля)"
    r"|(?:номерн|регистрационн)\w* знак\w*|грз|plate(?:_alternatives|_raw)?)\b", re.IGNORECASE,
)
_PLATE_FIELD_LOCATION = re.compile(r"\b(?:рядом с|под|над) полем [«„“\"]госномер[»“”\"]", re.IGNORECASE)


def mentions_plate_field(note: str) -> bool:
    return bool(PLATE_WARNING.search(_PLATE_FIELD_LOCATION.sub("", note)))


PHOTO_HEADER_NOTICE = re.compile(
    r"^(?:(?:сверьте|точное написание)\s+)?(?:гос\.?\s*номер[а-я]*|грз|vin|вин)(?=\W|$)",
    re.IGNORECASE,
)


def photo_customer_key(label: str) -> str:
    return re.sub(r"[^a-zа-яё]", "", label.casefold()).removeprefix("ооо")


def is_standard_photo_customer(label: str) -> bool:
    return photo_customer_key(label) in {"demofleet", "демопарк"}


class PhotoHeaderReading(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    vehicle_line_as_printed: _Text | None
    plate: _Text | None
    vin: _Text | None
    mileage: _Text | None
    customer: _Text | None = None
    uncertain_positions: list[_Text] = Field(max_length=30)


class PhotoTableRow(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    printed_row_number: _Text | None
    dedicated_code_column: _Text | None
    description_as_printed: _Text
    literal_between_parentheses: list[_Text] = Field(max_length=30)
    literal_suffix_after_final_parenthesis: _Text | None
    uncertain_positions: list[_Text] = Field(max_length=30)


class PhotoTableReading(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    rows: list[PhotoTableRow] = Field(max_length=100)
    unreadable_notes: list[_Text] = Field(max_length=100)


class PhotoWorkReading(BaseModel):
    first_name: str
    first_brackets: list[str] = Field(default_factory=list)
    first_bracket_articles: list[str]
    first_articles: list[str]
    first_column_articles: list[str]
    crop: PhotoTableRow | None = None
    article_source: Literal["whole_photo", "table_crop"] = "whole_photo"
    article_issue: str | None = None


class PhotoMileageBasis(BaseModel):
    date: date
    mileage: int
    order_number: str


class PhotoVINHistory(BaseModel):
    order_number: str
    order_date: str


class PhotoMileageConfirmation(BaseModel):
    source_date: date
    plate: str
    vin: str | None
    mileage: int
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=250)] | None = None
    basis: PhotoMileageBasis | None = None
