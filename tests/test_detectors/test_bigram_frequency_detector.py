"""Tests for BigramFrequencyDetector class.

This module tests the BigramFrequencyDetector implementation including:
- Initialization and configuration
- Training functionality to learn known values
- Detection logic for unexpected values
- Event-specific configuration handling
- Input/output schema validation
"""

from detectmatelibrary.bases.base_detectors import PersistConfig, SingleStabilityTracker
from detectmatelibrary.detectors.bigram_frequency_detector import (
    BigramFrequencyDetector, BigramFrequencyDetectorConfig
)
from detectmatelibrary.utils.data_buffer import BufferMode
from detectmatelibrary.common._core_op._fit_logic import EnumState
from detectmatelibrary.constants import GLOBAL_EVENT_ID
from detectmatelibrary.parsers.template_matcher import MatcherParser
from detectmatelibrary.helper.from_to import From
import detectmatelibrary.schemas as sc
from detectmatelibrary.utils.aux import time_test_mode
from tests.test_data import AUDIT_LOG, AUDIT_TEMPLATES, TRAIN_UNTIL
# Set time test mode for consistent timestamps
import pytest


time_test_mode()


_AUTO_SKIP_REPETITIONS_CONFIG = {
    "detectors": {
        "MultipleDetector": {
            "method_type": "bigram_frequency_detector",
            "auto_config": True,
            "params": {"skip_repetitions": True},
        }
    }
}


config = {
    "detectors": {
        "CustomInit": {
            "method_type": "bigram_frequency_detector",
            "auto_config": False,
            "params": {},
            "events": {
                1: {
                    "instance1": {
                        "params": {},
                        "variables": [{
                            "pos": 0, "name": "sad", "params": {}
                        }]
                    }
                }
            }
        },
        "MultipleDetector": {
            "method_type": "bigram_frequency_detector",
            "auto_config": False,
            "params": {},
            "events": {
                1: {
                    "test": {
                        "params": {},
                        "variables": [{
                            "pos": 1, "name": "test", "params": {}
                        }],
                        "header_variables": [{
                            "pos": "level", "params": {}
                        }]
                    }
                }
            }
        }
    }
}


class TestBigramFrequencyDetectorInitialization:
    """Test BigramFrequencyDetector initialization and configuration."""

    def test_default_initialization(self):
        """Test detector initialization with default parameters."""
        detector = BigramFrequencyDetector()

        assert detector.name == "BigramFrequencyDetector"
        assert hasattr(detector, 'config')
        assert detector.data_buffer.mode == BufferMode.NO_BUF
        assert detector.input_schema == sc.ParserSchema
        assert detector.output_schema == sc.DetectorSchema
        assert hasattr(detector, 'persistency')

    def test_custom_config_initialization(self):
        """Test detector initialization with custom configuration."""
        detector = BigramFrequencyDetector(name="CustomInit", config=config)

        assert detector.name == "CustomInit"
        assert hasattr(detector, 'persistency')
        assert isinstance(detector.persistency.event_struct.fast_persistency, dict)


class TestBigramFrequencyDetectorFederation:
    def test_load_binary_keeps_the_receivers_params(self):
        def detector(prob_thresh: float) -> BigramFrequencyDetector:
            cfg = BigramFrequencyDetectorConfig.from_dict(config, method_id="MultipleDetector")
            cfg.prob_thresh = prob_thresh
            return BigramFrequencyDetector(name="MultipleDetector", config=cfg)

        sender, receiver = detector(0.1), detector(0.9)
        sender.train(sc.ParserSchema({"eventID": 1, "variables": ["0", "abc"]}))
        receiver.load_binary(sender.to_binary())
        receiver.train(sc.ParserSchema({
            "eventID": 1, "variables": ["0", "xyz"], "headerVariables": {"level": "INFO"}
        }))

        trackers = receiver.persistency.get_event_data(1)
        for name in ("test", "level"):  # loaded from the sender, created after the load
            params = trackers[name].detector_config["detectors"]["BigramFrequencyDetector"]["params"]
            assert params["prob_thresh"] == 0.9

    def test_aggregate_counts_a_shared_value_once(self):
        target = BigramFrequencyDetector(name="CustomInit", config=config)
        source = BigramFrequencyDetector(name="CustomInit", config=config)
        target.train(sc.ParserSchema({"eventID": 1, "variables": ["ab"]}))
        source.train(sc.ParserSchema({"eventID": 1, "variables": ["ab"]}))
        source.train(sc.ParserSchema({"eventID": 1, "variables": ["ac"]}))

        target.aggregate_strategy({target, source})

        tracker = target.persistency.get_event_data(1)["sad"]
        assert tracker.unique_set == {"ab", "ac"}
        assert tracker.extra_state["freq"][-1] == {"a": 2}
        assert tracker.extra_state["freq"]["a"] == {"b": 1, "c": 1}
        assert tracker.extra_state["total_freq"]["a"] == 2

    @pytest.mark.parametrize("via_binary", [False, True], ids=["local", "binary"])
    @pytest.mark.parametrize("skip_repetitions", [True, False], ids=["distinct", "all-occurrences"])
    def test_aggregate_counts_new_observations_in_later_rounds(self, via_binary, skip_repetitions):
        cfg = BigramFrequencyDetectorConfig.from_dict(config, method_id="CustomInit")
        cfg.skip_repetitions = skip_repetitions
        left = BigramFrequencyDetector(name="CustomInit", config=cfg)
        right = BigramFrequencyDetector(name="CustomInit", config=cfg)
        left.train(sc.ParserSchema({"eventID": 1, "variables": ["ab"]}))
        right.train(sc.ParserSchema({"eventID": 1, "variables": ["ac"]}))
        if via_binary:
            left.stack(right.to_binary())
            right.load_binary(left.aggregate(unstack=True))
        else:
            (left + right).aggregate()

        left.train(sc.ParserSchema({"eventID": 1, "variables": ["ad"]}))
        for value in ("ad", "ab", "ae"):
            right.train(sc.ParserSchema({"eventID": 1, "variables": [value]}))

        if via_binary:
            left.stack(right.to_binary())
            right.load_binary(left.aggregate(unstack=True))
        else:
            left.aggregate()

        shared_count = 1 if skip_repetitions else 2
        expected = {"b": shared_count, "c": 1, "d": shared_count, "e": 1}
        for detector in (left, right):
            tracker = detector.persistency.get_event_data(1)["sad"]
            assert tracker.extra_state["freq"]["a"] == expected
            assert tracker.extra_state["total_freq"]["a"] == sum(expected.values())
            assert len(tracker.change_series) == 6


class TestBigramFrequencyDetectorTraining:
    @pytest.mark.parametrize("skip_repetitions, aaa_count", [(True, 1), (False, 2)])
    def test_training_counts_each_eligible_occurrence_once(self, skip_repetitions, aaa_count):
        cfg = BigramFrequencyDetectorConfig.from_dict(config, method_id="CustomInit")
        cfg.skip_repetitions = skip_repetitions
        detector = BigramFrequencyDetector(name="CustomInit", config=cfg)
        for value in ("aaa", "ab", "aaa"):
            detector.train(sc.ParserSchema({"eventID": 1, "variables": [value]}))

        tracker = detector.persistency.get_event_data(1)["sad"]
        assert tracker.extra_state["freq"] == {
            -1: {"a": aaa_count + 1},
            "a": {"a": 2 * aaa_count, -1: aaa_count, "b": 1},
            "b": {-1: 1},
        }
        assert tracker.extra_state["total_freq"] == {-1: aaa_count + 1, "a": 3 * aaa_count + 1, "b": 1}
        assert len(tracker.change_series) == 3

    def test_train_multiple_values(self):
        """Test training with multiple different values."""
        detector = BigramFrequencyDetector(config=config, name="MultipleDetector")
        # Train with multiple values (only event 1 should be tracked per config)
        for event in range(3):
            for level in ["INFO", "WARNING", "ERROR"]:
                parser_data = sc.ParserSchema({
                    "parserType": "test",
                    "eventID": event,
                    "template": "test template",
                    "variables": ["0", "assa"],
                    "logID": "1",
                    "parsedLogID": "1",
                    "parserID": "test_parser",
                    "log": "test log message",
                    "headerVariables": {"level": level}
                })
                detector.train(parser_data)

        # Only event 1 should be tracked (based on events config)
        assert len(detector.persistency) == 1
        event_data = detector.persistency.get_event_data(1)
        assert event_data is not None
        # Check the level values
        assert "INFO" in event_data["level"].unique_set
        assert "WARNING" in event_data["level"].unique_set
        assert "ERROR" in event_data["level"].unique_set
        # Check the variable at position 1 (named "test")
        assert "assa" in event_data["test"].unique_set


class TestBigramFrequencyDetectorDetection:
    """Test BigramFrequencyDetector detection functionality."""

    def test_detect_known_value_no_alert(self):
        detector = BigramFrequencyDetector(config=config, name="MultipleDetector")

        # Train with a value
        train_data = sc.ParserSchema({
            "parserType": "test",
            "eventID": 1,
            "template": "test template",
            "variables": ["adsasd", "asdasd"],
            "logID": "1",
            "parsedLogID": "1",
            "parserID": "test_parser",
            "log": "test log message",
            "headerVariables": {"level": "INFO"}
        })
        detector.train(train_data)

        # Detect with the same value
        test_data = sc.ParserSchema({
            "parserType": "test",
            "eventID": 12,
            "template": "test template",
            "variables": ["adsasd"],
            "logID": "2",
            "parsedLogID": "2",
            "parserID": "test_parser",
            "log": "test log message",
            "headerVariables": {"level": "CRITICAL"}
        })
        output = sc.DetectorSchema()

        result = detector.detect(test_data, output)

        assert not result
        assert output.score == 0.0

    def test_detect_known_value_alert(self):
        detector = BigramFrequencyDetector(config=config, name="MultipleDetector")

        # Train with a value
        train_data = sc.ParserSchema({
            "parserType": "test",
            "eventID": 1,
            "template": "test template",
            "variables": ["adsasd", "asdasd"],
            "logID": "1",
            "parsedLogID": "1",
            "parserID": "test_parser",
            "log": "test log message",
            "headerVariables": {"level": "INFO"}
        })
        detector.train(train_data)

        # Detect with the same value
        test_data = sc.ParserSchema({
            "parserType": "test",
            "eventID": 1,
            "template": "test template",
            "variables": ["adsasd", "asdasd"],
            "logID": "2",
            "parsedLogID": "2",
            "parserID": "test_parser",
            "log": "test log message",
            "headerVariables": {"level": "CRITICAL"}
        })
        output = sc.DetectorSchema()

        result = detector.detect(test_data, output)

        assert result
        assert output.score == 1.0


_PARSER_CONFIG = {
    "parsers": {
        "MatcherParser": {
            "method_type": "matcher_parser",
            "auto_config": False,
            "log_format": "type=<Type> msg=audit(<Time>): <Content>",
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


class TestBigramFrequencyDetectorEndToEnd:
    """Regression test: full configure/train/detect pipeline on audit.log."""

    @pytest.mark.ignored
    def test_audit_log_anomalies(self):
        parser = MatcherParser(config=_PARSER_CONFIG)
        detector = BigramFrequencyDetector(
            config=BigramFrequencyDetectorConfig(
                skip_repetitions=False
            )
        )

        logs = list(From.log(parser, in_path=AUDIT_LOG, do_process=True))

        for log in logs[:TRAIN_UNTIL]:
            detector.configure(log)
        detector.set_configuration()

        for log in logs[:TRAIN_UNTIL]:
            detector.train(log)

        detected_ids: set[str] = set()
        for log in logs[TRAIN_UNTIL:]:
            output = sc.DetectorSchema()
            if detector.detect(log, output_=output):
                detected_ids.add(log["logID"])

        assert detected_ids == {'1859', '1860', '1861', '1862'}

    @pytest.mark.ignored
    def test_audit_log_anomalie_fed(self):
        parser = MatcherParser(config=_PARSER_CONFIG)
        detector1 = BigramFrequencyDetector(
            config=BigramFrequencyDetectorConfig(skip_repetitions=False)
        )
        detector2 = BigramFrequencyDetector(
            config=BigramFrequencyDetectorConfig(skip_repetitions=False)
        )

        logs = list(From.log(parser, in_path=AUDIT_LOG, do_process=True))
        for log in logs[:TRAIN_UNTIL]:
            detector1.configure(log)
            detector2.configure(log)

        detector1.set_configuration()
        detector2.set_configuration()

        for i, log in enumerate(logs[:TRAIN_UNTIL]):
            if i < 10:
                detector1.train(log)
            else:
                detector2.train(log)
        assert detector2.persistency != detector1.persistency

        (detector1 + detector2).aggregate()
        assert detector2.persistency == detector1.persistency
        assert len(detector2.persistency) != 0

        detected_ids: set[str] = set()
        for log in logs[TRAIN_UNTIL:]:
            output = sc.DetectorSchema()
            if detector1.detect(log, output_=output):
                detected_ids.add(log["logID"])

        assert detected_ids == {'1859', '1860', '1861', '1862'}


class TestBigramFrequencyDetectorAutoConfig:
    """Test that process() drives configure/set_configuration/train/detect
    automatically."""

    @pytest.mark.ignored
    def test_audit_log_anomalies_via_process(self):
        parser = MatcherParser(config=_PARSER_CONFIG)
        detector = BigramFrequencyDetector(config=_AUTO_SKIP_REPETITIONS_CONFIG, name="MultipleDetector")

        logs = list(From.log(parser, in_path=AUDIT_LOG, do_process=True))

        # Phase 1: configure — keep configuring for logs[:TRAIN_UNTIL]
        detector.fitlogic.config_state.current = EnumState.KEEP
        for log in logs[:TRAIN_UNTIL]:
            detector.process(log)

        # Transition: stop configure so next process() call triggers set_configuration()
        detector.fitlogic.config_state.current = EnumState.STOP

        # Phase 2: train — keep training for logs[:TRAIN_UNTIL]
        detector.fitlogic.train_state.current = EnumState.KEEP
        for log in logs[:TRAIN_UNTIL]:
            detector.process(log)

        # Phase 3: detect — stop training so process() only calls detect()
        detector.fitlogic.train_state.current = EnumState.STOP
        detected_ids: set[str] = set()
        for log in logs[TRAIN_UNTIL:]:
            if detector.process(log) is not None:
                detected_ids.add(log["logID"])

        assert detected_ids == {'1859', '1860', '1861', '1862', '1864', '1865', '1866', '1867'}


class TestBigramFrequencyDetectorGlobalInstances:
    """Tests event-ID-independent global instance detection."""

    def test_global_instance_detects_new_type(self):
        """Global instance monitoring Type detects CRED_REFR, USER_AUTH,
        USER_CMD which only appear after the training window (line 1800+)."""
        parser = MatcherParser(config=_PARSER_CONFIG)
        config_dict = {
            "detectors": {
                "BigramFrequencyDetector": {
                    "method_type": "bigram_frequency_detector",
                    "prob_thresh": 0.2,
                    "auto_config": False,
                    "global": {
                        "test": {
                            "header_variables": [{"pos": "Type"}]
                        }
                    }
                }
            }
        }
        config = BigramFrequencyDetectorConfig.from_dict(config_dict, "BigramFrequencyDetector")
        detector = BigramFrequencyDetector(config=config)

        logs = list(From.log(parser, in_path=AUDIT_LOG, do_process=True))

        for log in logs[:TRAIN_UNTIL]:
            detector.train(log)

        # Global tracker must be populated under the sentinel event ID
        assert GLOBAL_EVENT_ID in detector.persistency.get_events_data()

        detected_ids: set[str] = set()
        for log in logs[TRAIN_UNTIL:]:
            output = sc.DetectorSchema()
            if detector.detect(log, output_=output):
                assert all(key.startswith("Global -") for key in output["alertDetails"])
                detected_ids.add(log["logID"])

        assert len(detected_ids) > 0


class TestBigramFrequencyDetectorPersistencyRegistration:
    def test_persist_saver_wraps_the_main_store(self):
        """`persist:` must save the store detection reads."""
        config = BigramFrequencyDetectorConfig(persist=PersistConfig(path="memory://bigram_persist/state"))
        with BigramFrequencyDetector(config=config) as detector:
            assert detector.saver is not None
            assert detector.saver._persistency is detector.persistency


class TestBigramFrequencyDetectorSetConfigurationPersist:
    def test_set_configuration_preserves_persist(self):
        """Auto-config must not silently drop the persist sub-config."""
        detector = BigramFrequencyDetector()
        sentinel_persist = PersistConfig(path="/tmp/sentinel")
        detector.config.persist = sentinel_persist
        detector.set_configuration()
        assert detector.config.persist == sentinel_persist


def _parser_data(event_id, level, var_value):
    return sc.ParserSchema({
        "parserType": "test",
        "eventID": event_id,
        "template": "test template",
        "variables": ["0", var_value],
        "logID": "1",
        "parsedLogID": "1",
        "parserID": "test_parser",
        "log": "test log message",
        "headerVariables": {"level": level},
    })


class TestBigramFrequencyDetectorDetectFixes:
    def test_detect_helper_survives_missing_variable(self):
        """Review #5: variables.get(var_name) returning None must not raise."""
        detector = BigramFrequencyDetector(config=config, name="MultipleDetector")
        # Train so the tracker for var 'test' exists
        detector.train(_parser_data(1, "INFO", "abc"))

        # Detect with a parser line that lacks the 'test' variable
        test_data = sc.ParserSchema({
            "parserType": "test",
            "eventID": 1,
            "template": "test template",
            "variables": ["0"],  # only pos 0 — no value at pos 1
            "logID": "2",
            "parsedLogID": "2",
            "parserID": "test_parser",
            "log": "test log message",
            "headerVariables": {"level": "INFO"},
        })
        output = sc.DetectorSchema()
        # Must not raise TypeError
        result = detector.detect(test_data, output)
        assert isinstance(result, bool)

    def test_default_freqs_false_does_not_consult_fallback(self):
        """default_freqs=False (the default): no fallback consultation."""
        detector = BigramFrequencyDetector(config=config, name="MultipleDetector")
        assert detector.config.default_freqs is False
        # Train a tracker on a value with no overlap to English text
        detector.train(_parser_data(1, "INFO", "qqq"))

        # Detect a typical English-looking value. Without fallback, sparse
        # per-var table → low prob → alert expected.
        test_data = _parser_data(1, "INFO", "the")
        output = sc.DetectorSchema()
        result = detector.detect(test_data, output)
        assert result is True

    def test_default_freqs_true_consults_fallback(self):
        """default_freqs=True: when the per-var table misses, fall back to the
        English bigram table — common English bigrams should not alert."""
        cfg = {
            "detectors": {
                "MultipleDetector": {
                    "method_type": "bigram_frequency_detector",
                    "auto_config": False,
                    "params": {"default_freqs": True, "prob_thresh": 0.001},
                    "events": {
                        1: {
                            "test": {
                                "params": {},
                                "variables": [{"pos": 1, "name": "test", "params": {}}],
                                "header_variables": [{"pos": "level", "params": {}}],
                            }
                        }
                    },
                }
            }
        }
        detector = BigramFrequencyDetector(config=cfg, name="MultipleDetector")
        # Train so the tracker exists (with sparse data — fallback will dominate)
        detector.train(_parser_data(1, "INFO", "x"))

        # Detect a common English word — fallback should produce non-zero probs
        test_data = _parser_data(1, "INFO", "the")
        output = sc.DetectorSchema()
        result = detector.detect(test_data, output)
        assert result is False


def test_bigram_tracker_uses_manager_for_training_and_restore(monkeypatch):
    def fail_on_detector_construction(*args, **kwargs):
        raise AssertionError("Creating a Bigram tracker constructed a detector")

    monkeypatch.setattr(BigramFrequencyDetector, "__init__", fail_on_detector_construction)
    tracker = SingleStabilityTracker(add_value_fn="BigramFrequencyDetector")
    tracker.add_value("ab")
    restored = SingleStabilityTracker.from_state(tracker.to_state())
    restored.add_value("ac")

    assert restored.unique_set == {"ab", "ac"}
    assert restored.extra_state["freq"]["a"] == {"b": 1, "c": 1}


class TestBigramFrequencyDetectorPersistenceRoundTrip:
    def test_import_rebuilds_legacy_distinct_counts_from_saved_values(self):
        source = BigramFrequencyDetector(name="CustomInit", config=config)
        for value in ("ab", "ac"):
            source.train(sc.ParserSchema({"eventID": 1, "variables": [value]}))
        tracker = source.persistency.get_event_data(1)["sad"]
        tracker.extra_state = {
            "freq": {-1: {"a": 3}, "a": {"b": 1, "c": 2}, "b": {-1: 1}, "c": {-1: 2}},
            "total_freq": {-1: 3, "a": 3, "b": 1, "c": 2},
        }

        restored = BigramFrequencyDetector(name="CustomInit", config=config)
        restored.import_state(source.export_state())

        tracker = restored.persistency.get_event_data(1)["sad"]
        assert tracker.extra_state["freq"] == {
            -1: {"a": 2}, "a": {"b": 1, "c": 1}, "b": {-1: 1}, "c": {-1: 1},
        }
        assert tracker.extra_state["total_freq"] == {-1: 2, "a": 2, "b": 1, "c": 1}
        assert len(tracker.change_series) == 2

    def test_count_triggered_snapshot_contains_the_latest_frequencies(self, tmp_path):
        cfg = BigramFrequencyDetectorConfig.from_dict(config, method_id="MultipleDetector")
        cfg.skip_repetitions = False
        cfg.persist = PersistConfig(path=str(tmp_path), events_until_save=2)
        reload_cfg = cfg.model_copy(update={"persist": PersistConfig(path=str(tmp_path), auto_load=True)})

        with BigramFrequencyDetector(name="MultipleDetector", config=cfg) as source:
            source.train(_parser_data(1, "INFO", "abc"))
            source.train(_parser_data(1, "INFO", "abd"))
            expected = source.persistency.get_event_data(1)["test"].extra_state

            with BigramFrequencyDetector(name="MultipleDetector", config=reload_cfg) as restored:
                tracker = restored.persistency.get_event_data(1)["test"]
                assert tracker.extra_state == expected


class TestBigramFrequencyDetectorPerVarIsolation:
    def test_two_variables_have_independent_freq_tables(self):
        """Training on one variable must not affect another variable's
        table."""
        cfg = {
            "detectors": {
                "TwoVarDetector": {
                    "method_type": "bigram_frequency_detector",
                    "auto_config": False,
                    "params": {},
                    "events": {
                        1: {
                            "test": {
                                "params": {},
                                "variables": [
                                    {"pos": 0, "name": "a", "params": {}},
                                    {"pos": 1, "name": "b", "params": {}},
                                ],
                            }
                        }
                    },
                }
            }
        }
        detector = BigramFrequencyDetector(config=cfg, name="TwoVarDetector")
        parser_data = sc.ParserSchema({
            "parserType": "test",
            "eventID": 1,
            "template": "test template",
            "variables": ["abc", "xyz"],
            "logID": "1",
            "parsedLogID": "1",
            "parserID": "test_parser",
            "log": "test log message",
            "headerVariables": {},
        })
        detector.train(parser_data)

        a_tracker = detector.persistency.get_event_data(1)["a"]
        b_tracker = detector.persistency.get_event_data(1)["b"]
        a_freq = a_tracker.extra_state["freq"]
        b_freq = b_tracker.extra_state["freq"]

        # 'a' learned bigrams from "abc": (a,b), (b,c), plus boundaries
        assert "a" in a_freq and "b" in a_freq["a"]
        # 'b' should NOT have learned anything from "abc"
        assert "a" not in b_freq
        # 'b' DID learn from "xyz"
        assert "x" in b_freq and "y" in b_freq["x"]
