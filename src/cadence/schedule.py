"""Time: reminders, recurring work and check-ins.

A schedule has a `when` written the way a person would say it, an `action`, and the next time it fires:

    action=reminder  tell the user `title` (web notice + messaging channels)
    action=task      queue a task (`prompt` is what to do) in the schedule's project
    action=checkin   write a check-in for the user (see partner.py)

`when` formats (local time):
    in 20m | in 2h | in 3d                one-off, relative
    2026-12-01 09:00 | 2026-12-01T09:00   one-off, absolute
    tomorrow 08:00 | today 18:30           one-off
    every 30m | every 2h | every 3d       interval
    daily 08:30 | every day 08:30         daily
    weekdays 09:00 | weekends 10:00
    weekly mon 09:00 | mon,wed,fri 18:00  weekly
    monthly 1 09:00                       day of month (clamped to the month's length)

The daemon calls `due()` on every tick (≈30 s); a schedule that was missed while Cadence was off fires
once on start, then moves to its next future time.
"""

from __future__ import annotations

import calendar
import datetime as dt
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from .store import JsonStore

ACTIONS = ("reminder", "task", "checkin")
DAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
_FULL = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
DAY_NAMES = {**DAYS, **{n: i for i, n in enumerate(_FULL)}, **{n + "s": i for i, n in enumerate(_FULL)},
             "tues": 1, "weds": 2, "thur": 3, "thurs": 3}
_UNITS = {"m": 60, "min": 60, "mins": 60, "minute": 60, "minutes": 60, "h": 3600, "hr": 3600, "hrs": 3600, "hour": 3600,
          "hours": 3600, "d": 86400, "day": 86400, "days": 86400, "w": 604800, "week": 604800, "weeks": 604800}
FORMATS = ("in 20m, in 2h, 2026-12-01 09:00, tomorrow 08:00, every 2h, daily 08:30, weekdays 09:00, "
           "weekly mon 09:00, mon,wed,fri 18:00, monthly 1 09:00")


class ScheduleError(ValueError):
    pass


def _hm(text: str) -> tuple[int, int]:
    m = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", text.strip())
    if not m:
        raise ScheduleError(f"bad time {text!r}: use HH:MM")
    h, mi, ampm = int(m.group(1)), int(m.group(2) or 0), m.group(3)
    if ampm == "pm" and h < 12:
        h += 12
    if ampm == "am" and h == 12:
        h = 0
    if not (0 <= h < 24 and 0 <= mi < 60):
        raise ScheduleError(f"bad time {text!r}")
    return h, mi


def _at(day: dt.date, hm: tuple[int, int]) -> float:
    return dt.datetime(day.year, day.month, day.day, hm[0], hm[1]).timestamp()


def _interval(n: str, unit: str) -> float:
    if unit not in _UNITS:
        raise ScheduleError(f"unknown unit {unit!r}")
    secs = float(n) * _UNITS[unit]
    if secs < 60:
        raise ScheduleError("the shortest interval is one minute")
    return secs


def parse(when: str) -> dict:
    """Normalise a `when` string to a rule dict. Raises ScheduleError with the accepted formats."""
    w = " ".join(str(when).lower().replace(" at ", " ").split())
    if not w:
        raise ScheduleError(f"empty schedule; use one of: {FORMATS}")
    try:
        if m := re.fullmatch(r"in (\d+(?:\.\d+)?) ?([a-z]+)", w):
            return {"type": "once_in", "secs": _interval(m.group(1), m.group(2))}
        if m := re.fullmatch(r"(\d{4}-\d{2}-\d{2})[ t](\d{1,2}:\d{2})", w):
            d = dt.date.fromisoformat(m.group(1))
            return {"type": "once", "at": _at(d, _hm(m.group(2)))}
        if m := re.fullmatch(r"(today|tomorrow) (.+)", w):
            d = dt.date.today() + dt.timedelta(days=1 if m.group(1) == "tomorrow" else 0)
            return {"type": "once", "at": _at(d, _hm(m.group(2)))}
        if m := re.fullmatch(r"every (\d+(?:\.\d+)?) ?([a-z]+)", w):
            return {"type": "every", "secs": _interval(m.group(1), m.group(2))}
        if m := re.fullmatch(r"every (minute|hour|day|week)", w):
            return {"type": "every", "secs": _UNITS[m.group(1)]}
        if m := re.fullmatch(r"(?:daily|every day) (.+)", w):
            return {"type": "days", "days": list(range(7)), "hm": list(_hm(m.group(1)))}
        if m := re.fullmatch(r"(?:every )?weekdays? (.+)", w):
            return {"type": "days", "days": [0, 1, 2, 3, 4], "hm": list(_hm(m.group(1)))}
        if m := re.fullmatch(r"(?:every )?weekends? (.+)", w):
            return {"type": "days", "days": [5, 6], "hm": list(_hm(m.group(1)))}
        if m := re.fullmatch(r"monthly (\d{1,2}) (.+)", w):
            day = int(m.group(1))
            if not 1 <= day <= 31:
                raise ScheduleError("day of month must be 1-31")
            return {"type": "monthly", "day": day, "hm": list(_hm(m.group(2)))}
        if m := re.fullmatch(r"(?:weekly |every )?([a-z,]+) (.+)", w):
            names = [d for d in m.group(1).split(",") if d]
            if names and all(n in DAY_NAMES for n in names):
                return {"type": "days", "days": sorted({DAY_NAMES[n] for n in names}), "hm": list(_hm(m.group(2)))}
    except ValueError as exc:
        raise ScheduleError(f"{exc}; use one of: {FORMATS}") from None
    raise ScheduleError(f"don't understand {when!r}; use one of: {FORMATS}")


def next_after(rule: dict, after: float, created: float | None = None) -> float:
    """The first firing time strictly after `after` (0 = never again)."""
    kind = rule["type"]
    if kind == "once":
        return rule["at"] if rule["at"] > after else 0.0
    if kind == "once_in":
        at = (created or after) + rule["secs"]
        return at if at > after else 0.0
    if kind == "every":
        base = created or after
        n = max(1, int((after - base) // rule["secs"]) + 1)
        return base + n * rule["secs"]
    hm = tuple(rule["hm"])
    start = dt.datetime.fromtimestamp(after).date()
    if kind == "days":
        for i in range(0, 8):
            d = start + dt.timedelta(days=i)
            if d.weekday() in rule["days"] and _at(d, hm) > after:  # type: ignore[arg-type]
                return _at(d, hm)  # type: ignore[arg-type]
        return 0.0
    if kind == "monthly":
        y, mo = start.year, start.month
        for _ in range(14):
            day = min(rule["day"], calendar.monthrange(y, mo)[1])
            t = _at(dt.date(y, mo, day), hm)  # type: ignore[arg-type]
            if t > after:
                return t
            y, mo = (y + 1, 1) if mo == 12 else (y, mo + 1)
        return 0.0
    raise ScheduleError(f"unknown rule {kind}")


def describe(rule: dict) -> str:
    kind = rule["type"]
    if kind in ("once", "once_in"):
        return "once"
    if kind == "every":
        s = rule["secs"]
        for unit, n in (("week", 604800), ("day", 86400), ("hour", 3600), ("minute", 60)):
            if s % n == 0:
                k = int(s // n)
                return f"every {k} {unit}{'s' if k != 1 else ''}" if k != 1 else f"every {unit}"
    hm = f"{rule['hm'][0]:02d}:{rule['hm'][1]:02d}"
    if kind == "days":
        days = rule["days"]
        if days == list(range(7)):
            return f"daily at {hm}"
        if days == [0, 1, 2, 3, 4]:
            return f"weekdays at {hm}"
        names = [k.capitalize() for k, v in sorted(DAYS.items(), key=lambda kv: kv[1]) if v in days]
        return f"{', '.join(names)} at {hm}"
    if kind == "monthly":
        return f"monthly on day {rule['day']} at {hm}"
    return kind


@dataclass
class Schedule:
    title: str
    when: str
    action: str = "reminder"        # reminder | task | checkin
    prompt: str = ""                # task: what to do (defaults to the title)
    project: str = ""
    rule: dict = field(default_factory=dict)
    next_run: float = 0.0
    last_run: float = 0.0
    runs: int = 0
    enabled: bool = True
    source: str = "user"            # user | agent | system
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    created: float = field(default_factory=time.time)
    updated: float = field(default_factory=time.time)

    @property
    def recurring(self) -> bool:
        return self.rule.get("type") not in ("once", "once_in")


class ScheduleStore(JsonStore[Schedule]):
    def __init__(self, path: Path):
        super().__init__(path, Schedule)

    def create(self, title: str, when: str, action: str = "reminder", *, prompt: str = "", project: str = "",
               source: str = "user", now: float | None = None) -> Schedule:
        if action not in ACTIONS:
            raise ScheduleError(f"action must be one of {', '.join(ACTIONS)}")
        title = " ".join(str(title).split())[:160]
        if not title:
            raise ScheduleError("title required")
        now = time.time() if now is None else now
        rule = parse(when)
        s = Schedule(title=title, when=when.strip(), action=action, prompt=str(prompt).strip(), project=project,
                     rule=rule, source=source, created=now, updated=now)
        s.next_run = next_after(rule, now, now)
        if not s.next_run:
            raise ScheduleError("that time is already in the past")
        return self.add(s)

    def reschedule(self, s: Schedule, when: str, now: float | None = None) -> Schedule:
        now = time.time() if now is None else now
        rule = parse(when)
        nxt = next_after(rule, now, now)
        if not nxt:
            raise ScheduleError("that time is already in the past")
        return self.update(s, when=when.strip(), rule=rule, next_run=nxt, created=now, enabled=True)

    def due(self, now: float | None = None) -> list[Schedule]:
        """Schedules whose time has come. Each is advanced (or retired) before it is returned, so a crash
        while acting on it never fires it twice."""
        now = time.time() if now is None else now
        out = []
        for s in self.all():
            if not s.enabled or not s.next_run or s.next_run > now:
                continue
            nxt = next_after(s.rule, now, s.created) if s.recurring else 0.0
            self.update(s, last_run=now, runs=s.runs + 1, next_run=nxt, enabled=bool(nxt))
            out.append(s)
        return out

    def upcoming(self, limit: int = 8, project: str | None = None) -> list[Schedule]:
        items = [s for s in self.all() if s.enabled and s.next_run and (project is None or s.project in ("", project))]
        return sorted(items, key=lambda s: s.next_run)[:limit]


def fmt_time(t: float, now: float | None = None) -> str:
    if not t:
        return "never"
    now = time.time() if now is None else now
    d, today = dt.datetime.fromtimestamp(t), dt.datetime.fromtimestamp(now).date()
    if d.date() == today:
        return f"today {d:%H:%M}"
    if d.date() == today + dt.timedelta(days=1):
        return f"tomorrow {d:%H:%M}"
    if 0 < (d.date() - today).days < 7:
        return f"{d:%a %H:%M}"
    return f"{d:%Y-%m-%d %H:%M}"
