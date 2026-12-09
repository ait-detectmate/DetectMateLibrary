from detectmatelibrary.common._config import generate_events_config
from detectmatelibrary.common._config._compile import get_global_variables, get_instance_variables
from detectmatelibrary.common._core_op._fed_component import FedOperations
from detectmatelibrary.bases.base_detectors import (
    SingleStabilityTracker, VariableDetector, VariableDetectorConfig
)
from detectmatelibrary.detectors.new_value_combo_detector import get_combo
from detectmatelibrary.constants import GLOBAL_EVENT_ID
from detectmatelibrary.schemas import ParserSchema, DetectorSchema
from detectmatelibrary.tools.logging import logger

from collections import OrderedDict
from contextlib import ExitStack, nullcontext
from copy import deepcopy
from typing import Any, ContextManager, Dict, List, Optional, Tuple, cast
from typing_extensions import override

from pydantic import Field, model_validator


class MissingValueDetectorConfig(VariableDetectorConfig):
    method_type: str = Field(
        default="missing_value_detector", description="Indicates what type of method it is."
    )
    default_interval: int = Field(
        default=3600,
        ge=1,
        description=(
            "Seconds of log time a value learned in training may stay unseen "
            "before it is reported missing."
        ),
    )
    realert_interval: int = Field(
        default=36000,
        ge=1,
        description=(
            "Seconds of log time after a report before a value that is still "
            "missing is reported again. Must be >= default_interval."
        ),
    )
    combine_values: bool = Field(
        default=True,
        description=(
            "Track the variables of an instance together, as one tuple of values. "
            "False tracks each variable on its own."
        ),
    )

    @model_validator(mode="after")
    def _validate_realert_interval(self) -> "MissingValueDetectorConfig":
        if self.realert_interval < self.default_interval:
            raise ValueError("realert_interval must be >= default_interval")
        return self


class MissingValueDetector(VariableDetector):
    """Detect values seen in training that stop appearing in the logs.

    Time is log time (the parser's ``Time`` header variable), not the
    clock: every log with a readable ``Time`` checks all learned values,
    so the detector reports nothing while no log comes in. Each tracker
    keeps, in ``extra_state``, when each of its values was last seen and
    until when a reported value stays quiet.
    """

    def __init__(
        self,
        name: str = "MissingValueDetector",
        config: MissingValueDetectorConfig | dict[str, Any] = MissingValueDetectorConfig(),
    ) -> None:
        if isinstance(config, dict):
            config = MissingValueDetectorConfig.from_dict(config, name)
        super().__init__(name=name, config=config)
        self.config: MissingValueDetectorConfig  # type narrowing for IDE
        # Latest log time seen. Not part of the saved state: after a restart
        # the first log is measured against the saved last-seen times.
        self.latest_time = 0
        self._warned_no_time = False

    # ---- trackers -----------------------------------------------------------

    def _event_data_kwargs(self) -> Optional[Dict[str, Any]]:
        # with combine_values, one tracker per group holds tuples of values,
        # as in the New Value Combo Detector
        return {"converter_function": get_combo} if self.config.combine_values else None

    def _auto_conf_kwargs(self) -> Optional[Dict[str, Any]]:
        # the configure phase classifies individual variables, with the
        # present/missing signal of add_value()
        return self._stability_kwargs()

    def _sync_from_state(self) -> None:
        super()._sync_from_state()
        # a saved state keeps only the JSON-serializable tracker kwargs, so
        # after loading, the converter that builds the tuples is set again
        kwargs = self._event_data_kwargs()
        if kwargs:
            self.persistency.event_struct.data_kwargs.update(kwargs)
            for event_tracker in self.persistency.get_events_data().values():
                event_tracker.converter_function = kwargs["converter_function"]

    def _event_variables(self, input_: ParserSchema) -> List[Dict[str, Any]]:
        if not self.config.combine_values:
            return super()._event_variables(input_)
        # every instance is its own tuple; an instance missing one of its
        # variables is left out, and the empty group keeps the event recorded
        # as seen
        return list(get_instance_variables(input_, self.config.events).values()) or [{}]

    def _global_groups(self, input_: ParserSchema) -> List[Dict[str, Any]]:
        """The global variables of ``input_``, one dict per group that is
        tracked on its own."""
        if not self.config.combine_values:
            global_vars = get_global_variables(input_, self.config.global_instances)
            return [global_vars] if global_vars else []
        # every global instance is its own tuple, as an event instance is; an
        # instance missing one of its variables is left out
        groups: List[Dict[str, Any]] = []
        for instance in self.config.global_instances.values():
            names = list(instance.header_variables)
            if names and all(name in input_["headerVariables"] for name in names):
                groups.append({name: input_["headerVariables"][name] for name in names})
        return groups

    # ---- helpers ------------------------------------------------------------

    def _log_time(self, input_: ParserSchema) -> int:
        """Log time of ``input_`` in seconds; 0 when it has none."""
        log_time = int(self._time_handler.parse_timestamp(input_["headerVariables"].get("Time", "")))
        if log_time <= 0 and not self._warned_no_time:
            self._warned_no_time = True
            logger.warning(
                f"[{self.name}] skipped a log without a readable Time. This detector "
                "measures log time; check that the parser's log_format captures <Time>."
            )
        return log_time

    def _as_tracked(self, variables: Dict[str, Any]) -> Dict[Any, Any]:
        """``variables`` keyed as the trackers key them."""
        if self.config.combine_values and variables:
            return cast(Dict[Any, Any], get_combo(variables))
        return variables

    def _monitored(self, input_: ParserSchema) -> List[Tuple[Any, Any, Any]]:
        """Monitored values of ``input_`` as (event ID, tracker key, value)."""
        found: List[Tuple[Any, Any, Any]] = []
        for group in self._event_variables(input_):
            for key, value in self._as_tracked(group).items():
                found.append((input_["eventID"], key, value))
        for group in self._global_groups(input_):
            for key, value in self._as_tracked(group).items():
                found.append((GLOBAL_EVENT_ID, key, value))
        return found

    def _state_lock(self) -> ContextManager[Any]:
        """The lock ``export_state`` and a running saver hold while they read
        the stores."""
        return self.saver.locked() if self.saver is not None else nullcontext()

    # ---- federation ---------------------------------------------------------

    def _own_times(self) -> Dict[Tuple[Any, Any], Dict[str, Any]]:
        """This detector's last-seen and realert times, by event and key."""
        return {
            (event_id, key): {
                name: deepcopy(tracker.extra_state[name])
                for name in ("last_seen", "realert_at") if name in tracker.extra_state
            }
            for event_id, event_tracker in self.persistency.get_events_data().items()
            for key, tracker in cast(Dict[Any, SingleStabilityTracker], event_tracker.get_data()).items()
        }

    def _keep_own_times(self, times: Dict[Tuple[Any, Any], Dict[str, Any]]) -> None:
        """Give every tracker this detector's own times back for the values it
        still knows; a value learned from another detector is checked once this
        detector has seen it."""
        for event_id, event_tracker in self.persistency.get_events_data().items():
            trackers = cast(Dict[Any, SingleStabilityTracker], event_tracker.get_data())
            for key, tracker in trackers.items():
                own = times.get((event_id, key), {})
                known = tracker.unique_set
                for name in ("last_seen", "realert_at"):
                    kept = {value: time for value, time in own.get(name, {}).items() if value in known}
                    if kept:
                        tracker.extra_state[name] = kept
                    else:
                        tracker.extra_state.pop(name, None)

    @override
    def load_binary(self, binary: bytes) -> None:
        """Take the learned values of a federated state; the last-seen and
        realert times stay this detector's own."""
        with self._state_lock():
            own = self._own_times()
            super().load_binary(binary)
            self._keep_own_times(own)

    @override
    def aggregate_strategy(self, components: set[FedOperations]) -> None:
        """Merge the learned values; each detector keeps its own times.

        The locks stay held, in the order the merge takes them, until
        every detector has its own times back, so no save or detection
        step sees another detector's times in place of its own.
        """
        detectors = cast(set["MissingValueDetector"], components) | {self}
        with ExitStack() as locks:
            for detector in sorted(detectors, key=lambda each: id(each.persistency._lock)):
                locks.enter_context(detector._state_lock())
            own = {detector: detector._own_times() for detector in detectors}
            super().aggregate_strategy(components)
            for detector, times in own.items():
                detector._keep_own_times(times)

    def _mark_seen(self, monitored: List[Tuple[Any, Any, Any]], log_time: int) -> None:
        """Record ``log_time`` as last seen for each learned value of a log.

        An older log does not move a last-seen time back. A reported
        value is quiet until its realert time; seen again at or after
        that time, it is back to normal.
        """
        known_events = self.persistency.get_events_data()
        for event_id, key, value in monitored:
            event_tracker = known_events.get(event_id)
            if event_tracker is None:
                continue
            tracker = cast(Dict[Any, SingleStabilityTracker], event_tracker.get_data()).get(key)
            if tracker is None or value not in tracker.unique_set:
                continue
            last_seen: Dict[Any, int] = tracker.extra_state.setdefault("last_seen", {})
            last_seen[value] = max(last_seen.get(value, log_time), log_time)
            realert_at: Dict[Any, int] = tracker.extra_state.get("realert_at", {})
            if value in realert_at and log_time >= realert_at[value]:
                del realert_at[value]

    def _overdue(self) -> Dict[str, List[str]]:
        """One message per value unseen for more than default_interval, grouped
        by alert key; starts the realert time of each reported value."""
        found: Dict[str, List[str]] = {}
        interval = self.config.default_interval
        for event_id, event_tracker in self.persistency.get_events_data().items():
            trackers = cast(Dict[Any, SingleStabilityTracker], event_tracker.get_data())
            for key, tracker in trackers.items():
                last_seen: Dict[Any, int] = tracker.extra_state.get("last_seen", {})
                for value, seen in last_seen.items():
                    if tracker.extra_state.get("realert_at", {}).get(value, 0) > self.latest_time:
                        continue  # reported before and still within realert_interval
                    overdue = self.latest_time - seen - interval
                    if overdue > 0:
                        realert_at = tracker.extra_state.setdefault("realert_at", {})
                        realert_at[value] = self.latest_time + self.config.realert_interval
                        alert_key = self._alert_key(event_id, key, event_id == GLOBAL_EVENT_ID)
                        found.setdefault(alert_key, []).append(
                            f"Missing value: {value!r} overdue {overdue}s (interval {interval})"
                        )
        return found

    # ---- auto-configuration -------------------------------------------------

    def add_value(self, tracker: SingleStabilityTracker, value: Any) -> None:
        """Add a value to the tracker (present/missing semantics).

        ``value`` is ``(value, log time)``, as ``configure()`` passes it. As
        in detection, a value is missing once it has not been seen for more
        than default_interval seconds of log time, and an older log does not
        move a last-seen time back. A step is a change when its value is new
        or comes back from missing, or when another value of the variable
        goes missing at it; ``outages`` counts each time a value went missing.
        """
        value, log_time = value
        interval = self.config.default_interval
        state = tracker.extra_state
        # values not missing, with the log time they were last seen, in the
        # order they were seen: oldest first while the logs come in time order
        present: "OrderedDict[Any, int]" = state.setdefault("present", OrderedDict())
        missing: Dict[Any, int] = state.setdefault("missing", {})
        last_seen = present.get(value, missing.get(value))
        if last_seen is not None and log_time <= last_seen:
            tracker.change_series.append(False)  # an older log changes nothing
            return
        now = state["latest"] = max(state.get("latest", log_time), log_time)
        change = value not in tracker.unique_set
        if value in missing:
            change = True
            del missing[value]
        elif last_seen is not None:
            del present[value]
            if log_time - last_seen > interval:  # back after a gap no step of the variable noticed
                change = True
                state["outages"] = state.get("outages", 0) + 1
        present[value] = log_time
        while present:
            oldest = next(iter(present))
            if now - present[oldest] <= interval:
                break
            missing[oldest] = present.pop(oldest)
            state["outages"] = state.get("outages", 0) + 1
            change = True
        tracker.unique_set.add(value)
        tracker.change_series.append(change)

    def configure(self, input_: ParserSchema) -> None:  # type: ignore
        log_time = self._log_time(input_)
        if log_time <= 0:
            return
        # as VariableDetector.configure, but every value comes with its log
        # time: the add_value() hook gets no time of its own
        self.auto_conf_persistency.ingest_event(
            event_id=input_["eventID"],
            event_template=input_["template"],
            variables=[(value, log_time) for value in input_["variables"]],
            named_variables={name: (value, log_time) for name, value in input_["headerVariables"].items()},
            timestamp=self._timestamps.read(input_),
        )

    def set_configuration(self) -> None:
        """As VariableDetector.set_configuration, but a variable with a single
        value is picked only if that value always came back within
        default_interval: STATIC is decided before the changes are looked at."""
        variables: Dict[Any, Any] = {}
        auto = self.config.auto_config_params
        for event_id, tracker in self.auto_conf_persistency.get_events_data().items():
            trackers = cast(Dict[Any, SingleStabilityTracker], tracker.get_data())
            stable = tracker.get_features_by_classification("STABLE") if auto.use_stable_vars else []
            static = tracker.get_features_by_classification("STATIC") if auto.use_static_vars else []
            static = [name for name in static if not trackers[name].extra_state.get("outages")]
            if stable or static:
                # one instance per variable, as rated: a tuple of one with combine_values
                variables[event_id] = [(name,) for name in stable + static]

        self.config.events = generate_events_config(variables, self.name)
        self.config.auto_config = False
        if not self.config.events.events:
            logger.warning(
                f"[{self.name}] auto_config=True generated an empty configuration. "
                "No stable variables were found in configure-phase data. "
                "The detector will produce no alerts."
            )

    # ---- lifecycle (overrides base: every log checks all learned values) ----

    def train(self, input_: ParserSchema) -> None:  # type: ignore
        log_time = self._log_time(input_)
        if log_time <= 0:
            return
        # as VariableDetector.train, but with combine_values each global instance is its own group
        for variables in self._event_variables(input_):
            self._ingest(input_, variables, input_["eventID"])
        for variables in self._global_groups(input_):
            self._ingest(input_, variables, GLOBAL_EVENT_ID)
        monitored = self._monitored(input_)
        with self._state_lock():
            self.latest_time = max(self.latest_time, log_time)
            self._mark_seen(monitored, log_time)

    def detect(self, input_: ParserSchema, output_: DetectorSchema) -> bool:  # type: ignore
        log_time = self._log_time(input_)
        if log_time <= 0:
            return False
        monitored = self._monitored(input_)
        with self._state_lock():
            self.latest_time = max(self.latest_time, log_time)
            # every log checks every learned value, before its own values are
            # marked, so a value that returns after a long gap is reported on
            # its own log
            found = self._overdue()
            self._mark_seen(monitored, log_time)

        if found:
            output_["score"] = float(sum(len(messages) for messages in found.values()))
            output_["description"] = self._description()
            output_["alertDetails"].update({key: "; ".join(messages) for key, messages in found.items()})
            return True
        return False

    def _description(self) -> str:
        return (
            f"{self.name} detects values seen in training that were not seen "
            f"for more than {self.config.default_interval}s of log time as anomalies."
        )
