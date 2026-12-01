from detectmatelibrary.common._config._compile import get_global_variables, get_instance_variables
from detectmatelibrary.bases.base_detectors import (
    SingleStabilityTracker, VariableDetector, VariableDetectorConfig
)
from detectmatelibrary.detectors.new_value_combo_detector import get_combo
from detectmatelibrary.constants import GLOBAL_EVENT_ID
from detectmatelibrary.schemas import ParserSchema, DetectorSchema
from detectmatelibrary.tools.logging import logger

from contextlib import nullcontext
from typing import Any, ContextManager, Dict, List, Optional, Tuple, cast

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
        return None  # the configure phase classifies individual variables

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
