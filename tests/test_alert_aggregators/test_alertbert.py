from pathlib import Path
from typing import Any

import numpy as np
import pytest
import torch
from pydantic import ValidationError

from detectmatelibrary.alert_aggregation import alertbert
from detectmatelibrary.alert_aggregation.alertbert import (
    AlertBERTAggregation,
    AlertBERTAggregationConfig,
)
from detectmatelibrary.bases.base_alert_aggregation import DensityClusteringAggregation
from detectmatelibrary.schemas import AggregateSchema, DetectorSchema
from detectmatelibrary.utils.alertbert.datasets import AlertDataset
from detectmatelibrary.utils.alertbert.models import MaskedLanguageModel


def make_alerts(count: int) -> list[DetectorSchema]:
    random = np.random.default_rng(42)
    descriptions = random.choice(
        np.array(["a", "b", "c", "d", "e", "f", "g", "h", "i", "j"]),
        p=[0.2, 0.15, 0.15, 0.1, 0.1, 0.1, 0.05, 0.05, 0.05, 0.05],
        size=count,
    )
    severities = random.choice(np.array(["w", "e", "c"]), p=[0.5, 0.3, 0.2], size=count)
    hostnames = random.choice(
        np.array(["host1", "host2", "host3", "host4", "host5", "host6"]), size=count
    )
    timestamps = np.floor(
        np.cumulative_sum(random.exponential(scale=1.2, size=count))
    ).astype(int)
    return [
        DetectorSchema(
            {
                "detectorID": "detector",
                "detectorType": "alertbert-test",
                "alertID": f"alert-{i}",
                "detectedTimestamp": timestamps[i],
                "logIDs": [f"log-{i}"],
                "score": 0.0,
                "logTimestamps": [timestamps[i]],
                "description": str(descriptions[i]),
                "receivedTimestamp": timestamps[i],
                "alertDetails": {
                    "severity": str(severities[i]),
                    "hostname": str(hostnames[i]),
                },
            }
        )
        for i in range(count)
    ]


def make_config(path: Path, train_model: bool) -> AlertBERTAggregationConfig:
    return AlertBERTAggregationConfig(
        path=str(path),
        model_id="alertbert-integration",
        train_model=train_model,
        delta=3.0,
        theta=9.0,
        clustering_backend="scipy",
        buffer_size=1_000,
        data_use_training=11,
        val_size=1_000,
        min_freq=10,
        features=("description", "alertDetails:severity", "alertDetails:hostname"),
        n_heads=2,
        dim_per_head=4,
        num_layers=1,
        context_size=64,
        batch_size=8,
        updates=(100, 150),
        warm_up_steps=10,
    )


@pytest.mark.ignored
def test_alertbert_aggregation_training_saving_loading_and_inference(
    tmp_path: Path,
) -> None:
    alerts = make_alerts(15_000)
    training_alerts = alerts[:11_000]
    first_inference = alerts[11_000:12_000]
    second_inference = alerts[12_000:-100]
    third_inference = alerts[-100:]

    aggregator = AlertBERTAggregation(config=make_config(tmp_path, train_model=True))
    assert feed(aggregator, training_alerts) == []
    assert aggregator.model_ready is False

    outputs = [aggregator.process(alert) for alert in first_inference]
    first_output = outputs[-1]
    assert aggregator.model_ready is True
    assert first_output is not None
    assert outputs[:-1] == [None] * (len(first_inference) - 1)

    model_path = tmp_path / "alertbert-integration"
    assert (model_path / "model.pt").exists()
    assert (model_path / "report.json").exists()
    assert (model_path / "vocab_description.json").exists()
    assert (model_path / "vocab_alertDetails:severity.json").exists()

    assert len(first_output["alertDetails"]) >= len(first_inference)
    assert {alert["alertID"] for alert in first_inference}.issubset(
        first_output["alertDetails"]
    )

    loaded_aggregator = AlertBERTAggregation(config=make_config(tmp_path, train_model=False))
    second_output = AggregateSchema()
    assert loaded_aggregator.aggregate_alerts(second_inference, second_output)
    assert len(second_output["alertDetails"]) >= len(second_inference)
    assert {alert["alertID"] for alert in second_inference}.issubset(
        second_output["alertDetails"]
    )
    assert second_output["description"] == "Alert aggregation by the AlertBERT method."
    assert set(loaded_aggregator.mlm.config["features"]) == {
        "description",
        "alertDetails:severity",
        "alertDetails:hostname",
    }

    loaded_aggregator.config.clustering_backend = "detectmate"
    detectmate_output = AggregateSchema()
    assert loaded_aggregator.aggregate_alerts(third_inference, detectmate_output)
    assert {alert["alertID"] for alert in third_inference}.issubset(
        detectmate_output["alertDetails"]
    )


def test_alertbert_config_excludes_aggregation_fields(tmp_path: Path) -> None:
    config = make_config(tmp_path, train_model=True)

    model_config = config._get_mlm_config()

    assert model_config["features"] == (
        "description",
        "alertDetails:severity",
        "alertDetails:hostname",
    )
    assert "buffer_size" not in model_config
    assert "clustering_backend" not in model_config
    assert "delta" not in model_config
    assert "layers" not in model_config


def test_alertbert_discards_alerts_outside_delta(tmp_path: Path) -> None:
    aggregator = AlertBERTAggregation(config=make_config(tmp_path, train_model=True))
    alerts = make_alerts(3)
    alerts[1]["logTimestamps"] = [0]
    alerts[2]["logTimestamps"] = [2]
    aggregator.relevant_alerts = alerts
    aggregator.config.delta = 1.0

    assert aggregator.discard_alert_fn(alerts) == [True, True, False]


TINY_MODEL: dict[str, Any] = {
    "n_heads": 2,
    "dim_per_head": 4,
    "context_size": 16,
    "batch_size": 2,
    "updates": (60, 90),
    "warm_up_steps": 2,
}


def make_small_config(**overrides: Any) -> AlertBERTAggregationConfig:
    return AlertBERTAggregationConfig(
        **{"buffer_size": 100, "val_size": 100, "save_model": False, **overrides}
    )


def feed(aggregator: AlertBERTAggregation, alerts: list[DetectorSchema]) -> list[int]:
    """Process the alerts and return after how many of them an output came."""
    return [i for i, alert in enumerate(alerts, 1) if aggregator.process(alert) is not None]


@pytest.fixture
def fits(monkeypatch: pytest.MonkeyPatch) -> list[tuple[list[str], list[str]]]:
    """Replace the neural models and record the alert IDs given to fit()."""
    calls: list[tuple[list[str], list[str]]] = []

    class FakeLanguageModel:
        def __init__(self, config: AlertBERTAggregationConfig) -> None:
            pass

        def fit(self, train_data: Any, val_data: Any) -> None:
            calls.append((train_data.data["alertID"], val_data.data["alertID"]))

    monkeypatch.setattr(alertbert, "MaskedLanguageModel", FakeLanguageModel)
    monkeypatch.setattr(alertbert, "AlertBERT", lambda model, config: None)
    monkeypatch.setattr(AlertBERTAggregation, "metric", DensityClusteringAggregation.metric)
    return calls


def test_config_rejects_train_size() -> None:
    with pytest.raises(ValidationError, match="train_size"):
        AlertBERTAggregationConfig(train_size=5)


def test_config_rejects_training_phase_without_training_alerts() -> None:
    with pytest.raises(ValueError, match="data_use_training"):
        make_small_config(data_use_training=1)


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({}, None),
        ({"data_use_training": 5}, 500),
        ({"data_use_training": 5, "data_use_configure": 2}, 700),
        (
            {
                "data_use_training": 5,
                "data_use_configure": 2,
                "use_config_data_as_training": False,
            },
            500,
        ),
    ],
)
def test_collected_alerts_counts_batches(
    overrides: dict[str, Any], expected: int | None
) -> None:
    assert make_small_config(**overrides)._collected_alerts() == expected


def test_training_phase_fits_once_and_emits_nothing(
    fits: list[tuple[list[str], list[str]]],
) -> None:
    aggregator = AlertBERTAggregation(config=make_small_config(data_use_training=5))

    assert feed(aggregator, make_alerts(1000)) == [600, 700, 800, 900, 1000]
    assert fits == [
        ([f"alert-{i}" for i in range(400)], [f"alert-{i}" for i in range(400, 500)])
    ]
    assert aggregator.collected_data == []


def test_skip_first_drops_leading_alerts(fits: list[tuple[list[str], list[str]]]) -> None:
    aggregator = AlertBERTAggregation(
        config=make_small_config(data_use_training=5, skip_first=50)
    )

    feed(aggregator, make_alerts(600))

    assert fits[0][0] == [f"alert-{i}" for i in range(50, 400)]


def test_configure_batches_are_used_for_training(
    fits: list[tuple[list[str], list[str]]],
) -> None:
    aggregator = AlertBERTAggregation(
        config=make_small_config(data_use_configure=2, data_use_training=3)
    )

    assert feed(aggregator, make_alerts(600)) == [600]
    assert [(len(train), len(val)) for train, val in fits] == [(400, 100)]


def test_stop_training_triggers_fit(fits: list[tuple[list[str], list[str]]]) -> None:
    aggregator = AlertBERTAggregation(config=make_small_config())
    alerts = make_alerts(600)

    aggregator.update_state("keep_training")
    assert feed(aggregator, alerts[:500]) == []
    aggregator.update_state("stop_training")
    assert feed(aggregator, alerts[500:]) == [100]
    assert [(len(train), len(val)) for train, val in fits] == [(400, 100)]


def test_stop_training_without_new_alerts_keeps_the_model(
    fits: list[tuple[list[str], list[str]]],
) -> None:
    aggregator = AlertBERTAggregation(config=make_small_config(data_use_training=5))
    alerts = make_alerts(700)
    feed(aggregator, alerts[:600])

    aggregator.update_state("stop_training")

    assert feed(aggregator, alerts[600:]) == [100]
    assert len(fits) == 1


def test_model_can_be_trained_again() -> None:
    aggregator = AlertBERTAggregation(
        config=make_small_config(data_use_training=5, **TINY_MODEL)
    )
    alerts = make_alerts(1200)
    feed(aggregator, alerts[:600])
    first_model = aggregator.alertbert

    aggregator.update_state("keep_training")
    assert feed(aggregator, alerts[600:1100]) == [100, 200, 300, 400, 500]
    aggregator.update_state("stop_training")

    assert feed(aggregator, alerts[1100:]) == [100]
    assert aggregator.alertbert is not first_model


def test_stop_training_too_early_raises(fits: list[tuple[list[str], list[str]]]) -> None:
    aggregator = AlertBERTAggregation(config=make_small_config())
    alerts = make_alerts(200)

    aggregator.update_state("keep_training")
    feed(aggregator, alerts[:100])
    aggregator.update_state("stop_training")
    with pytest.raises(ValueError, match="Collected 100 alerts"):
        feed(aggregator, alerts[100:])


def test_loaded_model_ignores_training_phase(
    fits: list[tuple[list[str], list[str]]],
) -> None:
    aggregator = AlertBERTAggregation(
        config=make_small_config(train_model=False, data_use_training=5)
    )

    assert len(feed(aggregator, make_alerts(1000))) == 10
    assert fits == []


def test_aggregating_without_model_raises(
    fits: list[tuple[list[str], list[str]]],
) -> None:
    aggregator = AlertBERTAggregation(config=make_small_config())

    with pytest.raises(RuntimeError, match="data_use_training"):
        feed(aggregator, make_alerts(100))


def test_loaded_model_uses_the_saved_weights(tmp_path: Path) -> None:
    saving = {"path": str(tmp_path), "model_id": "saved", "save_model": True, **TINY_MODEL}
    alerts = make_alerts(300)
    MaskedLanguageModel(make_small_config(**saving)).fit(
        AlertDataset(alerts[:200]), AlertDataset(alerts[200:])
    )

    loaded = AlertBERTAggregation(config=make_small_config(train_model=False, **saving)).mlm

    saved_weights = torch.load(tmp_path / "saved" / "model.pt", weights_only=True)
    loaded_weights = loaded.state_dict()
    assert loaded_weights.keys() == saved_weights.keys()
    for name, weights in saved_weights.items():
        assert torch.equal(loaded_weights[name].cpu(), weights.cpu()), name
    assert not loaded.training
