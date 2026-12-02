
from detectmatelibrary.bases.base_detectors import VariableDetector
from detectmatelibrary.utils.persistency import EventPersistency

import detectmatelibrary.schemas as sc

import pytest


CONFIG = {
    "detectors": {
        "detector": {
            "method_type": "variable_detector",
            "auto_config": False,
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

    def test_aggregate_merges_prior_round_once_when_groups_join(self):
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

    def test_training_after_aggregation_is_local_until_the_next_round(self):
        left = VariableDetector(name="detector", config=CONFIG)
        right = VariableDetector(name="detector", config=CONFIG)
        train(left, "A")
        train(right, "B")
        (left + right).aggregate()

        train(left, "C")
        train(right, "D")
        assert left.persistency.get_event_data(1)["user"].unique_set == {"A", "B", "C"}
        assert right.persistency.get_event_data(1)["user"].unique_set == {"A", "B", "D"}

        right.aggregate()
        right.aggregate()

        for detector in (left, right):
            tracker = detector.persistency.get_event_data(1)["user"]
            assert tracker.unique_set == {"A", "B", "C", "D"}
            assert len(tracker.change_series) == 4

    def test_aggregate_merges_overlapping_history_once_when_peers_rejoin(self):
        left, right, third = (VariableDetector(name="detector", config=CONFIG) for _ in range(3))
        train(left, "A")
        train(right, "B")
        train(third, "C")
        (left + right).aggregate()

        left - right
        train(right, "D")
        (right + third).aggregate()
        train(left, "E")

        (left + third).aggregate()

        for detector in (left, right, third):
            tracker = detector.persistency.get_event_data(1)["user"]
            assert tracker.unique_set == {"A", "B", "C", "D", "E"}
            assert len(tracker.change_series) == 5

    def test_imported_model_replaces_previous_contribution_history(self):
        left, right, incoming = (VariableDetector(name="detector", config=CONFIG) for _ in range(3))
        train(left, "A")
        train(right, "B")
        (left + right).aggregate()

        train(incoming, "C")
        left.load_binary(incoming.to_binary())
        left.aggregate()

        tracker = left.persistency.get_event_data(1)["user"]
        assert tracker.unique_set == {"A", "B", "C"}
        assert len(tracker.change_series) == 3
