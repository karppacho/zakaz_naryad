import pytest

from zakaz.one_c_search import (
    OrderCandidate,
    OrderChoices,
    plate_matches_query,
    validated_plate,
    validated_plate_query,
)


@pytest.mark.parametrize(("text", "expected"), [
    ("501", "501"), ("м501", "М501"), ("м501о", "М501О"), (" м 501-от ", "М501ОТ"),
    ("501o", "501О"), ("501 ot", "501ОТ"), ("m501ot0", "М501ОТ0"),
    ("501от00", "501ОТ00"), ("м501от000", "М501ОТ000"), ("001", "001"),
])
def test_plate_query_shapes_keep_known_letters_in_position(text, expected):
    assert validated_plate_query(text) == expected


@pytest.mark.parametrize("text", [
    "", None, "м", "57", "5710", "о57", "мо501", "501о9", "м5717", "м501от0000",
    "/501", "/start", "м501от смотри", "Ж501", "57١",
])
def test_plate_query_never_interprets_commands_free_text_or_partial_serials(text):
    assert validated_plate_query(text) is None


def test_fragment_is_anchored_to_serial_and_complete_plate_has_exact_region():
    plate = "М501ОТ000"
    for query in ("501", "М501", "м501от", "501о", "501ОТ", "501от00", "м501от0", plate):
        assert plate_matches_query(plate, query)
    for query in ("000", "о501", "501м", "м501то", "501от01", "м501от00", "57"):
        assert not plate_matches_query(plate, query)
    assert not plate_matches_query("А000ВС501", "501")
    assert not plate_matches_query("М501", "М501")
    assert plate_matches_query("m501ot00", "М501ОТ00")
    assert validated_plate("М501ОТ0") is None


def test_timestamp_identity_keeps_date_time_precision_and_order_number():
    order = OrderCandidate("42", "18.11.2026 0:00:00", "М501ОТ000")
    padded = OrderCandidate(order.number, "18.11.2026 00:00:00", order.plate)
    assert order.matches_heading(padded.number, padded.date)
    assert padded.matches_heading(order.number, order.date)
    assert not OrderChoices((order, padded), True).complete_for(order.plate)
    for value in ("18.11.2026", "17.11.2026 00:00:00", "18.11.2026 10:00:00",
                  "18.11.2026 00:01:00", "18.11.2026 0:00:01"):
        assert not order.matches_heading(order.number, value)
    assert not order.matches_heading("24", padded.date)
