from detectmatelibrary.bases.base_detectors import TrackerDetector, TrackerDetectorConfig
from detectmatelibrary.common._config import AutoConfigParams
from detectmatelibrary.common._config._compile import get_configured_variables
from detectmatelibrary.common._config._formats import EventsConfig
from detectmatelibrary.schemas import ParserSchema, DetectorSchema
from detectmatelibrary.tools.logging import logger
from detectmatelibrary.utils.time_format_handler import TimeFormatHandler

from abc import ABC, abstractmethod
from collections import OrderedDict, defaultdict, deque
from enum import Enum
from functools import lru_cache
from itertools import chain
from statistics import median
from typing import (
    Any, Callable, Deque, Dict, Generic, Iterable, Iterator, List, Optional, Set, Tuple, TypeVar
)
import json
import math
import random

from pydantic import Field, model_validator
from typing_extensions import override

# An event is a log's eventID, followed by (name, value) pairs of its configured variables.
Event = Tuple[Any, ...]
# A saved rule: max_observations, min_eval_true and the max_dtime it was learned with.
StoredRule = Tuple[int, int, float]
StoredRules = Dict[Tuple[bool, Event, Event], List[StoredRule]]

HIT, MISS = 1, 0

# The settings the configure phase picks while they are None, and their values without it.
PICKED_SETTINGS = ("max_dtime", "max_observations", "dtime_discard")
DEFAULT_MAX_DTIME = 5.0
DEFAULT_MAX_OBSERVATIONS = 500
DEFAULT_DTIME_DISCARD = 180.0
# The fewest observations the configure phase picks: fewer would make rules out of a few hits.
MIN_OBSERVATIONS = 10
# An event that follows another in at least this share of the cases belongs to it.
FOLLOW_SHARE = 0.9
# A follower that would come within the delay this often anyway, at its own rate, does not count:
# 0.2 allows delays up to about a fifth of the average time between two of them.
CHANCE_SHARE = 0.2
# The picked max_dtime holds this share of the delays of the events that belong together.
FOLLOW_QUANTILE = 0.999
# A hypothesis made half-way through the training still has this share left to become a rule.
TRAINING_SHARE = 0.5
# The picked dtime_discard is this many times the longest pause of a frequent event.
DISCARD_PAUSES = 2.0


def _probability_of_misses(misses: int, observations: int, p0: float) -> float:
    """Probability of exactly `misses` misses in `observations` tries.

    Each try is a hit with probability p0.
    """
    hits = observations - misses
    miss_rate = 1 - p0
    return math.comb(observations, misses) * miss_rate ** misses * p0 ** hits


@lru_cache(maxsize=1024)
def min_eval_true(max_observations: int, p0: float, alpha: float) -> int:
    """Fewest hits out of max_observations that pass the binomial test.

    A pair that holds with probability p0 gets at least this many hits
    with probability above 1 - alpha, for alpha above 0.
    """
    total = 0.0
    for misses in range(max_observations + 1):
        total += _probability_of_misses(misses, max_observations, p0)
        if total > 1 - alpha:
            return max_observations - misses
    return max_observations


def _event(value: List[Any]) -> Event:
    """An event read back from JSON, where its tuples became lists."""
    return tuple(tuple(part) if isinstance(part, list) else part for part in value)


def _describe(event: Event) -> str:
    """``EventID 3``, or ``EventID 3 (user=alice)`` with variables."""
    variables = ", ".join(f"{name}={value}" for name, value in event[1:])
    return f"EventID {event[0]}" + (f" ({variables})" if variables else "")


def _has_events(events: EventsConfig | Dict[str, Any]) -> bool:
    if isinstance(events, EventsConfig):
        return bool(events.events)
    return bool(events)


def _stored_rules(keys: Iterable[Any]) -> StoredRules:
    """The saved rules of each pair; a federation can save a pair twice."""
    stored: StoredRules = {}
    for key in sorted(str(key) for key in keys):
        direction, trigger, implied, max_observations, threshold, max_dtime = json.loads(key)
        pair = (direction == "forward", _event(trigger), _event(implied))
        stored.setdefault(pair, []).append((max_observations, threshold, max_dtime))
    return stored


def _longer_window(stored: StoredRules, max_dtime: float) -> Optional[float]:
    """The longest max_dtime the saved rules were learned with, if it is longer
    than max_dtime."""
    longest = max((window for _, _, window in chain.from_iterable(stored.values())), default=0.0)
    return longest if longest > max_dtime else None


class PairStatus(Enum):
    NOTDECIDED = 0
    STABLE = 1
    UNSTABLE = 2


class Pair(ABC):
    """Two events that belong together, like a login and its session.

    Forward: `implied` follows each `trigger` within max_dtime seconds.
    Backward: `implied` precedes each `trigger` within max_dtime seconds.

    A stamp is the time of a log that waits for its partner. `stamps`
    keeps them oldest first; a stamp whose partner came is None until it
    leaves the queue.
    """

    def __init__(
        self, forward: bool, trigger: Event, implied: Event, max_observations: int, min_eval_true: int
    ) -> None:
        self.forward = forward
        self.trigger = trigger
        self.implied = implied
        self.max_observations = max_observations
        self.min_eval_true = min_eval_true
        self.stamps: Deque[Optional[int]] = deque()

    @property
    @abstractmethod
    def active(self) -> bool:
        """Whether new logs stamp and resolve the pair."""

    @property
    def direction(self) -> str:
        return "forward" if self.forward else "back"

    def allowed_misses(self) -> int:
        return self.max_observations - self.min_eval_true

    def oldest_stamp_waits(self, window_start: float) -> bool:
        """The oldest stamp is still open and inside the window."""
        oldest = self.stamps[0] if self.stamps else None
        return oldest is not None and oldest >= window_start

    def resolve_oldest_stamp(self, window_start: float) -> bool:
        """Close the oldest open stamp if it is inside the window."""
        for index, stamp in enumerate(self.stamps):
            if stamp is None:
                continue
            if stamp < window_start:
                return False
            self.stamps[index] = None
            return True
        return False


class Rule(Pair):
    """A pair learned in training and checked on every log.

    It is broken when its recent checks miss more often than allowed.
    """

    def __init__(
        self, forward: bool, trigger: Event, implied: Event, max_observations: int, min_eval_true: int
    ) -> None:
        super().__init__(forward, trigger, implied, max_observations, min_eval_true)
        self.results: Deque[int] = deque(maxlen=max_observations)
        self.waiting = False

    @property
    def active(self) -> bool:
        return not self.waiting

    def is_broken(self) -> bool:
        misses = len(self.results) - sum(self.results)
        return misses > self.allowed_misses()

    def counts(self) -> str:
        hits = sum(self.results)
        return f"expected {self.min_eval_true}/{self.max_observations}, observed {hits}/{len(self.results)}"


class Hypothesis(Pair):
    """A pair seen once, observed until it is stable or unstable."""

    def __init__(
        self,
        forward: bool,
        trigger: Event,
        implied: Event,
        max_observations: int,
        min_eval_true: int,
        time: int,
    ) -> None:
        super().__init__(forward, trigger, implied, max_observations, min_eval_true)
        self.hits = 1
        self.observations = 1
        self.last_observed = time
        self.pair_status = PairStatus.NOTDECIDED
        self.listed = True

    @property
    def active(self) -> bool:
        return self.pair_status is PairStatus.NOTDECIDED

    def observations_done(self) -> bool:
        return self.observations >= self.max_observations

    def is_stable(self) -> bool:
        return self.hits >= self.min_eval_true

    def is_unstable(self) -> bool:
        return self.observations - self.hits > self.allowed_misses()

    def observe(self, result: int, time: int) -> PairStatus:
        """Count one observation and return the status."""
        self.last_observed = time

        if not self.observations_done():
            self.observations += 1
            self.hits += result

            if self.is_stable():
                self.pair_status = PairStatus.STABLE
            elif self.is_unstable():
                self.pair_status = PairStatus.UNSTABLE
            else:
                self.pair_status = PairStatus.NOTDECIDED

        return self.pair_status

    def to_rule(self, p0: float, alpha: float) -> Rule:
        """The rule made from this hypothesis.

        It allows the misses of the binomial test with p0, or with the
        hit rate of the training if that is lower.
        """
        hit_rate = min(self.hits / self.observations, p0)
        threshold = min_eval_true(self.max_observations, hit_rate, alpha)
        return Rule(self.forward, self.trigger, self.implied, self.max_observations, threshold)


P = TypeVar("P", bound=Pair)


class PairIndex(Generic[P]):
    """The pairs of one direction, by trigger and by implied event."""

    def __init__(self) -> None:
        self.by_trigger: Dict[Event, List[P]] = {}
        self.by_implied: Dict[Event, List[P]] = {}

    def add(self, pair: P) -> None:
        self.by_trigger.setdefault(pair.trigger, []).append(pair)
        self.by_implied.setdefault(pair.implied, []).append(pair)

    def remove(self, pair: P) -> None:
        self._unindex(self.by_trigger, pair.trigger, pair)
        self._unindex(self.by_implied, pair.implied, pair)

    def has(self, trigger: Event, implied: Event) -> bool:
        return any(pair.implied == implied for pair in self.by_trigger.get(trigger, ()))

    def __iter__(self) -> Iterator[P]:
        return (pair for pairs in self.by_trigger.values() for pair in pairs)

    def _unindex(self, index: Dict[Event, List[P]], event: Event, pair: P) -> None:
        index[event].remove(pair)
        if not index[event]:
            del index[event]


class Pairs(PairIndex[P]):
    """The pairs of one direction and the stamps they wait on."""

    def __init__(self, forward: bool) -> None:
        super().__init__()
        self.forward = forward
        self.stamped_by = self.by_trigger if forward else self.by_implied
        self.resolved_by = self.by_implied if forward else self.by_trigger
        self.queue: Deque[P] = deque()

    def watch(
        self, event: Event, time: int, max_dtime: float, on_result: Callable[[P, int, int], None]
    ) -> None:
        """Update the pairs with one log: stamp, expire and resolve."""
        window_start = time - max_dtime

        self._stamp(event, time)
        self._expire(window_start, time, on_result)
        self._resolve(event, window_start, time, on_result)

    def _stamp(self, event: Event, time: int) -> None:
        """Stamp the pairs that this event starts."""
        for pair in self.stamped_by.get(event, ()):
            if pair.active:
                pair.stamps.append(time)
                self.queue.append(pair)

    def _expire(self, window_start: float, time: int, on_result: Callable[[P, int, int], None]) -> None:
        """Drop the stamps that ran out; in a forward pair each is a miss."""
        while self._oldest_stamp_is_over(window_start):
            pair = self.queue.popleft()
            expired = pair.stamps.popleft() if pair.stamps else None
            if expired is not None and self.forward:
                on_result(pair, MISS, time)

    def _resolve(
        self, event: Event, window_start: float, time: int, on_result: Callable[[P, int, int], None]
    ) -> None:
        """Close the oldest recent stamp of each pair that this event ends.

        A backward pair without one misses at once.
        """
        for pair in list(self.resolved_by.get(event, ())):
            if not pair.active:
                continue
            if pair.resolve_oldest_stamp(window_start):
                on_result(pair, HIT, time)
            elif not self.forward:
                on_result(pair, MISS, time)

    def _oldest_stamp_is_over(self, window_start: float) -> bool:
        return bool(self.queue) and not self.queue[0].oldest_stamp_waits(window_start)


class Rules:
    """The learned rules of both directions.

    A rule learned from a log is checked from the next log on.
    """

    def __init__(self) -> None:
        self.forward_rules: Pairs[Rule] = Pairs(True)
        self.backward_rules: Pairs[Rule] = Pairs(False)
        self._waiting: List[Rule] = []
        self._broken: List[Tuple[Rule, str]] = []

    def load(self, stored: StoredRules) -> None:
        """Replace the rules with the stored ones, with empty windows.

        A pair saved twice keeps the rule that allows more misses.
        """
        self.forward_rules = Pairs(True)
        self.backward_rules = Pairs(False)
        for (forward, trigger, implied), saved in stored.items():
            rules = [
                Rule(forward, trigger, implied, max_observations, threshold)
                for max_observations, threshold, _ in saved
            ]
            self._of(forward).add(max(rules, key=Rule.allowed_misses))
        self._waiting = []

    def add(self, rule: Rule) -> None:
        rule.waiting = True
        self._waiting.append(rule)
        self._of(rule.forward).add(rule)

    def has(self, forward: bool, trigger: Event, implied: Event) -> bool:
        return self._of(forward).has(trigger, implied)

    def release(self) -> None:
        for rule in self._waiting:
            rule.waiting = False
        self._waiting = []

    def check(self, event: Event, time: int, max_dtime: float) -> List[Tuple[Rule, str]]:
        """Check the rules with one log and return the broken ones."""
        self._broken = []
        self.forward_rules.watch(event, time, max_dtime, self._check_rule)
        self.backward_rules.watch(event, time, max_dtime, self._check_rule)
        return self._broken

    def _check_rule(self, rule: Rule, result: int, time: int) -> None:
        rule.results.append(result)
        if result == MISS and rule.is_broken():
            self._broken.append((rule, rule.counts()))
            rule.results.clear()

    def __iter__(self) -> Iterator[Rule]:
        return chain(self.forward_rules, self.backward_rules)

    def _of(self, forward: bool) -> Pairs[Rule]:
        return self.forward_rules if forward else self.backward_rules


class CorrelationAutoConfigParams(AutoConfigParams):
    """Configure-phase input: how far apart the two events of a pair may be."""

    max_dtime_limit: float = Field(
        default=60.0,
        ge=1,
        description="Longest max_dtime the configure phase picks, in seconds of log time.",
    )


class EventCorrelationDetectorConfig(TrackerDetectorConfig):
    method_type: str = Field(
        default="event_correlation_detector", description="Indicates what type of method it is."
    )
    max_dtime: float | None = Field(
        default=None,
        ge=0.01,
        description=(
            "Seconds of log time within which the second event of a pair must follow "
            "(or precede) the first. None: the configure phase picks it; without one, 5."
        ),
    )
    max_hypotheses: int = Field(
        default=1000,
        ge=1,
        description=(
            "No new hypotheses are made while this many are open; checked once per log, "
            "so one log can add up to candidates_size more."
        ),
    )
    generation_prob: float = Field(
        default=1.0,
        ge=0,
        le=1,
        description="Probability that a log is kept as a candidate to pair later logs with.",
    )
    generation_factor: float = Field(
        default=1.0,
        ge=0,
        le=1,
        description="Probability that a log is paired with all current candidates into new hypotheses.",
    )
    candidates_size: int = Field(default=10, ge=1, description="Candidates kept at most.")
    max_observations: int | None = Field(
        default=None,
        ge=2,
        le=1000,
        description=(
            "Observations a hypothesis is tested on before it becomes a rule or is dropped, "
            "and the number of recent checks a rule is judged on. At least 2 and at most 1000; "
            "larger values can overflow the binomial test. None: the configure phase picks it; "
            "without one, 500."
        ),
    )
    p0: float = Field(
        default=0.9,
        ge=0,
        le=1,
        description="Share of observations in which a true pair is expected to hold (binomial test).",
    )
    alpha: float = Field(default=0.05, ge=0, le=1, description="Significance level of the binomial test.")
    eval_dtime: float = Field(
        default=120.0,
        ge=0.01,
        description="Seconds of log time between the rounds that drop hypotheses no longer observed.",
    )
    dtime_discard: float | None = Field(
        default=None,
        ge=0.01,
        description=(
            "Seconds of log time without observations after which a hypothesis is dropped. "
            "Must be >= eval_dtime. None: the configure phase picks it; without one, 180, "
            "or eval_dtime if that is longer."
        ),
    )
    seed: int = Field(
        default=0,
        description="Seed for the random hypothesis generation; the same seed and input give the same rules.",
    )

    auto_config_params: CorrelationAutoConfigParams = CorrelationAutoConfigParams()

    @model_validator(mode="after")
    def _validate_discard_time(self) -> "EventCorrelationDetectorConfig":
        if self.dtime_discard is not None and self.dtime_discard < self.eval_dtime:
            raise ValueError("dtime_discard must be >= eval_dtime")
        return self


class Hypotheses:
    """The hypotheses that are still observed, in both directions."""

    def __init__(self, config: EventCorrelationDetectorConfig) -> None:
        self.forward_hypotheses: Pairs[Hypothesis] = Pairs(True)
        self.backward_hypotheses: Pairs[Hypothesis] = Pairs(False)
        self.max_observations = config.max_observations or DEFAULT_MAX_OBSERVATIONS
        self.min_eval_true = min_eval_true(self.max_observations, config.p0, config.alpha)
        self.eval_dtime = config.eval_dtime
        self.dtime_discard = config.dtime_discard or max(DEFAULT_DTIME_DISCARD, config.eval_dtime)
        self.open = 0
        self._last_discard = -1.0

    def watch(
        self, event: Event, time: int, max_dtime: float, on_result: Callable[[Hypothesis, int, int], None]
    ) -> None:
        self.forward_hypotheses.watch(event, time, max_dtime, on_result)
        self.backward_hypotheses.watch(event, time, max_dtime, on_result)

    def has(self, forward: bool, trigger: Event, implied: Event) -> bool:
        return self._of(forward).has(trigger, implied)

    def add(self, forward: bool, trigger: Event, implied: Event, time: int) -> None:
        hypothesis = Hypothesis(forward, trigger, implied, self.max_observations, self.min_eval_true, time)
        self._of(forward).add(hypothesis)
        self.open += 1

    def drop(self, hypothesis: Hypothesis) -> None:
        """Stop observing a hypothesis, unless it is dropped already."""
        if not hypothesis.listed:
            return
        self.open -= 1
        self._of(hypothesis.forward).remove(hypothesis)
        hypothesis.listed = False

    def discard_idle(self, time: int, last_seen: Dict[Event, int]) -> None:
        """Drop the idle hypotheses, at most once every eval_dtime."""
        if time < self._last_discard + self.eval_dtime:
            return
        self._last_discard = time

        for hypothesis in self._idle(time - self.dtime_discard, last_seen):
            self.drop(hypothesis)

    def _idle(self, since: float, last_seen: Dict[Event, int]) -> List[Hypothesis]:
        """The active hypotheses that saw nothing since `since`.

        Forward: not observed. Backward: their trigger was not seen.
        """
        forward = [h for h in self.forward_hypotheses if h.active and h.last_observed < since]
        backward = [h for h in self.backward_hypotheses if h.active and last_seen[h.trigger] < since]
        return forward + backward

    def _of(self, forward: bool) -> Pairs[Hypothesis]:
        return self.forward_hypotheses if forward else self.backward_hypotheses


class HypothesisGenerator:
    """Pairs each log with recent logs into new hypotheses."""

    def __init__(self, config: EventCorrelationDetectorConfig, hypotheses: Hypotheses, rules: Rules) -> None:
        self.max_hypotheses = config.max_hypotheses
        self.generation_prob = config.generation_prob
        self.generation_factor = config.generation_factor
        self.candidates_size = config.candidates_size
        self._hypotheses = hypotheses
        self._rules = rules
        self._random = random.Random(config.seed)  # nosec B311
        self._candidates: Deque[Tuple[Event, int]] = deque()

    def generate(self, event: Event, time: int) -> None:
        """Pair the log with the candidates in one random direction."""
        if not self._candidates or not self._pairs_this_log():
            return
        forward = self._random.randint(0, 1) == 1
        if self._hypotheses.open >= self.max_hypotheses:
            return

        for candidate, _ in self._candidates:
            trigger, implied = (candidate, event) if forward else (event, candidate)
            if self._is_new(forward, trigger, implied):
                self._hypotheses.add(forward, trigger, implied, time)

    def remember(self, event: Event, time: int, max_dtime: float) -> None:
        """Keep the log until one comes more than max_dtime later."""
        while self._oldest_is_outdated(time - max_dtime):
            self._candidates.popleft()

        if self._is_candidate():
            self._candidates.append((event, time))

    def _pairs_this_log(self) -> bool:
        return self._random.uniform(0.0, 1.0) < self.generation_factor

    def _is_new(self, forward: bool, trigger: Event, implied: Event) -> bool:
        if trigger == implied:
            return False
        known = self._hypotheses.has(forward, trigger, implied) or self._rules.has(forward, trigger, implied)
        return not known

    def _oldest_is_outdated(self, window_start: float) -> bool:
        return bool(self._candidates) and self._candidates[0][1] < window_start

    def _is_candidate(self) -> bool:
        draw = self._random.uniform(0.0, 1.0)
        return len(self._candidates) < self.candidates_size and draw < self.generation_prob


class HypothesisManager:
    """Learns rules from hypotheses and checks the rules."""

    def __init__(self, config: EventCorrelationDetectorConfig) -> None:
        self.max_dtime = config.max_dtime or DEFAULT_MAX_DTIME
        self.p0 = config.p0
        self.alpha = config.alpha
        self._hypotheses = Hypotheses(config)
        self._rules = Rules()
        self._generator = HypothesisGenerator(config, self._hypotheses, self._rules)
        self._last_seen: Dict[Event, int] = {}
        self._learned: List[Rule] = []

    def learn(self, event: Event, time: int) -> List[Rule]:
        """Learn from one log and return the rules learned from it."""
        self._rules.release()
        self._learned = []
        self._last_seen[event] = time

        self._hypotheses.watch(event, time, self.max_dtime, self._observe)

        self._generator.generate(event, time)
        self._hypotheses.discard_idle(time, self._last_seen)

        self._generator.remember(event, time, self.max_dtime)

        return self._learned

    def check(self, event: Event, time: int, learned_from_it: bool) -> List[Tuple[Rule, str]]:
        """Check the rules with one log, but not those learned from it."""
        if not learned_from_it:
            self._rules.release()
        broken = self._rules.check(event, time, self.max_dtime)
        self._rules.release()
        return broken

    def load(self, stored: StoredRules) -> None:
        """Replace the rules with the stored ones."""
        self._rules.load(stored)

    def rules(self) -> Iterator[Rule]:
        return iter(self._rules)

    def _observe(self, hypothesis: Hypothesis, result: int, time: int) -> None:
        status = hypothesis.observe(result, time)

        if result == HIT and status is PairStatus.STABLE:
            self._learn_rule(hypothesis)
        elif status is not PairStatus.NOTDECIDED:
            self._hypotheses.drop(hypothesis)

    def _learn_rule(self, hypothesis: Hypothesis) -> None:
        rule = hypothesis.to_rule(self.p0, self.alpha)
        hypothesis.stamps.clear()
        self._hypotheses.drop(hypothesis)

        if not self._rules.has(rule.forward, rule.trigger, rule.implied):
            self._rules.add(rule)
            self._learned.append(rule)


class EventReader:
    """Reads the event and the log time of a parsed log."""

    def __init__(
        self, name: str, config: EventCorrelationDetectorConfig, handler: TimeFormatHandler
    ) -> None:
        self.name = name
        self.config = config
        self.handler = handler
        self._warned = False

    def read(self, input_: ParserSchema) -> Optional[Tuple[Event, int]]:
        """The event and the log time in seconds, or None to skip the log."""
        log_time = int(self.handler.parse_timestamp(input_["headerVariables"].get("Time", "")))
        if log_time <= 0:
            self._warn_no_time()
            return None

        events = self.config.events
        if not _has_events(events):
            return (input_["eventID"],), log_time
        if input_["eventID"] not in events:
            return None

        variables = get_configured_variables(input_, events)
        return (input_["eventID"], *variables.items()), log_time

    def _warn_no_time(self) -> None:
        if self._warned:
            return
        self._warned = True
        logger.warning(
            f"[{self.name}] skipped a log without a readable Time. This detector "
            "measures log time; check that the parser's log_format captures <Time> with its date."
        )


class FollowUps:
    """Delays in seconds between events, up to limit.

    Forward: from an event until each other event first follows it.
    Backward: from the last time each other event came until this event.
    """

    def __init__(self, limit: float) -> None:
        self.limit = limit
        self.forward: Dict[Tuple[Event, Event], List[int]] = defaultdict(list)
        self.backward: Dict[Tuple[Event, Event], List[int]] = defaultdict(list)
        self._recent: "OrderedDict[Event, int]" = OrderedDict()
        self._followed: Dict[Event, Set[Event]] = {}

    def add(self, event: Event, time: int) -> None:
        self._forget_before(time - self.limit)
        self._add_backward(event, time)
        self._recent.pop(event, None)
        self._add_forward(event, time)

        self._recent[event] = time
        self._followed[event] = set()

    def _add_forward(self, event: Event, time: int) -> None:
        """The event follows each recent event that it did not follow yet."""
        for trigger, seen in self._recent.items():
            if event not in self._followed[trigger]:
                self._followed[trigger].add(event)
                self.forward[(trigger, event)].append(time - seen)

    def _add_backward(self, event: Event, time: int) -> None:
        """The events since the event came last precede it."""
        for implied, seen in reversed(self._recent.items()):
            if implied == event:
                break
            self.backward[(event, implied)].append(time - seen)

    def _forget_before(self, oldest: float) -> None:
        while self._earliest_is_before(oldest):
            event, _ = self._recent.popitem(last=False)
            del self._followed[event]

    def _earliest_is_before(self, oldest: float) -> bool:
        return bool(self._recent) and next(iter(self._recent.values())) < oldest


class EventTiming:
    """How often the events of the configure logs come, how long they pause,
    and which events follow them."""

    def __init__(self, limit: float) -> None:
        self.logs = 0
        self.counts: Dict[Event, int] = defaultdict(int)
        self.pauses: Dict[Event, List[int]] = defaultdict(list)
        self.follow_ups = FollowUps(limit)
        self._last_time: Dict[Event, int] = {}
        self._first, self._latest = math.inf, -math.inf

    def add(self, parsed: Optional[Tuple[Event, int]]) -> None:
        """Count a configure log; one without event and time only as a log."""
        self.logs += 1
        if parsed is not None:
            self._add_event(*parsed)

    def typical_count(self) -> int:
        """The count of the event that the median log belongs to."""
        logs_before_median = sum(self.counts.values()) // 2
        for count in sorted(self.counts.values()):
            logs_before_median -= count
            if logs_before_median < 0:
                return count
        return 0

    def longest_pause(self, min_count: float) -> Optional[int]:
        """The longest pause of an event that comes min_count times or more."""
        frequent = [max(pauses) for event, pauses in self.pauses.items() if self.counts[event] >= min_count]
        return max(frequent, default=None)

    def comes_by_chance(self, event: Event, delay: int) -> bool:
        """The event comes within delay seconds by chance, at its rate.

        By chance means in at least CHANCE_SHARE of the cases, with
        chance = 1 - exp(-rate * delay) and a delay of at least 1 second.
        """
        rate = self.counts[event] / max(1.0, self._latest - self._first)
        chance = 1 - math.exp(-rate * max(1, delay))
        return chance >= CHANCE_SHARE

    def _add_event(self, event: Event, time: int) -> None:
        """An event that is older than the latest one changes no pause and no
        delay."""
        self.counts[event] += 1
        if time < self._latest:
            return

        if event in self._last_time:
            self.pauses[event].append(time - self._last_time[event])
        self._last_time[event] = time
        self.follow_ups.add(event, time)
        self._first, self._latest = min(self._first, time), time


def _is_gap_between_pairs(
    timing: EventTiming, pair: Tuple[Event, Event], found: Dict[Tuple[Event, Event], List[int]]
) -> bool:
    """The delays lead from one pair to the next, not from an event to its
    partner.

    They are longer than half a typical pause of the trigger, and the other
    order is at least as frequent: a long pause interrupts the gap, not a pair.
    """
    trigger, implied = pair
    delays, other_order = found[pair], found.get((implied, trigger), [])
    typical_pause = median(timing.pauses.get(trigger, [math.inf]))
    return len(other_order) >= len(delays) and 2 * median(delays) > typical_pause


def _delays_that_belong(
    timing: EventTiming, pair: Tuple[Event, Event], found: Dict[Tuple[Event, Event], List[int]],
    min_count: float
) -> List[int]:
    """The delays too short to be chance, if the trigger comes often enough for
    a rule, they cover FOLLOW_SHARE of its cases and do not lead to the next
    pair; otherwise none."""
    trigger, implied = pair
    count = timing.counts[trigger]
    if count < min_count:
        return []

    short = [delay for delay in found[pair] if not timing.comes_by_chance(implied, delay)]
    covered = len(short) >= FOLLOW_SHARE * count
    return short if covered and not _is_gap_between_pairs(timing, pair, found) else []


def pick_window(timing: EventTiming, min_count: float) -> Optional[float]:
    """Seconds that hold FOLLOW_QUANTILE of the delays of the events that
    belong together, at least 1."""
    delays: List[int] = []
    for found in (timing.follow_ups.forward, timing.follow_ups.backward):
        delays += chain.from_iterable(_delays_that_belong(timing, pair, found, min_count) for pair in found)
    if not delays:
        return None

    delays.sort()
    index = math.ceil(FOLLOW_QUANTILE * (len(delays) - 1))
    return float(max(1, delays[index]))


def observations_for(occurrences: float, p0: float, alpha: float) -> int:
    """The largest max_observations up to the default whose min_eval_true is at
    most occurrences, at least MIN_OBSERVATIONS."""
    candidates = range(MIN_OBSERVATIONS, DEFAULT_MAX_OBSERVATIONS + 1)
    fitting = [n for n in candidates if min_eval_true(n, p0, alpha) <= occurrences]
    return max(fitting, default=MIN_OBSERVATIONS)


def training_scale(config: EventCorrelationDetectorConfig, configure_logs: int) -> float:
    """How many training logs there are per configure log."""
    reused = configure_logs if config.use_config_data_as_training else 0
    return (reused + (config.data_use_training or 0)) / configure_logs


def pick_settings(timing: EventTiming, config: EventCorrelationDetectorConfig) -> Dict[str, float]:
    """The settings left at None, measured on the configure logs."""
    if not timing.counts:
        return {}
    scale = training_scale(config, timing.logs)
    if not scale:
        return {}

    occurrences = timing.typical_count() * scale * TRAINING_SHARE
    observations = config.max_observations or observations_for(occurrences, config.p0, config.alpha)
    count_for_rule = min_eval_true(observations, config.p0, config.alpha) / scale

    pause = timing.longest_pause(count_for_rule)
    measured = {
        "max_dtime": pick_window(timing, count_for_rule),
        "max_observations": observations,
        "dtime_discard": None if pause is None else max(DISCARD_PAUSES * pause, config.eval_dtime),
    }
    return {
        setting: value for setting, value in measured.items()
        if value is not None and getattr(config, setting) is None
    }


class ConfigurePhase:
    """Measures the configure logs and picks the settings left at None."""

    def __init__(self, name: str, config: EventCorrelationDetectorConfig, reader: EventReader) -> None:
        self.name = name
        self.config = config
        self._reader = reader
        self._timing = EventTiming(config.auto_config_params.max_dtime_limit)

    def measure(self, input_: ParserSchema) -> None:
        if self._unset_settings():
            self._timing.add(self._reader.read(input_))

    def picked_settings(self) -> Dict[str, float]:
        """Pick and log the settings, and drop the measurements."""
        picked = pick_settings(self._timing, self.config)
        self._log(picked)
        self._timing = EventTiming(self.config.auto_config_params.max_dtime_limit)
        return picked

    def _unset_settings(self) -> List[str]:
        return [setting for setting in PICKED_SETTINGS if getattr(self.config, setting) is None]

    def _log(self, picked: Dict[str, float]) -> None:
        kept = [setting for setting in self._unset_settings() if setting not in picked]
        if kept:
            logger.warning(
                f"[{self.name}] auto_config {self._why_kept(kept)}; "
                f"keeping the defaults of {', '.join(kept)}. "
                "Without rules the detector will produce no alerts."
            )

        if picked.get("max_observations") == MIN_OBSERVATIONS:
            logger.warning(
                f"[{self.name}] auto_config picked max_observations={MIN_OBSERVATIONS}, "
                "the smallest it picks: the training may be too short for rules."
            )

        if picked:
            values = ", ".join(f"{setting}={value}" for setting, value in picked.items())
            logger.debug(f"[{self.name}] auto_config picked {values}.")

    def _why_kept(self, kept: List[str]) -> str:
        if self._timing.counts and not training_scale(self.config, self._timing.logs):
            return "has no training logs to pick the settings for"
        if kept == ["max_dtime"]:
            return "found no events that follow each other often enough and soon enough"
        return "found no event in the configure logs that comes often enough for a rule"


def _rule_key(rule: Rule, max_dtime: float) -> str:
    """A rule as it is saved, with the max_dtime it was learned with."""
    counts = [rule.max_observations, rule.min_eval_true]
    return json.dumps([rule.direction, rule.trigger, rule.implied, *counts, max_dtime])


def _alert_details(broken: List[Tuple[Rule, str]]) -> Dict[str, str]:
    """The alert text of each broken rule, keyed by the rule."""
    details: Dict[str, List[str]] = {}
    for rule, counts in broken:
        trigger, implied = _describe(rule.trigger), _describe(rule.implied)
        if rule.forward:
            key, text = f"{trigger} -> {implied}", f"{implied} is missing, but should follow {trigger}"
        else:
            key, text = f"{implied} <- {trigger}", f"{implied} is missing, but should precede {trigger}"
        details.setdefault(key, []).append(f"{text} ({counts})")
    return {key: "; ".join(texts) for key, texts in details.items()}


def _rule_tuples(rules: Iterable[Rule]) -> List[Tuple[str, Event, Event, int]]:
    """Rules as sorted (direction, trigger, implied, min_eval_true)."""
    return sorted((rule.direction, rule.trigger, rule.implied, rule.min_eval_true) for rule in rules)


def _report(output_: DetectorSchema, name: str, broken: List[Tuple[Rule, str]]) -> None:
    output_["score"] = float(len(broken))
    output_["description"] = f"{name} detects violated correlation rules between events as anomalies."
    output_["alertDetails"].update(_alert_details(broken))


def _picks_max_dtime(config: EventCorrelationDetectorConfig) -> bool:
    """The configure phase still picks max_dtime, so it has to stay None."""
    return config.auto_config and config.max_dtime is None


class EventCorrelationDetector(TrackerDetector):
    """Detects events that stop following or preceding each other."""

    def __init__(
        self,
        name: str = "EventCorrelationDetector",
        config: EventCorrelationDetectorConfig | dict[str, Any] = EventCorrelationDetectorConfig(),
    ) -> None:
        if isinstance(config, dict):
            config = EventCorrelationDetectorConfig.from_dict(config, name)
        # Set before super().__init__(), whose _sync_from_state loads the rules.
        self._manager = HypothesisManager(config)
        self._learned_from: Optional[ParserSchema] = None
        super().__init__(name=name, config=config)
        self.config: EventCorrelationDetectorConfig
        self._reader = EventReader(self.name, self.config, self._time_handler)
        self._configure_phase = ConfigurePhase(self.name, self.config, self._reader)

    @override
    def _sync_from_state(self) -> None:
        """Rebuild the saved rules and take over a longer saved window."""
        stored = _stored_rules(self.persistency.get_events_seen())
        longer = _longer_window(stored, self._manager.max_dtime)
        if longer is not None:
            logger.warning(f"[{self.name}] restored rules were learned with max_dtime {longer}; using it.")
            self._manager.max_dtime = longer
            if not _picks_max_dtime(self.config):
                self.config.max_dtime = longer
        self._manager.load(stored)

    def configure(self, input_: ParserSchema) -> None:  # type: ignore
        self._configure_phase.measure(input_)

    def set_configuration(self) -> None:
        for setting, value in self._configure_phase.picked_settings().items():
            setattr(self.config, setting, value)
        self.config.auto_config = False
        self._manager = HypothesisManager(self.config)
        self._sync_from_state()

    def train(self, input_: ParserSchema) -> None:  # type: ignore
        parsed = self._reader.read(input_)
        if parsed is None:
            return
        self._learned_from = input_
        for rule in self._manager.learn(*parsed):
            self._ingest(input_, {}, _rule_key(rule, self._manager.max_dtime))

    def detect(self, input_: ParserSchema, output_: DetectorSchema) -> bool:  # type: ignore
        parsed = self._reader.read(input_)
        if parsed is None:
            return False

        broken = self._manager.check(*parsed, learned_from_it=input_ is self._learned_from)
        if broken:
            _report(output_, self.name, broken)
        return bool(broken)

    def get_rules(self) -> List[Tuple[str, Event, Event, int]]:
        """Learned rules as (direction, trigger, implied, min_eval_true)."""
        return _rule_tuples(self._manager.rules())
