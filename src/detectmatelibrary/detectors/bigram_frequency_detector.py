from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from itertools import chain, pairwise
from typing import Any, Dict, Optional, cast

from pydantic import Field

from detectmatelibrary.bases.base_detectors import (
    EventStabilityTracker,
    SingleStabilityTracker,
    VariableDetector,
    VariableDetectorConfig,
)
from detectmatelibrary.constants import DEFAULT_FREQUENCIES

_DEFAULT_FREQ: dict[str, dict[str, int]] | None = None
_DEFAULT_TOTAL_FREQ: dict[str, int] | None = None
_DISTINCT_COUNTS = "distinct_frequency_counts"


def _default_freq_tables() -> tuple[dict[str, dict[str, int]], dict[str, int]]:
    """Lazily parse DEFAULT_FREQUENCIES into string-keyed lookup tables."""
    global _DEFAULT_FREQ, _DEFAULT_TOTAL_FREQ
    if _DEFAULT_FREQ is None or _DEFAULT_TOTAL_FREQ is None:
        freq: dict[str, dict[str, int]] = {}
        total: dict[str, int] = {}
        for first_char_raw, second_list in DEFAULT_FREQUENCIES:
            first_char = cast(str, first_char_raw)
            row: dict[str, int] = {}
            row_total = 0
            for second_char_raw, count_raw in second_list:
                second_char = cast(str, second_char_raw)
                count = cast(int, count_raw)
                row[second_char] = count
                row_total += count
            freq[first_char] = row
            total[first_char] = row_total
        _DEFAULT_FREQ = freq
        _DEFAULT_TOTAL_FREQ = total
    return _DEFAULT_FREQ, _DEFAULT_TOTAL_FREQ


def _bigrams(value: str) -> Iterator[tuple[str | int, str | int]]:
    return pairwise(chain((-1,), value, (-1,)))


def _add_frequency_counts(tracker: SingleStabilityTracker, values: Iterable[str]) -> None:
    freq = tracker.extra_state.setdefault("freq", {})
    total_freq = tracker.extra_state.setdefault("total_freq", {})
    for value in values:
        for first, second in _bigrams(value):
            row = freq.setdefault(first, {})
            row[second] = row.get(second, 0) + 1
            total_freq[first] = total_freq.get(first, 0) + 1


def _bigram_probabilities(
    tracker: SingleStabilityTracker, value: str, use_default_freqs: bool
) -> list[float]:
    default_freq, default_total = _default_freq_tables() if use_default_freqs else ({}, {})
    freq: dict[Any, dict[Any, int]] = tracker.extra_state.get("freq", {})
    total_freq: dict[Any, int] = tracker.extra_state.get("total_freq", {})
    probs: list[float] = []
    for first, second in _bigrams(value):
        if first in freq and second in freq[first] and total_freq.get(first, 0) > 0:
            probability = freq[first][second] / total_freq[first]
        elif (
            isinstance(first, str) and isinstance(second, str)
            and second in default_freq.get(first, {}) and default_total.get(first, 0) > 0
        ):
            probability = default_freq[first][second] / default_total[first]
        else:
            probability = 0.0
        probs.append(probability)
    return probs


@dataclass(frozen=True)
class BigramTrackerManager:
    """Apply the configured bigram rules to a single variable tracker."""

    skip_repetitions: bool
    default_freqs: bool
    prob_thresh: float

    def add_value(self, tracker: SingleStabilityTracker, value: str) -> None:
        """Record an observation and update its bigram counts."""
        if self.skip_repetitions and value in tracker.unique_set:
            tracker.change_series.append(False)
            return

        probs = _bigram_probabilities(tracker, value, self.default_freqs)
        change = sum(probs) / len(probs) > self.prob_thresh or 0.0 in probs
        _add_frequency_counts(tracker, (value,))
        if self.skip_repetitions:
            tracker.extra_state[_DISTINCT_COUNTS] = True
        tracker.unique_set.add(value)
        tracker.change_series.append(change)

    def restore_tracker_state(self, tracker: SingleStabilityTracker) -> None:
        """Rebuild legacy distinct-value frequencies from the saved values."""
        if self.skip_repetitions and not tracker.extra_state.get(_DISTINCT_COUNTS):
            tracker.extra_state["freq"] = {}
            tracker.extra_state["total_freq"] = {}
            _add_frequency_counts(tracker, tracker.unique_set)
            tracker.extra_state[_DISTINCT_COUNTS] = True

    def merge_tracker_state(self, tracker: SingleStabilityTracker, other: SingleStabilityTracker) -> None:
        """Merge learned frequencies according to the repetition setting."""
        if self.skip_repetitions:
            _add_frequency_counts(tracker, other.unique_set - tracker.unique_set)
        else:
            freq = tracker.extra_state.setdefault("freq", {})
            for first, counts in other.extra_state.get("freq", {}).items():
                row = freq.setdefault(first, {})
                for second, count in counts.items():
                    row[second] = row.get(second, 0) + count

            totals = tracker.extra_state.setdefault("total_freq", {})
            for first, count in other.extra_state.get("total_freq", {}).items():
                totals[first] = totals.get(first, 0) + count
        tracker.unique_set.update(other.unique_set)

    @staticmethod
    def tracker_state_changes(
        tracker: SingleStabilityTracker, previous: SingleStabilityTracker
    ) -> dict[str, Any]:
        """Return the frequency counts added since a previous snapshot."""
        earlier = previous.extra_state.get("freq", {})
        freq = {}
        for first, row in tracker.extra_state.get("freq", {}).items():
            added = Counter(row) - Counter(earlier.get(first, {}))
            if added:
                freq[first] = dict(added)
        total = Counter(tracker.extra_state.get("total_freq", {})) - Counter(
            previous.extra_state.get("total_freq", {})
        )
        return {"freq": freq, "total_freq": dict(total)} if freq or total else {}


class BigramFrequencyDetectorConfig(VariableDetectorConfig):
    method_type: str = Field(
        default="bigram_frequency_detector", description="Indicates what type of method it is."
    )
    prob_thresh: float = Field(
        default=0.05,
        description=(
            "Limit for the average probability of character pairs below "
            "which anomalies are reported."
        ),
    )
    default_freqs: bool = Field(
        default=False,
        description=(
            "Initialize the probabilities with default values from "
            "https://github.com/markbaggett/freq."
        ),
    )
    skip_repetitions: bool = Field(
        default=True,
        description=(
            "Only use distinct values for character-pair counting. This "
            "counteracts the problem of imbalanced word frequencies that "
            "distort the frequency table generated in a single run."
        ),
    )


class BigramFrequencyDetector(VariableDetector):
    """Detect bigram-frequency-based anomalies in log data."""

    def __init__(
        self,
        name: str = "BigramFrequencyDetector",
        config: BigramFrequencyDetectorConfig | dict[str, Any] = BigramFrequencyDetectorConfig(),
    ) -> None:
        if isinstance(config, dict):
            config = BigramFrequencyDetectorConfig.from_dict(config, name)

        super().__init__(name=name, config=config)
        self.config: BigramFrequencyDetectorConfig  # type narrowing for IDE

    @classmethod
    def _new_tracker_manager(cls, config: dict[str, Any] | None = None) -> BigramTrackerManager:
        """Create the manager from the configuration saved with a tracker."""
        settings = (
            BigramFrequencyDetectorConfig.from_dict(config, method_id=cls.__name__)
            if config is not None else BigramFrequencyDetectorConfig()
        )
        return BigramTrackerManager(
            skip_repetitions=settings.skip_repetitions,
            default_freqs=settings.default_freqs,
            prob_thresh=settings.prob_thresh,
        )

    def _event_data_kwargs(self) -> Optional[Dict[str, Any]]:
        return self._stability_kwargs()

    def _description(self) -> str:
        return f"{self.name} anomalies in the bigram frequencies."

    # ---- detection (overrides _check_event: event-level +1 scoring) ----------

    def _check_event(
        self,
        alerts: Dict[str, str],
        event_id: Any,
        event_tracker: EventStabilityTracker,
        variables: Dict[str, Any],
        is_global: bool,
    ) -> float:
        anomaly = False
        var_trackers = cast(dict[str, SingleStabilityTracker], event_tracker.get_data())
        for var_name, single_tracker in var_trackers.items():
            value: Any = variables.get(var_name)
            if value is None:
                continue
            probs = _bigram_probabilities(single_tracker, value, self.config.default_freqs)
            critical_val = sum(probs) / len(probs)
            if critical_val < self.config.prob_thresh:
                alerts[self._alert_key(event_id, var_name, is_global)] = (
                    f"Bigram frequency anomaly with value {value}, critical_val {critical_val} and "
                    f"threshold {self.config.prob_thresh}."
                )
                anomaly = True
        return 1.0 if anomaly else 0.0
