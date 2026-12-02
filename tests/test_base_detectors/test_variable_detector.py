
from detectmatelibrary.base_detectors import VariableDetector
from detectmatelibrary.utils.persistency import EventPersistency
import detectmatelibrary.schemas as sc

import polars as pl
import pytest


CONFIG = {
    "detectors": {
        "detector": {
            "method_type": "variable_detector",
            "auto_config": False,
            "params": {
                "allow_fed": True,
            },
            "events": {
                1: {
                    "i": {
                        "params": {},
                        "variables": [{"pos": 0, "name": "user", "params": {}}]
                    }
                }
            },
        }
    }
}


def train(detector: VariableDetector, *users) -> None:
    for u in users:
        detector.train(sc.ParserSchema({
            "parserType": "t", "eventID": 1, "template": "t", "variables": [u],
            "logID": "1", "parsedLogID": "1", "parserID": "p", "log": "l",
            "headerVariables": {},
        }))


class TestFederation:
    def test_train(self):
        detector1 = VariableDetector(name="detector", config=CONFIG)
        train(detector1, "A", "B", "C")

        tracker = detector1.persistency.get_event_data(1)["user"]
        assert tracker.unique_set == {"A", "B", "C"}
        assert len(tracker.change_series) == 3

    def test_agregate_strategy_stack(self):
        detector1 = VariableDetector(name="detector", config=CONFIG)
        detector2 = VariableDetector(name="detector", config=CONFIG)

        train(detector1, "A", "B", "C")
        train(detector2, "B", "D")

        detector1.stack(detector2)
        detector1.aggregate()

        tracker = detector1.persistency.get_event_data(1)["user"]
        assert tracker.unique_set == {"A", "B", "C", "D"}
        assert len(tracker.change_series) == 5

    def test_agregate_strategy_first(self):
        detector1 = VariableDetector(name="detector", config=CONFIG)
        detector2 = VariableDetector(name="detector", config=CONFIG)
        detector3 = VariableDetector(name="detector", config=CONFIG)
        detector1 + detector2 + detector3

        train(detector1, "A", "B", "C")
        train(detector2, "B", "D")
        train(detector3, "B", "E")

        detector1.aggregate()

        tracker = detector2.persistency.get_event_data(1)["user"]
        assert tracker.unique_set == {"A", "B", "C", "D", "E"}
        assert len(tracker.change_series) == 7

    def test_aggregate_strategy_stack_binary(self, monkeypatch):
        detector1 = VariableDetector(name="detector", config=CONFIG)
        detector2 = VariableDetector(name="detector", config=CONFIG)

        train(detector1, "A", "B", "C")
        train(detector2, "B", "D")

        def fail_on_replay(*args, **kwargs):
            pytest.fail("Federation replayed observations")

        monkeypatch.setattr(EventPersistency, "ingest_event", fail_on_replay)
        detector1.stack(detector2.to_binary())
        result = detector1.aggregate()

        detector3 = detector1.from_binary(result)

        tracker = detector3.persistency.get_event_data(1)["user"]
        assert tracker.unique_set == {"A", "B", "C", "D"}
        assert len(tracker.change_series) == 5

    def test_aggregate_merges_each_shared_store_once(self):
        detector1 = VariableDetector(name="detector", config=CONFIG)
        detector2 = VariableDetector(name="detector", config=CONFIG)
        detector3 = VariableDetector(name="detector", config=CONFIG)
        train(detector1, "A")
        train(detector2, "B")
        train(detector3, "C")
        (detector2 + detector3).aggregate()

        (detector1 + detector2).aggregate()
        detector1.aggregate()

        tracker = detector1.persistency.get_event_data(1)["user"]
        assert tracker.unique_set == {"A", "B", "C"}
        assert len(tracker.change_series) == 3

    def test_restores_legacy_federation_bytes(self):
        binary = pl.DataFrame({
            "EventIDs": [1, 1, 2],
            "Templates": ["test", "test", "no variables"],
            "Timestamps": [None, None, None],
            "Vars": [repr(b'{"user": "A"}'), repr(b'{"user": "B"}'), repr(b"{}")],
        }).serialize()
        detector = VariableDetector(name="detector", config=CONFIG).from_binary(binary)

        assert detector.persistency.get_events_seen() == {1, 2}
        assert detector.persistency.get_event_data(1)["user"].unique_set == {"A", "B"}
