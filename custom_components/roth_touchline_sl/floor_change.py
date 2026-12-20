"""Pure floor edit validation and readback comparison. No I/O or device bindings."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from enum import StrEnum

from .const import CONF_ALLOW_FLOOR_CHANGES

_ACTIVE = {0: (), 1: ("upper",), 2: ("upper", "lower")}


def floor_changes_allowed(entry) -> bool:
    """Read the option on this Master entry only; no legacy setting opts in."""
    return entry.options.get(CONF_ALLOW_FLOOR_CHANGES) is True


@dataclass(frozen=True, slots=True)
class LimitRule:
    """Exact integer units on a common scale supplied by the binding, not guessed here."""

    minimum: int
    maximum: int
    step: int

    def accepts(self, value: int | None) -> bool:
        return (type(value) is int and self.step > 0 and self.minimum <= value <= self.maximum
                and (value - self.minimum) % self.step == 0)


@dataclass(frozen=True, slots=True)
class FloorRules:
    mapped_zones: frozenset[str]
    upper: LimitRule
    lower: LimitRule
    minimum_gap: int
    write_order: tuple[str, ...]
    allowed_modes: frozenset[int] | None = None  # Legacy synthetic planners omit the profile restriction.

    def allows_mode(self, mode: object) -> bool:
        return (type(mode) is int and mode in _ACTIVE
                and (self.allowed_modes is None or mode in self.allowed_modes))


@dataclass(frozen=True, slots=True)
class FloorSnapshot:
    mode: int | None
    upper: int | None
    lower: int | None
    sequence: int
    fresh: bool


class FloorField(StrEnum):
    MODE = 'mode'
    UPPER = 'upper'
    LOWER = 'lower'


@dataclass(frozen=True, slots=True)
class SingleFloorProposal:
    field: FloorField
    value: int


@dataclass(frozen=True, slots=True)
class FloorPairConstraint:
    sibling: LimitRule
    minimum_gap: int


@dataclass(frozen=True, slots=True)
class FloorLimitCapability:
    """One editable limit in one verified mode; the sibling is never writable."""
    mapped_zones: frozenset[str]
    allowed_modes: frozenset[int]  # Verified sensor capabilities, not edit permissions.
    field: FloorField
    mode: int
    limit: LimitRule
    evidence: str
    pair: FloorPairConstraint | None = None


@dataclass(frozen=True, slots=True)
class FloorObservationRange:
    """A readback envelope in wire tenths, not a writable range or step."""
    minimum: int
    maximum: int

    def accepts(self, value: int | None) -> bool:
        return type(value) is int and 0 <= self.minimum <= value <= self.maximum <= 65535


@dataclass(frozen=True, slots=True)
class FloorModeCapability:
    """Verified standalone transitions that do not turn on an inactive limit."""
    mapped_zones: frozenset[str]
    allowed_modes: frozenset[int]
    transitions: frozenset[tuple[int, int]]
    evidence: str
    upper: FloorObservationRange | LimitRule | None = None
    lower: FloorObservationRange | LimitRule | None = None
    minimum_gap: int | None = None
    required_source_mode: int | None = None

    @property
    def field(self) -> FloorField:
        return FloorField.MODE


SingleFloorCapability = FloorLimitCapability | FloorModeCapability
SINGLE_FLOOR_TYPES = (FloorLimitCapability, FloorModeCapability)


def single_floor_dependencies(rules: SingleFloorCapability, mode: int | None) -> tuple[str, ...]:
    if type(mode) is not int or mode not in _ACTIVE or mode not in rules.allowed_modes:
        return ()
    if isinstance(rules, FloorModeCapability):
        source = rules.required_source_mode
        if source is not None and mode != source and (source, mode) not in rules.transitions:
            return ()
        return _ACTIVE[mode]
    if (type(rules.field) is not FloorField or rules.field not in (FloorField.UPPER, FloorField.LOWER)
            or type(rules.mode) is not int or mode != rules.mode
            or rules.field.value not in _ACTIVE[mode]):
        return ()
    sibling = 'lower' if rules.field is FloorField.UPPER else 'upper'
    return (rules.field.value, sibling) if rules.pair is not None else (rules.field.value,)


def validate_single_floor_state(rules: SingleFloorCapability, state: FloorSnapshot, *, for_edit: bool = False) -> None:
    if (state.fresh is not True or type(state.mode) is not int or state.mode not in _ACTIVE
            or state.mode not in rules.allowed_modes or not rules.evidence.strip()):
        raise ValueError('missing verified single-field floor state')
    if isinstance(rules, FloorLimitCapability):
        dependencies = single_floor_dependencies(rules, state.mode)
        if not dependencies or not rules.limit.accepts(getattr(state, rules.field.value)):
            raise ValueError('invalid or inapplicable floor limit')
        pair = rules.pair
        if state.mode == 2 and pair is None:
            raise ValueError('missing verified floor limit pair rule')
        if pair is not None and (type(pair.minimum_gap) is not int or pair.minimum_gap < 0
                or not pair.sibling.accepts(getattr(state, dependencies[1]))
                or state.upper - state.lower < pair.minimum_gap):
            raise ValueError('invalid or unavailable floor limit pair')
        return
    source = rules.required_source_mode
    if source is not None and (type(source) is not int or source not in rules.allowed_modes
            or (state.mode != source and (for_edit or (source, state.mode) not in rules.transitions))):
        raise ValueError('floor mode does not match the verified starting mode')
    for field in single_floor_dependencies(rules, state.mode):
        rule = getattr(rules, field)
        if rule is None or not rule.accepts(getattr(state, field)):
            raise ValueError('missing or invalid active floor limit')
    if state.mode == 2 and (type(rules.minimum_gap) is not int or rules.minimum_gap < 0
                            or state.upper - state.lower < rules.minimum_gap):
        raise ValueError('missing or invalid active floor limit pair')


def plan_single_floor_change(rules: SingleFloorCapability, state: FloorSnapshot,
                             proposal: SingleFloorProposal) -> tuple[tuple[str, int], ...]:
    if proposal.field is not rules.field or type(proposal.value) is not int:
        raise ValueError('only the verified floor field may be supplied')
    validate_single_floor_state(rules, state, for_edit=True)
    value = proposal.value
    if isinstance(rules, FloorModeCapability) and value != state.mode:
        if ((state.mode, value) not in rules.transitions or value not in rules.allowed_modes
                or value not in _ACTIVE or not set(_ACTIVE[value]).issubset(_ACTIVE[state.mode])):
            raise ValueError('unsupported standalone floor mode transition')
    intended = replace(state, **{rules.field.value: value})
    validate_single_floor_state(rules, intended)
    return () if intended == state else ((rules.field.value, value),)


def _validate_active(state: FloorSnapshot, rules: FloorRules) -> None:
    if not rules.allows_mode(state.mode):
        raise ValueError("unknown or unsupported floor mode")
    for field in _ACTIVE[state.mode]:
        if not getattr(rules, field).accepts(getattr(state, field)):
            raise ValueError(f"invalid active {field} limit")
    if state.mode == 2 and state.upper - state.lower < rules.minimum_gap:
        raise ValueError("invalid active limit pair")


def plan_floor_change(
    zone: str, *, allowed: bool, admitted: bool, expected: FloorSnapshot, current: FloorSnapshot,
    proposed: Mapping[str, int] | None, rules: FloorRules | None,
) -> tuple[tuple[str, int], ...]:
    """Validate a draft without inventing intermediate values or reordering commands."""
    if proposed is None:  # Cancel
        return ()
    if allowed is not True or admitted is not True or rules is None or zone not in rules.mapped_zones:
        raise ValueError("floor change is not allowed or mapped")
    if current.fresh is not True or current != expected:
        raise ValueError("stale floor state")
    if (len(rules.write_order) != 3 or set(rules.write_order) != {"mode", "upper", "lower"}
            or rules.minimum_gap < 0):
        raise ValueError("missing safe transition rules")
    mode = proposed.get("mode")
    if type(mode) is not int or mode not in _ACTIVE or set(proposed) != {"mode", *_ACTIVE[mode]}:
        raise ValueError("incomplete or inapplicable proposal")
    _validate_active(current, rules)
    _validate_active(replace(current, **proposed), rules)
    # Do not use an inactive limit from the draft/current snapshot to justify
    # activating that limit before it has been established by the approved plan.
    current = replace(current, **{field: None for field in ("upper", "lower")
                                 if field not in _ACTIVE[current.mode]})
    steps = []
    for field in rules.write_order:
        if field in proposed and proposed[field] != getattr(current, field):
            value = proposed[field]
            current = replace(current, **{field: value})
            _validate_active(current, rules)
            steps.append((field, value))
    return tuple(steps)


def reconcile_floor_readback(
    proposed: Mapping[str, int], observed: FloorSnapshot | None, *, after_sequence: int,
) -> dict[str, str]:
    """Compare a fresh post-attempt observation from the same floor and generation.

    The caller must supply only newly read fields (None for a failed field),
    never cached pre-attempt values. A match is not a write acknowledgement.
    """
    if (observed is None or observed.fresh is not True or observed.sequence <= after_sequence
            or type(observed.mode) is not int or observed.mode not in _ACTIVE):
        return dict.fromkeys(proposed, "unknown")
    readable = {"mode", *_ACTIVE[observed.mode]}
    result = {}
    for field, wanted in proposed.items():
        actual = getattr(observed, field) if field in readable else None
        result[field] = "unknown" if type(actual) is not int else "matches" if actual == wanted else "differs"
    return result


@dataclass(frozen=True, slots=True)
class FloorTarget:
    master_entry_id: str
    zone: str
    generation: str


@dataclass(frozen=True, slots=True)
class ScopedFloorSnapshot:
    target: FloorTarget
    state: FloorSnapshot


@dataclass(frozen=True, slots=True)
class FloorFieldResult:
    status: str
    observed: int | None = None
    sequence: int | None = None


def simulate_floor_apply(
    *, master_entry, draft_base: ScopedFloorSnapshot, proposed: Mapping[str, int] | None,
    rules: FloorRules, is_active: Callable[[FloorTarget], bool],
    read_model: Callable[[FloorTarget], ScopedFloorSnapshot | None],
    send_model: Callable[[FloorTarget, str, int], None],
) -> dict[str, FloorFieldResult]:
    """Exercise Apply using injected model operations only; no service or device route."""
    if proposed is None:
        return {}  # Cancel does not even read the model.
    target = draft_base.target

    def permitted() -> bool:
        return (master_entry.entry_id == target.master_entry_id and is_active(target)
                and floor_changes_allowed(master_entry))

    if not permitted():
        raise PermissionError('floor change is not allowed for this Master')
    current = read_model(target)
    if current != draft_base:
        raise ValueError('stale or differently scoped floor state')
    steps = plan_floor_change(target.zone, allowed=True, admitted=True, expected=draft_base.state,
                              current=current.state, proposed=dict(proposed), rules=rules)
    result = dict.fromkeys((field for field, _ in steps), FloorFieldResult('not_sent'))
    prior = current.state
    staged = set()
    for field, value in steps:
        if not permitted():  # Read the live per-Master option at each send, not the draft's value.
            if all(item.status == 'not_sent' for item in result.values()):
                raise PermissionError('floor change is no longer allowed for this Master')
            break
        intended = replace(prior, **{field: value})
        try:
            send_model(target, field, value)
        except OSError:
            uncertain = True  # Includes a timeout. Read once; never replay or compensate.
        else:
            uncertain = False
        try:
            observed = read_model(target)
        except OSError:
            observed = None
        if (observed is None or observed.target != target or observed.state.fresh is not True
                or observed.state.sequence <= prior.sequence or type(observed.state.mode) is not int
                or observed.state.mode not in _ACTIVE or not is_active(target)):
            result[field] = FloorFieldResult('unknown')
            break

        # The synthetic model can explicitly read a newly staged inactive limit.
        # That does not make the limit active or permit a cached value to stand in.
        state = observed.state
        actual = getattr(state, field)
        if type(actual) is not int:
            result[field] = FloorFieldResult('unknown')
            break
        status = 'matches' if actual == value else 'differs'
        result[field] = FloorFieldResult(status, actual, state.sequence)
        if field != 'mode' and field not in _ACTIVE[intended.mode]:
            staged.add(field)
        checked = {'mode', *_ACTIVE[intended.mode], *staged}
        if uncertain or status != 'matches' or any(getattr(state, part) != getattr(intended, part) for part in checked):
            break
        prior = state
    return result
