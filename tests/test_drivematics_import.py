from datetime import UTC, datetime

import pytest

from zakaz.drivematics_import import export_time


def test_original_export_time_survives_browser_copy_or_rename():
    stamp = datetime(2026, 12, 1, 11, 8, 53, 914000, UTC)
    assert export_time("cars_1796123333914.xlsx", None) == stamp
    assert export_time("cars_1796123333914 (1).xlsx", None) == stamp
    assert export_time("cars.xlsx", "2026-12-01T14:08:53.914+03:00") == stamp


@pytest.mark.parametrize(
    "value", [None, "2026-12-01T14:08:53", "yesterday", "0001-01-01T00:00:00+01:00"]
)
def test_missing_or_ambiguous_export_time_is_rejected(value):
    with pytest.raises(ValueError):
        export_time("cars.xlsx", value)


def test_original_timestamp_cannot_be_overwritten_by_hand():
    with pytest.raises(ValueError, match="исходном имени"):
        export_time("cars_1796123333914.xlsx", "2026-12-01T15:00:00+03:00")
