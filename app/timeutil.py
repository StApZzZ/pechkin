"""Расписания площадок: следующий запуск, разбор и подписи времени."""
from datetime import datetime, timedelta, timezone
from datetime import time as dtime
from zoneinfo import ZoneInfo

from .config import settings

DAY_PRESETS = {
    "daily": "0,1,2,3,4,5,6",
    "weekdays": "0,1,2,3,4",
    "weekend": "5,6",
}
DAY_NAMES = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]


def tz() -> ZoneInfo:
    return ZoneInfo(settings.tz_name)


def parse_hhmm(text: str) -> str | None:
    text = text.strip().replace(".", ":").replace(" ", ":").replace("-", ":")
    parts = [p for p in text.split(":") if p != ""]
    if len(parts) != 2:
        return None
    try:
        h, m = int(parts[0]), int(parts[1])
    except ValueError:
        return None
    if not (0 <= h <= 23 and 0 <= m <= 59):
        return None
    return f"{h:02d}:{m:02d}"


def parse_times(times: str) -> list[tuple[int, int]]:
    """CSV «09:00,18:30» → отсортированный список (час, минута)."""
    out: set[tuple[int, int]] = set()
    for chunk in times.split(","):
        hhmm = parse_hhmm(chunk)
        if hhmm:
            h, m = hhmm.split(":")
            out.add((int(h), int(m)))
    return sorted(out)


def add_time(times: str, hhmm: str) -> str:
    known = parse_times(times)
    h, m = (int(x) for x in hhmm.split(":"))
    known.append((h, m))
    return ",".join(f"{h:02d}:{m:02d}" for h, m in sorted(set(known)))


def remove_time(times: str, hhmm: str) -> str:
    known = [t for t in parse_times(times) if f"{t[0]:02d}:{t[1]:02d}" != hhmm]
    return ",".join(f"{h:02d}:{m:02d}" for h, m in known)


def compute_next_run(
    times: str, days: str, after: datetime | None = None
) -> datetime | None:
    """Ближайший запуск в UTC. times — CSV ЧЧ:ММ в TZ_NAME, days — CSV дней (0=Пн)."""
    zone = tz()
    now = (after or datetime.now(timezone.utc)).astimezone(zone)
    tlist = parse_times(times)
    try:
        dayset = {int(x) for x in days.split(",") if x != ""}
    except ValueError:
        return None
    if not tlist or not dayset:
        return None
    for i in range(8):
        d = (now + timedelta(days=i)).date()
        if d.weekday() not in dayset:
            continue
        for h, m in tlist:
            cand = datetime.combine(d, dtime(h, m), tzinfo=zone)
            if cand > now:
                return cand.astimezone(timezone.utc)
    return None


def humanize_days(days: str) -> str:
    for preset, csv in DAY_PRESETS.items():
        if days == csv:
            return {
                "daily": "каждый день",
                "weekdays": "по будням",
                "weekend": "по выходным",
            }[preset]
    try:
        return ", ".join(DAY_NAMES[int(x)] for x in days.split(",") if x != "")
    except (ValueError, IndexError):
        return days or "—"


def fmt_local(dt: datetime | None) -> str:
    if dt is None:
        return "—"
    return dt.astimezone(tz()).strftime("%d.%m.%Y %H:%M")


def fmt_date(dt: datetime | None = None) -> str:
    dt = dt or datetime.now(timezone.utc)
    return dt.astimezone(tz()).strftime("%d.%m.%Y")
