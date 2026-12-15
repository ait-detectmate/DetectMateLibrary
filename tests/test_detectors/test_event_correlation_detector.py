"""Tests for EventCorrelationDetector class.

This module tests the EventCorrelationDetector implementation including:
- Configuration: the AMiner defaults, validation and selection by method_type
- Initialization with the default and a custom configuration
- The binomial test threshold, against AMiner's get_min_eval_true
- Training: rules in both directions; the same seed gives the same rules
- Detection: every log checks the rules, from the log after the one a rule
  was learned from, also during training
- Events with configured variables and logs without a readable Time
- The state: only the rules are saved
- Federation: both detectors get the rules of both, locally and through a
  binary; a pair learned twice keeps the more tolerant rule
- Parity with the AMiner EventCorrelationDetector, and where it deliberately differs
- End-to-end regression on audit.log, also federated and through a binary
"""
from detectmatelibrary.detectors.event_correlation_detector import (
    HIT,
    MISS,
    EventCorrelationDetector,
    EventCorrelationDetectorConfig,
    Hypothesis,
    PairStatus,
    Rule,
    Rules,
    min_eval_true,
)
from detectmatelibrary.helper.from_to import From
from detectmatelibrary.helper.select_component import selectComponent
from detectmatelibrary.parsers.template_matcher import MatcherParser
import detectmatelibrary.schemas as sc
from detectmatelibrary.utils.aux import time_test_mode
from detectmatelibrary.utils.data_buffer import BufferMode
from tests.test_data import AUDIT_LOG, AUDIT_TEMPLATES, TRAIN_UNTIL

from pydantic import ValidationError

import pytest
import logging

# Set time test mode for consistent timestamps
time_test_mode()

EPOCH = 1_700_000_000
# p0 1.0: a rule allows no miss, and a hypothesis becomes a rule after 5 hits
STRICT = {"max_observations": 5, "p0": 1.0}


def _detector(training=None, name="EventCorrelationDetector", events=None, **params):
    """A detector trained on its first `training` logs, seed 0."""
    config = {
        "method_type": "event_correlation_detector",
        "auto_config": False,
        "params": {"seed": 0, "data_use_training": training, **params},
    }
    if events is not None:
        config["events"] = events
    return EventCorrelationDetector(name=name, config={"detectors": {name: config}})


def _log(event_id, time, user=None):
    header_variables = {"Time": str(time)}
    if user is not None:
        header_variables["User"] = user
    return sc.ParserSchema({
        "parserType": "test",
        "eventID": event_id,
        "template": f"event {event_id}",
        "variables": [],
        "logID": str(time),
        "parsedLogID": str(time),
        "parserID": "test_parser",
        "log": "test log message",
        "headerVariables": header_variables,
    })


def _ring(events, cycles, spacing, start=EPOCH, skip=lambda cycle, event: False):
    """Events 1..`events` in a ring, one every `spacing` seconds, as in
    AMiner's own test; `skip` leaves a log out.

    Returns (lines, next time).
    """
    lines, time = [], start
    for cycle in range(cycles):
        for event_id in range(1, events + 1):
            if not skip(cycle, event_id):
                lines.append((event_id, time))
            time += spacing
    return lines, time


def _event_3_in_second_cycle(cycle, event_id):
    return (cycle, event_id) == (1, 3)


def _pairs(count, start=EPOCH, missing=(), events=(1, 2)):
    """Event 1 and, a second later, event 2, every 10 seconds; event 2 is
    missing from the pairs numbered in `missing`.

    Returns (lines, next time).
    """
    first, second = events
    lines = []
    for number in range(count):
        time = start + 10 * number
        lines += [(first, time)] if number in missing else [(first, time), (second, time + 1)]
    return lines, start + 10 * count


def _run(detector, lines):
    """Feed (eventID, time) lines through process(), as the pipeline does;
    returns {line number: alert details} of the logs that raised an alert."""
    alerts = {}
    for number, (event_id, time) in enumerate(lines):
        output = detector.process(_log(event_id, time))
        if output is not None:
            alerts[number] = dict(output["alertDetails"])
    return alerts


def _keys(alerts):
    """{line number: alert keys} of `_run`'s result."""
    return {number: set(details) for number, details in alerts.items()}


def _rules(detector):
    """The learned rules as (direction, trigger eventID, implied eventID,
    min_eval_true)."""
    return {(direction, trigger[0], implied[0], k) for direction, trigger, implied, k in detector.get_rules()}


class TestEventCorrelationDetectorConfig:
    """Test the configuration."""

    def test_defaults_are_the_aminer_defaults(self):
        config = EventCorrelationDetectorConfig()
        assert config.method_type == "event_correlation_detector"
        assert config.max_dtime == 5.0
        assert (config.max_hypotheses, config.candidates_size) == (1000, 10)
        assert (config.generation_prob, config.generation_factor) == (1.0, 1.0)
        assert (config.max_observations, config.p0, config.alpha) == (500, 0.9, 0.05)
        assert (config.eval_dtime, config.dtime_discard) == (120.0, 180.0)
        assert config.seed == 0

    @pytest.mark.parametrize("params", [
        {"p0": 1.5}, {"alpha": -0.1}, {"generation_factor": 2.0}, {"max_observations": 1},
        {"max_observations": 1001}, {"max_dtime": 0.0},
        {"dtime_discard": 60.0},  # below eval_dtime
    ])
    def test_invalid_values_are_rejected(self, params):
        with pytest.raises(ValidationError):
            EventCorrelationDetectorConfig(**params)

    def test_selected_by_method_type(self):
        config = {"detectors": {"EventCorrelationDetector": {
            "method_type": "event_correlation_detector", "auto_config": False, "params": {"seed": 7}
        }}}
        detector = selectComponent(config, "detectors")

        assert isinstance(detector, EventCorrelationDetector)
        assert detector.config.seed == 7


class TestEventCorrelationDetectorInitialization:
    """Test EventCorrelationDetector initialization and configuration."""

    def test_default_initialization(self):
        detector = EventCorrelationDetector()

        assert detector.name == "EventCorrelationDetector"
        assert detector.data_buffer.mode == BufferMode.NO_BUF
        assert detector.input_schema == sc.ParserSchema
        assert detector.output_schema == sc.DetectorSchema
        assert detector.get_rules() == []

    def test_custom_config_initialization(self):
        detector = _detector(name="CustomInit", max_dtime=10.0, seed=3)

        assert detector.name == "CustomInit"
        assert (detector.config.max_dtime, detector.config.seed) == (10.0, 3)
        assert isinstance(detector.persistency.event_struct.fast_persistency, dict)


class TestMinEvalTrue:
    """The threshold of the binomial test."""

    @pytest.mark.parametrize("max_observations, p0, alpha, expected", [
        (10, 0.9, 0.05, 7), (50, 0.9, 0.05, 41), (500, 0.9, 0.05, 439), (1000, 0.9, 0.05, 884),
        (500, 1.0, 0.05, 500), (500, 439 / 440, 0.05, 497), (1000, 0.5, 0.01, 463), (5, 1.0, 0.05, 5),
        (5, 0.9, 0.0, 5),
    ])
    def test_matches_aminer(self, max_observations, p0, alpha, expected):
        """AMiner 0933064 get_min_eval_true gives the same values."""
        assert min_eval_true(max_observations, p0, alpha) == expected


class TestHypothesis:
    """When a hypothesis is stable, unstable or not decided yet."""

    def test_stable_once_it_has_enough_hits(self):
        hypothesis = Hypothesis(True, (1,), (2,), max_observations=5, min_eval_true=5, time=0)
        statuses = [hypothesis.observe(HIT, time) for time in range(1, 5)]
        assert statuses == [PairStatus.NOTDECIDED] * 3 + [PairStatus.STABLE]

    def test_unstable_once_enough_hits_are_out_of_reach(self):
        hypothesis = Hypothesis(True, (1,), (2,), max_observations=5, min_eval_true=5, time=0)
        assert hypothesis.observe(MISS, 1) is PairStatus.UNSTABLE

    def test_not_decided_while_both_are_possible(self):
        hypothesis = Hypothesis(True, (1,), (2,), max_observations=10, min_eval_true=7, time=0)
        hypothesis.observe(HIT, 1)
        assert hypothesis.observe(MISS, 2) is PairStatus.NOTDECIDED
        assert hypothesis.active

    def test_status_stays_after_the_last_observation(self):
        hypothesis = Hypothesis(True, (1,), (2,), max_observations=2, min_eval_true=2, time=0)
        assert hypothesis.observe(HIT, 1) is PairStatus.STABLE
        assert hypothesis.observe(MISS, 2) is PairStatus.STABLE
        assert (hypothesis.hits, hypothesis.observations) == (2, 2)


class TestRule:
    """When a rule is broken."""

    def test_broken_only_beyond_the_allowed_misses(self):
        rule = Rule(True, (1,), (2,), max_observations=10, min_eval_true=7)
        rule.results.extend([MISS] * 3)
        assert not rule.is_broken()
        rule.results.append(MISS)
        assert rule.is_broken()
        assert rule.counts() == "expected 7/10, observed 0/4"

    def test_window_starts_again_after_an_alert(self):
        """After an alert, the rule needs as many misses again."""
        rules = Rules()
        rules.add(Rule(True, (1,), (2,), max_observations=10, min_eval_true=7))
        rules.release()
        alerts = [bool(rules.check((1,), time, max_dtime=5)) for time in range(0, 60, 10)]
        assert alerts == [False, False, False, False, True, False]


class TestPair:
    """Which stamp of a pair a log resolves."""

    def test_resolving_skips_stamps_already_resolved(self):
        pair = Rule(True, (1,), (2,), max_observations=5, min_eval_true=5)
        pair.stamps.extend([None, 5])
        assert pair.resolve_oldest_stamp(window_start=0)
        assert list(pair.stamps) == [None, None]

    def test_stamp_outside_the_window_is_not_resolved(self):
        pair = Rule(True, (1,), (2,), max_observations=5, min_eval_true=5)
        pair.stamps.append(1)
        assert not pair.resolve_oldest_stamp(window_start=5)
        assert list(pair.stamps) == [1]


class TestEventCorrelationDetectorTraining:
    """Test learning rules."""

    def test_same_seed_gives_same_rules(self):
        lines, _ = _ring(5, 30, 2)
        params = {**STRICT, "generation_prob": 0.5, "generation_factor": 0.3}
        rules = []
        for seed in (0, 0, 1):
            detector = _detector(training=len(lines), **{**params, "seed": seed})
            _run(detector, lines)
            rules.append(_rules(detector))
        assert rules[0] == rules[1]
        assert rules[0] != rules[2]

    def test_failed_hypothesis_makes_room(self):
        """With max_hypotheses 1, the pair 3/4 is only learned once the
        hypotheses about 1 and 2 are gone: one misses (event 2 without event 1
        before it), the next one, paired with an old candidate, goes idle."""
        first, time = _pairs(4, missing={1})
        second, _ = _pairs(40, start=time, events=(3, 4))
        lines = first + [(2, time - 3)] + second
        detector = _detector(training=len(lines), max_hypotheses=1, **STRICT)
        _run(detector, lines)
        assert {rule[1:3] for rule in _rules(detector)} & {(3, 4), (4, 3)}

    def test_idle_hypothesis_is_discarded(self):
        """With max_hypotheses 1, the pair 3/4 is only learned once the
        backward hypothesis about 1 and 2 (seed 1), idle for dtime_discard, is
        dropped."""
        first, time = _pairs(3)
        second, _ = _pairs(20, start=time + 300, events=(3, 4))
        detector = _detector(training=len(first + second), max_hypotheses=1, seed=1, **STRICT)
        _run(detector, first + second)
        assert {rule[1:3] for rule in _rules(detector)} & {(3, 4), (4, 3)}
        assert not {rule[1:3] for rule in _rules(detector)} & {(1, 2), (2, 1)}

    def test_logs_without_time_are_skipped(self, caplog):
        lines, _ = _pairs(20)
        detector, reference = _detector(training=100, **STRICT), _detector(training=100, **STRICT)
        _run(reference, lines)
        with caplog.at_level(logging.WARNING):
            for event_id, time in lines:
                assert detector.process(_log(event_id, time)) is None
                assert detector.process(_log(3, "")) is None
        assert detector.get_rules() == reference.get_rules() != []
        assert sum("without a readable Time" in message for message in caplog.messages) == 1


class TestEventCorrelationDetectorDetection:
    """Test checking the rules."""

    def test_alert_output(self):
        detector = _detector(training=60, **STRICT)
        lines, time = _ring(6, 10, 5)
        check, _ = _ring(6, 2, 5, start=time, skip=_event_3_in_second_cycle)
        _run(detector, lines + check[:8])
        output = detector.process(_log(*check[8]))  # event 4: event 3 did not follow 2, nor precede 4
        assert output["score"] == 2.0
        assert output["description"] == (
            "EventCorrelationDetector detects violated correlation rules between events as anomalies."
        )
        assert dict(output["alertDetails"]) == {
            "EventID 2 -> EventID 3": (
                "EventID 3 is missing, but should follow EventID 2 (expected 5/5, observed 4/5)"
            ),
            "EventID 3 <- EventID 4": (
                "EventID 3 is missing, but should precede EventID 4 (expected 5/5, observed 4/5)"
            ),
        }

    def test_rule_is_checked_from_the_log_after_it_was_learned(self):
        """A rule "event 1 precedes event 2" is learned on a log of event 2;
        checked on that same log, it would miss at once."""
        detector = _detector(training=200, **STRICT)
        lines, _ = _pairs(100)
        assert _run(detector, lines) == {}
        assert ("back", 2, 1, 5) in _rules(detector)

    def test_rules_are_checked_during_training(self):
        detector = _detector(training=200, **STRICT)
        lines, _ = _pairs(100, missing={50})
        assert _run(detector, lines) == {
            101: {"EventID 1 -> EventID 2": (
                "EventID 2 is missing, but should follow EventID 1 (expected 5/5, observed 4/5)"
            )}
        }

    def test_events_with_configured_variables(self):
        """With `events`, only the configured eventIDs take part, and their
        variables are part of the event."""
        events = {
            event_id: {"login": {"header_variables": [{"pos": "User"}]}} for event_id in (1, 2)
        }
        detector = _detector(training=40, events=events, **STRICT)
        for number in range(20):
            for event_id, offset in ((1, 0), (3, 0), (2, 1)):
                detector.process(_log(event_id, EPOCH + 10 * number + offset, user="alice"))
        assert ("forward", (1, ("User", "alice")), (2, ("User", "alice")), 5) in detector.get_rules()
        assert all(event[0] != 3 for rule in detector.get_rules() for event in rule[1:3])
        time = EPOCH + 200
        detector.process(_log(1, time, user="alice"))
        output = detector.process(_log(1, time + 10, user="bob"))
        assert dict(output["alertDetails"]) == {
            "EventID 1 (User=alice) -> EventID 2 (User=alice)": (
                "EventID 2 (User=alice) is missing, but should follow EventID 1 (User=alice) "
                "(expected 5/5, observed 4/5)"
            )
        }


class TestEventCorrelationDetectorState:
    """Only the rules are saved: hypotheses, pending checks and rule windows start empty."""

    def test_rules_survive_export_import(self):
        detector = _detector(training=200, **STRICT)
        lines, time = _pairs(100)
        _run(detector, lines)
        restored = _detector(**STRICT)
        restored.import_state(detector.export_state())
        assert restored.get_rules() == detector.get_rules()
        check = [(1, time), (1, time + 10)]
        alerts = [_keys(_run(d, check)) for d in (restored, detector)]
        assert alerts[0] == alerts[1] == {1: {"EventID 1 -> EventID 2"}}

    def test_pending_check_is_not_saved(self):
        detector = _detector(training=200, **STRICT)
        lines, time = _pairs(100)
        _run(detector, lines + [(1, time)])
        restored = _detector(**STRICT)
        restored.import_state(detector.export_state())
        assert restored.process(_log(1, time + 10)) is None  # the check started by event 1 at `time` is gone
        assert detector.process(_log(1, time + 10)) is not None

    def test_from_binary_keeps_rules(self):
        detector = _detector(training=200, **STRICT)
        _run(detector, _pairs(100)[0])
        assert detector.from_binary(detector.to_binary()).get_rules() == detector.get_rules()


class TestEventCorrelationDetectorFederation:
    """Each detector learns one pair; after federation both report a break of
    either pair."""

    @pytest.mark.parametrize("via_binary", [False, True], ids=["local", "binary"])
    def test_combining_detectors_updates_both_models(self, via_binary):
        left, right = _detector(training=40, **STRICT), _detector(training=40, **STRICT)
        _run(left, _pairs(20)[0])
        lines, time = _pairs(20, events=(3, 4))
        _run(right, lines)
        breaks = [(2, time), (4, time + 10)]  # event 2 without event 1 before it, event 4 without event 3
        assert _keys(_run(left, breaks)) == {0: {"EventID 1 <- EventID 2"}}
        assert _keys(_run(right, breaks)) == {1: {"EventID 3 <- EventID 4"}}

        if via_binary:
            left.stack(right.to_binary())
            right.load_binary(left.aggregate(unstack=True))
        else:
            (left + right).aggregate()

        both = {0: {"EventID 1 <- EventID 2"}, 1: {"EventID 3 <- EventID 4"}}
        intact = _pairs(5, start=time + 20)[0] + _pairs(5, start=time + 70, events=(3, 4))[0]
        for detector in (left, right):
            assert _keys(_run(detector, breaks)) == both
            assert _run(detector, intact) == {}

    def test_loading_aggregated_binary_replaces_an_existing_model(self):
        aggregator, worker, receiver = [_detector(training=40, **STRICT) for _ in range(3)]
        _run(aggregator, _pairs(20)[0])
        _run(worker, _pairs(20, events=(3, 4))[0])
        lines, time = _pairs(20, events=(5, 6))
        _run(receiver, lines)

        aggregator.stack(worker.to_binary())
        receiver.load_binary(aggregator.aggregate(unstack=True))

        assert _rules(receiver) == {
            ("forward", 1, 2, 5), ("back", 2, 1, 5), ("forward", 3, 4, 5), ("back", 4, 3, 5)
        }
        breaks = [(2, time), (4, time + 10), (6, time + 20)]
        assert _keys(_run(receiver, breaks)) == {0: {"EventID 1 <- EventID 2"}, 1: {"EventID 3 <- EventID 4"}}

    def test_federation_keeps_the_more_tolerant_rule(self):
        """Federation can bring one pair twice, with different thresholds."""
        params = {"max_observations": 10, "training": 40}
        clean, missed = _detector(**params), _detector(**params)
        _run(clean, _pairs(20)[0])
        _run(missed, _pairs(20, missing={4, 6})[0])
        clean.aggregate_strategy({clean, missed})
        assert [rule[3] for rule in clean.get_rules() if rule[:3] == ("forward", (1,), (2,))] == [6]


class TestEventCorrelationDetectorAMinerParity:
    """Same rules and alerts as the AMiner EventCorrelationDetector (0933064)
    on the same logs, with random.seed(0) there."""

    # each event to the next one in the ring, both ways
    RING_RULES = {("forward", e, e % 6 + 1, 5) for e in range(1, 7)} | {
        ("back", e % 6 + 1, e, 5) for e in range(1, 7)
    }

    @pytest.mark.parametrize("events, cycles, spacing, params, rules, alerts", [
        pytest.param(
            6, 10, 5, STRICT, RING_RULES, {68: {"EventID 2 -> EventID 3", "EventID 3 <- EventID 4"}},
            id="neighbours",
        ),
        pytest.param(5, 30, 2, {**STRICT, "generation_prob": 0.5, "generation_factor": 0.3}, {
            ("back", 1, 4, 5), ("back", 1, 5, 5), ("back", 2, 1, 5), ("back", 2, 5, 5),
            ("back", 4, 2, 5), ("back", 4, 3, 5), ("back", 5, 3, 5), ("back", 5, 4, 5),
            ("forward", 1, 2, 5), ("forward", 1, 3, 5), ("forward", 2, 3, 5), ("forward", 2, 4, 5),
            ("forward", 3, 4, 5), ("forward", 3, 5, 5), ("forward", 4, 1, 5), ("forward", 4, 5, 5),
            ("forward", 5, 1, 5), ("forward", 5, 2, 5),
        }, {157: {"EventID 1 -> EventID 3", "EventID 3 <- EventID 4"},
            158: {"EventID 2 -> EventID 3", "EventID 3 <- EventID 5"}}, id="random"),
        pytest.param(7, 12, 1, {**STRICT, "max_hypotheses": 2}, {
            ("forward", 1, 2, 5), ("forward", 1, 3, 5), ("forward", 2, 3, 5), ("forward", 5, 3, 5),
            ("forward", 6, 3, 5), ("forward", 7, 3, 5),
        }, {93: {"EventID 5 -> EventID 3"}, 94: {"EventID 6 -> EventID 3"}, 95: {"EventID 7 -> EventID 3"},
            96: {"EventID 1 -> EventID 3"}}, id="max_hypotheses"),
    ])
    def test_same_rules_and_alerts_as_aminer(self, events, cycles, spacing, params, rules, alerts):
        """Training, then two more cycles with event 3 missing once; every log
        is checked, also in training."""
        lines, time = _ring(events, cycles, spacing)
        check, _ = _ring(events, 2, spacing, start=time, skip=_event_3_in_second_cycle)
        detector = _detector(training=len(lines), **params)
        found = _run(detector, lines + check)
        assert _rules(detector) == rules
        assert _keys(found) == alerts


class TestEventCorrelationDetectorAMinerDifferences:
    """Where the port deliberately differs from the AMiner
    EventCorrelationDetector (0933064); AMiner's result is in each
    docstring."""

    def test_single_missing_event_does_not_alert(self):
        """A rule allows at least the misses of the binomial test (61 of 500).

        AMiner judges a rule by the hit rate seen in training: it learns
        "event 2 follows event 1" with min_eval_true 497 (one miss in
        training) and "event 1 precedes event 2" with 500 (none), and
        reports the first event 2 below without an event 1.
        """
        lines, time = _pairs(460, missing={200})
        detector = _detector(training=len(lines))
        _run(detector, lines)
        # pairs of an event with itself are the subject of test_event_is_not_paired_with_itself
        assert {rule for rule in _rules(detector) if rule[1] != rule[2]} == {
            ("forward", 1, 2, 439), ("back", 2, 1, 439)
        }
        assert _run(detector, [(2, time)]) == {}

    def test_expired_stamp_does_not_hide_a_recent_one(self):
        """Event 1 at 0 s and 4 s, event 2 at 6 s: only the first event 1
        misses its event 2, and event 2 has an event 1 before it.

        AMiner resolves with the oldest stamp even when it has run out,
        so it also reports "EventID 1 <- EventID 2" on line 2 and the
        second event 1 on line 3.
        """
        lines, time = _pairs(20)
        detector = _detector(training=len(lines), **STRICT)
        _run(detector, lines)
        found = _run(detector, [(1, time), (1, time + 4), (2, time + 6), (1, time + 10), (2, time + 11)])
        assert _keys(found) == {2: {"EventID 1 -> EventID 2"}}

    def test_event_is_not_paired_with_itself(self):
        """AMiner skips "1 -> 1" but learns "1 <- 1", which every event 1
        resolves itself: it never alerts and takes a place among
        max_hypotheses."""
        lines, _ = _pairs(20)
        detector = _detector(training=len(lines), **STRICT)
        _run(detector, lines)
        assert _rules(detector) == {("forward", 1, 2, 5), ("back", 2, 1, 5)}


_PARSER_CONFIG = {
    "parsers": {
        "MatcherParser": {
            "method_type": "matcher_parser",
            "auto_config": False,
            # <Line> keeps the record number out of <Time>, the log time this detector reads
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
# the nine templates of audit_templates.txt, told apart by the record type (USER_START, CRED_DISP, ...)
_AUDIT_EVENTS = {event_id: {"type": {"header_variables": [{"pos": "Type"}]}} for event_id in range(9)}
# The su and sudo sessions of the attack (1859-1867) skip steps of a cron session, such as LOGIN, and close
# in another order; a missing follower is reported on the first log after its window (1863, 1868). 1800 is
# a SERVICE_STOP whose SERVICE_START is the last training log: train() does not check rules.
_AUDIT_ALERTS = {"1800", "1862", "1863", "1865", "1866", "1867", "1868"}


def _audit_detector():
    """Rules that held in all of their ten observations (p0 1.0).

    The cron sessions in audit.log are up to half an hour apart, so a
    hypothesis waits an hour for its next observation, and max_dtime is
    10 seconds, as one cron job in the test part runs 5.7 seconds.
    """
    return _detector(events=_AUDIT_EVENTS, p0=1.0, max_observations=10, max_dtime=10, dtime_discard=3600)


def _detected_ids(detector, logs):
    """The logIDs of the logs that raised an alert."""
    return {log["logID"] for log in logs if detector.detect(log, output_=sc.DetectorSchema())}


class TestEventCorrelationDetectorEndToEnd:
    """Regression test: full train/detect pipeline on audit.log."""

    @pytest.mark.ignored
    def test_audit_log_anomalies(self):
        parser = MatcherParser(config=_PARSER_CONFIG)
        detector = _audit_detector()

        logs = list(From.log(parser, in_path=AUDIT_LOG, do_process=True))
        for log in logs[:TRAIN_UNTIL]:
            detector.train(log)

        assert _detected_ids(detector, logs[TRAIN_UNTIL:]) == _AUDIT_ALERTS

    @pytest.mark.ignored
    def test_audit_log_anomalie_fed(self):
        parser = MatcherParser(config=_PARSER_CONFIG)
        detector1, detector2 = _audit_detector(), _audit_detector()

        logs = list(From.log(parser, in_path=AUDIT_LOG, do_process=True))
        for i, log in enumerate(logs[:TRAIN_UNTIL]):
            if i < 10:
                detector1.train(log)
            else:
                detector2.train(log)
        assert detector2.persistency != detector1.persistency

        (detector1 + detector2).aggregate()
        assert detector2.persistency == detector1.persistency
        assert detector1.get_rules() == detector2.get_rules() != []

        assert _detected_ids(detector1, logs[TRAIN_UNTIL:]) == _AUDIT_ALERTS

    @pytest.mark.ignored
    def test_audit_log_anomalie_binary(self):
        parser = MatcherParser(config=_PARSER_CONFIG)
        detector1 = _audit_detector()

        logs = list(From.log(parser, in_path=AUDIT_LOG, do_process=True))
        for log in logs[:TRAIN_UNTIL]:
            detector1.train(log)

        detector2 = _audit_detector().from_binary(detector1.to_binary())
        assert detector2.persistency == detector1.persistency
        assert detector2.get_rules() == detector1.get_rules() != []

        assert _detected_ids(detector2, logs[TRAIN_UNTIL:]) == _AUDIT_ALERTS
