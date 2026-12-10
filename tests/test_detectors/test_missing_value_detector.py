"""Tests for MissingValueDetector class.

This module tests the MissingValueDetector implementation including:
- Initialization and configuration
- Training: learning values and the log time they were last seen
- Detection of learned values that are not seen within default_interval,
  checked on every log
- combine_values: one tuple per instance or each variable on its own
- The realert window, the state kept across a restart and the lock it is
  changed under
- Parity with the AMiner MissingMatchPathValueDetector on its own examples
- Where it deliberately differs from AMiner
"""
from detectmatelibrary.bases.base_detectors import PersistConfig, SingleStabilityTracker, TrackerDetector
from detectmatelibrary.detectors.missing_value_detector import (
    MissingValueDetector,
    MissingValueDetectorConfig,
)
from detectmatelibrary.helper.select_component import selectComponent
from detectmatelibrary.utils.data_buffer import BufferMode
from detectmatelibrary.constants import GLOBAL_EVENT_ID
from detectmatelibrary.parsers.template_matcher import MatcherParser
from detectmatelibrary.helper.from_to import From
import detectmatelibrary.schemas as sc
from detectmatelibrary.utils.aux import time_test_mode
from tests.test_data import AUDIT_LOG, AUDIT_TEMPLATES, TRAIN_UNTIL

from pydantic import ValidationError

import pytest
import ast
import logging
import re
import threading

# Set time test mode for consistent timestamps
time_test_mode()


def _config(default_interval: int = 10, realert_interval: int = 60, **params):
    return {
        "detectors": {
            "MissingValueDetector": {
                "method_type": "missing_value_detector",
                "auto_config": False,
                "params": {
                    "default_interval": default_interval, "realert_interval": realert_interval, **params
                },
                "events": {
                    1: {
                        "user": {
                            "header_variables": [{"pos": "User"}]
                        }
                    }
                }
            }
        }
    }


def _log(time, user=None, event_id=1, log_id="1"):
    """A parsed log of event 1 at log time `time`; without `user` the log lacks
    the monitored variable."""
    header_variables = {"Time": str(time)}
    if user is not None:
        header_variables["User"] = user
    return sc.ParserSchema({
        "parserType": "test",
        "eventID": event_id,
        "template": "test template",
        "variables": [],
        "logID": log_id,
        "parsedLogID": log_id,
        "parserID": "test_parser",
        "log": "test log message",
        "headerVariables": header_variables,
    })


def _train(detector, entries):
    for time, user in entries:
        detector.train(_log(time, user))


def _alerts(detector, entries):
    """(log time, alert details) for every log that raised an alert; an entry
    is (time, user) or (time, user, event ID)."""
    found = []
    for time, user, *event_id in entries:
        output = sc.DetectorSchema()
        if detector.detect(_log(time, user, *event_id), output):
            found.append((time, dict(output["alertDetails"])))
    return found


def _missing(*reports, interval=10, combine_values=True):
    """The alert details for (user, overdue) pairs, in the order reported.

    With combine_values (the default) a user is tracked as a one-value
    tuple.
    """
    if combine_values:
        key, values = "EventID 1 - ('User',)", [((user,), overdue) for user, overdue in reports]
    else:
        key, values = "EventID 1 - User", list(reports)
    return {key: "; ".join(
        f"Missing value: {value!r} overdue {overdue}s (interval {interval})" for value, overdue in values
    )}


# alice and bob alternate from 1000 to 1009
_ALTERNATING = [(1000 + i, "alice" if i % 2 == 0 else "bob") for i in range(10)]


def _pair_config(combine_values):
    config = _config(combine_values=combine_values)
    config["detectors"]["MissingValueDetector"]["events"] = {
        1: {"login": {"header_variables": [{"pos": "User"}, {"pos": "Host"}]}}
    }
    return config


def _pair_log(time, user=None, host=None):
    log = _log(time, user)
    if host is not None:
        log["headerVariables"]["Host"] = host
    return log


# alice logs in on web-1 and bob on web-2
_PAIR_TRAINING = [
    (1000, "alice", "web-1"), (1001, "bob", "web-2"), (1002, "alice", "web-1"), (1003, "bob", "web-2")
]


def _pair_detector(combine_values):
    detector = MissingValueDetector(config=_pair_config(combine_values))
    for time, user, host in _PAIR_TRAINING:
        detector.train(_pair_log(time, user, host))
    return detector


def _pair_alerts(detector, entries):
    found = []
    for time, user, host in entries:
        output = sc.DetectorSchema()
        if detector.detect(_pair_log(time, user, host), output):
            found.append((time, dict(output["alertDetails"])))
    return found


def _missing_pair(pair, overdue):
    return {"EventID 1 - ('User', 'Host')": f"Missing value: {pair!r} overdue {overdue}s (interval 10)"}


def _global_config(instances, combine_values=True):
    """Global instances only, {instance name: [header variable, ...]}."""
    config = _config(combine_values=combine_values)
    detector_config = config["detectors"]["MissingValueDetector"]
    del detector_config["events"]
    detector_config["global"] = {
        name: {"header_variables": [{"pos": variable} for variable in variables]}
        for name, variables in instances.items()
    }
    return config


def _host_log(time, **header_variables):
    """A log of event 7, which no instance configures, with the given header
    variables."""
    log = _log(time, event_id=7)
    log["headerVariables"].update(header_variables)
    return log


def _global_alerts(detector, entries):
    """Like _alerts, for entries (time, {header variable: value})."""
    found = []
    for time, header_variables in entries:
        output = sc.DetectorSchema()
        if detector.detect(_host_log(time, **header_variables), output):
            found.append((time, dict(output["alertDetails"])))
    return found


class TestMissingValueDetectorInitialization:
    """Test MissingValueDetector initialization and configuration."""

    def test_default_initialization(self):
        detector = MissingValueDetector()

        assert detector.name == "MissingValueDetector"
        assert detector.config.method_type == "missing_value_detector"
        assert detector.config.default_interval == 3600
        assert detector.config.realert_interval == 36000
        assert detector.config.combine_values is True
        assert detector.data_buffer.mode == BufferMode.NO_BUF
        assert detector.input_schema == sc.ParserSchema
        assert detector.output_schema == sc.DetectorSchema
        assert hasattr(detector, "persistency")

    def test_custom_config_initialization(self):
        detector = MissingValueDetector(
            config=_config(default_interval=5, realert_interval=30, combine_values=False)
        )

        assert detector.config.default_interval == 5
        assert detector.config.realert_interval == 30
        assert detector.config.combine_values is False
        assert 1 in detector.config.events

    def test_non_positive_intervals_are_rejected(self):
        with pytest.raises(ValidationError):
            MissingValueDetectorConfig(default_interval=0)
        with pytest.raises(ValidationError):
            MissingValueDetectorConfig(realert_interval=-1)

    def test_realert_interval_below_default_interval_is_rejected(self):
        """As in AMiner's YAML schema, realert_interval is at least
        default_interval (check_interval there)."""
        with pytest.raises(ValidationError):
            MissingValueDetectorConfig(default_interval=60, realert_interval=30)
        with pytest.raises(ValidationError):
            MissingValueDetector(config=_config(default_interval=60, realert_interval=30))

        assert MissingValueDetectorConfig(default_interval=60, realert_interval=60).realert_interval == 60

    def test_selected_by_method_type(self):
        detector = selectComponent(_config(), "detectors")

        assert isinstance(detector, MissingValueDetector)
        assert detector.config.default_interval == 10


class TestMissingValueDetectorTraining:
    """Test that training learns the values and when they were last seen."""

    def test_train_records_last_seen(self):
        detector = MissingValueDetector(config=_config())
        _train(detector, [(100, "alice"), (101, "bob"), (105, "alice")])

        tracker = detector.persistency.get_events_data()[1].get_data()[("User",)]
        assert tracker.unique_set == {("alice",), ("bob",)}
        assert tracker.extra_state["last_seen"] == {("alice",): 105, ("bob",): 101}
        assert detector.latest_time == 105

    def test_train_skips_logs_without_time(self):
        detector = MissingValueDetector(config=_config())
        detector.train(_log("", "alice"))

        assert detector.persistency.get_events_data() == {}

    def test_older_training_log_moves_no_time_back(self):
        detector = MissingValueDetector(config=_config())
        _train(detector, [(1000, "alice"), (1030, "bob"), (1020, "alice"), (1015, "alice")])

        tracker = detector.persistency.get_events_data()[1].get_data()[("User",)]
        assert tracker.extra_state["last_seen"] == {("alice",): 1020, ("bob",): 1030}
        assert detector.latest_time == 1030


class TestMissingValueDetectorDetection:
    """Test detection of learned values that stop appearing."""

    def test_no_alert_while_values_keep_appearing(self):
        detector = MissingValueDetector(config=_config())
        _train(detector, _ALTERNATING)

        detection = [(1010 + i, "alice" if i % 2 == 0 else "bob") for i in range(100)]
        assert _alerts(detector, detection) == []

    def test_value_unseen_longer_than_default_interval_is_reported(self):
        detector = MissingValueDetector(config=_config())
        _train(detector, _ALTERNATING)

        # bob is last seen at 1019, alice keeps coming
        detection = [(1010 + i, "alice" if (i % 2 == 0 or i > 10) else "bob") for i in range(91)]
        assert _alerts(detector, detection) == [
            (1030, _missing(("bob", 1))),
            (1090, _missing(("bob", 61))),
        ]

    def test_alert_output(self):
        detector = MissingValueDetector(config=_config())
        _train(detector, [(1000, "alice")])

        output = sc.DetectorSchema()
        assert detector.detect(_log(1011, "bob"), output)
        assert output["score"] == 1.0
        assert output["description"] == (
            "MissingValueDetector detects values seen in training that were not seen "
            "for more than 10s of log time as anomalies."
        )
        assert dict(output["alertDetails"]) == _missing(("alice", 1))

    def test_every_overdue_value_is_reported(self):
        detector = MissingValueDetector(config=_config())
        _train(detector, [(1000, "alice"), (1000, "bob"), (1000, "carol")])

        output = sc.DetectorSchema()
        assert not detector.detect(_log(1010, "carol"), output)
        output = sc.DetectorSchema()
        assert detector.detect(_log(1011, "carol"), output)
        assert output["score"] == 2.0
        assert dict(output["alertDetails"]) == _missing(("alice", 1), ("bob", 1))

    def test_every_log_checks_all_values(self):
        """A log without the monitored variable, or of an event that is not
        configured, checks the learned values too (see
        TestMissingValueDetectorAMinerDifferences for AMiner)."""
        detector = MissingValueDetector(config=_config())
        _train(detector, [(1000, "alice"), (1001, "bob")])

        assert _alerts(detector, [(1011, None)]) == [(1011, _missing(("alice", 1)))]
        assert _alerts(detector, [(1012, None, 2)]) == [(1012, _missing(("bob", 1)))]

    def test_log_without_time_is_skipped(self):
        """A log without a readable Time neither checks nor counts as seen."""
        detector = MissingValueDetector(config=_config())
        # alice is overdue at 1011 already, but training does not check
        _train(detector, [(1000, "alice"), (1011, "bob")])

        assert _alerts(detector, [("", "alice"), (1012, "bob")]) == [(1012, _missing(("alice", 2)))]

    def test_warns_once_about_logs_without_time(self, caplog):
        """A parser that does not fill Time is reported once, not on every
        log."""
        detector = MissingValueDetector(config=_config())
        _train(detector, [(1000, "alice")])

        def warnings():
            return [r for r in caplog.records if "without a readable Time" in r.message]

        with caplog.at_level(logging.WARNING):
            detector.detect(_log(1001, "alice"), sc.DetectorSchema())
            assert warnings() == []
            for log in [_log("", "alice"), _log("", "bob")]:
                detector.detect(log, sc.DetectorSchema())
            detector.train(_log("", "alice"))
        assert len(warnings()) == 1

    def test_reported_value_stays_quiet_until_realert_time(self):
        detector = MissingValueDetector(config=_config())
        _train(detector, _ALTERNATING)

        # bob returns at 1040-1042 (inside the realert window) and at 1150-1152 (after it)
        detection = []
        for time in range(1011, 1200):
            detection.append((time, "alice"))
            if 1040 <= time <= 1042 or 1150 <= time <= 1152:
                detection.append((time, "bob"))
        assert _alerts(detector, detection) == [
            (1020, _missing(("bob", 1))),
            (1080, _missing(("bob", 28))),
            (1140, _missing(("bob", 88))),
        ]

    def test_value_returning_after_gap_is_reported_on_its_own_log(self):
        detector = MissingValueDetector(config=_config())
        _train(detector, [(1000 + i, "alice") for i in range(11)])

        assert _alerts(detector, [(1111, "alice"), (1112, "alice")]) == [(1111, _missing(("alice", 91)))]

    def test_unknown_value_triggers_check_but_is_not_learned(self):
        detector = MissingValueDetector(config=_config())
        _train(detector, [(1000 + i, "alice") for i in range(6)])

        assert _alerts(detector, [(1006 + i, "dave") for i in range(80)]) == [
            (1016, _missing(("alice", 1))),
            (1076, _missing(("alice", 61))),
        ]
        tracker = detector.persistency.get_events_data()[1].get_data()[("User",)]
        assert ("dave",) not in tracker.unique_set

    def test_global_instance(self):
        detector = MissingValueDetector(config=_global_config({"hosts": ["Host"]}))
        for time, host in [(1000, "web-1"), (1001, "web-2"), (1002, "web-1")]:
            detector.train(_host_log(time, Host=host))
        assert GLOBAL_EVENT_ID in detector.persistency.get_events_data()

        assert _global_alerts(detector, [(1012, {"Host": "web-1"})]) == [
            (1012, {"Global - ('Host',)": "Missing value: ('web-2',) overdue 1s (interval 10)"})
        ]


class TestMissingValueDetectorCombineValues:
    """combine_values: the variables of an instance as one tuple, or each
    variable on its own."""

    def test_combined_values_are_one_tuple(self):
        detector = _pair_detector(combine_values=True)

        trackers = detector.persistency.get_events_data()[1].get_data()
        assert list(trackers) == [("User", "Host")]
        assert trackers[("User", "Host")].unique_set == {("alice", "web-1"), ("bob", "web-2")}

    def test_each_variable_on_its_own(self):
        detector = _pair_detector(combine_values=False)

        trackers = detector.persistency.get_events_data()[1].get_data()
        assert trackers["User"].unique_set == {"alice", "bob"}
        assert trackers["Host"].unique_set == {"web-1", "web-2"}

    def test_log_missing_a_variable_does_not_count_as_seen(self):
        """With combine_values, a log lacking one of the variables does not
        renew the tuple; without it, the variables it has are renewed."""
        # from 1005 alice and bob keep logging in, without a host
        detection = [(t, "alice" if t % 2 else "bob", None) for t in range(1005, 1015)]

        combined = _pair_detector(combine_values=True)
        assert _pair_alerts(combined, detection) == [
            (1013, _missing_pair(("alice", "web-1"), 1)),
            (1014, _missing_pair(("bob", "web-2"), 1)),
        ]

        separate = _pair_detector(combine_values=False)
        assert _pair_alerts(separate, detection) == [
            (1013, {"EventID 1 - Host": "Missing value: 'web-1' overdue 1s (interval 10)"}),
            (1014, {"EventID 1 - Host": "Missing value: 'web-2' overdue 1s (interval 10)"}),
        ]

    def test_event_without_a_complete_instance_counts_as_seen(self):
        """As in the New Value Combo Detector, a training log without a
        complete instance still records its event as seen."""
        detector = MissingValueDetector(config=_pair_config(combine_values=True))
        detector.train(_pair_log(1000, "alice"))

        assert 1 in detector.persistency.get_events_seen()

    @pytest.mark.parametrize("combine_values", [True, False])
    def test_global_instances_are_tracked_on_their_own(self, combine_values):
        """Hosts and levels from two global instances are tracked apart, so new
        pairs still count as sightings of both; a host that stops is
        reported."""
        detector = MissingValueDetector(
            config=_global_config({"hosts": ["Host"], "levels": ["Level"]}, combine_values=combine_values)
        )
        for time, host, level in [(1000, "web-1", "INFO"), (1001, "web-2", "WARN")]:
            detector.train(_host_log(time, Host=host, Level=level))

        trackers = list(detector.persistency.get_events_data()[GLOBAL_EVENT_ID].get_data())
        assert trackers == ([("Host",), ("Level",)] if combine_values else ["Host", "Level"])

        # the pairs change from 1002 and web-2 stops after 1029; both levels go on
        detection = [
            (t, {"Host": "web-1", "Level": "WARN"} if t % 2 == 0 else
             {"Host": "web-2" if t < 1030 else "web-1", "Level": "INFO"})
            for t in range(1002, 1046)
        ]
        if combine_values:
            expected = {"Global - ('Host',)": "Missing value: ('web-2',) overdue 1s (interval 10)"}
        else:
            expected = {"Global - Host": "Missing value: 'web-2' overdue 1s (interval 10)"}
        assert _global_alerts(detector, detection) == [(1040, expected)]

    def test_global_log_missing_a_variable_is_left_out(self):
        """A log without one of a global instance's variables does not count
        for that instance, in training either."""
        detector = MissingValueDetector(config=_global_config({"node": ["Host", "Level"]}))
        for time, header_variables in [(1000, {"Host": "web-1", "Level": "INFO"}), (1001, {"Host": "web-1"})]:
            detector.train(_host_log(time, **header_variables))

        assert list(detector.persistency.get_events_data()[GLOBAL_EVENT_ID].get_data()) == [("Host", "Level")]
        detection = [(t, {"Host": "web-1", "Level": "INFO"}) for t in range(1002, 1016)]
        assert _global_alerts(detector, detection) == []


class TestMissingValueDetectorPersistence:
    """Test that the last-seen and realert times survive a restart."""

    @pytest.mark.parametrize("combine_values", [True, False])
    def test_state_survives_export_import(self, combine_values):
        detector = MissingValueDetector(config=_config(combine_values=combine_values))
        _train(detector, _ALTERNATING)
        assert _alerts(detector, [(1010 + i, "alice") for i in range(11)]) == [
            (1020, _missing(("bob", 1), combine_values=combine_values))
        ]

        restarted = MissingValueDetector(config=_config(combine_values=combine_values))
        restarted.import_state(detector.export_state())

        # bob was reported at 1020: quiet until 1080, then reported again
        detection = [(1021 + i, "alice") for i in range(60)]
        assert _alerts(restarted, detection) == [(1080, _missing(("bob", 61), combine_values=combine_values))]

    def test_persist_block_restores_state(self):
        config = MissingValueDetectorConfig.from_dict(_config(), "MissingValueDetector")
        config.persist = PersistConfig(path="memory://missing_value_persist/state", auto_load=True)
        detector = MissingValueDetector(config=config)
        _train(detector, _ALTERNATING)
        detector.saver.stop()  # final save, as on shutdown

        restarted = MissingValueDetector(config=config)
        assert _alerts(restarted, [(1010 + i, "alice") for i in range(11)]) == [(1020, _missing(("bob", 1)))]
        restarted.saver.stop()

    @pytest.mark.parametrize("load", ["import_state", "auto_load"])
    def test_values_learned_after_a_restart_are_tracked_as_tuples(self, load):
        """A saved state keeps no converter function, so it is set again on
        loading: values trained after a restart still form tuples, also in an
        event first seen after the restart."""
        config_dict = _config()
        config_dict["detectors"]["MissingValueDetector"]["events"][2] = {
            "user": {"header_variables": [{"pos": "User"}]}
        }
        config = MissingValueDetectorConfig.from_dict(config_dict, "MissingValueDetector")
        if load == "auto_load":
            config.persist = PersistConfig(path="memory://missing_value_relearn/state", auto_load=True)
        detector = MissingValueDetector(config=config)
        _train(detector, [(1000, "alice")])
        if load == "auto_load":
            detector.saver.stop()  # final save, as on shutdown
            restarted = MissingValueDetector(config=config)
        else:
            restarted = MissingValueDetector(config=config)
            restarted.import_state(detector.export_state())

        for time, user, event_id in [(1001, "bob", 1), (1001, "carol", 2), (1002, "alice", 1)]:
            restarted.train(_log(time, user, event_id))
        events = restarted.persistency.get_events_data()
        assert [list(events[event_id].get_data()) for event_id in (1, 2)] == [[("User",)], [("User",)]]
        carol = {"EventID 2 - ('User',)": "Missing value: ('carol',) overdue 1s (interval 10)"}
        assert _alerts(restarted, [(1012, "alice")]) == [(1012, {**_missing(("bob", 1)), **carol})]
        if restarted.saver is not None:
            restarted.saver.stop()

    def test_detect_waits_for_the_saver_lock(self):
        """The last-seen and realert times change under the lock that
        export_state() and the saver take, so a save never sees half of a
        detection step."""
        config = MissingValueDetectorConfig.from_dict(_config(), "MissingValueDetector")
        config.persist = PersistConfig(path="memory://missing_value_lock/state")
        detector = MissingValueDetector(config=config)
        _train(detector, _ALTERNATING)
        tracker = detector.persistency.get_events_data()[1].get_data()[("User",)]

        results = []
        with detector.saver.locked():
            worker = threading.Thread(
                target=lambda: results.append(detector.detect(_log(1030, "alice"), sc.DetectorSchema()))
            )
            worker.start()
            worker.join(timeout=0.5)
            assert worker.is_alive()
            assert tracker.extra_state["last_seen"][("alice",)] == 1008
            assert "realert_at" not in tracker.extra_state
        worker.join(timeout=30)

        assert results == [True]  # alice (last seen at 1008) and bob (1009) are overdue
        assert tracker.extra_state["last_seen"][("alice",)] == 1030
        assert tracker.extra_state["realert_at"] == {("alice",): 1090, ("bob",): 1090}
        detector.saver.stop()


class TestMissingValueDetectorFederation:
    """Federation exchanges the learned values; each detector keeps its own
    last-seen times."""

    def test_from_binary_keeps_learned_values(self):
        config = MissingValueDetectorConfig.from_dict(_config(), "MissingValueDetector")
        detector = MissingValueDetector(config=config)
        _train(detector, _ALTERNATING)

        copy = detector.from_binary(detector.to_binary())
        tracker = copy.persistency.get_events_data()[1].get_data()[("User",)]
        assert tracker.unique_set == {("alice",), ("bob",)}
        assert tracker.extra_state.get("last_seen", {}) == {}

        # alice is checked only once this detector has seen her
        assert _alerts(copy, [(2000 + i, "bob") for i in range(30)]) == []
        detection = [(2030, "alice")] + [(2031 + i, "bob") for i in range(11)]
        assert _alerts(copy, detection) == [(2041, _missing(("alice", 1)))]

    @staticmethod
    def _user_tracker(detector):
        return detector.persistency.get_events_data()[1].get_data()[("User",)]

    def test_aggregation_keeps_each_detectors_own_times(self):
        left = MissingValueDetector(config=_config())
        right = MissingValueDetector(config=_config())
        _train(left, _ALTERNATING)  # alice and bob up to 1009
        _train(right, [(1500 + i, "carol" if i % 2 == 0 else "bob") for i in range(10)])

        left + right
        left.aggregate()

        for detector in (left, right):
            assert self._user_tracker(detector).unique_set == {("alice",), ("bob",), ("carol",)}
        assert self._user_tracker(left).extra_state["last_seen"] == {("alice",): 1008, ("bob",): 1009}
        assert self._user_tracker(right).extra_state["last_seen"] == {("carol",): 1508, ("bob",): 1509}
        # right has never seen alice, so it does not report her
        assert _alerts(right, [(1515, "bob"), (1525, "bob")]) == [(1525, _missing(("carol", 7)))]

    def test_aggregation_keeps_each_detectors_own_realert_times(self):
        left = MissingValueDetector(config=_config())
        right = MissingValueDetector(config=_config())
        _train(left, _ALTERNATING)  # alice and bob up to 1009
        _train(right, [(1500 + i, "bob") for i in range(10)])
        _alerts(left, [(1020, None)])  # reports alice and bob, quiet until 1080

        left + right
        left.aggregate()

        assert self._user_tracker(left).extra_state["realert_at"] == {("alice",): 1080, ("bob",): 1080}
        assert "realert_at" not in self._user_tracker(right).extra_state

    def test_stack_later_keeps_the_remote_times(self):
        central = MissingValueDetector(config=_config())
        remote = MissingValueDetector(config=_config())
        _train(central, _ALTERNATING)
        _train(remote, [(1500 + i, "bob") for i in range(10)])

        central.stack(remote.to_binary())
        remote.load_binary(central.aggregate(unstack=True))

        assert self._user_tracker(remote).unique_set == {("alice",), ("bob",)}
        assert self._user_tracker(remote).extra_state["last_seen"] == {("bob",): 1509}
        assert _alerts(remote, [(1515, "bob")]) == []

    def test_load_binary_forgets_the_times_of_values_it_no_longer_knows(self):
        detector = MissingValueDetector(config=_config())
        other = MissingValueDetector(config=_config())
        _train(detector, _ALTERNATING)  # alice and bob up to 1009
        _alerts(detector, [(1020, None)])  # reports alice and bob, quiet until 1080
        _train(other, [(1500 + i, "carol") for i in range(10)])

        detector.load_binary(other.to_binary())

        tracker = self._user_tracker(detector)
        assert tracker.unique_set == {("carol",)}
        assert "last_seen" not in tracker.extra_state
        assert "realert_at" not in tracker.extra_state
        # alice and bob are no longer known, so they are not reported
        assert _alerts(detector, [(1090 + i, "alice") for i in range(30)]) == []

    def test_save_during_aggregation_waits_for_the_own_times(self, monkeypatch):
        """The merge gives every detector the times of the one that aggregates;
        a save from another thread waits until each detector has its own times
        back."""
        detectors = []
        for name in ("left", "right"):
            config = MissingValueDetectorConfig.from_dict(_config(), "MissingValueDetector")
            config.persist = PersistConfig(path=f"memory://missing_value_fed_{name}/state")
            detectors.append(MissingValueDetector(config=config))
        left, right = detectors
        _train(left, _ALTERNATING)
        _train(right, [(1500 + i, "carol" if i % 2 == 0 else "bob") for i in range(10)])

        merge = TrackerDetector.aggregate_strategy
        saved, workers = [], []

        def merge_then_save(detector, components):
            merge(detector, components)
            worker = threading.Thread(target=lambda: saved.append(right.export_state()))
            worker.start()
            worker.join(timeout=0.5)
            assert worker.is_alive()
            workers.append(worker)

        monkeypatch.setattr(TrackerDetector, "aggregate_strategy", merge_then_save)
        left + right
        left.aggregate()
        workers[0].join(timeout=30)

        restored = MissingValueDetector(config=_config())
        restored.import_state(saved[0])
        assert self._user_tracker(restored).extra_state["last_seen"] == {("carol",): 1508, ("bob",): 1509}
        for detector in detectors:
            detector.saver.stop()


class TestMissingValueDetectorAutoConfig:
    """Test that the configure phase picks the variables to monitor."""

    def test_configure_phase_picks_stable_variable(self):
        config = MissingValueDetectorConfig(default_interval=10, data_use_configure=40, data_use_training=40)
        detector = MissingValueDetector(config=config)

        def host_log(i, host):
            log = _log(3000 + i, event_id=1, log_id=str(i))
            log["headerVariables"]["Host"] = host
            log["headerVariables"]["Pid"] = str(1000 + i)  # a new value on every log: not picked
            return log

        alerts = []
        for i in range(91):
            # web-1 and web-2 alternate during configuration and training, then only web-1 logs
            host = "web-1" if (i % 2 == 0 or i >= 80) else "web-2"
            if (alert := detector.process(host_log(i, host))) is not None:
                alerts.append((3000 + i, dict(alert["alertDetails"])))

        assert detector.config.auto_config is False
        assert alerts == [
            (3090, {"EventID 1 - ('Host',)": "Missing value: ('web-2',) overdue 1s (interval 10)"})
        ]

    def test_signal_flags_values_going_missing_and_coming_back(self):
        """The change signal on its own: a step is a change when its value is
        new or comes back after more than default_interval, or when another
        value goes missing at it; unique_set keeps the raw values."""
        detector = MissingValueDetector(config=MissingValueDetectorConfig(default_interval=10))
        tracker = SingleStabilityTracker()
        steps = [
            (100, "a"),  # new
            (105, "a"),  # back within default_interval
            (106, "b"),  # new
            (110, "b"),
            (118, "b"),  # a unseen for 13s: goes missing here
            (120, "a"),  # back from missing
            (125, "a"),
            (140, "a"),  # back after 15s, and b goes missing
        ]
        for log_time, value in steps:
            detector.add_value(tracker, (value, log_time))
        assert list(tracker.change_series) == [True, False, True, False, True, True, False, True]
        assert tracker.unique_set == {"a", "b"}
        assert tracker.extra_state["outages"] == 3

    def test_signal_counts_a_single_value_coming_back_late(self):
        """A variable with one value has no other value to notice its gap: its
        return after more than default_interval counts as the outage."""
        detector = MissingValueDetector(config=MissingValueDetectorConfig(default_interval=10))
        tracker = SingleStabilityTracker()
        for log_time in (100, 108, 120):  # back after 8s, then after 12s
            detector.add_value(tracker, ("root", log_time))
        assert list(tracker.change_series) == [True, False, True]
        assert tracker.extra_state["outages"] == 1

    def test_signal_counts_each_outage_once_with_many_values(self):
        """A new value every second: each goes missing exactly once."""
        detector = MissingValueDetector(config=MissingValueDetectorConfig(default_interval=10))
        tracker = SingleStabilityTracker()
        for i in range(1000):
            detector.add_value(tracker, (str(i), 1000 + i))
        assert list(tracker.change_series) == [True] * 1000
        assert len(tracker.unique_set) == 1000
        assert tracker.extra_state["outages"] == 989  # all but the 11 seen in the last 10s

    def test_signal_changes_nothing_on_an_older_log(self):
        """A log older than a value's last sighting changes nothing, as in
        detection: another value's gap is still noticed in time, and a missing
        value does not come back."""
        detector = MissingValueDetector(config=MissingValueDetectorConfig(default_interval=10))
        tracker = SingleStabilityTracker()
        steps = [
            (100, "a"),  # new
            (110, "b"),  # new
            (95, "a"),  # older log of a
            (112, "c"),  # new, and a unseen for 12s: goes missing here
            (113, "b"),
            (96, "a"),  # older log of a, which is missing
            (120, "b"),
        ]
        for log_time, value in steps:
            detector.add_value(tracker, (value, log_time))
        assert list(tracker.change_series) == [True, True, False, True, False, False, False]
        assert list(tracker.extra_state["missing"]) == ["a"]
        assert tracker.extra_state["outages"] == 1

    def test_configure_skips_logs_without_time(self):
        """Logs without a readable Time take no part in the configure phase, as
        in training and detection."""
        detector = MissingValueDetector(config=MissingValueDetectorConfig(default_interval=10))
        detector.configure(_log(3000, "alice"))
        detector.configure(_log("", "alice"))
        tracker = detector.auto_conf_persistency.get_events_data()[1].get_data()["User"]
        assert len(tracker.change_series) == 1

    def test_empty_configuration_warns(self, caplog):
        """A configure phase that picks nothing warns, as in the base class."""
        detector = MissingValueDetector()
        with caplog.at_level(logging.WARNING):
            detector.set_configuration()
        assert any("empty configuration" in r.message for r in caplog.records)

    def test_configure_phase_picks_variables_whose_values_keep_coming_back(self):
        """Five fields through process(): picked are two values and one value
        that keep coming back within default_interval; left out are a new value
        on every log, and two values and one value that sometimes come back
        later."""
        config = MissingValueDetectorConfig(
            default_interval=10, combine_values=False, data_use_configure=200, data_use_training=200
        )
        detector = MissingValueDetector(config=config)
        for i in range(201):  # 200 logs configure, the next one ends the phase
            log = _log(3000 + i, log_id=str(i))
            log["headerVariables"].update({
                "Host": "web-1" if i % 2 == 0 else "web-2",  # two values, back every 2s
                "Pid": str(1000 + i),  # a new value on every log
                "Level": "WARN" if i % 20 in (5, 13) else "INFO",  # WARN back after 8s, then 12s
                "Service": "sshd",  # a single value on every log
            })
            if i % 20 in (2, 10):
                log["headerVariables"]["User"] = "root"  # a single value, back after 8s, then 12s
            detector.process(log)

        assert detector.config.auto_config is False
        instances = detector.config.events[1].instances.values()
        assert {name for instance in instances for name in instance.get_all()} == {"Host", "Service"}

    def test_each_picked_variable_is_monitored_on_its_own(self):
        """The configure phase rates each variable on its own, so each picked
        variable gets an instance of its own: a value that stops is reported,
        a pair of values that stops is not."""
        config = MissingValueDetectorConfig(default_interval=10, data_use_configure=40, data_use_training=40)
        detector = MissingValueDetector(config=config)

        def pair_log(i, user, host):
            log = _log(3000 + i, user, log_id=str(i))
            log["headerVariables"]["Host"] = host
            return log

        alerts = []
        for i in range(115):
            if i < 80:  # configuration and training: every pair of the two users and hosts
                user, host = ("alice", "bob")[i % 2], ("web-1", "web-2")[i // 2 % 2]
            elif i < 100:  # alice only on web-1 and bob only on web-2: two pairs stop
                user, host = ("alice", "web-1") if i % 2 == 0 else ("bob", "web-2")
            else:  # bob and web-2 stop
                user, host = "alice", "web-1"
            if (alert := detector.process(pair_log(i, user, host))) is not None:
                alerts.append((3000 + i, dict(alert["alertDetails"])))

        instances = detector.config.events[1].instances.values()
        assert sorted(tuple(instance.get_all()) for instance in instances) == [("Host",), ("User",)]
        assert alerts == [(3110, {
            "EventID 1 - ('User',)": "Missing value: ('bob',) overdue 1s (interval 10)",
            "EventID 1 - ('Host',)": "Missing value: ('web-2',) overdue 1s (interval 10)",
        })]


def _howto_logs():
    """The 43 logs of AMiner's HowTo: alice at 20:28:01, 03, 05 and 07 (UTC),
    bob in all the other seconds up to 20:28:43."""
    start = 1595104081  # 2020-07-18 20:28:01 UTC
    return [(start + i, "alice" if i in (0, 2, 4, 6) else "bob") for i in range(43)]


class TestMissingValueDetectorAMinerParity:
    """Same alerts as the AMiner MissingMatchPathValueDetector.

    The expected values are what AMiner (development 0933064) reports on
    the same inputs, with combine_values true as in AMiner's YAML
    defaults unless a test sets it.
    """

    def _restarted(self, learned_at):
        detector = MissingValueDetector(config=_config(default_interval=5, realert_interval=30))
        _train(detector, [(learned_at, "alice")])
        restarted = MissingValueDetector(config=_config(default_interval=5, realert_interval=30))
        restarted.import_state(detector.export_state())
        return restarted

    def test_howto_after_restart(self):
        """AMiner's HowTo (wiki page "HowTo-MissingMatchPathValueDetector";
        log lines from aecid-testsuite/runHowToMissingMatchPathValueDetector.sh)
        with check_interval 5 and realert_interval 30: alice is learned at
        19:43:18, the detector restarts, then alice stops after 20:28:07
        while bob continues. AMiner reports the gap since 19:43:18 on
        alice's first log, then stays quiet for realert_interval."""
        detector = self._restarted(learned_at=1595101398)  # 19:43:18 UTC

        assert _alerts(detector, _howto_logs()) == [
            (1595104081, _missing(("alice", 2678), interval=5)),
            (1595104111, _missing(("alice", 19), interval=5)),
        ]

    def test_howto_wiki_expectation(self):
        """With alice last seen at 20:28:00 before the restart: the values
        printed in the HowTo, where alice keeps logging until her script is
        stopped."""
        detector = self._restarted(learned_at=1595104080)  # 20:28:00 UTC

        assert _alerts(detector, _howto_logs()) == [
            (1595104093, _missing(("alice", 1), interval=5)),
            (1595104123, _missing(("alice", 31), interval=5)),
        ]

    def test_two_variables_pairs_swapped(self):
        """From 1004 alice logs in on web-2 and bob on web-1: the learned pairs
        stop, every single value goes on."""
        detection = [(t, "alice", "web-2") if t % 2 == 0 else (t, "bob", "web-1") for t in range(1004, 1041)]

        assert _pair_alerts(_pair_detector(combine_values=True), detection) == [
            (1013, _missing_pair(("alice", "web-1"), 1)),
            (1014, _missing_pair(("bob", "web-2"), 1)),
        ]
        assert _pair_alerts(_pair_detector(combine_values=False), detection) == []

    def test_two_variables_host_goes_silent(self):
        """From 1004 both users log in on web-1 only."""
        detection = [(t, "alice" if t % 2 == 0 else "bob", "web-1") for t in range(1004, 1041)]

        assert _pair_alerts(_pair_detector(combine_values=True), detection) == [
            (1014, _missing_pair(("bob", "web-2"), 1)),
        ]
        assert _pair_alerts(_pair_detector(combine_values=False), detection) == [
            (1014, {"EventID 1 - Host": "Missing value: 'web-2' overdue 1s (interval 10)"}),
        ]

    def test_each_variable_on_its_own_with_one_missing(self):
        """combine_values false; from 1005 only alice logs, without a host."""
        detector = MissingValueDetector(config=_pair_config(combine_values=False))
        for time, user, host in [(1000, "alice", "web-1"), (1001, "bob", "web-2")]:
            detector.train(_pair_log(time, user, host))

        assert _pair_alerts(detector, [(t, "alice", None) for t in range(1005, 1021)]) == [
            (1011, {"EventID 1 - Host": "Missing value: 'web-1' overdue 1s (interval 10)"}),
            (1012, {
                "EventID 1 - User": "Missing value: 'bob' overdue 1s (interval 10)",
                "EventID 1 - Host": "Missing value: 'web-2' overdue 1s (interval 10)",
            }),
        ]


class TestMissingValueDetectorAMinerDifferences:
    """Where this detector and AMiner differ on purpose; AMiner's result on the
    same inputs (development 0933064) is in each docstring.

    AMiner checks only on logs that carry the monitored paths, updates
    the last-seen times after the check also while learning, lets an
    older log move a last-seen time back, and its first check after a
    start stops at the first value that is not due yet (the early
    ``break`` in ``check_timeouts``). This detector checks every learned
    value on every log.
    """

    def test_log_without_the_variable_triggers_check(self):
        """AMiner checks only on a log with the path and reports alice at 1102
        (overdue 90s); here the first log after the gap reports her."""
        detector = MissingValueDetector(config=_config())
        _train(detector, [(1000 + i, "alice") for i in range(3)])

        detection = [(1100, None), (1101, None), (1102, "dave")]
        assert _alerts(detector, detection) == [(1100, _missing(("alice", 88)))]

    def test_training_log_without_the_variable_moves_log_time(self):
        """AMiner ignores the training log at 1030 without the path and reports
        both values 5s overdue at 1015; here every log moves the log time, so
        they are 20s overdue."""
        detector = MissingValueDetector(config=_config())
        _train(detector, [(1000, "alice"), (1000, "bob"), (1030, None)])

        assert _alerts(detector, [(1015, "alice")]) == [(1015, _missing(("alice", 20), ("bob", 20)))]

    def test_log_missing_a_combined_variable_triggers_check(self):
        """With combine_values AMiner ignores a log that lacks one of the paths
        and reports the pair on the next complete log, at 1012 (2s)."""
        detector = MissingValueDetector(config=_pair_config(combine_values=True))
        detector.train(_pair_log(1000, "alice", "web-1"))

        detection = [(1005, "alice", None), (1011, "alice", None), (1012, "alice", "web-1")]
        assert _pair_alerts(detector, detection) == [(1011, _missing_pair(("alice", "web-1"), 1))]

    def test_value_returning_in_training_is_marked_before_the_check(self):
        """Through process(), a training log's values are marked before the
        check runs.

        bob comes back at 1030 after a gap and is not reported on that
        log, only once he is overdue again, at 1041. AMiner updates the
        last-seen times after the check, also while learning: it reports
        alice and bob at 1030 (18s and 19s) and bob again at 1090 (50s).
        """
        config = MissingValueDetectorConfig.from_dict(_config(), "MissingValueDetector")
        config.data_use_training = 5
        detector = MissingValueDetector(config=config)

        training = [(1000, "alice"), (1001, "bob"), (1002, "alice"), (1030, "bob"), (1031, "alice")]
        alerts = []
        for time, user in training + [(t, "alice") for t in range(1040, 1101)]:
            if (alert := detector.process(_log(time, user))) is not None:
                alerts.append((time, dict(alert["alertDetails"])))
        assert alerts == [(1030, _missing(("alice", 18))), (1041, _missing(("bob", 1)))]

    def test_older_log_does_not_move_last_seen_back(self):
        """An older log moves no time back.

        alice is seen at 1015, then a log of hers from 1003 arrives.
        Here her last-seen time stays 1015 and she is overdue at 1026
        (1s); AMiner takes 1003 as her last-seen time and reports her at
        1016 (3s).
        """
        detector = MissingValueDetector(config=_config())
        _train(detector, [(1000 + i, "alice") for i in range(11)])

        detection = [(1015, "alice"), (1003, "alice")] + [(t, "dave") for t in range(1016, 1027)]
        assert _alerts(detector, detection) == [(1026, _missing(("alice", 1)))]

    def test_restart_checks_every_value(self):
        """After a restart every learned value is checked on the first log.

        alice (learned first) is not due yet, bob is. AMiner stops its
        first check after a start at the first value that is not due yet
        and reports bob only at 1026 (11s); this detector reports bob at
        once.
        """
        detector = MissingValueDetector(config=_config())
        _train(detector, sorted([(1000 + i, "alice") for i in range(16)] + [(1001, "bob"), (1005, "bob")]))
        restarted = MissingValueDetector(config=_config())
        restarted.import_state(detector.export_state())

        assert _alerts(restarted, [(1020 + i, "alice") for i in range(10)]) == [(1020, _missing(("bob", 5)))]

    def test_realert_time_counts_right_after_restart(self):
        """A realert time saved before a restart ends on a log at exactly that
        time.

        alice and bob are reported at 1011 and stay quiet until 1041.
        After the restart this detector reports them again at 1041.
        AMiner's first check after a start moves its next-check time to
        the earliest realert time and checks only on a later log, so it
        reports them at 1042 (32s).
        """
        detector = MissingValueDetector(config=_config(realert_interval=30))
        _train(detector, [(1000, "alice"), (1000, "bob")])
        assert _alerts(detector, [(1011, "dave")]) == [(1011, _missing(("alice", 1), ("bob", 1)))]
        restarted = MissingValueDetector(config=_config(realert_interval=30))
        restarted.import_state(detector.export_state())

        assert _alerts(restarted, [(1020, "dave"), (1041, "dave"), (1042, "dave")]) == [
            (1041, _missing(("alice", 31), ("bob", 31)))
        ]


_PARSER_CONFIG = {
    "parsers": {
        "MatcherParser": {
            "method_type": "matcher_parser",
            "auto_config": False,
            "log_format": "type=<Type> msg=audit(<Time>:<Line>): <Content>",
            "time_format": None,
            "params": {
                "remove_spaces": True,
                "remove_punctuation": True,
                "lowercase": True,
                "path_templates": AUDIT_TEMPLATES,
            },
        }
    }
}

_TYPE_CONFIG = {
    "detectors": {
        "MissingValueDetector": {
            "method_type": "missing_value_detector",
            "auto_config": False,
            "global": {
                "types": {
                    "header_variables": [{"pos": "Type"}]
                }
            }
        }
    }
}

# AVC, SYSCALL and PROCTITLE appear only in lines 155-166 of audit.log and USER_LOGIN last in line 1587;
# none of them after the training part
_GONE_IN_TRAINING = {"AVC", "SYSCALL", "PROCTITLE", "USER_LOGIN"}

# (logID, {type: overdue in s}) of the alerts AMiner's class raises on the same inputs (logdata-anomaly-miner,
# development 0933064): learn mode for the first 1800 logs, then detection
_AUDIT_ALERTS = [
    (228, {"AVC": 559, "SYSCALL": 559, "PROCTITLE": 559}),
    (344, {"USER_LOGIN": 1767}),
    (481, {"AVC": 36559, "SYSCALL": 36559, "PROCTITLE": 36559}),
    (577, {"USER_LOGIN": 25340}),
    (703, {"AVC": 72559, "SYSCALL": 72559, "PROCTITLE": 72559}),
    (815, {"USER_LOGIN": 61340}),
    (943, {"AVC": 108559, "SYSCALL": 108559, "PROCTITLE": 108559}),
    (1039, {"USER_LOGIN": 97340}),
    (1167, {"AVC": 144559, "SYSCALL": 144559, "PROCTITLE": 144559}),
    (1271, {"USER_LOGIN": 133340}),
    (1415, {"AVC": 180559, "SYSCALL": 180559, "PROCTITLE": 180559}),
    (1515, {"USER_LOGIN": 169340}),
    (1653, {"AVC": 216559, "SYSCALL": 216559, "PROCTITLE": 216559}),
    (1753, {"USER_LOGIN": 23893}),
    (1890, {"AVC": 252559, "SYSCALL": 252559, "PROCTITLE": 252559}),
    (2000, {"USER_LOGIN": 59893}),
    (2128, {"AVC": 288559, "SYSCALL": 288559, "PROCTITLE": 288559}),
    (2224, {"USER_LOGIN": 95893}),
]

_REPORTED = re.compile(r"Missing value: (.+?) overdue (\d+)s")


def _reported(alert_details):
    """{type: overdue in s} of an alert; a one-value tuple counts as its
    value."""
    found = {}
    for message in alert_details.values():
        for value, overdue in _REPORTED.findall(message):
            value = ast.literal_eval(value)
            found[value[0] if isinstance(value, tuple) and len(value) == 1 else value] = int(overdue)
    return found


class TestMissingValueDetectorEndToEnd:
    """Regression tests on audit.log, event types as values."""

    @pytest.mark.ignored
    def test_audit_log_missing_types(self):
        parser = MatcherParser(config=_PARSER_CONFIG)
        detector = MissingValueDetector(config=_TYPE_CONFIG)

        logs = list(From.log(parser, in_path=AUDIT_LOG, do_process=True))
        for log in logs[:TRAIN_UNTIL]:
            detector.train(log)

        detected: dict[str, set[str]] = {}
        for log in logs[TRAIN_UNTIL:]:
            output = sc.DetectorSchema()
            if detector.detect(log, output_=output):
                detected[log["logID"]] = set(_reported(output["alertDetails"]))

        # reported on the first detection log, then again once realert_interval (10 h) has passed
        assert detected == {"1800": _GONE_IN_TRAINING, "2048": _GONE_IN_TRAINING, "2270": _GONE_IN_TRAINING}

    @pytest.mark.ignored
    @pytest.mark.parametrize("combine_values", [True, False])
    def test_audit_log_missing_types_via_process(self, combine_values):
        """Through process() the check also runs on the training logs, as in
        AMiner's learn mode: the same 18 alerts as AMiner, 14 of them while
        training.

        With one variable, combine_values does not change them.
        """
        parser = MatcherParser(config=_PARSER_CONFIG)
        config = MissingValueDetectorConfig.from_dict(_TYPE_CONFIG, "MissingValueDetector")
        config.data_use_training = TRAIN_UNTIL
        config.combine_values = combine_values
        detector = MissingValueDetector(config=config)

        alerts = []
        for log in From.log(parser, in_path=AUDIT_LOG, do_process=True):
            if (alert := detector.process(log)) is not None:
                alerts.append((int(alert["logIDs"][0]), _reported(alert["alertDetails"])))

        assert alerts == _AUDIT_ALERTS
        assert len([log_id for log_id, _ in alerts if log_id < TRAIN_UNTIL]) == 14
