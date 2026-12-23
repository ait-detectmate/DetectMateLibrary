"""Tests for EventCorrelationDetector class.

This module tests the EventCorrelationDetector implementation including:
- Configuration, initialization and the binomial test threshold
- Pairs, hypotheses and rules: which stamp a log resolves, and when a
  hypothesis is stable or unstable and a rule is broken
- The configure phase: follow-ups, timing and the settings it picks
- Training and detection of rules in both directions, also with variables
- Saved state, federation and end-to-end regression on audit.log
"""
from detectmatelibrary.detectors.event_correlation_detector import (
    HIT,
    MISS,
    EventCorrelationDetector,
    EventCorrelationDetectorConfig,
    EventTiming,
    FollowUps,
    Hypotheses,
    Hypothesis,
    HypothesisManager,
    PairStatus,
    Rule,
    Rules,
    min_eval_true,
    observations_for,
    pick_settings,
    pick_window,
    training_scale,
)
from detectmatelibrary.helper.from_to import From
from detectmatelibrary.helper.select_component import selectComponent
from detectmatelibrary.parsers.template_matcher import MatcherParser
import detectmatelibrary.schemas as sc
from detectmatelibrary.utils.aux import time_test_mode
from tests.test_data import AUDIT_LOG, AUDIT_TEMPLATES, TRAIN_UNTIL

from pydantic import ValidationError

import pytest
import logging

# Set time test mode for consistent timestamps
time_test_mode()

EPOCH = 1_700_000_000
# p0 1.0: a rule allows no miss, and a hypothesis becomes a rule after 5 hits
STRICT = {"max_observations": 5, "p0": 1.0}


def _detector(training=None, name="EventCorrelationDetector", events=None, auto_config=False, **params):
    """A detector trained on its first `training` logs, seed 0."""
    config = {
        "method_type": "event_correlation_detector",
        "auto_config": auto_config,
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
    """Events 1..`events` in a ring, one every `spacing` seconds; `skip` leaves
    a log out.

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


def _pairs(count, start=EPOCH, missing=(), events=(1, 2), period=10, delay=1):
    """Event 1 and, `delay` seconds later, event 2, every `period` seconds;
    event 2 is missing from the pairs numbered in `missing`.

    Returns (lines, next time).
    """
    first, second = events
    lines = []
    for number in range(count):
        time = start + period * number
        lines += [(first, time)] if number in missing else [(first, time), (second, time + delay)]
    return lines, start + period * count


def _slow_pairs():
    """Event 2 seven seconds after event 1, every ten minutes: with the
    defaults (5 s, 180 s, 439 hits) no rule can be learned from it."""
    return _pairs(40, period=600, delay=7)


def _auto_detector(**params):
    """A detector that picks its settings from its first 80 logs."""
    return _detector(auto_config=True, data_use_configure=80, **params)


def _timing(lines, limit=60.0):
    """The timing of (eventID, time) lines, as the configure phase measures
    it."""
    timing = EventTiming(limit)
    for event_id, time in lines:
        timing.add(((event_id,), time))
    return timing


def _follow_ups(lines, limit=60.0):
    follow_ups = FollowUps(limit)
    for event_id, time in lines:
        follow_ups.add((event_id,), time)
    return follow_ups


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


def _settings(detector):
    """The settings the configure phase picks: max_dtime, max_observations
    and dtime_discard."""
    config = detector.config
    return config.max_dtime, config.max_observations, config.dtime_discard


class TestEventCorrelationDetectorConfig:
    """Test the configuration."""

    def test_default_values(self):
        config = EventCorrelationDetectorConfig()
        assert config.method_type == "event_correlation_detector"
        assert (config.max_dtime, config.max_observations, config.dtime_discard) == (None, None, None)
        assert (config.max_hypotheses, config.candidates_size) == (1000, 10)
        assert (config.generation_prob, config.generation_factor) == (1.0, 1.0)
        assert (config.p0, config.alpha) == (0.9, 0.05)
        assert config.eval_dtime == 120.0
        assert config.seed == 0
        assert config.auto_config_params.max_dtime_limit == 60.0

    def test_unset_settings_fall_back_to_the_defaults(self):
        config = EventCorrelationDetectorConfig()
        hypotheses = Hypotheses(config)
        assert HypothesisManager(config).max_dtime == 5.0
        assert (hypotheses.max_observations, hypotheses.dtime_discard) == (500, 180.0)
        assert Hypotheses(EventCorrelationDetectorConfig(eval_dtime=600)).dtime_discard == 600

    @pytest.mark.parametrize("params", [
        {"p0": 1.5}, {"alpha": -0.1}, {"generation_factor": 2.0}, {"max_observations": 1},
        {"max_observations": 1001}, {"max_dtime": 0.0}, {"auto_config_params": {"max_dtime_limit": 0.5}},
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
        assert detector.get_rules() == []

    def test_custom_config_initialization(self):
        detector = _detector(name="CustomInit", max_dtime=10.0, seed=3)

        assert detector.name == "CustomInit"
        assert (detector.config.max_dtime, detector.config.seed) == (10.0, 3)


class TestMinEvalTrue:
    """The threshold of the binomial test."""

    @pytest.mark.parametrize("max_observations, p0, alpha, expected", [
        (10, 0.9, 0.05, 7), (50, 0.9, 0.05, 41), (500, 0.9, 0.05, 439), (1000, 0.9, 0.05, 884),
        (500, 1.0, 0.05, 500), (500, 439 / 440, 0.05, 497), (1000, 0.5, 0.01, 463), (5, 1.0, 0.05, 5),
        (5, 0.9, 0.0, 5),
    ])
    def test_known_thresholds(self, max_observations, p0, alpha, expected):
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


class TestFollowUps:
    """Which event follows or precedes another, and how long it takes."""

    def test_forward_partner_is_the_first_event_before_the_trigger_comes_again(self):
        follow_ups = _follow_ups([(1, 0), (2, 1), (2, 2), (1, 3), (2, 5)])
        assert follow_ups.forward[((1,), (2,))] == [1, 2]

    def test_backward_partner_is_the_last_event_since_the_trigger_came(self):
        follow_ups = _follow_ups([(1, 0), (1, 2), (2, 3), (2, 6)])
        assert follow_ups.backward[((2,), (1,))] == [1]

    def test_events_in_the_same_second_count_in_their_order(self):
        follow_ups = _follow_ups([(1, 0), (2, 0), (2, 5), (1, 5), (2, 9)])
        assert follow_ups.backward[((2,), (1,))] == [0, 4]

    def test_partners_beyond_the_limit_are_not_counted(self):
        follow_ups = _follow_ups([(1, 0), (2, 61)])
        assert not follow_ups.forward and not follow_ups.backward


class TestEventTiming:
    """How often the events of the configure logs come and how long they
    pause."""

    def test_typical_count_ignores_rare_events(self):
        lines, time = _ring(3, 40, 1)
        assert _timing(lines + [(4, time)]).typical_count() == 40

    def test_typical_count_without_events_is_zero(self):
        assert _timing([]).typical_count() == 0

    def test_longest_pause_counts_only_frequent_events(self):
        lines, time = _ring(3, 40, 1)
        timing = _timing(lines + [(4, time), (4, time + 5000)])
        assert timing.longest_pause(min_count=10) == 3
        assert timing.longest_pause(min_count=1) == 5000

    def test_older_logs_change_no_pause_and_no_delay(self):
        timing = _timing([(1, 100), (2, 101), (1, 50), (2, 40), (1, 110)])
        assert timing.counts == {(1,): 3, (2,): 2}
        assert timing.pauses == {(1,): [10]}
        assert dict(timing.follow_ups.forward) == {((1,), (2,)): [1], ((2,), (1,)): [9]}


class TestSettingsPicking:
    """How the configure phase turns the timing into settings."""

    def test_window_holds_the_follow_ups_of_events_that_belong_together(self):
        lines, _ = _slow_pairs()
        assert pick_window(_timing(lines), min_count=10) == 7

        late = list(lines)
        for index in range(19, len(late), 20):  # event 2 of every tenth pair comes after 20 seconds
            event_id, time = late[index]
            late[index] = (event_id, time + 13)
        assert pick_window(_timing(late), min_count=10) == 20

    def test_a_partner_that_comes_by_chance_does_not_widen_the_window(self):
        """Event 3 comes every 30 seconds, so it follows anything by chance."""
        lines, time = _slow_pairs()
        noise = [(3, second) for second in range(EPOCH + 15, time, 30)]
        timing = _timing(sorted(lines + noise, key=lambda line: line[1]))
        assert pick_window(timing, min_count=10) == 7

    def test_a_pair_that_takes_a_while_is_picked(self):
        lines, _ = _pairs(40, period=60, delay=7)
        assert pick_window(_timing(lines), min_count=10) == 7

    def test_one_late_partner_does_not_change_the_window(self):
        for late in range(0, 80, 2):
            lines, _ = _pairs(40, period=120, delay=7)
            lines[late + 1] = (2, lines[late][1] + 30)
            assert pick_window(_timing(lines), min_count=10) == 7

    def test_the_gap_to_the_next_pair_does_not_widen_the_window(self):
        """Event 1 comes again 7 seconds after event 2, except after a long
        pause; some events 2 are missing, one is late, and the logs start and
        end in the middle of a pair."""
        before, time = _pairs(40, period=8, missing=range(3, 40, 7))
        before[3] = (2, before[3][1] + 4)
        after, _ = _pairs(1, start=time + 3600)
        assert pick_window(_timing((before + after)[1:-1]), min_count=10) == 5

    def test_a_pair_longer_than_the_gap_to_the_next_is_picked(self):
        """Event 1 comes again 1 second after event 2, except after a pause."""
        before, time = _pairs(20, period=6, delay=5)
        after, _ = _pairs(20, start=time + 3600, period=6, delay=5)
        assert pick_window(_timing(before + after), min_count=10) == 5

    def test_a_partner_on_both_sides_is_picked(self):
        """Event 2 comes 3 seconds before and 4 seconds after event 1, which
        comes every 8 seconds, once 2 seconds early."""
        before, time = _pairs(20, period=8, delay=4)
        after, _ = _pairs(20, start=time + 3600, period=8, delay=4)
        lines = before + after
        early = [(2, time - 3) for _, time in lines[::2]]
        lines[10] = (1, lines[10][1] - 2)
        timing = _timing(sorted(lines + early, key=lambda line: line[1]))
        assert pick_window(timing, min_count=10) == 6

    def test_an_event_that_comes_once_can_have_a_partner(self):
        """It has no pause to compare its delays with."""
        lines = [(2, 0), (3, 10), (2, 20), (1, 10_000)]
        assert pick_window(_timing(lines), min_count=1) == 10

    def test_window_holds_the_longest_delay_of_a_few(self):
        """Event 2 also comes alone, so only the delays after event 1 count."""
        lines, _ = _slow_pairs()
        lines[-1] = (2, lines[-1][1] + 1)
        alone = [(2, EPOCH + 600 * number + 300) for number in range(10)]
        timing = _timing(sorted(lines + alone, key=lambda line: line[1]))
        assert pick_window(timing, min_count=10) == 8

    def test_window_without_pairs_is_none(self):
        lines, _ = _ring(1, 20, 10)
        assert pick_window(_timing(lines), min_count=10) is None

    @pytest.mark.parametrize("occurrences, p0, expected", [(20, 0.9, 25), (115, 0.9, 134), (20, 1.0, 20)])
    def test_observations_are_the_most_that_fit_the_occurrences(self, occurrences, p0, expected):
        assert observations_for(occurrences, p0, alpha=0.05) == expected

    def test_observations_are_at_least_ten(self):
        assert observations_for(5, p0=0.9, alpha=0.05) == 10

    @pytest.mark.parametrize("reuse, training, scale", [(True, 40, 2), (False, 40, 1), (False, None, 0)])
    def test_training_scale_counts_reused_configure_logs(self, reuse, training, scale):
        config = EventCorrelationDetectorConfig(use_config_data_as_training=reuse, data_use_training=training)
        assert training_scale(config, configure_logs=40) == scale

    def test_observations_fit_half_the_training_occurrences(self):
        """Event 1 comes 40 times, so a hypothesis made half-way has 20 more
        chances: 25 observations need 20 hits."""
        picked = pick_settings(_timing(_slow_pairs()[0]), EventCorrelationDetectorConfig())
        assert picked == {"max_dtime": 7, "max_observations": 25, "dtime_discard": 1200}

    def test_settings_you_set_are_not_picked(self):
        config = EventCorrelationDetectorConfig(max_observations=10, data_use_training=80)
        picked = pick_settings(_timing(_slow_pairs()[0]), config)
        assert "max_observations" not in picked
        assert picked["max_dtime"] == 7

    def test_discard_time_is_at_least_eval_dtime(self):
        config = EventCorrelationDetectorConfig(eval_dtime=1500)
        assert pick_settings(_timing(_slow_pairs()[0]), config)["dtime_discard"] == 1500

    def test_nothing_is_picked_without_training(self):
        config = EventCorrelationDetectorConfig(use_config_data_as_training=False)
        assert pick_settings(_timing(_slow_pairs()[0]), config) == {}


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

    def test_missed_hypothesis_frees_its_pair(self):
        """With max_observations 2, one hit is already enough: a miss right
        after it ends the hypothesis, and the pair is learned later."""
        first = [(1, EPOCH), (2, EPOCH + 1), (1, EPOCH + 10), (2, EPOCH + 20)]
        second, _ = _pairs(40, start=EPOCH + 100)
        detector = _detector(training=len(first + second), max_observations=2)
        _run(detector, first + second)
        assert _rules(detector) == {("forward", 1, 2, 1), ("back", 2, 1, 1)}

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

    def test_event_is_not_paired_with_itself(self):
        """Only pairs of two different events become rules."""
        lines, _ = _pairs(20)
        detector = _detector(training=len(lines), **STRICT)
        _run(detector, lines)
        assert _rules(detector) == {("forward", 1, 2, 5), ("back", 2, 1, 5)}

    def test_max_hypotheses_is_checked_once_per_log(self):
        """One log pairs with all its candidates, also past max_hypotheses."""
        lines, _ = _ring(7, 12, 1)
        detector = _detector(training=len(lines), max_hypotheses=2, **STRICT)
        _run(detector, lines)
        assert _rules(detector) == {
            ("forward", 1, 2, 5), ("forward", 1, 3, 5), ("forward", 2, 3, 5), ("forward", 5, 3, 5),
            ("forward", 6, 3, 5), ("forward", 7, 3, 5),
        }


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

    def test_single_missing_event_does_not_alert(self):
        """One missing event is within the misses the binomial test allows."""
        lines, time = _pairs(460, missing={200})
        detector = _detector(training=len(lines))
        _run(detector, lines)
        assert _rules(detector) == {("forward", 1, 2, 439), ("back", 2, 1, 439)}
        assert _run(detector, [(2, time)]) == {}

    def test_expired_stamp_does_not_hide_a_recent_one(self):
        """Event 1 at 0 s and 4 s, event 2 at 6 s: only the first misses."""
        lines, time = _pairs(20)
        detector = _detector(training=len(lines), **STRICT)
        _run(detector, lines)
        found = _run(detector, [(1, time), (1, time + 4), (2, time + 6), (1, time + 10), (2, time + 11)])
        assert _keys(found) == {2: {"EventID 1 -> EventID 2"}}


class TestEventCorrelationDetectorAutoConfig:
    """Test the configure phase, which picks max_dtime, max_observations and
    dtime_discard."""

    def test_defaults_learn_no_rule(self):
        lines, _ = _slow_pairs()
        detector = _detector(training=len(lines))
        _run(detector, lines)
        assert detector.get_rules() == []

    def test_configure_phase_picks_the_settings(self):
        detector = _auto_detector()
        lines, time = _slow_pairs()
        _run(detector, lines + [(1, time)])
        assert _settings(detector) == (7, 25, 1200)
        assert detector.config.auto_config is False

    def test_rules_are_learned_without_hand_set_parameters(self):
        detector = _auto_detector()
        lines, time = _slow_pairs()
        _run(detector, lines + [(1, time)])
        assert _rules(detector) == {("forward", 1, 2, 20), ("back", 2, 1, 20)}

    def test_one_late_partner_causes_no_false_alerts(self):
        """Event 2 comes 1 second after event 1, but once 25 seconds: with a
        window that wide, event 1 would also have to follow event 2."""
        before, time = _pairs(5)
        late = [(1, time), (2, time + 25)]
        after, time = _pairs(34, start=time + 30)
        quiet, _ = _pairs(5, start=time + 60, period=60)
        detector = _auto_detector(p0=1.0)
        assert _run(detector, before + late + after + quiet) == {}
        assert {rule[:3] for rule in _rules(detector)} == {("forward", 1, 2), ("back", 2, 1)}

    def test_a_long_pause_causes_no_false_alerts(self):
        """A long pause makes the 7 seconds to the next event 1 look like more
        than chance: event 1 would also have to follow event 2."""
        before, time = _pairs(40, period=8)
        after, time = _pairs(1, start=time + 3600)
        quiet, _ = _pairs(5, start=time + 60, period=60)
        detector = _detector(auto_config=True, data_use_configure=len(before + after), p0=1.0)
        assert _run(detector, before + after + quiet) == {}
        assert {rule[:3] for rule in _rules(detector)} == {("forward", 1, 2), ("back", 2, 1)}

    def test_values_you_set_are_kept(self):
        detector = _auto_detector(max_dtime=3, max_observations=10)
        lines, time = _slow_pairs()
        _run(detector, lines + [(1, time)])
        assert _settings(detector) == (3, 10, 1200)

    def test_configure_phase_without_time_keeps_the_defaults(self, caplog):
        detector = _auto_detector()
        with caplog.at_level(logging.WARNING):
            for _ in range(81):
                detector.process(_log(1, ""))
        assert _settings(detector) == (None, None, None)
        assert sum("comes often enough for a rule" in message for message in caplog.messages) == 1

    def test_configure_phase_without_logs_keeps_the_defaults(self, caplog):
        detector = _auto_detector()
        with caplog.at_level(logging.WARNING):
            detector.set_configuration()
        assert _settings(detector) == (None, None, None)
        assert sum("comes often enough for a rule" in message for message in caplog.messages) == 1

    def test_configure_phase_without_training_keeps_the_defaults(self, caplog):
        detector = _auto_detector(use_config_data_as_training=False)
        lines, time = _slow_pairs()
        with caplog.at_level(logging.WARNING):
            _run(detector, lines + [(1, time)])
        assert _settings(detector) == (None, None, None)
        assert sum("no training logs" in message for message in caplog.messages) == 1

    def test_configure_phase_without_follow_ups_keeps_the_default_window(self, caplog):
        detector = _auto_detector()
        lines, time = _ring(1, 80, 10)
        with caplog.at_level(logging.WARNING):
            _run(detector, lines + [(1, time)])
        assert detector.config.max_dtime is None
        assert sum("follow each other often enough" in message for message in caplog.messages) == 1
        assert sum("the detector will produce no alerts" in message for message in caplog.messages) == 1

    def test_configure_phase_without_frequent_events_keeps_the_defaults(self, caplog):
        detector = _auto_detector()
        lines, time = _ring(20, 4, 1)
        with caplog.at_level(logging.WARNING):
            _run(detector, lines + [(1, time)])
        assert _settings(detector) == (None, 10, None)
        assert sum("comes often enough for a rule" in message for message in caplog.messages) == 1

    def test_short_training_is_reported(self, caplog):
        detector = _detector(auto_config=True, data_use_configure=20)
        lines, _ = _slow_pairs()
        with caplog.at_level(logging.WARNING):
            _run(detector, lines[:21])
        assert detector.config.max_observations == 10
        assert sum("training may be too short" in message for message in caplog.messages) == 1

    def test_configuration_replays_with_auto_config_off(self):
        detector = _auto_detector()
        lines, time = _slow_pairs()
        _run(detector, lines + [(1, time)])
        replay = EventCorrelationDetector(config=detector.config.to_dict("EventCorrelationDetector"))
        _run(replay, lines + [(1, time)])
        assert replay.config.auto_config is False
        assert _settings(replay) == _settings(detector)
        assert replay.get_rules() == detector.get_rules() != []


class TestEventCorrelationDetectorState:
    """Only the rules are saved, each with the max_dtime it was learned with.

    Hypotheses, pending checks and recent checks start empty.
    """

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

    def test_restored_rules_keep_their_window(self, caplog):
        """Rules learned with 7 seconds still accept a follower after 7
        seconds."""
        detector = _detector(training=80, max_dtime=7, dtime_discard=1200, **STRICT)
        lines, time = _slow_pairs()
        _run(detector, lines)
        restored = _detector(max_dtime=5, **STRICT)
        with caplog.at_level(logging.WARNING):
            restored.import_state(detector.export_state())
        assert restored.config.max_dtime == 7
        assert sum("learned with max_dtime 7.0" in message for message in caplog.messages) == 1
        assert _run(restored, [(1, time), (2, time + 7)]) == {}

    def test_restored_window_does_not_replace_the_measured_one(self):
        """Rules saved with 7 seconds; the pairs of the new logs take 20."""
        saved, restored = _auto_detector(), _auto_detector()
        lines, time = _slow_pairs()
        _run(saved, lines + [(1, time)])
        restored.import_state(saved.export_state())
        lines, time = _pairs(40, period=600, delay=20)
        _run(restored, lines + [(1, time)])
        assert restored.config.max_dtime == 20

    def test_restored_window_does_not_replace_the_one_measured_on_request(self):
        """The same, but update_state starts and ends the configure phase."""
        saved, restored = _auto_detector(), _detector(auto_config=True)
        lines, time = _slow_pairs()
        _run(saved, lines + [(1, time)])
        restored.import_state(saved.export_state())
        restored.update_state("keep_configuring")
        lines, time = _pairs(40, period=600, delay=20)
        _run(restored, lines)
        restored.update_state("stop_configuring")
        _run(restored, [(1, time)])
        assert restored.config.max_dtime == 20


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

    def test_federation_checks_with_the_longest_window(self):
        left = _auto_detector()
        lines, time = _slow_pairs()
        _run(left, lines + [(1, time)])
        right = _detector(training=40, max_dtime=3, **STRICT)
        _run(right, _pairs(20, events=(3, 4))[0])
        (left + right).aggregate()
        assert left.config.max_dtime == right.config.max_dtime == 7

    def test_federation_takes_the_longer_window_of_a_pair_learned_twice(self):
        """Both detectors learn the same pair, with 7 and 3 seconds."""
        slow = _detector(training=80, max_dtime=7, dtime_discard=1200, **STRICT)
        _run(slow, _slow_pairs()[0])
        fast = _detector(training=80, max_dtime=3, dtime_discard=1200, **STRICT)
        _run(fast, _pairs(40, period=600, delay=2)[0])
        assert _rules(slow) == _rules(fast) != set()
        (slow + fast).aggregate()
        assert slow.config.max_dtime == fast.config.max_dtime == 7

    def test_federation_keeps_the_more_tolerant_rule(self):
        """Federation can bring one pair twice, with different thresholds."""
        params = {"max_observations": 10, "training": 40}
        clean, missed = _detector(**params), _detector(**params)
        _run(clean, _pairs(20)[0])
        _run(missed, _pairs(20, missing={4, 6})[0])
        clean.aggregate_strategy({clean, missed})
        assert [rule[3] for rule in clean.get_rules() if rule[:3] == ("forward", (1,), (2,))] == [6]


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
    def test_audit_log_anomalies_with_auto_config(self):
        """The configure phase picks the settings from the first 1800 logs,
        which are then only trained on, as with _audit_detector()."""
        parser = MatcherParser(config=_PARSER_CONFIG)
        detector = _detector(events=_AUDIT_EVENTS, auto_config=True, p0=1.0, data_use_configure=TRAIN_UNTIL)

        logs = list(From.log(parser, in_path=AUDIT_LOG, do_process=True))
        found = {log["logID"] for log in logs if detector.process(log) is not None}

        assert _settings(detector) == (20, 118, 3610)
        assert found == _AUDIT_ALERTS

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
