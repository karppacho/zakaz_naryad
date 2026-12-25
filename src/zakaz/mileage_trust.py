"""Conservative screening for service decisions, not a correction of the register."""

from collections.abc import Sequence
from datetime import datetime, timedelta

from zakaz.maintenance_source import MileageReading

# Provisional review threshold, NOT a GPS tolerance. Keep the existing 500 km
# allowance for order timestamps, which need not be dashboard timestamps.
_REVIEW_KM_PER_DAY = 1_500


def suspicious_growth(start: datetime, start_km: int, end: datetime, end_km: int) -> bool:
    days = (end - start) / timedelta(days=1)
    return end_km - start_km > 500 + _REVIEW_KM_PER_DAY * days


def cycle_growth_issue(readings: Sequence[MileageReading], service_id: str) -> str | None:
    """Check each leg and the total; repeated short hops must not hide a jump."""
    anchor = None
    previous = None
    for point in readings:
        if point.event_id == service_id:
            anchor = point
        elif anchor is not None and previous is not None:
            for start in (previous, anchor):
                if suspicious_growth(start.measured_at, start.mileage, point.gps_from, point.mileage):
                    return (f"Необъяснимый скачок пробега в 1С: {start.mileage} → {point.mileage} км. "
                            "Нужна сверка одометра.")
        previous = point
    return None
