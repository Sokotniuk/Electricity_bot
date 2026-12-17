"""Every region of Ukraine through the ua_outages library (ukraine-energy-monitor, MIT).

The library is async (aiohttp); the bot is not. One event loop runs in its own thread and every
call here waits for its result, so the rest of the bot stays plain synchronous code.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Sequence
from datetime import date, datetime

from ua_outages import (
    OPERATORS,
    REGIONS,
    AddressSource,
    Choice,
    DaySchedule,
    FetchError,
    Fetcher,
    Operator,
    Region,
    Resolution,
    combine_schedules,
    now_kyiv,
    operator,
    region,
)
from ua_outages.http import new_session

log = logging.getLogger(__name__)

TIMEOUT = 120
Interval = tuple[int, int]  # [start_minute, end_minute) from midnight


class OutagesError(Exception):
    """No source of the operator answered."""


def get_operator(operator_id: str) -> Operator | None:
    return operator(operator_id)


def get_region(region_id: str) -> Region | None:
    return region(region_id)


def regions() -> tuple[Region, ...]:
    return REGIONS


def operators() -> tuple[Operator, ...]:
    return OPERATORS


def region_of(op: Operator) -> Region | None:
    return region(op.region)


def to_intervals(schedule: DaySchedule, group: str) -> list[Interval] | None:
    """A group's definite outages on one day as minutes from midnight; None if unreadable."""
    if group not in schedule.groups:
        return None
    midnight = datetime.combine(schedule.day, datetime.min.time(), now_kyiv().tzinfo)
    out = []
    for o in schedule.groups[group]:
        if o.possible:
            continue
        start = max(0, round((o.start - midnight).total_seconds() / 60))
        end = min(1440, round((o.end - midnight).total_seconds() / 60))
        if end > start:
            out.append((start, end))
    return out


class Outages:
    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True, name="ua-outages").start()
        self.session = self._run(self._open())

    async def _open(self):
        return new_session()

    def _run(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(TIMEOUT)

    # ---------- schedules ----------

    def fetch(self, operator_id: str, addresses: Sequence[str] = ()) -> dict[date, DaySchedule]:
        """Schedules of an operator by day. ``addresses``: for operators that publish per address."""
        op = operator(operator_id)
        if op is None or not op.available:
            raise OutagesError(f"{operator_id}: no schedules")
        return self._run(self._fetch(op, tuple(addresses)))

    async def _fetch(self, op: Operator, addresses: tuple[str, ...]) -> dict[date, DaySchedule]:
        errors = []
        for source in op.sources:  # primary first, then fallbacks
            http = Fetcher(self.session, source.hosts)
            try:
                if isinstance(source, AddressSource):
                    parts = []
                    for address in addresses:
                        if source.valid_address(address):
                            parts.append(await source.fetch_address(http, now_kyiv(), address))
                            await asyncio.sleep(source.request_gap)
                    return combine_schedules(parts)
                return await source.fetch(http, now_kyiv())
            except FetchError as err:
                errors.append(f"{source.name}: {err}")
                log.info("%s: %s failed: %s", op.id, source.name, err)
        raise OutagesError("; ".join(errors) or f"{op.id}: no sources")

    # ---------- finding a group by address ----------

    def options(self, operator_id: str, path: Sequence[str], query: str) -> list[Choice]:
        op = operator(operator_id)
        if op is None or op.lookup is None:
            return []
        return self._run(self._options(op, list(path), query))

    async def _options(self, op: Operator, path: list[str], query: str) -> list[Choice]:
        try:
            return await op.lookup.options(Fetcher(self.session, op.lookup.hosts), path, query)
        except (FetchError, ValueError) as err:
            raise OutagesError(str(err)) from err

    def resolve(self, operator_id: str, path: Sequence[str]) -> Resolution:
        op = operator(operator_id)
        if op is None or op.lookup is None:
            raise OutagesError(f"{operator_id}: no address search")
        return self._run(self._resolve(op, list(path)))

    async def _resolve(self, op: Operator, path: list[str]) -> Resolution:
        try:
            return await op.lookup.resolve(Fetcher(self.session, op.lookup.hosts), path)
        except (FetchError, ValueError) as err:
            raise OutagesError(str(err)) from err
