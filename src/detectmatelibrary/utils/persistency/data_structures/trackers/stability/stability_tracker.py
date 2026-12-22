"""Tracks whether a variable is converging to a constant value."""

import importlib
from copy import deepcopy
from functools import partial
from typing import Any, Callable, Dict, List, Literal, Self, Set
from detectmatelibrary.utils.preview_helpers import list_preview_str
from detectmatelibrary.utils.persistency.data_structures.trackers.rle_list import RLEList
from ..base import SingleTracker, MultiTracker, EventTracker, Classification
from .stability_classifier import StabilityClassifier
from .classification_methods import ClassificationMethods


def restore_tracker_options(options: Dict[str, Any]) -> Dict[str, Any]:
    """Keep archived detector parameters supported by the current config."""
    method_id = options.get("add_value_fn", "default")
    config = options.get("detector_config")
    if method_id == "default" or not isinstance(config, dict):
        return options

    detectors = importlib.import_module("detectmatelibrary.detectors")
    config_type = getattr(detectors, f"{method_id}Config", None)
    fields = getattr(config_type, "model_fields", None)
    entries = config.get("detectors", {})
    entry = entries.get(method_id, {})
    params = entry.get("params", {})
    if fields is None or not isinstance(params, dict):
        return options
    entry_fields = fields.keys() | {"params", "global"}
    if entry.keys() <= entry_fields and params.keys() <= fields.keys():
        return options

    current = {name: value for name, value in entry.items() if name in entry_fields}
    if "params" in current:
        current["params"] = {name: value for name, value in params.items() if name in fields}
    return {
        **options,
        "detector_config": {**config, "detectors": {**entries, method_id: current}},
    }


def _strip_persist(detector_config: Any, method_id: str) -> Any:
    """Remove persistence from configs used to create tracker handlers.

    The fallback handler can be a temporary detector. Drop its persist
    block to avoid starting a second saver for the same state file.
    """
    if not isinstance(detector_config, dict):
        return detector_config
    detectors = detector_config.get("detectors")
    if not isinstance(detectors, dict):
        return detector_config
    entry = detectors.get(method_id)
    if not (isinstance(entry, dict) and "persist" in entry):
        return detector_config
    return {
        **detector_config,
        "detectors": {
            **detectors,
            method_id: {k: v for k, v in entry.items() if k != "persist"},
        },
    }


def _as_methods(
    classification: "ClassificationMethods | Dict[str, Any] | None",
) -> ClassificationMethods:
    """Accept the block as a model, a plain dict, or nothing.

    to_state() writes a dict and the config layer forwards a dict, so the
    tracker has to take both without either caller converting first.

    Returns a deep copy when given a model instance: an
    ``EventStabilityTracker`` shares one passed-in ``ClassificationMethods``
    across every per-variable tracker it creates, so storing the caller's
    instance as-is would let a later in-place mutation of it silently change
    every variable already built from it. Deep, because the block carries a
    list (``segment_thresholds``) and a shallow copy would leave that list
    shared.
    """
    if classification is None:
        return ClassificationMethods()
    if isinstance(classification, ClassificationMethods):
        return classification.model_copy(deep=True)
    return ClassificationMethods(**classification)


def _classification_from_state(state: Dict[str, Any]) -> ClassificationMethods:
    """The classification block for a state dict, old or new.

    Two generations of state predate the current shape, and this is the
    only place their names survive -- the config layer rejects them
    outright.

    * 0.5.3 (the four-method split) wrote the ``classification`` block
      without ``segment_thresholds`` and the list as a top-level key.
    * Earlier snapshots have no block at all: their ``segmentation`` enum
      maps onto the two segment-threshold methods and ``require_declining``
      onto ``slope_index``; their semantics were always AND, so they decide
      by consensus. They too carried the list at top level.

    The list is resolved the same way in both cases: one inside the block
    wins, else the top-level key, else the field default. Every read is
    ``.get()``, matching the tolerance ``from_state`` already extends to
    snapshots older than ``add_value_fn``.
    """
    if "classification" in state:
        block = dict(state["classification"])
    else:
        segmentation = state.get("segmentation", "count")
        block = {
            "index": segmentation in ("count", "both"),
            "time": segmentation in ("time", "both"),
            "slope_index": bool(state.get("require_declining", False)),
            "slope_threshold": state.get("incline_threshold", -0.05),
            "decision": "consensus",
        }
    if "segment_thresholds" not in block and "segment_thresholds" in state:
        block["segment_thresholds"] = state["segment_thresholds"]
    return ClassificationMethods(**block)


class SingleStabilityTracker(SingleTracker):
    """Tracks stability of a single feature."""

    def __init__(
        self,
        min_samples: int = 3,
        classification: "ClassificationMethods | Dict[str, Any] | None" = None,
        add_value_fn: str = "default",
        detector_config: Dict[str, Any] | None = None,
    ) -> None:
        self.min_samples = min_samples
        self.change_series: RLEList[bool] = RLEList()
        self.unique_set: Set[Any] = set()
        self.stability_classifier: StabilityClassifier = StabilityClassifier(
            classification=_as_methods(classification),
        )
        # ponytail: O(N) timestamps; switch to fixed-width time buckets if
        # this ever runs unbounded/streaming.
        self.timestamps: List[float] = []
        # Opaque slot for detectors to stash per-variable model state that
        # must survive save/load. Schema-free; the tracker does not interpret it.
        self.extra_state: Dict[str, Any] = {}
        self.add_value_fn = add_value_fn
        self.detector_config = detector_config
        # Transient: set by _is_stable() as classify()'s reason string. Not
        # persisted -- it is derived from change_series on every classify().
        self._stability_note: str = ""
        self._value_fn: Callable[[Any], None] = self._default_add_value
        self._merge_tracker_state: Callable[
            [SingleStabilityTracker, SingleStabilityTracker], None
        ] | None = None
        self._tracker_state_changes: Callable[
            [SingleStabilityTracker, SingleStabilityTracker], Dict[str, Any]
        ] | None = None
        self._restore_tracker_state: Callable[[SingleStabilityTracker], None] | None = None
        if add_value_fn != "default":
            detector_cls = getattr(importlib.import_module("detectmatelibrary.detectors"), add_value_fn)
            make_handler = getattr(detector_cls, "_new_tracker_manager", detector_cls)
            if detector_config is not None:
                handler = make_handler(config=_strip_persist(detector_config, add_value_fn))
            else:
                handler = make_handler()
            self._value_fn = partial(handler.add_value, self)
            self._merge_tracker_state = getattr(handler, "merge_tracker_state", None)
            self._tracker_state_changes = getattr(handler, "tracker_state_changes", None)
            self._restore_tracker_state = getattr(handler, "restore_tracker_state", None)

    @property
    def classification(self) -> ClassificationMethods:
        """The classification methods in force, owned by the classifier.

        A property rather than a second attribute: the tracker reads it at
        ingest time (to decide whether to collect timestamps) and the
        classifier reads it at classify() time, and two copies would let
        those two drift apart. Reassignable between classify() calls -- the
        methods are read when classify() runs, never when values arrive, so
        several verdicts can be taken from one ingest by swapping this.
        """
        return self.stability_classifier.classification

    @classification.setter
    def classification(
        self, value: "ClassificationMethods | Dict[str, Any] | None"
    ) -> None:
        self.stability_classifier.classification = _as_methods(value)

    def _default_add_value(self, value: Any) -> None:
        """Default value semantics: one set entry per whole value."""
        before = len(self.unique_set)
        self.unique_set.add(value)
        self.change_series.append(len(self.unique_set) > before)

    def add_value(self, value: Any, timestamp: float | None = None) -> None:
        """Add a new value to the tracker.

        Record timestamps when the value handler appends to ``change_series``.
        This keeps the two sequences aligned when a handler skips an input.
        """
        before = len(self.change_series)
        self._value_fn(value)
        if (
            self.classification.needs_timestamps
            and timestamp is not None
            and len(self.change_series) > before
        ):
            self.timestamps.append(float(timestamp))

    def classify(self) -> Classification:
        """Classify the variable.

        Five steps, in order: below the tracker's ``min_samples`` is
        INSUFFICIENT_DATA; one unique value is STATIC; every value unique is
        RANDOM; fewer observations than the enabled segment methods need
        (one per segment) is INSUFFICIENT_DATA again, with a reason naming
        the segment count; otherwise the methods decide STABLE / UNSTABLE.
        The segment floor sits after STATIC and RANDOM so those two stay on
        the tracker's floor alone: three identical values are STATIC under
        any segment count. The effective minimum for a STABLE / UNSTABLE
        verdict is therefore the larger of ``min_samples`` and the segment
        count when a segment method is enabled, and ``min_samples`` alone
        otherwise.
        """
        n_have = len(self.change_series)
        if n_have < self.min_samples:
            return Classification(
                type="INSUFFICIENT_DATA",
                reason=f"Not enough data (have {n_have}, need {self.min_samples})"
            )
        elif len(self.unique_set) == 1:
            return Classification(
                type="STATIC",
                reason="Unique set size is 1"
            )
        elif len(self.unique_set) == n_have:
            return Classification(
                type="RANDOM",
                reason=f"Unique set size equals number of samples ({n_have})"
            )
        elif n_have < self.stability_classifier.min_samples:
            n_segments = self.stability_classifier.n_segments
            return Classification(
                type="INSUFFICIENT_DATA",
                reason=f"Not enough data for {n_segments} segments (have {n_have}, need {n_segments})"
            )
        stable = self._is_stable()
        return Classification(
            type="STABLE" if stable else "UNSTABLE",
            reason=self._stability_note,
        )

    def _is_stable(self) -> bool:
        """Stability verdict under the configured classification methods.

        Builds ``_stability_note``, which is ``classify()``'s whole reason
        string. The note names every enabled method, what it found, and how
        the decision rule resolved -- with four selectable methods and two
        decision rules, naming only the verdict would leave a reader unable
        to tell which method drove it.
        """
        clf = self.stability_classifier
        verdicts = clf.verdicts(self.change_series, timestamps=self._aligned_timestamps())
        n_stable, n_total = sum(verdicts.values()), len(verdicts)
        verdict = clf.decide(verdicts)
        details = clf.get_last_details()
        self._stability_note = "; ".join(
            [details[name] for name in verdicts]
            + [f"decision={clf.classification.decision} ({n_stable}/{n_total}) -> "
               f"{'STABLE' if verdict else 'UNSTABLE'}"]
        )
        return verdict

    def _aligned_timestamps(self) -> List[float] | None:
        """Timestamps to classify with, or None to fall back to the index
        axis."""
        if (
            self.classification.needs_timestamps
            and len(self.timestamps) == len(self.change_series)
        ):
            return self.timestamps
        return None

    def merged(self, other: SingleTracker) -> Self:
        """Merge model state and append the source's recorded observations."""
        if not isinstance(other, SingleStabilityTracker):
            return super().merged(other)
        if self.add_value_fn != other.add_value_fn:
            raise ValueError(
                f"Cannot merge incompatible value handlers {self.add_value_fn!r} and {other.add_value_fn!r}"
            )

        result = self.copy()
        if result._merge_tracker_state is None:
            result.unique_set.update(other.unique_set)
        else:
            result._merge_tracker_state(result, other)
        result.change_series.extend(other.change_series)
        result.timestamps.extend(other.timestamps)
        result.extra_state.update({
            key: deepcopy(value) for key, value in other.extra_state.items()
            if key not in result.extra_state
        })
        return result

    def changes_since(self, previous: SingleTracker) -> Self | None:
        """Extract new observations and model state from this tracker."""
        if not isinstance(previous, SingleStabilityTracker):
            return super().changes_since(previous)

        runs = self.change_series.runs_after(len(previous.change_series))
        values = self.unique_set - previous.unique_set
        timestamps = self.timestamps[len(previous.timestamps):]
        extra_state = {
            key: value for key, value in self.extra_state.items()
            if key not in previous.extra_state
        }
        if self._tracker_state_changes is not None:
            extra_state.update(self._tracker_state_changes(self, previous))
        if not (runs or values or timestamps or extra_state):
            return None

        state = self.to_state()
        state.update(runs=runs, unique_set=list(values), timestamps=timestamps, extra_state=extra_state)
        return self.from_state(deepcopy(state))

    def to_state(self) -> Dict[str, Any]:
        """Serialize tracker state to a plain dict (must be msgpack-
        compatible)."""
        return {
            "type": self.__class__.__name__,
            "module": self.__class__.__module__,
            "min_samples": self.min_samples,
            "classification": self.classification.model_dump(),
            "timestamps": self.timestamps,
            "add_value_fn": self.add_value_fn,
            "detector_config": self.detector_config,
            "runs": self.change_series.runs(),
            "unique_set": list(self.unique_set),
            "extra_state": self.extra_state,
        }

    @classmethod
    def from_state(cls, state: Dict[str, Any]) -> Self:
        """Restore tracker from a state dict produced by to_state().

        Every optional key is read with .get(): a snapshot old enough to still
        carry the removed `expand_value` predates `add_value_fn` too, so
        indexing here would KeyError on exactly the states this tolerance is
        for. The same applies to the classification block -- snapshots written
        before the four-method split carry `segmentation` / `require_declining`
        / `incline_threshold` instead, and those from 0.5.3 carry
        `segment_thresholds` at top level; _classification_from_state
        translates both.
        """
        state = restore_tracker_options(state)
        classification = _classification_from_state(state)
        tracker = cls(
            min_samples=state["min_samples"],
            classification=classification,
            add_value_fn=state.get("add_value_fn", "default"),
            detector_config=state.get("detector_config"),
        )
        runs = [(bool(r[0]), int(r[1])) for r in state["runs"]]
        tracker.change_series._runs = runs
        tracker.change_series._len = sum(count for _, count in runs)
        tracker.unique_set = {
            tuple(v) if isinstance(v, list) else v for v in state["unique_set"]
        }
        tracker.timestamps = [float(t) for t in state.get("timestamps", [])]
        tracker.extra_state = state.get("extra_state", {})
        if tracker._restore_tracker_state is not None:
            tracker._restore_tracker_state(tracker)
        return tracker

    def __repr__(self) -> str:
        # show only part of the series for brevity
        series_str = list_preview_str(self.change_series)
        unique_set_str = "{" + ", ".join(map(str, list_preview_str(self.unique_set))) + "}"
        RLE_str = list_preview_str(self.change_series.runs())
        return (
            f"{self.__class__.__name__}(verdict={self.classify()}, change_series={series_str}, "
            f"unique_set={unique_set_str}, RLE={RLE_str})"
        )


class MultiStabilityTracker(MultiTracker):
    """Tracks multiple features (e.g. variables or variable combos) using
    individual trackers."""

    def get_features_by_classification(
        self,
        classification_type: Literal["INSUFFICIENT_DATA", "STATIC", "RANDOM", "STABLE", "UNSTABLE"]
    ) -> List[str]:
        """Get a list of variable names that are classified as the given
        type."""
        variables = []
        for name, tracker in self.single_trackers.items():
            classification = tracker.classify()
            if classification.type == classification_type:
                variables.append(name)
        return variables


class EventStabilityTracker(EventTracker):
    """Event data structure that tracks the stability of each event over time /
    number of events."""

    def __init__(
        self,
        converter_function: Callable[[Any], Any] = lambda x: x,
        classification: "ClassificationMethods | Dict[str, Any] | None" = None,
        add_value_fn: str = "default",
        detector_config: Dict[str, Any] | None = None,
    ) -> None:
        self.multi_tracker: MultiStabilityTracker  # for type hinting

        def make_tracker() -> SingleStabilityTracker:
            return SingleStabilityTracker(
                classification=classification,
                add_value_fn=add_value_fn,
                detector_config=detector_config,
            )

        # Mirror class identity onto the closure so dump()/load() can resolve
        # the underlying SingleStabilityTracker via its module + qualname.
        make_tracker.__name__ = SingleStabilityTracker.__name__
        make_tracker.__module__ = SingleStabilityTracker.__module__

        super().__init__(
            single_tracker_type=make_tracker,
            multi_tracker_type=MultiStabilityTracker,
            converter_function=converter_function,
        )

    def get_features_by_classification(
        self, classification_type: Literal["INSUFFICIENT_DATA", "STATIC", "RANDOM", "STABLE", "UNSTABLE"]
    ) -> List[str]:
        """Get a list of variable names that are classified as the given
        type."""
        return self.multi_tracker.get_features_by_classification(classification_type)

    @staticmethod
    def _with_store_options(tracker_state: Dict[str, Any], options: Dict[str, Any]) -> Dict[str, Any]:
        """Restored trackers use the store's detector params and
        classification, as the trackers it creates later do."""
        overrides = {
            name: options[name] for name in ("add_value_fn", "detector_config")
            if options.get(name) is not None
        }
        if options.get("classification") is not None:
            overrides["classification"] = _as_methods(options["classification"]).model_dump()
        return {**tracker_state, **overrides}
