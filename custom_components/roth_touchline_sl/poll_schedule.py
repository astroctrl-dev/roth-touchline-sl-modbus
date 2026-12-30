"""Select one due telemetry read from the existing entry allowlist."""
from collections.abc import Callable
from dataclasses import dataclass
from math import inf

from .const import MeasurementKind as Kind
from .floor_details import FLOOR_DETAIL_KINDS
from .master_status import MasterWord as Word
from .read_plan import ReadKey, ReadPlan

STATIC_REPEAT = 4.0
STATIC_RECOVERY = 60.0


@dataclass(frozen=True)
class Poll:
    keys: tuple[ReadKey, ...]
    interval: float | None
    static: bool = False
    identity: bool = False


def compile_polls(plan: ReadPlan, *, identity_interval: float | None,
                  legacy_sweep: float) -> tuple[Poll, ...]:
    """Order Master first reads, then zone demand, temperatures and other reads."""
    polls = []

    def master(*words, interval=None, static=False, identity=False):
        keys = tuple(("master", word) for word in words)
        if all(key in plan.offsets for key in keys):
            polls.append(Poll(keys, interval, static, identity))

    master(Word.CLOCK_DAY, Word.CLOCK_MONTH, Word.CLOCK_YEAR, Word.CLOCK_HOUR,
           Word.CLOCK_MINUTE, Word.CLOCK_SECOND, interval=60)
    master(Word.BOOT_MAJOR, Word.BOOT_MINOR, Word.BOOT_REVISION, static=True)
    master(Word.PUMP, interval=60)
    master(Word.CONFIGURED_MODE, interval=30)
    master(Word.ACTUAL_DIRECTION, interval=30)
    master(Word.QUICK_ACTION, interval=legacy_sweep)  # No new cadence assigned.
    master(Word.FW_DATE, Word.FW_TIME, static=True)
    master(Word.FW_MAJOR, Word.FW_MINOR, Word.FW_REVISION, interval=identity_interval,
           static=True, identity=True)
    master(Word.PCB, static=True)
    master(Word.SERIAL_HIGH, Word.SERIAL_LOW, interval=identity_interval, static=True, identity=True)

    zone_keys = sorted(key for key in plan.offsets if key[0] in plan.selected_zones)
    demand_words = set()
    for key in zone_keys:
        zone, kind = key
        if kind is Kind.ZONE_HEAT_DEMAND:
            word, _ = plan.demand[zone]
            if word not in demand_words:
                demand_words.add(word)
                polls.append(Poll((key,), 10))
    window_words = set()
    for key in zone_keys:
        zone, kind = key
        if kind is Kind.WINDOW_STATE and plan.window is not None:
            word, _ = plan.window[zone]
            if word not in window_words:
                window_words.add(word)
                polls.append(Poll((key,), 30))

    for kind in (Kind.ROOM_MEASURED, Kind.FLOOR_MEASURED, Kind.ROOM_TARGET, Kind.ROOM_HUMIDITY):
        interval = 30 if kind in (Kind.ROOM_MEASURED, Kind.FLOOR_MEASURED) else 60
        polls.extend(Poll((key,), interval) for key in zone_keys if key[1] is kind)
    polls.extend(Poll((key,), 300) for key in zone_keys
                 if key[1] in (Kind.ROOM_RF_SIGNAL, Kind.ROOM_BATTERY))
    polls.extend(Poll((key,), 300) for key in zone_keys if key[1] in FLOOR_DETAIL_KINDS)

    for slot, words in sorted(plan.extensions.items()):
        for word, interval in ((words.rf, 300), (words.configured, 30),
                               (words.actual, 30), (words.pump, 60)):
            key = (f"8ch:{slot}", word)
            if key in plan.offsets:
                polls.append(Poll((key,), interval))
    return tuple(polls)


def extension_poll_is_eligible(poll: Poll, extensions, fresh_slots) -> bool:
    """Permit only RF confirmation probes before a slot has confirmed."""
    zone, kind = poll.keys[0]
    if not zone.startswith("8ch:"):
        return False
    slot = int(zone[4:])
    registers = extensions.get(slot)
    return registers is not None and (kind == registers.rf or slot in fresh_slots)


class PollSchedule:
    """Track first attempts, one static follow-up, and one deadline per poll."""

    def __init__(self, polls: tuple[Poll, ...]) -> None:
        self._first = dict.fromkeys(polls)
        self._unsent_static = {poll for poll in polls if poll.static}
        self._repeat: dict[Poll, float] = {}
        self._next: dict[Poll, tuple[float, bool]] = {}
        self._zone_started = False

    def select(self, now: float, eligible: Callable[[Poll], bool],
               recurring: Callable[[Poll], bool]) -> tuple[Poll | None, float]:
        """Return the next poll or the deadline for the next wake."""
        first = next((poll for poll in self._first if eligible(poll)), None)
        if first is not None and (first.keys[0][0] == "master" or not self._zone_started):
            return first, now
        repeat = min(self._repeat, key=self._repeat.__getitem__, default=None)
        if repeat is not None and self._repeat[repeat] <= now:
            return repeat, now
        if first is not None:
            return first, now
        # A pending first read may still be waiting for admission. Do not let
        # that gate hold up static repeats or other eligible recurring work.
        deadline = self._repeat[repeat] if repeat is not None else inf
        due = min(((when, poll) for poll, (when, recovering) in self._next.items()
                   if eligible(poll) and (recovering or recurring(poll))),
                  key=lambda item: item[0], default=None)
        if due is not None:
            when, poll = due
            if when <= now:
                return poll, now
            deadline = min(deadline, when)
        return None, deadline

    def needs_send_time(self, poll: Poll) -> bool:
        return poll in self._unsent_static

    def complete(self, poll: Poll, now: float, *, first_send: float | None = None,
                 resolved: bool = False) -> None:
        if poll in self._first:
            del self._first[poll]
            if poll.keys[0][0] != "master":
                self._zone_started = True
        self._repeat.pop(poll, None)
        self._next.pop(poll, None)
        if poll in self._unsent_static and first_send is not None:
            self._unsent_static.remove(poll)
            self._repeat[poll] = first_send + STATIC_REPEAT
            return
        if poll.static and not resolved:
            # Unresolved fields share the regular due order, so repeated
            # failure cannot crowd out a zone's already-due request.
            delay = min(poll.interval, STATIC_RECOVERY) if poll.interval is not None else STATIC_RECOVERY
            self._next[poll] = now + delay, True
        elif poll.interval is not None:
            # Missed intervals are not enqueued.
            self._next[poll] = now + poll.interval, False
