from datetime import date, datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))


def today_ist() -> date:
    return datetime.now(IST).date()


def valid_reattempt_dates(base: date | None = None) -> list[date]:
    """Return allowed re-attempt dates: today to +3 days IST, excluding Sundays."""
    start = base or today_ist()
    return [
        d for d in (start + timedelta(days=i) for i in range(4))
        if d.weekday() != 6  # Sunday == 6
    ]


def is_valid_reattempt_date(target: date, base: date | None = None) -> bool:
    return target in valid_reattempt_dates(base)


def resolve_day_offset(offset: int, base: date | None = None) -> date:
    start = base or today_ist()
    candidate = start + timedelta(days=offset)
    if candidate.weekday() == 6:
        candidate += timedelta(days=1)
    return candidate
