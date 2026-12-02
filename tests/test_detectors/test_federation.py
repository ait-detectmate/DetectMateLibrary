"""Exercise the trained model of each tracker detector across federation."""

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial

import pytest

from detectmatelibrary.base_detectors import TrackerDetector
from detectmatelibrary.common._config._compile import generate_events_config
from detectmatelibrary.detectors import (
    BigramFrequencyDetector, BigramFrequencyDetectorConfig,
    CharsetDetector, CharsetDetectorConfig,
    ECVCDetector, ECVCDetectorConfig,
    EventSequenceDetector, EventSequenceDetectorConfig,
    NewEventDetector,
    NewValueComboDetector, NewValueComboDetectorConfig,
    NewValueDetector, NewValueDetectorConfig,
    SCVSDetector, SCVSDetectorConfig,
    ValueRangeDetector, ValueRangeDetectorConfig,
)
from detectmatelibrary.schemas import DetectorSchema, ParserSchema


type Observations = tuple[ParserSchema | list[ParserSchema], ...]


@dataclass(frozen=True)
class FederationCase:
    detector: Callable[[], TrackerDetector]
    left: Observations
    right: Observations
    unfamiliar: Observations


def _event(event_id: int, *values: str) -> ParserSchema:
    return ParserSchema({"eventID": event_id, "template": "sample event", "variables": list(values)})


def _values(*values: str) -> Observations:
    return (_event(1, *values),)


def _window(*event_ids: int) -> Observations:
    return ([_event(event_id) for event_id in event_ids],)


_VARIABLE = generate_events_config({1: ["var_0"]}, "variable")
_COMBO = generate_events_config({1: [("var_0", "var_1")]}, "combo")


@pytest.fixture(params=[
    pytest.param(FederationCase(NewEventDetector, (_event(1),), (_event(2),), (_event(3),)), id="new-event"),
    pytest.param(FederationCase(
        partial(NewValueDetector, config=NewValueDetectorConfig(events=_VARIABLE)),
        _values("alice"), _values("bob"), _values("charlie"),
    ), id="new-value"),
    pytest.param(FederationCase(
        partial(NewValueComboDetector, config=NewValueComboDetectorConfig(events=_COMBO)),
        _values("alice", "host1"), _values("bob", "host2"), _values("alice", "host2"),
    ), id="value-combo"),
    pytest.param(FederationCase(
        partial(CharsetDetector, config=CharsetDetectorConfig(events=_VARIABLE)),
        _values("ab"), _values("bc"), _values("xyz"),
    ), id="charset"),
    pytest.param(FederationCase(
        partial(ValueRangeDetector, config=ValueRangeDetectorConfig(events=_VARIABLE)),
        _values("1"), _values("10"), _values("15"),
    ), id="value-range"),
    pytest.param(FederationCase(
        partial(
            BigramFrequencyDetector, config=BigramFrequencyDetectorConfig(events=_VARIABLE, prob_thresh=0.7)
        ),
        _values("ab"), _values("ac"), _values("xy"),
    ), id="bigram-frequency"),
    pytest.param(FederationCase(
        partial(EventSequenceDetector, config=EventSequenceDetectorConfig(fixed_window_size=2)),
        (_event(1), _event(2)), (_event(3), _event(4)), (_event(1), _event(4)),
    ), id="event-sequence"),
    pytest.param(FederationCase(
        partial(SCVSDetector, config=SCVSDetectorConfig(window_size=2)),
        _window(1, 1), _window(2, 2), _window(1, 2),
    ), id="scvs"),
    pytest.param(FederationCase(
        partial(ECVCDetector, config=ECVCDetectorConfig(window_size=2)),
        _window(1, 1), _window(2, 2), _window(1, 2),
    ), id="ecvc"),
])
def federation_case(request: pytest.FixtureRequest) -> FederationCase:
    return request.param


def _train(case: FederationCase, observations: Observations) -> TrackerDetector:
    detector = case.detector()
    for observation in observations:
        detector.train(observation)
    detector.post_train()
    return detector


def _alerts(detector: TrackerDetector, observations: Observations) -> bool:
    for observation in observations[:-1]:
        detector.detect(observation, DetectorSchema())
    return detector.detect(observations[-1], DetectorSchema())


def _assert_federated_model(detector: TrackerDetector, case: FederationCase) -> None:
    assert not _alerts(detector, case.left)
    assert not _alerts(detector, case.right)
    assert _alerts(detector, case.unfamiliar)


def test_combining_detectors_shares_their_learned_models(federation_case: FederationCase) -> None:
    left = _train(federation_case, federation_case.left)
    right = _train(federation_case, federation_case.right)
    assert _alerts(left, federation_case.right)
    assert _alerts(right, federation_case.left)

    (left + right).aggregate()

    _assert_federated_model(left, federation_case)
    _assert_federated_model(right, federation_case)


def test_loading_aggregated_binary_replaces_an_existing_model(federation_case: FederationCase) -> None:
    aggregator = _train(federation_case, federation_case.left)
    worker = _train(federation_case, federation_case.right)
    receiver = _train(federation_case, federation_case.unfamiliar)
    assert not _alerts(receiver, federation_case.unfamiliar)

    worker_binary = worker.to_binary()
    assert worker_binary
    aggregator.stack(worker_binary)
    combined_binary = aggregator.aggregate(unstack=True)
    assert isinstance(combined_binary, bytes)
    receiver.load_binary(combined_binary)

    _assert_federated_model(receiver, federation_case)
