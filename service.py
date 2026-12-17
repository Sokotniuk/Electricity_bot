"""What the bot does on its own: refreshing schedules of every operator in use, sending warnings."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from datetime import date, datetime, timedelta

import logic
from outages import Interval, Outages, OutagesError, get_operator, to_intervals
from storage import Storage, User

log = logging.getLogger(__name__)

Send = Callable[[int, str], None]


def label(user: User) -> str:
    op = get_operator(user.operator) if user.operator else None
    return op.group_label if op else "черга"


class Service:
    def __init__(self, storage: Storage, outages: Outages, send: Send,
                 now: Callable[[], datetime] = logic.now_kyiv, clock: Callable[[], float] = time.monotonic):
        self.storage, self.outages, self.send, self.now, self.clock = storage, outages, send, now, clock
        self._last_fetch: dict[str, float] = {}

    # ---------- reading ----------

    def days_for(self, user: User, today: date) -> dict[date, list[Interval] | None]:
        days = {}
        for day in (today, today + timedelta(days=1)):
            schedule = self.storage.schedule(user.operator, day)
            if user.grp in schedule:
                days[day] = schedule[user.grp]
        return days

    def timeline(self, user: User, today: date) -> list[logic.Outage]:
        known = {}
        for day, intervals in sorted(self.days_for(user, today).items()):
            if intervals is None:  # hours unreadable: the timeline stops before that day
                break
            known[day] = intervals
        return logic.timeline(known)

    def where(self, user: User) -> str:
        op = get_operator(user.operator)
        parts = [op.name if op else user.operator]
        if user.address_label:
            parts.append(user.address_label)
        return " · ".join(parts)

    def status_text(self, user: User) -> str:
        now = self.now()
        op = get_operator(user.operator)
        known = bool(self.days_for(user, now.date()))
        text = logic.format_state(now, logic.state(now, self.timeline(user, now.date())), user.grp, known, label(user))
        if not known and op and op.note:
            text += f"\n\nℹ️ {op.note}"
        return f"📍 {self.where(user)}\n\n{text}"

    def day_text(self, user: User, offset: int) -> str:
        today = self.now().date()
        day = today + timedelta(days=offset)
        schedule = self.storage.schedule(user.operator, day)
        if user.grp not in schedule:
            return f"📅 Графік на {logic.day_title(day, today)} ще не опубліковано. Я надішлю його, щойно він з'явиться."
        return logic.format_day(day, today, user.grp, schedule[user.grp], label(user))

    # ---------- refreshing ----------

    def due(self, operator_id: str, force: bool) -> bool:
        op = get_operator(operator_id)
        if op is None or not op.available:
            return False
        last = self._last_fetch.get(operator_id)
        return force or last is None or self.clock() - last >= max(op.poll_interval, 300)

    def refresh(self, force: bool = False, only: str | None = None) -> str:
        report = []
        for operator_id, addresses in self.storage.operators_in_use().items():
            if only and operator_id != only:
                continue
            if not self.due(operator_id, force):
                continue
            self._last_fetch[operator_id] = self.clock()
            try:
                days = self.outages.fetch(operator_id, sorted(addresses))
            except OutagesError as err:
                log.warning("%s: %s", operator_id, err)
                report.append(f"{operator_id}: помилка ({err})"[:200])
                continue
            except Exception:
                log.exception("%s: fetch crashed", operator_id)
                report.append(f"{operator_id}: помилка")
                continue
            changed = self._store(operator_id, days)
            report.append(f"{operator_id}: {changed or 'без змін'}")
        today = self.now().date()
        self.storage.forget_before(today - timedelta(days=1))
        return "; ".join(report) or "немає підписок"

    def _store(self, operator_id: str, days: dict) -> str:
        today = self.now().date()
        first_run = self.storage.meta(f"init:{operator_id}") is None
        notes = []
        for day, schedule in sorted(days.items()):
            if not today <= day <= today + timedelta(days=1):
                continue
            groups = {g: to_intervals(schedule, g) for g in schedule.mentioned_groups()}
            old = self.storage.schedule(operator_id, day)
            merged = {**old, **groups}  # a group missing from this fetch keeps its last known hours
            if merged == old:
                continue
            self.storage.save_schedule(operator_id, day, merged, schedule.image_url)
            notes.append(f"{day:%d.%m} {'новий' if not old else 'змінено'}")
            if first_run:
                continue
            if not old:
                self._announce(operator_id, day, merged, None, "🆕 Опубліковано графік")
            else:
                changed = {g for g in merged if merged.get(g) != old.get(g)}
                self._announce(operator_id, day, merged, changed, "🔄 Графік змінився")
        self.storage.set_meta(f"init:{operator_id}", "1")
        return ", ".join(notes)

    def _announce(self, operator_id: str, day: date, groups: dict, only: set[str] | None, title: str) -> None:
        today = self.now().date()
        for user in self.storage.users(operator=operator_id):
            if not user.notify_new or user.grp not in groups or (only is not None and user.grp not in only):
                continue
            self.send(user.user_id, f"{title}!\n\n" + logic.format_day(day, today, user.grp, groups[user.grp], label(user)))

    # ---------- warnings ----------

    def tick(self) -> int:
        now = self.now()
        timelines: dict[tuple[str, str], list[logic.Outage]] = {}
        sent = 0
        for user in self.storage.users():
            if not (user.warn_off or user.warn_on):
                continue
            key = (user.operator, user.grp)
            if key not in timelines:
                timelines[key] = self.timeline(user, now.date())
            for ev in logic.due_events(now, timelines[key], user.lead):
                if (ev.kind == "off" and not user.warn_off) or (ev.kind == "on" and not user.warn_on):
                    continue
                if user.quiet and logic.is_quiet(ev.at):
                    continue
                if self.storage.mark_sent(user.user_id, ev.key, ev.at.date()):
                    self.send(user.user_id, logic.format_event(ev, now, user.grp, label(user)))
                    sent += 1
        return sent
