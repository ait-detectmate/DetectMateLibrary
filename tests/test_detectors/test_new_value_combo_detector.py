
from detectmatelibrary.detectors.new_value_combo_detector import (
    NewValueComboDetector,
    NewValueComboDetectorConfig,
    ComboAutoConfigParams,
)
from detectmatelibrary.utils.persistency.data_structures.trackers import (
    ClassificationMethods,
)
from detectmatelibrary.utils.data_buffer import BufferMode
from detectmatelibrary.common._config import generate_detector_config
from detectmatelibrary.parsers.template_matcher import MatcherParser
from detectmatelibrary.helper.from_to import From
import detectmatelibrary.schemas as sc
from detectmatelibrary.utils.aux import time_test_mode
from tests.test_data import AUDIT_LOG, AUDIT_TEMPLATES, TRAIN_UNTIL

import pytest

# Set time test mode for consistent timestamps
time_test_mode()


config = {
    "detectors": {
        "CustomInit": {
            "method_type": "new_value_combo_detector",
            "auto_config": False,
            "auto_config_params": {
                "max_combo_size": 4
            },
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
            "method_type": "new_value_combo_detector",
            "auto_config": False,
            "auto_config_params": {
                "max_combo_size": 2
            },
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


class TestNewValueComboDetectorInitialization:

    def test_default_initialization(self):
        detector = NewValueComboDetector()

        assert detector.name == "NewValueComboDetector"
        assert detector.data_buffer.mode == BufferMode.NO_BUF
        assert detector.input_schema == sc.ParserSchema
        assert detector.output_schema == sc.DetectorSchema

    def test_custom_config_initialization(self):
        detector = NewValueComboDetector(name="CustomInit", config=config)

        assert detector.name == "CustomInit"
        assert detector.config.auto_config_params.max_combo_size == 4


class TestNewValueComboDetectorTraining:

    def test_train_multiple_values(self):
        detector = NewValueComboDetector(config=config, name="MultipleDetector")

        # Train with multiple values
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


class TestNewValueComboDetectorDetection:
    """Test NewValueComboDetector detection functionality."""

    def test_detect_known_value_no_alert(self):
        detector = NewValueComboDetector(config=config, name="MultipleDetector")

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

        train_data = sc.ParserSchema({
            "parserType": "test",
            "eventID": 1,
            "template": "test template",
            "variables": ["adsasd", "other_value"],
            "logID": "1",
            "parsedLogID": "1",
            "parserID": "test_parser",
            "log": "test log message",
            "headerVariables": {"level": "CRITICAL"}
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
        detector = NewValueComboDetector(config=config, name="MultipleDetector")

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

        train_data = sc.ParserSchema({
            "parserType": "test",
            "eventID": 1,
            "template": "test template",
            "variables": ["adsasd", "other_value"],
            "logID": "1",
            "parsedLogID": "1",
            "parserID": "test_parser",
            "log": "test log message",
            "headerVariables": {"level": "CRITICAL"}
        })
        detector.train(train_data)

        # Detect with an unknown combination (pos 1 has a new value)
        test_data = sc.ParserSchema({
            "parserType": "test",
            "eventID": 1,
            "template": "test template",
            "variables": ["adsasd", "new_unknown_value"],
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


class TestNewValueComboDetectorConfiguration:
    """Test NewValueComboDetector configuration functionality."""

    def test_generate_detector_config_basic(self):
        """Test basic config generation with single event."""
        variable_selection = {
            1: ["var_0", "var_1"]
        }

        config_dict = generate_detector_config(
            variable_selection=variable_selection,
            detector_name="TestDetector",
            method_type="new_value_combo_detector",
            max_combo_size=2
        )

        assert "detectors" in config_dict
        assert "TestDetector" in config_dict["detectors"]
        detector_config = config_dict["detectors"]["TestDetector"]
        assert detector_config["method_type"] == "new_value_combo_detector"
        assert detector_config["params"]["max_combo_size"] == 2
        assert len(detector_config["events"]) == 1

    def test_generate_detector_config_multiple_events(self):
        """Test config generation with multiple events."""
        variable_selection = {
            1: ["var_0", "var_1"],
            2: ["var_0", "var_2", "var_3"],
            3: ["level"]
        }

        config_dict = generate_detector_config(
            variable_selection=variable_selection,
            detector_name="MultiEventDetector",
            method_type="new_value_combo_detector"
        )

        assert len(config_dict["detectors"]["MultiEventDetector"]["events"]) == 3

    def test_configure_method_ingests_events(self):
        """Test that configure method properly ingests events."""
        detector = NewValueComboDetector()

        # Configure with sample events
        for event_id in [1, 2, 3]:
            parser_data = sc.ParserSchema({
                "parserType": "test",
                "eventID": event_id,
                "template": f"Template {event_id}",
                "variables": ["val1", "val2", "val3"],
                "logID": str(event_id),
                "parsedLogID": str(event_id),
                "parserID": "test_parser",
                "log": "test log",
                "headerVariables": {"level": "INFO"}
            })
            detector.configure(parser_data)

        # Verify events were ingested
        events_data = detector.auto_conf_persistency.get_events_data()
        assert len(events_data) == 3
        assert 1 in events_data
        assert 2 in events_data
        assert 3 in events_data

    def test_set_configuration_updates_config(self):
        """Test that set_configuration properly updates detector config."""
        detector = NewValueComboDetector()

        # Configure with events that have varying stability
        for i in range(10):
            parser_data = sc.ParserSchema({
                "parserType": "test",
                "eventID": 1,
                "template": "Template 1",
                "variables": ["constant", f"varying_{i}", "another_constant"],
                "logID": str(i),
                "parsedLogID": str(i),
                "parserID": "test_parser",
                "log": "test log",
                "headerVariables": {"level": "INFO"}
            })
            detector.configure(parser_data)

        # Set configuration
        detector.set_configuration(max_combo_size=2)

        # Verify config was updated
        assert detector.config.events is not None
        assert detector.config.auto_config_params.max_combo_size == 2

    def test_configuration_workflow(self):
        """Test complete configuration workflow like in notebook."""
        detector = NewValueComboDetector()

        # Step 1: Configure phase - ingest events
        training_data = []
        for i in range(20):
            for event_id in [1, 2]:
                parser_data = sc.ParserSchema({
                    "parserType": "test",
                    "eventID": event_id,
                    "template": f"Template {event_id}",
                    "variables": ["stable_val", f"var_{i % 3}", "another_stable"],
                    "logID": str(len(training_data)),
                    "parsedLogID": str(len(training_data)),
                    "parserID": "test_parser",
                    "log": "test log",
                    "headerVariables": {"level": "INFO"}
                })
                training_data.append(parser_data)
                detector.configure(parser_data)

        # Step 2: Set configuration based on stable variables
        detector.set_configuration(max_combo_size=3)

        # Step 3: Train detector with configuration
        for data in training_data:
            detector.train(data)

        # Step 4: Verify detector can detect anomalies
        test_data = sc.ParserSchema({
            "parserType": "test",
            "eventID": 1,
            "template": "Template 1",
            "variables": ["stable_val", "new_value", "another_stable"],
            "logID": "999",
            "parsedLogID": "999",
            "parserID": "test_parser",
            "log": "test log",
            "headerVariables": {"level": "INFO"}
        })
        output = sc.DetectorSchema()

        # Should detect anomaly due to new combination
        result = detector.detect(test_data, output)
        assert isinstance(result, bool)

    def test_set_configuration_with_combo_size(self):
        """Test set_configuration respects max_combo_size parameter."""
        detector = NewValueComboDetector()

        # Configure with multiple variable events
        for i in range(15):
            parser_data = sc.ParserSchema({
                "parserType": "test",
                "eventID": 1,
                "template": "Multi-var template",
                "variables": ["v1", "v2", "v3", "v4", "v5"],
                "logID": str(i),
                "parsedLogID": str(i),
                "parserID": "test_parser",
                "log": "test log",
                "headerVariables": {}
            })
            detector.configure(parser_data)

        # Set configuration with specific combo size
        detector.set_configuration(max_combo_size=4)

        # Verify max_combo_size was updated
        assert detector.config.auto_config_params.max_combo_size == 4

    def test_configuration_with_no_stable_variables(self):
        """Test configuration when no stable variables are found."""
        detector = NewValueComboDetector()

        # Configure with highly variable data
        for i in range(10):
            parser_data = sc.ParserSchema({
                "parserType": "test",
                "eventID": 1,
                "template": "Variable template",
                "variables": [f"val_{i}_0", f"val_{i}_1"],
                "logID": str(i),
                "parsedLogID": str(i),
                "parserID": "test_parser",
                "log": "test log",
                "headerVariables": {}
            })
            detector.configure(parser_data)

        # Set configuration
        detector.set_configuration()

        # Should handle gracefully without stable variables
        assert detector.config is not None


class TestNewValueComboDetectorEndToEnd:
    """Test the full configure → set_configuration → train → detect workflow as
    demonstrated in the commented-out example in
    new_value_combo_detector.py."""

    @staticmethod
    def _make_schema(event_id, template, variables, log_format_variables, log_id="1"):
        return sc.ParserSchema({
            "parserType": "test",
            "eventID": event_id,
            "template": template,
            "variables": variables,
            "logID": log_id,
            "parsedLogID": log_id,
            "parserID": "test_parser",
            "log": "test log message",
            "headerVariables": log_format_variables,
        })

    def test_configure_train_detect_anomalous_combo(self):
        """Anomalous user/IP combo is detected after auto-configuration."""
        sample_events = []
        # Repeat the pattern 3x so variables are classified as STABLE
        for _ in range(3):
            for _ in range(3):
                sample_events.append(self._make_schema(
                    4624, "User <*> logged in from <*>",
                    ["user1", "192.168.1.100"],
                    {"username": "user1", "src_ip": "192.168.1.100"},
                ))
            for _ in range(3):
                sample_events.append(self._make_schema(
                    4624, "User <*> logged in from <*>",
                    ["user2", "10.0.0.50"],
                    {"username": "user2", "src_ip": "10.0.0.50"},
                ))
            for _ in range(2):
                sample_events.append(self._make_schema(
                    4663, "User <*> accessed file <*>",
                    ["user1", "/data/report.pdf"],
                    {"username": "user1", "filepath": "/data/report.pdf"},
                ))

        detector = NewValueComboDetector(name="TestComboDetector")

        # Phase 1: Configuration — learn variable stability
        for schema in sample_events:
            detector.configure(schema)
        detector.set_configuration(max_combo_size=2)

        # Phase 2: Training — learn normal value combinations
        for schema in sample_events:
            detector.train(schema)

        # Phase 3: Detection — unknown combo must trigger alert
        anomalous = self._make_schema(
            4624, "User <*> logged in from <*>",
            ["MALICIOUS_USER", "MALICIOUS_IP"],
            {"username": "MALICIOUS_USER", "src_ip": "MALICIOUS_IP"},
        )
        output = sc.DetectorSchema()
        result = detector.detect(anomalous, output)

        assert result is True
        assert output.score > 0

    def test_configure_train_detect_benign_combo(self):
        """Known user/IP combo is NOT flagged after auto-configuration."""
        sample_events = []
        for _ in range(3):
            for _ in range(3):
                sample_events.append(self._make_schema(
                    4624, "User <*> logged in from <*>",
                    ["user1", "192.168.1.100"],
                    {"username": "user1", "src_ip": "192.168.1.100"},
                ))
            for _ in range(3):
                sample_events.append(self._make_schema(
                    4624, "User <*> logged in from <*>",
                    ["user2", "10.0.0.50"],
                    {"username": "user2", "src_ip": "10.0.0.50"},
                ))
            for _ in range(2):
                sample_events.append(self._make_schema(
                    4663, "User <*> accessed file <*>",
                    ["user1", "/data/report.pdf"],
                    {"username": "user1", "filepath": "/data/report.pdf"},
                ))

        detector = NewValueComboDetector(name="TestComboDetector")

        for schema in sample_events:
            detector.configure(schema)
        detector.set_configuration(max_combo_size=2)

        for schema in sample_events:
            detector.train(schema)

        # Benign event — known combo must NOT trigger alert
        benign = self._make_schema(
            4624, "User <*> logged in from <*>",
            ["user1", "192.168.1.100"],
            {"username": "user1", "src_ip": "192.168.1.100"},
        )
        output = sc.DetectorSchema()
        result = detector.detect(benign, output)

        assert result is False
        assert output.score == 0.0

    def test_configure_only_selects_stable_event_types(self):
        """Event types with only STATIC variables (single unique value) are
        excluded from the auto-generated config."""
        sample_events = []
        for _ in range(3):
            for _ in range(3):
                sample_events.append(self._make_schema(
                    4624, "User <*> logged in from <*>",
                    ["user1", "192.168.1.100"],
                    {"username": "user1", "src_ip": "192.168.1.100"},
                ))
            for _ in range(3):
                sample_events.append(self._make_schema(
                    4624, "User <*> logged in from <*>",
                    ["user2", "10.0.0.50"],
                    {"username": "user2", "src_ip": "10.0.0.50"},
                ))
            # EventID 4663 always has the exact same values → STATIC, not STABLE
            for _ in range(2):
                sample_events.append(self._make_schema(
                    4663, "User <*> accessed file <*>",
                    ["user1", "/data/report.pdf"],
                    {"username": "user1", "filepath": "/data/report.pdf"},
                ))

        detector = NewValueComboDetector(name="TestComboDetector")

        for schema in sample_events:
            detector.configure(schema)
        detector.set_configuration(max_combo_size=2)

        # EventID 4624 has STABLE variables → should be in config
        # EventID 4663 has only STATIC variables → should NOT be in config
        assert 4624 in detector.config.events
        # Detecting for EventID 4663 should produce no alert (no config for it)
        file_event = self._make_schema(
            4663, "User <*> accessed file <*>",
            ["hacker", "/etc/shadow"],
            {"username": "hacker", "filepath": "/etc/shadow"},
        )
        output = sc.DetectorSchema()
        result = detector.detect(file_event, output)
        assert result is False


_PARSER_CONFIG = {
    "parsers": {
        "MatcherParser": {
            "method_type": "matcher_parser",
            "auto_config": False,
            "log_format": "type=<Type> msg=audit(<Time>): <Content>",
            "params": {"path_templates": AUDIT_TEMPLATES},
        }
    }
}


class TestNewValueComboDetectorEndToEndWithRealData:
    """Regression test: full configure/train/detect pipeline on audit.log."""

    @pytest.mark.ignored
    def test_audit_log_anomalies(self):
        pars = MatcherParser(config=_PARSER_CONFIG)
        detector = NewValueComboDetector()

        logs = list(From.log(pars, in_path=AUDIT_LOG, do_process=True))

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

        assert detected_ids == {"1859", "1860", "1861", "1862", "1864", "1865", "1866", "1867"}

    @pytest.mark.ignored
    def test_audit_log_anomalies_to_binary(self):
        parser = MatcherParser(config=_PARSER_CONFIG)
        detector = NewValueComboDetector(config=NewValueComboDetectorConfig(allow_fed=True))
        detector2 = NewValueComboDetector(config=NewValueComboDetectorConfig(allow_fed=True))

        logs = list(From.log(parser, in_path=AUDIT_LOG, do_process=True))

        for log in logs[:TRAIN_UNTIL]:
            detector.configure(log)
            detector2.configure(log)
        detector.set_configuration()
        detector2.set_configuration()

        for log in logs[:TRAIN_UNTIL]:
            detector.train(log)

        detector2 = detector2.from_binary(detector.to_binary())

        detected_ids: set[str] = set()
        for log in logs[TRAIN_UNTIL:]:
            output = sc.DetectorSchema()
            if detector2.detect(log, output_=output):
                detected_ids.add(log["logID"])

        assert detected_ids == {"1859", "1860", "1861", "1862", "1864", "1865", "1866", "1867"}

    @pytest.mark.ignored
    def test_audit_log_anomalie_fed(self):
        parser = MatcherParser(config=_PARSER_CONFIG)
        detector1 = NewValueComboDetector(config=NewValueComboDetectorConfig(allow_fed=True))
        detector2 = NewValueComboDetector(config=NewValueComboDetectorConfig(allow_fed=True))

        logs = list(From.log(parser, in_path=AUDIT_LOG, do_process=True))
        for log in logs[:TRAIN_UNTIL]:
            detector1.configure(log)
            detector2.configure(log)

        detector1.set_configuration()
        detector2.set_configuration()

        for i, log in enumerate(logs[:TRAIN_UNTIL]):
            if i < 1:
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

        assert detected_ids == {"1859", "1860", "1861", "1862", "1864", "1865", "1866", "1867"}


class TestNewValueComboDetectorClassificationConfigPreservation:
    """auto_config_params survive set_configuration untouched.

    The configure phase writes only `events` and `auto_config`; every other
    field on the config is operator input.
    """

    def test_classification_fields_survive_set_configuration(self):
        cfg = NewValueComboDetectorConfig(
            auto_config_params=ComboAutoConfigParams(
                classification=ClassificationMethods(index=False, time=True),
                timestamp_variable="level",
                timestamp_format="%y%m%d %H%M%S",
            ),
        )
        detector = NewValueComboDetector(config=cfg, name="NewValueComboDetector")
        assert detector.config.auto_config is True  # the default (set_configuration-first) path

        for i in range(10):
            parser_data = sc.ParserSchema({
                "parserType": "test",
                "eventID": 1,
                "template": "Template 1",
                "variables": ["constant", f"varying_{i}", "another_constant"],
                "logID": str(i),
                "parsedLogID": str(i),
                "parserID": "test_parser",
                "log": "test log",
                "headerVariables": {"level": "081109 203615"},
            })
            detector.configure(parser_data)

        detector.set_configuration(max_combo_size=2)

        assert detector.config.auto_config_params.classification.enabled == ("time",)
        assert detector.config.auto_config_params.timestamp_variable == "level"
        assert detector.config.auto_config_params.timestamp_format == "%y%m%d %H%M%S"

    @staticmethod
    def _configured(classification: ClassificationMethods) -> NewValueComboDetector:
        cfg = NewValueComboDetectorConfig(
            auto_config_params=ComboAutoConfigParams(classification=classification),
        )
        detector = NewValueComboDetector(config=cfg, name="NewValueComboDetector")
        for i in range(10):
            detector.configure(sc.ParserSchema({
                "parserType": "test",
                "eventID": 1,
                "template": "Template 1",
                "variables": ["constant", f"varying_{i}", "another_constant"],
                "logID": str(i),
                "parsedLogID": str(i),
                "parserID": "test_parser",
                "log": "test log",
                "headerVariables": {},
            }))
        return detector

    def test_threshold_only_block_reaches_the_trackers(self):
        """The config layer forwards the block iff it differs from the default,
        so a block that differs only in its list must be forwarded."""
        detector = self._configured(ClassificationMethods(segment_thresholds=[0.5, 0.5]))
        trackers = detector.auto_conf_persistency.get_events_data()[1].get_data()
        assert trackers["var_1"].stability_classifier.segment_threshs == [0.5, 0.5]
        assert trackers["var_1"].stability_classifier.n_segments == 2

    def test_default_block_is_still_the_default_on_the_trackers(self):
        detector = self._configured(ClassificationMethods())
        trackers = detector.auto_conf_persistency.get_events_data()[1].get_data()
        assert trackers["var_1"].classification == ClassificationMethods()
        assert trackers["var_1"].stability_classifier.segment_threshs == [1.1, 0.3, 0.1, 0.01]


class TestNewValueComboDetectorClassificationCombos:
    """The combo-stability pass must honour the classification block too.

    auto_conf_persistency_combos is built directly in __init__ rather than from
    the _event_data_kwargs hook, and its re-ingest loop in set_configuration
    calls ingest_event itself -- so both halves of the classification block
    (the tracker kwarg and the per-record timestamp) have to be wired up
    explicitly. A classification block that reaches the first-pass trackers
    but not the combo trackers is worse than none at all: the generated
    config would be selected on a different rule than the one the operator
    asked for.
    """

    @staticmethod
    def _records(classification=None):
        detector = NewValueComboDetector(
            config=NewValueComboDetectorConfig(
                auto_config_params=ComboAutoConfigParams(
                    classification=classification or ClassificationMethods(
                        index=False, time=True
                    ),
                    timestamp_variable="ts",
                ),
            ),
            name="NewValueComboDetector",
        )
        for i in range(12):
            # var_0 and var_1 both cycle over 3 values -> both STABLE in pass 1,
            # so pass 2 gets a ("var_0", "var_1") combo tracker to look at.
            detector.configure(sc.ParserSchema({
                "parserType": "test",
                "eventID": 1,
                "template": "Template 1",
                "variables": [f"a{i % 3}", f"b{i % 3}", "constant"],
                "logID": str(i),
                "parsedLogID": str(i),
                "parserID": "test_parser",
                "log": "test log",
                "headerVariables": {"ts": str(1700000000 + i * 60)},
            }))
        return detector

    def test_combo_trackers_record_timestamps(self):
        detector = self._records()
        detector.set_configuration(max_combo_size=2)

        combo_trackers = detector.auto_conf_persistency_combos.get_events_data()[1].get_data()
        assert ("var_0", "var_1") in combo_trackers
        tracker = combo_trackers[("var_0", "var_1")]
        assert tracker.classification.enabled == ("time",)
        assert len(tracker.timestamps) == len(tracker.change_series) == 12
        assert tracker.timestamps[1] - tracker.timestamps[0] == 60.0

    def test_combo_trackers_stay_index_based_when_no_time_method_is_on(self):
        detector = self._records(classification=ClassificationMethods(index=True))
        detector.set_configuration(max_combo_size=2)

        tracker = detector.auto_conf_persistency_combos.get_events_data()[1].get_data()[
            ("var_0", "var_1")
        ]
        assert tracker.classification.enabled == ("index",)
        assert tracker.timestamps == []

    def test_auto_config_params_round_trip(self):
        """A populated block survives from_dict -> to_dict unchanged and never
        leaks into params."""
        block = {
            "use_stable_vars": True,
            "use_static_vars": True,
            "classification": {"index": True, "time": True, "slope_index": True},
            "timestamp_variable": "level",
            "timestamp_format": "%y%m%d %H%M%S",
        }
        source = {
            "detectors": {
                "NewValueComboDetector": {
                    "method_type": "new_value_combo_detector",
                    "auto_config": True,
                    "auto_config_params": block,
                    # Explicit (rather than omitted) so the first from_dict
                    # already coerces `events` to EventsConfig -- otherwise it
                    # stays the bare-dict field default and the round-trip
                    # equality below fails on that unrelated field, not on
                    # auto_config_params (pydantic does not validate/coerce
                    # field defaults, only explicit constructor input).
                    "events": {},
                }
            }
        }
        config = NewValueComboDetectorConfig.from_dict(source, "NewValueComboDetector")
        dumped = config.to_dict(method_id="NewValueComboDetector")
        entry = dumped["detectors"]["NewValueComboDetector"]
        auto_params = entry["auto_config_params"]
        # Subset, not equality: later tasks add fields to this model and an
        # exact-match assertion would break every time one lands. `classification`
        # round-trips as a full six-key dict (slope_time, slope_threshold and
        # decision included), so it is compared via model equality rather than
        # raw dict equality.
        non_classification = {k: v for k, v in block.items() if k != "classification"}
        assert non_classification.items() <= auto_params.items()
        assert ClassificationMethods(**auto_params["classification"]) == ClassificationMethods(
            **block["classification"]
        )
        assert not set(block) & set(entry.get("params", {}))
        assert NewValueComboDetectorConfig.from_dict(dumped, "NewValueComboDetector") == config


class TestNewValueComboDetectorConfigureSpill:
    """The configure records kept for the second pass spill to disk past
    train_buffer_max_records, like the train buffer, and are released
    afterwards."""

    @staticmethod
    def _record(i: int) -> sc.ParserSchema:
        return sc.ParserSchema({
            "parserType": "test",
            "eventID": 1,
            "template": "Template 1",
            "variables": [f"a{min(i, 3)}", f"b{min(i, 4)}", f"c{min(i, 2)}"],
            "logID": str(i),
            "parsedLogID": str(i),
            "parserID": "test_parser",
            "log": "test log",
        })

    def _configured(self, **config) -> NewValueComboDetector:
        detector = NewValueComboDetector(
            config=NewValueComboDetectorConfig(**config), name="NewValueComboDetector"
        )
        for i in range(25):
            detector.configure(self._record(i))
        return detector

    def _processed(self, n: int, **config) -> NewValueComboDetector:
        """Feed ``n`` records through process(); the first 25 configure."""
        detector = NewValueComboDetector(
            config=NewValueComboDetectorConfig(data_use_configure=25, data_use_training=3, **config),
            name="NewValueComboDetector",
        )
        for i in range(n):
            detector.process(self._record(i))
        return detector

    def test_configure_inputs_spill_and_are_released(self, tmp_path):
        detector = self._configured(train_buffer_max_records=10, train_buffer_dir=str(tmp_path))
        assert len(list(tmp_path.glob("*/part-*.parquet"))) == 2
        detector.set_configuration(max_combo_size=2)
        assert list(tmp_path.iterdir()) == []

    def test_spilled_configuration_matches_in_memory(self, tmp_path):
        spilled = self._configured(train_buffer_max_records=10, train_buffer_dir=str(tmp_path))
        in_memory = self._configured()
        spilled.set_configuration(max_combo_size=2)
        in_memory.set_configuration(max_combo_size=2)
        assert len(in_memory.config.events[1].instances) == 3
        assert spilled.config.events == in_memory.config.events

    @pytest.mark.parametrize("replay", [True, False])
    @pytest.mark.parametrize("max_records", [10, 100_000])
    def test_processed_configuration_matches_direct(self, tmp_path, monkeypatch, replay, max_records):
        trained: list[str] = []
        train = NewValueComboDetector.train

        def spy(self, input_):
            trained.append(input_["logID"])
            train(self, input_)

        monkeypatch.setattr(NewValueComboDetector, "train", spy)
        processed = self._processed(
            26, use_config_data_as_training=replay,
            train_buffer_max_records=max_records, train_buffer_dir=str(tmp_path),
        )
        direct = self._configured()
        direct.set_configuration()
        assert len(direct.config.events[1].instances) > 0
        assert processed.config.events == direct.config.events
        # the second configure pass leaves the configure records to training
        assert trained == ([str(i) for i in range(26)] if replay else ["25"])
        assert list(processed.buffer_train) == list(processed.inputs) == []
        assert list(tmp_path.iterdir()) == []


class TestNewValueComboDetectorAllCombos:
    """Every instance of an event is its own combination: all of them are
    trained and checked, and the generated config does not depend on the order
    the variables arrive in."""

    @staticmethod
    def _record(variables, log_format_variables=None, event_id=1, log_id="1"):
        return sc.ParserSchema({
            "parserType": "test",
            "eventID": event_id,
            "template": "Template 1",
            "variables": variables,
            "logID": log_id,
            "parsedLogID": log_id,
            "parserID": "test_parser",
            "log": "test log",
            "headerVariables": log_format_variables or {},
        })

    @staticmethod
    def _two_combos(allow_fed=False):
        return NewValueComboDetector(name="TwoCombos", config={
            "detectors": {
                "TwoCombos": {
                    "method_type": "new_value_combo_detector",
                    "auto_config": False,
                    "params": {"allow_fed": allow_fed},
                    "events": {
                        1: {
                            "first": {
                                "params": {},
                                "variables": [
                                    {"pos": 0, "name": "var_0", "params": {}},
                                    {"pos": 1, "name": "var_1", "params": {}},
                                ],
                            },
                            "second": {
                                "params": {},
                                "variables": [{"pos": 0, "name": "var_0", "params": {}}],
                                "header_variables": [{"pos": "level", "params": {}}],
                            },
                        }
                    },
                }
            }
        })

    def test_unseen_value_pair_in_a_later_combo_alerts(self):
        detector = self._two_combos()
        detector.train(self._record(["a", "x"], {"level": "INFO"}))
        detector.train(self._record(["b", "y"], {"level": "ERROR"}))

        # ("a", "x") is known to the first combo; ("a", "ERROR") is new to the second
        output = sc.DetectorSchema()
        assert detector.detect(self._record(["a", "x"], {"level": "ERROR"}), output)
        assert output.score == 1.0
        assert list(output.alertDetails) == ["EventID 1 - ('var_0', 'level')"]

    def test_every_combo_is_trained(self):
        detector = self._two_combos()
        detector.train(self._record(["a", "x"], {"level": "INFO"}))

        trackers = detector.persistency.get_events_data()[1].get_data()
        assert list(trackers) == [("var_0", "var_1"), ("var_0", "level")]
        assert not detector.detect(
            self._record(["a", "x"], {"level": "INFO"}), sc.DetectorSchema()
        )

    def test_combo_with_a_missing_variable_is_skipped(self):
        detector = self._two_combos()
        detector.train(self._record(["a", "x"], {"level": "INFO"}))
        # no `level`: the second combo is incomplete and must not be learned in part
        detector.train(self._record(["b", "y"]))

        trackers = detector.persistency.get_events_data()[1].get_data()
        assert list(trackers) == [("var_0", "var_1"), ("var_0", "level")]
        assert trackers[("var_0", "level")].unique_set == {("a", "INFO")}

        output = sc.DetectorSchema()
        assert not detector.detect(self._record(["b", "y"]), output)
        assert not detector.detect(self._record(["new"]), output)

    def test_every_combo_survives_federation(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)  # the federation table is written under the cwd
        detector = self._two_combos(allow_fed=True)
        detector.train(self._record(["a", "x"], {"level": "INFO"}))
        detector.train(self._record(["b", "y"], {"level": "ERROR"}))

        received = self._two_combos(allow_fed=True).from_binary(detector.to_binary())

        trackers = received.persistency.get_events_data()[1].get_data()
        assert trackers[("var_0", "var_1")].unique_set == {("a", "x"), ("b", "y")}
        assert trackers[("var_0", "level")].unique_set == {("a", "INFO"), ("b", "ERROR")}
        assert received.detect(
            self._record(["a", "x"], {"level": "ERROR"}), sc.DetectorSchema()
        )

    @staticmethod
    def _configured(header_order):
        """Configure a detector whose header variables reach the first pass in
        ``header_order``.

        ParserSchema keeps headerVariables in a protobuf map, whose
        iteration order changes from process to process, so the order is
        fixed here by feeding the first-pass store directly.
        """
        detector = NewValueComboDetector(name="Ordered")
        for i in range(12):
            headers = {"user": f"u{i % 3}", "ip": f"p{i % 3}", "method": f"m{i % 3}"}
            record = TestNewValueComboDetectorAllCombos._record(
                [f"a{i % 3}"], headers, log_id=str(i)
            )
            detector.inputs.add(record)
            detector.auto_conf_persistency.ingest_event(
                event_id=1,
                event_template="Template 1",
                variables=record["variables"],
                named_variables={name: headers[name] for name in header_order},
            )
        detector.set_configuration(max_combo_size=2)
        return detector

    def test_generated_config_ignores_the_variable_order(self):
        forward = self._configured(["user", "ip", "method"])
        backward = self._configured(["method", "ip", "user"])

        expected = [
            "Ordered_var_0_ip", "Ordered_var_0_method", "Ordered_var_0_user",
            "Ordered_ip_method", "Ordered_ip_user", "Ordered_method_user",
        ]
        assert list(forward.config.events[1].instances) == expected
        assert list(backward.config.events[1].instances) == expected


class TestNewValueComboDetectorLoadedState:
    """A detector loaded from a saved state keeps learning combinations: the
    saved state holds only the JSON-serializable tracker arguments, and loading
    keeps the detector's combination converter, whichever way it loads."""

    @staticmethod
    def _detector(persist=None):
        events = {
            event_id: {
                "pair": {
                    "params": {},
                    "variables": [
                        {"pos": 0, "name": "var_0", "params": {}},
                        {"pos": 1, "name": "var_1", "params": {}},
                    ],
                }
            }
            for event_id in (1, 2, 3)
        }
        entry = {"method_type": "new_value_combo_detector", "auto_config": False, "events": events}
        if persist is not None:
            entry["persist"] = persist
        return NewValueComboDetector(name="Loaded", config={"detectors": {"Loaded": entry}})

    @pytest.mark.parametrize("load", ["import_state", "auto_load", "saver_load"])
    def test_combos_learned_after_loading_are_known(self, load):
        record = TestNewValueComboDetectorAllCombos._record
        path = f"memory://nvcd_loaded/{load}"
        with self._detector(persist={"path": path}) as trained:  # saves on exit
            trained.train(record(["a", "x"]))
            trained.train(record(["a", "x"], event_id=3))
            state = trained.export_state()

        if load == "import_state":
            detector = self._detector()
            detector.import_state(state)
        elif load == "auto_load":
            detector = self._detector(persist={"path": path, "auto_load": True})
        else:  # as DetectMateService's POST /persistency/load
            detector = self._detector(persist={"path": path})
            detector.saver.load()

        with detector:
            # new combinations of two known events, and an event first seen after loading
            detector.train(record(["b", "y"]))
            detector.train(record(["b", "y"], event_id=3))
            detector.train(record(["c", "z"], event_id=2))

            trackers = detector.persistency.get_events_data()
            for event_id in (1, 2, 3):
                assert list(trackers[event_id].get_data()) == [("var_0", "var_1")]
            for variables, event_id in [(["a", "x"], 1), (["b", "y"], 1), (["b", "y"], 3), (["c", "z"], 2)]:
                assert not detector.detect(record(variables, event_id=event_id), sc.DetectorSchema())
            assert detector.detect(record(["c", "y"], event_id=2), sc.DetectorSchema())
