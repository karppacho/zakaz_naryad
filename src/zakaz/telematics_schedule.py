"""Moscow wall-clock times for the daily telematics export and service digest."""

from datetime import datetime, time
from zoneinfo import ZoneInfo

MOSCOW = ZoneInfo("Europe/Moscow")
DRIVEMATICS_TIME = time(10, 0)
DIGEST_TIME = time(10, 30)


def moscow_slot(now: datetime, at: time) -> datetime:
    if now.utcoffset() is None:
        raise ValueError("Для расписания телематики нужно время с часовым поясом")
    return datetime.combine(now.astimezone(MOSCOW).date(), at, tzinfo=MOSCOW)
