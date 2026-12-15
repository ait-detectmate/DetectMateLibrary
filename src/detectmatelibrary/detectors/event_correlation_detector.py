from detectmatelibrary.bases.base_detectors import TrackerDetector, TrackerDetectorConfig
from detectmatelibrary.common._config._compile import get_configured_variables
from detectmatelibrary.common._config._formats import EventsConfig
from detectmatelibrary.schemas import ParserSchema, DetectorSchema
from detectmatelibrary.tools.logging import logger
from detectmatelibrary.utils.time_format_handler import TimeFormatHandler

from abc import ABC, abstractmethod
from collections import deque
from enum import Enum
from functools import lru_cache
from itertools import chain
from typing import Any, Callable, Deque, Dict, Generic, Iterable, Iterator, List, Optional, Tuple, TypeVar
import json
import math
import random

from pydantic import Field, model_validator
from typing_extensions import override

# An event is a log's eventID, followed by (name, value) pairs of its configured variables.
Event = Tuple[Any, ...]
StoredRules = Dict[Tuple[bool, Event, Event], Tuple[int, int]]

HIT, MISS = 1, 0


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
    with probability above 1 - alpha.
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


def _allowed_misses(rule: Tuple[int, int]) -> int:
    n, k = rule
    return n - k


def _stored_rules(keys: Iterable[Any]) -> StoredRules:
    """The saved rules; a pair saved twice keeps the more tolerant rule."""
    stored: StoredRules = {}
    for key in sorted(str(key) for key in keys):
        direction, trigger, implied, n, k = json.loads(key)
        pair = (direction == "forward", _event(trigger), _event(implied))
        if pair not in stored or _allowed_misses((n, k)) > _allowed_misses(stored[pair]):
            stored[pair] = (n, k)
    return stored


class PairStatus(Enum):
    NOTDECIDED = 0
    STABLE = 1
    UNSTABLE = 2


class Pair(ABC):
    """Two events that belong together, like a login and its session.

    Forward: `implied` follows each `trigger` within max_dtime seconds.
    Backward: `implied` precedes each `trigger` within max_dtime seconds.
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

        It allows at least the misses of the binomial test, more if
        training missed more often.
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
    """The rules of both directions, as Pairs.

    A rule learned from a log waits: it is checked from the next log on.
    """

    def __init__(self) -> None:
        self.forward_rules: Pairs[Rule] = Pairs(True)
        self.backward_rules: Pairs[Rule] = Pairs(False)
        self._waiting: List[Rule] = []
        self._broken: List[Tuple[Rule, str]] = []

    def load(self, stored: StoredRules) -> None:
        """Replace the rules with the stored ones, with empty windows."""
        self.forward_rules = Pairs(True)
        self.backward_rules = Pairs(False)
        for (forward, trigger, implied), (n, k) in stored.items():
            self._of(forward).add(Rule(forward, trigger, implied, n, k))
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
        """Check the rules with one log; returns the broken rules with their
        counts."""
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


class EventCorrelationDetectorConfig(TrackerDetectorConfig):
    method_type: str = Field(
        default="event_correlation_detector", description="Indicates what type of method it is."
    )
    max_dtime: float = Field(
        default=5.0,
        ge=0.01,
        description=(
            "Seconds of log time within which the second event of a pair must follow "
            "(or precede) the first."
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
    max_observations: int = Field(
        default=500,
        ge=2,
        le=1000,
        description=(
            "Observations a hypothesis is tested on before it becomes a rule or is dropped, "
            "and the number of recent checks a rule is judged on. At least 2 and at most 1000; "
            "larger values can overflow the binomial test."
        ),
    )
    p0: float = Field(
        default=0.9,
        ge=0,
        le=1,
        description="Share of observations in which a pair must hold to become a rule (binomial test).",
    )
    alpha: float = Field(default=0.05, ge=0, le=1, description="Significance level of the binomial test.")
    eval_dtime: float = Field(
        default=120.0,
        ge=0.01,
        description="Seconds of log time between the rounds that drop hypotheses no longer observed.",
    )
    dtime_discard: float = Field(
        default=180.0,
        ge=0.01,
        description=(
            "Seconds of log time without observations after which a hypothesis is dropped. "
            "Must be >= eval_dtime."
        ),
    )
    seed: int = Field(
        default=0,
        description="Seed for the random hypothesis generation; the same seed and input give the same rules.",
    )

    @model_validator(mode="after")
    def _validate_discard_time(self) -> "EventCorrelationDetectorConfig":
        if self.dtime_discard < self.eval_dtime:
            raise ValueError("dtime_discard must be >= eval_dtime")
        return self


class Hypotheses:
    """The hypotheses that are still observed, in both directions."""

    def __init__(self, config: EventCorrelationDetectorConfig) -> None:
        self.forward_hypotheses: Pairs[Hypothesis] = Pairs(True)
        self.backward_hypotheses: Pairs[Hypothesis] = Pairs(False)
        self.max_observations = config.max_observations
        self.min_eval_true = min_eval_true(config.max_observations, config.p0, config.alpha)
        self.eval_dtime = config.eval_dtime
        self.dtime_discard = config.dtime_discard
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
        self.max_dtime = config.max_dtime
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

    def remember(self, event: Event, time: int) -> None:
        """Keep the log as a candidate for the next logs."""
        while self._oldest_is_outdated(time):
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

    def _oldest_is_outdated(self, time: int) -> bool:
        return bool(self._candidates) and self._candidates[0][1] < time - self.max_dtime

    def _is_candidate(self) -> bool:
        draw = self._random.uniform(0.0, 1.0)
        return len(self._candidates) < self.candidates_size and draw < self.generation_prob


class HypothesisManager:
    """Learns rules from hypotheses and checks the rules."""

    def __init__(self, config: EventCorrelationDetectorConfig) -> None:
        self.max_dtime = config.max_dtime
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

        self._generator.remember(event, time)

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
        elif result == MISS and status is PairStatus.UNSTABLE:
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
            "measures log time; check that the parser's log_format captures <Time>."
        )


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


class EventCorrelationDetector(TrackerDetector):
    """Learn rules "event B follows (or precedes) event A within a few seconds"
    and report rules that stop holding. Port of AMiner's
    EventCorrelationDetector.

    The detector reads the logs, saves the rules and reports the broken
    ones; HypothesisManager learns and checks the rules.
    """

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

    @override
    def _sync_from_state(self) -> None:
        """Rebuild the rules from the store, with empty windows."""
        self._manager.load(_stored_rules(self.persistency.get_events_seen()))

    def _save_rule(self, rule: Rule) -> None:
        key = [rule.direction, rule.trigger, rule.implied, rule.max_observations, rule.min_eval_true]
        self.persistency.ingest_event(event_id=json.dumps(key), event_template="")

    def train(self, input_: ParserSchema) -> None:  # type: ignore
        parsed = self._reader.read(input_)
        if parsed is None:
            return
        self._learned_from = input_
        for rule in self._manager.learn(*parsed):
            self._save_rule(rule)

    def detect(self, input_: ParserSchema, output_: DetectorSchema) -> bool:  # type: ignore
        parsed = self._reader.read(input_)
        if parsed is None:
            return False

        broken = self._manager.check(*parsed, learned_from_it=input_ is self._learned_from)
        if not broken:
            return False

        output_["score"] = float(len(broken))
        output_["description"] = (
            f"{self.name} detects violated correlation rules between events as anomalies."
        )
        output_["alertDetails"].update(_alert_details(broken))
        return True

    def get_rules(self) -> List[Tuple[str, Event, Event, int]]:
        """Learned rules as (direction, trigger, implied, min_eval_true)."""
        return sorted(
            (rule.direction, rule.trigger, rule.implied, rule.min_eval_true) for rule in self._manager.rules()
        )
