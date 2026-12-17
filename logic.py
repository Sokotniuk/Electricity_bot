"""Pure schedule logic and message texts: no Telegram, no network, easy to test."""

from __future__ import annotations

import re

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

Interval = tuple[int, int]  # [start_minute, end_minute) from midnight

KYIV = ZoneInfo("Europe/Kyiv")
QUIET_FROM, QUIET_TO = 23, 7  # quiet mode: no warnings from 23:00 to 07:00


def now_kyiv() -> datetime:
    return datetime.now(KYIV)


def at(day: date, minute: int) -> datetime:
    """Kyiv wall-clock time ``minute`` minutes after midnight of ``day`` (1440 = next midnight)."""
    extra, minute = divmod(minute, 1440)
    return datetime.combine(day + timedelta(days=extra), time(minute // 60, minute % 60), KYIV)


@dataclass(frozen=True)
class Outage:
    start: datetime
    end: datetime
    #: the end is only where the known schedule stops, not a real "power back" time
    open_end: bool = False


def timeline(days: dict[date, list[Interval] | None]) -> list[Outage]:
    """Outages of several known days, joined where one runs over midnight into the next."""
    out: list[Outage] = []
    for day in sorted(days):
        for start, end in days[day] or []:
            s, e = at(day, start), at(day, end)
            if out and s <= out[-1].end:
                out[-1] = Outage(out[-1].start, max(e, out[-1].end))
            else:
                out.append(Outage(s, e))
    if out and days:
        last_known_end = at(max(days), 1440)
        if out[-1].end >= last_known_end:
            out[-1] = Outage(out[-1].start, out[-1].end, open_end=True)
    return out


@dataclass(frozen=True)
class State:
    off: bool
    #: when the state changes next, None if not within the known schedule
    change_at: datetime | None
    #: the change time is only the end of the known schedule
    uncertain: bool = False


def state(now: datetime, outages: list[Outage]) -> State:
    for o in outages:
        if o.start <= now < o.end:
            return State(True, o.end, o.open_end)
        if now < o.start:
            return State(False, o.start)
    return State(False, None)


@dataclass(frozen=True)
class Event:
    kind: str  # "off" or "on"
    at: datetime
    until: datetime | None = None  # for "off": when power is back

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.at.isoformat()}"


def due_events(now: datetime, outages: list[Outage], lead_minutes: int) -> list[Event]:
    """Changes coming within ``lead_minutes`` from now (and not already past)."""
    horizon = now + timedelta(minutes=lead_minutes)
    events = []
    for o in outages:
        if now < o.start <= horizon:
            events.append(Event("off", o.start, None if o.open_end else o.end))
        if not o.open_end and now < o.end <= horizon:
            events.append(Event("on", o.end))
    return events


def is_quiet(moment: datetime) -> bool:
    return moment.hour >= QUIET_FROM or moment.hour < QUIET_TO


#: "3.2", "черга 3-2", "очередь 3.2", "группа 19", "підчерга 1.1", "queue 4.1"
GROUP_TEXT = re.compile(
    r"^(?:(?:під)?черг[аиуі]?|груп[аиуі]|группа|группу|(?:под)?очеред[ьи]|group|queue)?\s*№?\s*"
    r"(\d{1,2}(?:\s*[.\-,/]\s*\d{1,2})?)\.?$", re.IGNORECASE)

RUSSIAN = re.compile(r"[ыэъё]|\b(?:что|где|как|когда|свет|улица|очередь|группа|город|область|дом|привет)\b", re.IGNORECASE)


def is_russian(text: str) -> bool:
    return bool(RUSSIAN.search(text)) and not re.search(r"[іїєґ]", text, re.IGNORECASE)


def valid_group(text: str, groups: tuple[str, ...]) -> str | None:
    """ "3-2", "3,2", "3.2" -> "3.2" if the operator has that group."""
    m = GROUP_TEXT.match(text.strip())
    if not m:
        return None
    text = re.sub(r"\s", "", m.group(1)).replace("-", ".").replace(",", ".").replace("/", ".")
    if text in groups:
        return text
    return text + ".1" if text + ".1" in groups else None


# ---------- texts (Ukrainian, as the bot speaks) ----------

def clock(minute: int) -> str:
    return f"{minute // 60:02d}:{minute % 60:02d}"


def duration(td: timedelta) -> str:
    minutes = max(0, round(td.total_seconds() / 60))
    h, m = divmod(minutes, 60)
    if h and m:
        return f"{h} год {m} хв"
    return f"{h} год" if h else f"{m} хв"


DAY_NAMES = {0: "сьогодні", 1: "завтра"}


def day_title(day: date, today: date) -> str:
    name = DAY_NAMES.get((day - today).days)
    return f"{name} ({day:%d.%m})" if name else f"{day:%d.%m.%Y}"


def format_day(day: date, today: date, grp: str, intervals: list[Interval] | None, label: str = "черга") -> str:
    head = f"📅 Графік на {day_title(day, today)}, {label} {grp}"
    if intervals is None:
        return f"{head}\n\nГодини для цієї групи є лише на картинці оператора: /image"
    if not intervals:
        return f"{head}\n\n✅ Відключень немає, світло весь день."
    lines = [f"🔴 {clock(s)} – {clock(e)}  ({duration(timedelta(minutes=e - s))})" for s, e in intervals]
    total = timedelta(minutes=sum(e - s for s, e in intervals))
    return f"{head}\n\n" + "\n".join(lines) + f"\n\nБез світла: {duration(total)}, зі світлом: {duration(timedelta(days=1) - total)}"


def format_state(now: datetime, st: State, grp: str, known: bool, label: str = "черга") -> str:
    if not known:
        return (f"{label.capitalize()} {grp}.\n\nГрафік на сьогодні ще не опубліковано або відключення зараз "
                "не застосовуються. Я напишу, щойно він з'явиться.")
    if st.off:
        text = f"❌ Зараз світла немає ({label} {grp})."
        if st.change_at and not st.uncertain:
            text += f"\n💡 Увімкнуть о {st.change_at:%H:%M}, через {duration(st.change_at - now)}."
        elif st.change_at:
            text += "\nЗа відомим графіком відключення триває до кінця доби."
        return text
    text = f"✅ Зараз світло є ({label} {grp})."
    if st.change_at:
        text += f"\n⚠️ Наступне відключення {when(st.change_at, now)}, через {duration(st.change_at - now)}."
    else:
        text += "\nЗа відомим графіком відключень більше немає."
    return text


def when(moment: datetime, now: datetime) -> str:
    return f"о {moment:%H:%M}" if moment.date() == now.date() else f"завтра о {moment:%H:%M}"


def format_event(ev: Event, now: datetime, grp: str, label: str = "черга") -> str:
    if ev.kind == "off":
        text = f"⚠️ Через {duration(ev.at - now)} (о {ev.at:%H:%M}) вимкнуть світло. {label.capitalize()} {grp}."
        if ev.until:
            text += f"\nЗа графіком світла не буде до {ev.until:%H:%M} ({duration(ev.until - ev.at)})."
        return text
    return f"💡 Через {duration(ev.at - now)} (о {ev.at:%H:%M}) мають увімкнути світло. {label.capitalize()} {grp}."
