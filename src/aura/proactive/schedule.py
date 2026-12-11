"""Timezone-aware and DST-safe schedule calculation utilities."""

from __future__ import annotations

import calendar
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from aura.proactive.contracts import ScheduleKind, ScheduleSpec
from aura.proactive.exceptions import ProactiveScheduleError


def get_zoneinfo(tz_name: str) -> ZoneInfo:
    """Resolve an IANA timezone name into a ZoneInfo instance."""
    try:
        return ZoneInfo(tz_name)
    except ZoneInfoNotFoundError as exc:
        raise ProactiveScheduleError(f"Unknown IANA timezone: '{tz_name}'.") from exc


def ensure_utc(dt: datetime) -> datetime:
    """Convert a timezone-aware datetime to UTC."""
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ProactiveScheduleError("Datetime must be timezone-aware.")
    return dt.astimezone(UTC)


def parse_hhmm(time_of_day: str) -> tuple[int, int]:
    """Parse validated 'HH:MM' into (hour, minute)."""
    parts = time_of_day.split(":")
    if len(parts) != 2:
        raise ProactiveScheduleError(f"Invalid time_of_day '{time_of_day}'.")
    return int(parts[0]), int(parts[1])


def resolve_local_wall_time(
    *,
    year: int,
    month: int,
    day: int,
    hour: int,
    minute: int,
    tz: ZoneInfo,
) -> datetime:
    """Resolve a local calendar wall-clock time to a valid UTC datetime.

    DST handling:
    - Fall-back overlap (ambiguous time, e.g. 01:30 twice): chooses fold=0
      (first occurrence) so scheduled work fires once and never duplicates.
    - Spring-forward gap (non-existent wall time, e.g. 02:30 skipped when
      clocks jump 02:00 -> 03:00): shifts cleanly forward to the first valid
      local instant after the transition gap (e.g. 03:00 EDT).
    """
    naive = datetime(year, month, day, hour, minute, 0, 0)
    candidate_fold0 = naive.replace(tzinfo=tz, fold=0)
    roundtrip = candidate_fold0.astimezone(UTC).astimezone(tz)

    if (
        roundtrip.year == year
        and roundtrip.month == month
        and roundtrip.day == day
        and roundtrip.hour == hour
        and roundtrip.minute == minute
    ):
        return candidate_fold0.astimezone(UTC)

    candidate_fold1 = naive.replace(tzinfo=tz, fold=1)
    post_gap_utc = candidate_fold1.astimezone(UTC)
    pre_gap_utc = candidate_fold0.astimezone(UTC)
    if post_gap_utc < pre_gap_utc:
        lo = int(post_gap_utc.timestamp())
        hi = int(pre_gap_utc.timestamp())
        while lo < hi:
            mid = (lo + hi) // 2
            mid_local = datetime.fromtimestamp(mid, tz=UTC).astimezone(tz)
            if mid_local.replace(tzinfo=None) >= naive:
                hi = mid
            else:
                lo = mid + 1
        return datetime.fromtimestamp(lo, tz=UTC)

    return roundtrip.astimezone(UTC)


def compute_next_run(
    spec: ScheduleSpec,
    *,
    after: datetime,
    run_count: int = 0,
    include_exact: bool = False,
) -> datetime | None:
    """Compute the next UTC execution timestamp for a ScheduleSpec.

    Returns None when a one-time schedule has already completed, max_runs is
    reached, or the next occurrence exceeds spec.end_at.
    """
    ref_utc = ensure_utc(after)

    if spec.max_runs is not None and run_count >= spec.max_runs:
        return None

    end_utc = ensure_utc(spec.end_at) if spec.end_at is not None else None

    if spec.kind is ScheduleKind.ONCE:
        if run_count >= 1 or spec.run_at is None:
            return None
        target_utc = ensure_utc(spec.run_at)
        if end_utc is not None and target_utc > end_utc:
            return None
        return target_utc

    if spec.kind is ScheduleKind.INTERVAL:
        if spec.interval_seconds is None:
            raise ProactiveScheduleError("INTERVAL schedule requires interval_seconds.")
        if run_count == 0 and spec.run_at is not None:
            candidate = ensure_utc(spec.run_at)
            if candidate > ref_utc or (include_exact and candidate >= ref_utc):
                next_utc = candidate
            else:
                elapsed = (ref_utc - candidate).total_seconds()
                steps = int(elapsed // spec.interval_seconds) + 1
                next_utc = candidate + timedelta(seconds=steps * spec.interval_seconds)
        else:
            next_utc = ref_utc + timedelta(seconds=spec.interval_seconds)
        if end_utc is not None and next_utc > end_utc:
            return None
        return next_utc

    tz = get_zoneinfo(spec.timezone)
    local_ref = ref_utc.astimezone(tz)
    if spec.time_of_day is None:
        raise ProactiveScheduleError("Calendar schedule requires time_of_day.")
    hour, minute = parse_hhmm(spec.time_of_day)

    def _is_eligible(candidate_utc: datetime) -> bool:
        return candidate_utc >= ref_utc if include_exact else candidate_utc > ref_utc

    if spec.kind is ScheduleKind.DAILY:
        base_date = local_ref.date()
        for day_offset in range(0, 4):
            d = base_date + timedelta(days=day_offset)
            candidate_utc = resolve_local_wall_time(
                year=d.year,
                month=d.month,
                day=d.day,
                hour=hour,
                minute=minute,
                tz=tz,
            )
            if _is_eligible(candidate_utc):
                if end_utc is not None and candidate_utc > end_utc:
                    return None
                return candidate_utc
        raise ProactiveScheduleError("Unable to resolve next DAILY occurrence.")

    if spec.kind is ScheduleKind.WEEKLY:
        base_date = local_ref.date()
        allowed_days = set(spec.weekdays)
        for day_offset in range(0, 15):
            d = base_date + timedelta(days=day_offset)
            if d.weekday() not in allowed_days:
                continue
            candidate_utc = resolve_local_wall_time(
                year=d.year,
                month=d.month,
                day=d.day,
                hour=hour,
                minute=minute,
                tz=tz,
            )
            if _is_eligible(candidate_utc):
                if end_utc is not None and candidate_utc > end_utc:
                    return None
                return candidate_utc
        raise ProactiveScheduleError("Unable to resolve next WEEKLY occurrence.")

    if spec.kind is ScheduleKind.MONTHLY:
        if spec.day_of_month is None:
            raise ProactiveScheduleError("MONTHLY schedule requires day_of_month.")
        year = local_ref.year
        month = local_ref.month
        for _ in range(0, 14):
            last_day = calendar.monthrange(year, month)[1]
            clamped_day = min(spec.day_of_month, last_day)
            candidate_utc = resolve_local_wall_time(
                year=year,
                month=month,
                day=clamped_day,
                hour=hour,
                minute=minute,
                tz=tz,
            )
            if _is_eligible(candidate_utc):
                if end_utc is not None and candidate_utc > end_utc:
                    return None
                return candidate_utc
            month += 1
            if month > 12:
                month = 1
                year += 1
        raise ProactiveScheduleError("Unable to resolve next MONTHLY occurrence.")

    raise ProactiveScheduleError(f"Unsupported schedule kind: {spec.kind}")
