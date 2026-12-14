from detectmatelibrary.bases.base_detectors import TrackerDetector, TrackerDetectorConfig
from detectmatelibrary.common._config._compile import get_configured_variables
from detectmatelibrary.common._config._formats import EventsConfig
from detectmatelibrary.schemas import ParserSchema, DetectorSchema
from detectmatelibrary.tools.logging import logger

from collections import deque
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Callable, Deque, Dict, Iterator, List, Optional, Tuple
import json
import math
import random

from pydantic import Field, model_validator
from typing_extensions import override

# An event is a log's eventID, followed by (name, value) pairs of its configured variables.
Event = Tuple[Any, ...]


@lru_cache(maxsize=1024)
def min_eval_true(max_observations: int, p0: float, alpha: float) -> int:
    """Fewest hits out of ``max_observations`` that keep a pair holding with
    probability ``p0`` at significance level ``alpha``.

    Sums the binomial distribution of misses as AMiner's
    ``get_min_eval_true`` does, in the same order, so both give the same
    number.
    """
    total = 0.0
    for misses in range(max_observations + 1):
        total += math.comb(max_observations, misses) * (1 - p0) ** misses * p0 ** (max_observations - misses)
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


class Pair:
    """A hypothesis or rule: within ``max_dtime`` of each ``trigger``,
    ``implied`` follows it (forward) or precedes it (backward).

    AMiner's ``Implication``.
    """

    def __init__(
        self, forward: bool, trigger: Event, implied: Event, max_observations: int,
        min_eval_true: int, time: int = 0, rule: bool = False,
    ) -> None:
        self.forward = forward
        self.trigger = trigger
        self.implied = implied
        self.max_observations = max_observations
        self.min_eval_true = min_eval_true
        self.rule = rule
        # times waiting to be resolved, oldest first; None once resolved
        self.stamps: Deque[Optional[int]] = deque()
        # hypothesis: made from one observed pair, so it starts at 1 hit of 1
        self.hits = self.observations = 1
        self.last_observed = time
        self.stable = 0  # 1 holds, -1 never will, 0 not decided yet
        self.listed = True
        # rule: results of its last max_observations checks, and whether it
        # waits for the next log (it was learned from the current one)
        self.results: Deque[int] = deque(maxlen=max_observations)
        self.waiting = False

    @property
    def active(self) -> bool:
        """Rules are checked unless waiting; hypotheses only until decided."""
        return not self.waiting if self.rule else self.stable == 0

    def observe(self, result: int, time: int) -> int:
        """Count one observation of a hypothesis and return its stability."""
        self.last_observed = time
        if self.observations < self.max_observations:
            self.observations += 1
            self.hits += result
        if self.hits >= self.min_eval_true:
            self.stable = 1
        elif self.observations - self.hits > self.max_observations - self.min_eval_true:
            self.stable = -1
        else:
            self.stable = 0
        return self.stable


class Pairs:
    """The hypotheses or the rules of one direction, by trigger and by implied
    event, with one queue entry per stamp, oldest first."""

    def __init__(self, forward: bool) -> None:
        self.forward = forward
        self.by_trigger: Dict[Event, List[Pair]] = {}
        self.by_implied: Dict[Event, List[Pair]] = {}
        self.queue: Deque[Pair] = deque()

    def add(self, pair: Pair) -> None:
        self.by_trigger.setdefault(pair.trigger, []).append(pair)
        self.by_implied.setdefault(pair.implied, []).append(pair)

    def remove(self, pair: Pair) -> None:
        for index, event in ((self.by_trigger, pair.trigger), (self.by_implied, pair.implied)):
            index[event].remove(pair)
            if not index[event]:
                del index[event]

    def has(self, trigger: Event, implied: Event) -> bool:
        return any(pair.implied == implied for pair in self.by_trigger.get(trigger, ()))

    def __iter__(self) -> Iterator[Pair]:
        return (pair for pairs in self.by_trigger.values() for pair in pairs)

    def watch(
        self, event: Event, time: int, max_dtime: float, on_result: Callable[[Pair, int, int], None]
    ) -> None:
        """Stamp, expire and resolve the pairs for one log.

        Forward pairs are stamped by their trigger and resolved by the
        implied event; a stamp that runs out is a miss. Backward pairs
        are stamped by the implied event and resolved by the trigger,
        which is a miss at once when no recent stamp waits. Only the
        oldest open stamp can resolve, so stamps that ran out are
        expired first (AMiner resolves first).
        """
        oldest = time - max_dtime
        stamp_on, resolve_on = (
            (self.by_trigger, self.by_implied) if self.forward else (self.by_implied, self.by_trigger)
        )
        for pair in stamp_on.get(event, ()):
            if pair.active:
                pair.stamps.append(time)
                self.queue.append(pair)
        while self.queue:
            pair = self.queue[0]
            if pair.stamps and pair.stamps[0] is not None and pair.stamps[0] >= oldest:
                break
            self.queue.popleft()
            if pair.stamps and pair.stamps.popleft() is not None and self.forward:
                on_result(pair, 0, time)
        for pair in list(resolve_on.get(event, ())):
            if not pair.active:
                continue
            first = next((i for i, stamp in enumerate(pair.stamps) if stamp is not None), None)
            if first is not None and pair.stamps[first] >= oldest:  # type: ignore[operator]
                pair.stamps[first] = None
                on_result(pair, 1, time)
            elif not self.forward:
                on_result(pair, 0, time)


class Rules:
    """The rules of both directions, as Pairs.

    A rule learned from a log waits: it is checked from the next log on.
    """

    def __init__(self) -> None:
        self._pairs = {True: Pairs(True), False: Pairs(False)}
        self._waiting: List[Pair] = []
        self._broken: List[Tuple[Pair, str]] = []

    def load(self, stored: Dict[Tuple[bool, Event, Event], Tuple[int, int]]) -> None:
        """Replace the rules: (forward, trigger, implied) -> (max_observations,
        min_eval_true), with empty windows."""
        self._pairs = {True: Pairs(True), False: Pairs(False)}
        for (forward, trigger, implied), (n, k) in stored.items():
            self._pairs[forward].add(Pair(forward, trigger, implied, n, k, rule=True))
        self._waiting = []

    def add(self, rule: Pair) -> None:
        rule.waiting = True
        self._waiting.append(rule)
        self._pairs[rule.forward].add(rule)

    def has(self, forward: bool, trigger: Event, implied: Event) -> bool:
        return self._pairs[forward].has(trigger, implied)

    def release(self) -> None:
        for rule in self._waiting:
            rule.waiting = False
        self._waiting = []

    def check(self, event: Event, time: int, max_dtime: float) -> List[Tuple[Pair, str]]:
        """Check the rules with one log; returns the broken rules with their
        counts."""
        self._broken = []
        for forward in (True, False):
            self._pairs[forward].watch(event, time, max_dtime, self._check_rule)
        return self._broken

    def _check_rule(self, rule: Pair, result: int, time: int) -> None:
        rule.results.append(result)
        if result:
            return  # only a miss can break a rule
        hits = sum(rule.results)
        if len(rule.results) - hits > rule.max_observations - rule.min_eval_true:
            counts = (
                f"expected {rule.min_eval_true}/{rule.max_observations}, observed {hits}/{len(rule.results)}"
            )
            self._broken.append((rule, counts))
            rule.results.clear()

    def __iter__(self) -> Iterator[Pair]:
        return (rule for pairs in self._pairs.values() for rule in pairs)


@dataclass
class HypothesisManager:
    """Learn rules from random hypotheses, and check them.

    In training, a log is paired with recent logs (the candidates) into
    hypotheses; a hypothesis that holds often enough becomes a rule.
    Hypotheses and rules are Pairs.
    """

    max_dtime: float
    max_hypotheses: int
    generation_prob: float
    generation_factor: float
    candidates_size: int
    max_observations: int
    p0: float
    alpha: float
    eval_dtime: float
    dtime_discard: float
    seed: int

    def __post_init__(self) -> None:
        self._random = random.Random(self.seed)  # nosec B311
        self._min_eval_true = min_eval_true(self.max_observations, self.p0, self.alpha)
        self._hypotheses = {True: Pairs(True), False: Pairs(False)}
        self._rules = Rules()
        self._open = 0  # hypotheses not decided yet
        self._candidates: Deque[Tuple[Event, int]] = deque()
        self._last_seen: Dict[Event, int] = {}
        self._last_discard = -1.0
        self._learned: List[Pair] = []

    def learn(self, event: Event, time: int) -> List[Pair]:
        """Observe, make and drop hypotheses with one log; returns the rules
        learned from it."""
        self._rules.release()
        self._learned = []
        self._last_seen[event] = time
        for forward in (True, False):
            self._hypotheses[forward].watch(event, time, self.max_dtime, self._observe)
        self._generate(event, time)
        self._discard_idle(time)
        while self._candidates and self._candidates[0][1] < time - self.max_dtime:
            self._candidates.popleft()
        draw = self._random.uniform(0.0, 1.0)
        if len(self._candidates) < self.candidates_size and draw < self.generation_prob:
            self._candidates.append((event, time))
        return self._learned

    def check(self, event: Event, time: int, learned_from_it: bool) -> List[Tuple[Pair, str]]:
        """Check the rules with one log, but not those just learned from it;
        returns the broken rules with their counts."""
        if not learned_from_it:
            self._rules.release()
        broken = self._rules.check(event, time, self.max_dtime)
        self._rules.release()
        return broken

    def load(self, stored: Dict[Tuple[bool, Event, Event], Tuple[int, int]]) -> None:
        """Replace the rules with the stored ones."""
        self._rules.load(stored)

    def rules(self) -> Iterator[Pair]:
        return iter(self._rules)

    def _drop(self, hypothesis: Pair) -> None:
        self._open -= 1
        self._hypotheses[hypothesis.forward].remove(hypothesis)
        hypothesis.listed = False

    def _observe(self, hypothesis: Pair, result: int, time: int) -> None:
        stability = hypothesis.observe(result, time)
        if result and stability == 1:
            # the rule's own threshold comes from the hit rate seen in training,
            # capped at p0 so that it allows at least the misses of the test
            hit_rate = min(hypothesis.hits / hypothesis.observations, self.p0)
            rule = Pair(
                hypothesis.forward, hypothesis.trigger, hypothesis.implied, self.max_observations,
                min_eval_true(self.max_observations, hit_rate, self.alpha), rule=True,
            )
            hypothesis.stamps.clear()
            self._drop(hypothesis)
            # a restored or federated rule can already hold this pair
            if not self._rules.has(rule.forward, rule.trigger, rule.implied):
                self._rules.add(rule)
                self._learned.append(rule)
        elif not result and stability == -1 and hypothesis.listed:
            self._drop(hypothesis)

    def _generate(self, event: Event, time: int) -> None:
        """Pair ``event`` with every candidate into new hypotheses of one
        random direction.

        The limit max_hypotheses is checked once per log, so one log can
        add up to candidates_size hypotheses.
        """
        if not self._candidates or self._random.uniform(0.0, 1.0) >= self.generation_factor:
            return
        forward = self._random.randint(0, 1) == 1
        if self._open >= self.max_hypotheses:
            return
        for candidate, _ in self._candidates:
            if candidate == event:
                continue  # an event is not paired with itself
            trigger, implied = (candidate, event) if forward else (event, candidate)
            if self._hypotheses[forward].has(trigger, implied) or self._rules.has(forward, trigger, implied):
                continue
            self._hypotheses[forward].add(
                Pair(forward, trigger, implied, self.max_observations, self._min_eval_true, time)
            )
            self._open += 1

    def _discard_idle(self, time: int) -> None:
        """Drop idle hypotheses, once every eval_dtime.

        Idle for dtime_discard means: a backward hypothesis whose trigger
        was not seen, a forward one that was not observed.
        """
        if time < self._last_discard + self.eval_dtime:
            return
        self._last_discard = time
        limit = time - self.dtime_discard
        for pairs in self._hypotheses.values():
            for hypothesis in list(pairs):
                seen = hypothesis.last_observed if pairs.forward else self._last_seen[hypothesis.trigger]
                if hypothesis.active and seen < limit:
                    self._drop(hypothesis)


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
        ge=1,
        le=1000,
        description=(
            "Observations a hypothesis is tested on before it becomes a rule or is dropped, "
            "and the number of recent checks a rule is judged on. At most 1000; larger values "
            "can overflow the binomial test."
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
        self._manager = HypothesisManager(
            max_dtime=config.max_dtime, max_hypotheses=config.max_hypotheses,
            generation_prob=config.generation_prob, generation_factor=config.generation_factor,
            candidates_size=config.candidates_size, max_observations=config.max_observations,
            p0=config.p0, alpha=config.alpha, eval_dtime=config.eval_dtime,
            dtime_discard=config.dtime_discard, seed=config.seed,
        )
        self._learned_from: Optional[ParserSchema] = None
        self._warned_no_time = False
        super().__init__(name=name, config=config)
        self.config: EventCorrelationDetectorConfig  # type narrowing for IDE

    # ---- state --------------------------------------------------------------

    @override
    def _sync_from_state(self) -> None:
        """Rebuild the rules from the store with empty windows, as AMiner loads
        them; a pair stored twice (after federation) keeps the more tolerant
        rule."""
        stored: Dict[Tuple[bool, Event, Event], Tuple[int, int]] = {}
        for key in sorted(str(key) for key in self.persistency.get_events_seen()):
            direction, trigger, implied, n, k = json.loads(key)
            pair = (direction == "forward", _event(trigger), _event(implied))
            if pair not in stored or n - k > stored[pair][0] - stored[pair][1]:
                stored[pair] = (n, k)
        self._manager.load(stored)

    def _save_rule(self, rule: Pair) -> None:
        direction = "forward" if rule.forward else "back"
        key = [direction, rule.trigger, rule.implied, rule.max_observations, rule.min_eval_true]
        self.persistency.ingest_event(event_id=json.dumps(key), event_template="")

    # ---- helpers ------------------------------------------------------------

    def _event_and_time(self, input_: ParserSchema) -> Optional[Tuple[Event, int]]:
        """The event of ``input_`` and its log time in seconds; None for a log
        without a readable Time or, with ``events`` set, of another eventID."""
        log_time = int(self._time_handler.parse_timestamp(input_["headerVariables"].get("Time", "")))
        if log_time <= 0:
            if not self._warned_no_time:
                self._warned_no_time = True
                logger.warning(
                    f"[{self.name}] skipped a log without a readable Time. This detector "
                    "measures log time; check that the parser's log_format captures <Time>."
                )
            return None
        events = self.config.events
        if not (events.events if isinstance(events, EventsConfig) else events):
            return (input_["eventID"],), log_time
        if input_["eventID"] not in events:
            return None
        variables = get_configured_variables(input_, events)
        return (input_["eventID"], *variables.items()), log_time

    # ---- lifecycle ----------------------------------------------------------

    def train(self, input_: ParserSchema) -> None:  # type: ignore
        parsed = self._event_and_time(input_)
        if parsed is None:
            return
        self._learned_from = input_
        for rule in self._manager.learn(*parsed):
            self._save_rule(rule)

    def detect(self, input_: ParserSchema, output_: DetectorSchema) -> bool:  # type: ignore
        parsed = self._event_and_time(input_)
        if parsed is None:
            return False
        broken = self._manager.check(*parsed, learned_from_it=input_ is self._learned_from)
        if not broken:
            return False

        details: Dict[str, List[str]] = {}
        for rule, counts in broken:
            trigger, implied = _describe(rule.trigger), _describe(rule.implied)
            if rule.forward:
                key, text = f"{trigger} -> {implied}", f"{implied} is missing, but should follow {trigger}"
            else:
                key, text = f"{implied} <- {trigger}", f"{implied} is missing, but should precede {trigger}"
            details.setdefault(key, []).append(f"{text} ({counts})")
        output_["score"] = float(len(broken))
        output_["description"] = (
            f"{self.name} detects violated correlation rules between events as anomalies."
        )
        output_["alertDetails"].update({key: "; ".join(texts) for key, texts in details.items()})
        return True

    def get_rules(self) -> List[Tuple[str, Event, Event, int]]:
        """Learned rules as (direction, trigger, implied, min_eval_true)."""
        return sorted(
            ("forward" if rule.forward else "back", rule.trigger, rule.implied, rule.min_eval_true)
            for rule in self._manager.rules()
        )
