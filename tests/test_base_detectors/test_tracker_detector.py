"""TrackerDetector: the one owner of EventPersistency stores."""
from pathlib import Path

import fsspec
import pytest
from pydantic import ValidationError

from detectmatelibrary import schemas
from detectmatelibrary.common.core import CoreComponent
from detectmatelibrary.detectors import (
    BigramFrequencyDetector,
    CharsetDetector,
    ECVCDetector,
    EventSequenceDetector,
    MissingValueDetector,
    NewEventDetector,
    NewValueComboDetector,
    NewValueDetector,
    SCVSDetector,
    ValueRangeDetector,
)
from detectmatelibrary.detectors.deeplog_detector import DeeplogDetectorConfig
from detectmatelibrary.detectors.logbert_detector import LogBertDetectorConfig
from detectmatelibrary.detectors.random_detector import RandomDetectorConfig
from detectmatelibrary.detectors.rule_detector import RuleDetectorConfig
from detectmatelibrary.bases.base_detectors import (
    PersistConfig,
    StabilityAutoConfigParams,
    TrackerDetector,
    TrackerDetectorConfig,
)
from detectmatelibrary.utils.persistency.data_structures.trackers.stability import ClassificationMethods
from detectmatelibrary.utils.persistency.persistency_saver import PersistencyLoadError


def _event(event_id: int) -> schemas.ParserSchema:
    return schemas.ParserSchema({
        "parserType": "test",
        "eventID": event_id,
        "template": "test template",
        "variables": [],
        "logID": str(event_id),
        "parsedLogID": str(event_id),
        "parserID": "test_parser",
        "log": "test log message",
        "headerVariables": {},
    })


class _Recorder(TrackerDetector):
    """Counts `_sync_from_state` calls; trains by ingesting the EventID."""

    def __init__(
        self,
        name: str = "Recorder",
        config: TrackerDetectorConfig = TrackerDetectorConfig(),
        stability_params: StabilityAutoConfigParams = StabilityAutoConfigParams(),
    ) -> None:
        self.synced = 0  # before super().__init__: the first sync runs inside it
        super().__init__(name=name, config=config, stability_params=stability_params)

    def _sync_from_state(self) -> None:
        self.synced += 1

    def train(self, input_: schemas.ParserSchema) -> None:  # type: ignore[override]
        self._ingest(input_, {}, input_["eventID"])


class TestSyncFromState:
    def test_runs_once_at_construction(self) -> None:
        assert _Recorder().synced == 1

    def test_runs_after_import_state(self) -> None:
        source = _Recorder()
        source.train(_event(1))
        target = _Recorder()
        target.import_state(source.export_state())
        assert target.synced == 2
        assert target.persistency.get_events_seen() == {1}

    def test_does_not_run_when_import_state_fails(self) -> None:
        det = _Recorder()
        det.train(_event(1))
        with pytest.raises(PersistencyLoadError, match="metadata.json missing"):
            det.import_state("memory://tracker_persist/never_saved")
        assert det.synced == 1
        assert det.persistency.get_events_seen() == {1}

    def test_runs_on_the_detector_from_binary_returns(self) -> None:
        source = _Recorder()
        source.train(_event(1))

        assert _Recorder.from_binary is CoreComponent.from_binary
        restored = source.from_binary(source.to_binary())

        assert restored is not source
        assert restored.synced == 2
        assert restored.persistency.get_events_seen() == {1}

    def test_runs_after_loading_binary_into_existing_detector(self) -> None:
        source = _Recorder()
        source.train(_event(1))
        target = _Recorder()
        target.train(_event(2))

        target.load_binary(source.to_binary())

        assert target.synced == 2
        assert target.persistency.get_events_seen() == {1}

    def test_load_binary_keeps_state_when_snapshot_is_invalid(self) -> None:
        target = _Recorder()
        target.train(_event(1))

        with pytest.raises(PersistencyLoadError, match="ZIP archive"):
            target.load_binary(b"invalid snapshot bytes")

        assert target.synced == 1
        assert target.persistency.get_events_seen() == {1}

    def test_runs_on_every_component_after_aggregate(self) -> None:
        a = _Recorder()
        b = _Recorder()
        a.train(_event(1))
        b.train(_event(2))
        a + b
        a.aggregate()
        assert (a.synced, b.synced) == (2, 2)
        assert a.persistency is not b.persistency
        assert a.persistency.get_events_seen() == {1, 2}
        assert b.persistency.get_events_seen() == {1, 2}


class TestNewStore:
    _TIME = StabilityAutoConfigParams(classification=ClassificationMethods(time=True))

    def test_classified_store_uses_configured_methods(self) -> None:
        store = _Recorder(stability_params=self._TIME)._new_store({"k": 1}, classified=True)
        assert store.event_struct.data_kwargs == {
            "k": 1, "classification": self._TIME.classification.model_dump()
        }

    def test_plain_store_ignores_configured_methods(self) -> None:
        store = _Recorder(stability_params=self._TIME)._new_store({"k": 1})
        assert store.event_struct.data_kwargs == {"k": 1}

    def test_default_methods_add_nothing(self) -> None:
        store = _Recorder()._new_store(classified=True)
        assert store.event_struct.data_kwargs == {}


class TestPersist:
    def test_saver_saves_the_main_store_on_exit(self) -> None:
        config = TrackerDetectorConfig(persist=PersistConfig(path="memory://tracker_persist/state"))
        with _Recorder(config=config) as det:
            assert det.saver is not None
            assert det.saver._persistency is det.persistency
            det.train(_event(1))
        assert fsspec.filesystem("memory").exists("tracker_persist/state/Recorder/metadata.json")

    def test_no_saver_without_persist(self) -> None:
        assert _Recorder().saver is None

    def test_with_block_without_persist(self) -> None:
        with _Recorder() as det:
            det.train(_event(1))
        assert det.persistency.get_events_seen() == {1}


class TestFederationStorage:
    def test_savers_write_each_nodes_own_model_after_aggregation(self, tmp_path: Path) -> None:
        config = TrackerDetectorConfig(persist=PersistConfig(path=str(tmp_path)))
        with _Recorder(name="left", config=config) as left, _Recorder(name="right", config=config) as right:
            left.train(_event(1))
            right.train(_event(2))
            (left + right).aggregate()

            left.train(_event(3))
            right.train(_event(4))

        for name, expected in (("left", {1, 2, 3}), ("right", {1, 2, 4})):
            restored = _Recorder()
            restored.import_state(str(tmp_path / name))
            assert restored.persistency.get_events_seen() == expected

    def test_stacked_binaries_start_no_saver(self) -> None:
        config = TrackerDetectorConfig(persist=PersistConfig(path="memory://tracker_stack/state"))
        with _Recorder(config=config) as receiver:
            receiver.stack([_Recorder().to_binary(), _Recorder().to_binary()])

            stacked = receiver._components - {receiver}
            assert receiver.saver is not None
            assert len(stacked) == 2 and all(component.saver is None for component in stacked)

    def test_stacking_keeps_the_receivers_persist(self) -> None:
        persist = PersistConfig(path="memory://tracker_stack/state")
        with _Recorder(config=TrackerDetectorConfig(persist=persist)) as receiver:
            receiver.stack(_Recorder().to_binary())

            assert receiver.config.persist == persist

    def test_federation_does_not_create_temporary_files(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        det = _Recorder()
        det.train(_event(1))
        receiver = _Recorder()
        receiver.stack(det.to_binary())
        receiver.aggregate()

        assert receiver.persistency.get_events_seen() == {1}
        assert list(tmp_path.iterdir()) == []


_TRACKER_DETECTORS = [
    BigramFrequencyDetector, CharsetDetector, ECVCDetector, EventSequenceDetector, MissingValueDetector,
    NewEventDetector, NewValueComboDetector, NewValueDetector, SCVSDetector, ValueRangeDetector,
]
_NON_TRACKER_CONFIGS = [
    DeeplogDetectorConfig, LogBertDetectorConfig, RuleDetectorConfig, RandomDetectorConfig,
]


class TestPersistField:
    """`persist:` saves EventPersistency stores, so only tracker detectors
    accept it."""

    def test_accepted_on_tracker_detector_config(self) -> None:
        config = TrackerDetectorConfig(persist=PersistConfig(path="./custom"))
        assert config.persist is not None
        assert config.persist.path == "./custom"

    @pytest.mark.parametrize("detector_cls", _TRACKER_DETECTORS)
    def test_yaml_persist_saves_every_tracker_detector(self, detector_cls) -> None:
        path = f"memory://persist_yaml/{detector_cls.__name__}"
        data = {"detectors": {"Det": {
            "method_type": detector_cls().config.method_type,
            "persist": {"path": path},
        }}}
        with detector_cls(name="Det", config=data) as det:
            assert det.config.persist == PersistConfig(path=path)
            assert det.saver is not None
        assert fsspec.filesystem("memory").exists(f"persist_yaml/{detector_cls.__name__}/Det/metadata.json")

    @pytest.mark.parametrize("config_cls", _NON_TRACKER_CONFIGS)
    def test_rejected_by_constructor(self, config_cls) -> None:
        with pytest.raises(ValidationError, match="persist"):
            config_cls(persist={"path": "./state"})

    @pytest.mark.parametrize("config_cls", _NON_TRACKER_CONFIGS)
    def test_rejected_by_from_dict(self, config_cls) -> None:
        data = {"detectors": {"Det": {
            "method_type": config_cls().method_type,
            "persist": {"path": "./state"},
        }}}
        with pytest.raises(ValidationError, match="persist"):
            config_cls.from_dict(data, "Det")
