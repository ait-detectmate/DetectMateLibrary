from collections.abc import Callable
from datetime import datetime as dt
from typing import Any, Literal, cast

from pydantic import Field, NonNegativeFloat
from typing_extensions import override

from detectmatelibrary.bases.base_alert_aggregation import (
    DensityClusteringAggregation,
    DensityClusteringAggregationConfig,
)
from detectmatelibrary.common._core_op._fit_logic import FitLogicState
from detectmatelibrary.schemas import AggregateSchema, DetectorSchema
from detectmatelibrary.tools.logging import logger
from detectmatelibrary.utils.alertbert.datasets import AlertDataset
from detectmatelibrary.utils.alertbert.models import (
    AlertBERT,
    MaskedLanguageModel,
)
from detectmatelibrary.utils.data_buffer import BufferMode


class AlertBERTAggregationConfig(DensityClusteringAggregationConfig):
    """Configuration of the AlertBERTAggregation class.

    This configuration covers alert aggregation and training for the
    masked language model that produces alert embeddings.
    """
    # general
    method_type: str = Field(
        default="AlertBERTAggregation",
        description="The type of the aggregation method. Defaults to 'AlertBERT_aggregator'.",
    )
    _model_id: str = f"{method_type.default}_{dt.now().isoformat()}"  # type: ignore[attr-defined]
    model_id: str = Field(
        default=_model_id,
        description="""The unique identifier of the model.
            Defaults to 'AlertBERT_aggregator_<current_datetime>'.""",
    )
    path: str = Field(
        default="alertbert_models",
        description="The path to the save location of the AlertBERT model. Defaults to 'alertbert_models'.",
    )
    train_model: bool = Field(
        default=True,
        description="""Whether to train the AlertBERT model on the alerts of the training phase
            (see data_use_training).
            If False, the model will be loaded from disk.
            Defaults to True.""",
    )
    save_model: bool = Field(
        default=True,
        description="""Whether to save the trained AlertBERT model to disk.
            Defaults to True.""",
    )

    # aggregation
    delta: NonNegativeFloat = Field(
        default=10.0,
        description="The threshold for the clustering. Defaults to 10.0."
    )
    theta: NonNegativeFloat = Field(
        default=20.0,
        description="The parameter for the time-cosine-distance. Defaults to 20.0.",
    )
    dim_reduction: int = Field(
        default=2,
        description="""The dimension to which the alert embeddings will be reduced via PCA before clustering.
            Defaults to 2."""
    )
    clustering_backend: Literal["detectmate", "scipy"] = Field(
        default="detectmate",
        description="""The backend to use for clustering.
            The option "detectmate" uses the implementation inherited from the parent class,
            the option "scipy" uses the implementation of the AlertBERT model.
            Defaults to "detectmate".""",
    )
    layers: tuple[str] | tuple[str, str] = Field(
        default=("embedding", "encoder"),
        description="""The layers of the AlertBERT model to use for obtaining the alert embeddings.
            Defaults to ("embedding", "encoder").""",
    )
    buffer_size: int = Field(
        default=1000,
        description="The size of the buffer. Defaults to 1000."
    )
    buffer_mode: BufferMode = Field(
        default=BufferMode.BATCH,
        description="The mode of the buffer. Defaults to 'BATCH'.",
    )

    # data
    data_use_training: int | None = Field(
        default=None,
        description="""The number of batches to use for training the AlertBERT model, including the
            alerts for skip_first and val_size. A batch holds buffer_size alerts, so 60 batches of
            1000 alerts are 60000 alerts. None skips training.""",
    )
    val_size: int = Field(
        default=10000,
        description="""The number of alerts to use for validation during training of the AlertBERT model.
            They are the last alerts of the training phase.
            Defaults to 10000."""
    )
    skip_first: int = Field(
        default=0,
        description="""The number of alerts to skip before starting to collect alerts for training the
            AlertBERT model.
            Defaults to 0."""
    )
    min_freq: int = Field(
        default=10,
        description="""The minimum frequency of tokens to be included in the
            vocabulary of the AlertBERT model.
            Defaults to 10.""",
    )

    # model
    features: tuple[str, ...] = Field(
        default=("description",),
        description="""The keys of fields of the alerts to use as features for training the AlertBERT model.
            Fields within the 'alertDetails' field can be accessed by the syntax 'alertDetails:fieldName'.
            Defaults to ("description",).""",
    )
    encoding: Literal["index", "relevantTimestamp"] = Field(
        default="relevantTimestamp",
        description="""The features of the alerts to use for rotary positional encoding.
            Defaults to "relevantTimestamp".""",
    )
    n_heads: int = Field(
        default=4,
        description="The number of attention heads in the AlertBERT model. Defaults to 4."
    )
    dim_per_head: int = Field(
        default=16,
        description="The dimensionality of each attention head in the AlertBERT model. Defaults to 16.",
    )
    num_layers: int = Field(
        default=1,
        description="The number of layers in the model in the AlertBERT model. Defaults to 1."
    )
    feedforward_factor: int = Field(
        default=4,
        description="""The factor by which the feedforward dimension is larger than the model dimension
            in the AlertBERT model. Defaults to 4.""",
    )
    rotary_max_exp: int = Field(
        default=14,
        description="""The maximum exponent for the rotary positional encoding in the AlertBERT model.
            Defaults to 14.""",
    )
    rotary_cutoff: float = Field(
        default=0.75,
        description="""The cutoff for the rotary positional encoding in the AlertBERT model.
            Defaults to 0.75.""",
    )

    # training
    context_size: int = Field(
        default=1024,
        description="The context size for the AlertBERT model. Defaults to 1024."
    )
    batch_size: int = Field(
        default=8,
        description="The batch size for training the AlertBERT model. Defaults to 8."
    )
    updates: tuple[int, int] = Field(
        default=(240, 300),
        description="The number of updates for training the AlertBERT model. Defaults to (240, 300).",
    )
    lr: float = Field(
        default=5e-3,
        description="The learning rate for training the AlertBERT model. Defaults to 5e-3.",
    )
    warm_up_steps: int = Field(
        default=20,
        description="The number of warm-up steps for training the AlertBERT model. Defaults to 100."
    )

    def __init__(self, **data: Any) -> None:
        """Initialize the AlertBERTAggregationConfig class.

        Args:
            **data (Any): The data to initialize the configuration with.
        """
        super().__init__(**data)
        if self.theta <= self.delta:
            logger.warning(
                f"The parameter theta ({self.theta}) should be larger than delta ({
                    self.delta
                }). For theta <= delta, AlertBERT is equivalent to TimeDelta!"
            )
        if self.train_model:
            self._check_train_size()

    def _collected_alerts(self) -> int | None:
        """Return how many alerts the training phase collects.

        Returns:
            int | None: The number of alerts, or None if data_use_training is not set.
        """
        if self.data_use_training is None:
            return None
        steps = self.data_use_training
        if self.use_config_data_as_training:
            steps += self.data_use_configure or 0
        return steps * self.buffer_size if self.buffer_mode == BufferMode.BATCH else steps

    def _check_train_size(self) -> None:
        """Check that the training phase collects enough alerts.

        Raises:
            ValueError: If no alerts are left for training.
        """
        if (collected := self._collected_alerts()) is None:
            return
        train_size = collected - self.skip_first - self.val_size
        if train_size <= 0:
            raise ValueError(
                f"The training phase collects {collected} alerts, but skip_first ({self.skip_first}) and "
                f"val_size ({self.val_size}) leave none for training. Increase data_use_training, which "
                "counts batches of buffer_size alerts."
            )
        if train_size < self.context_size * self.batch_size:
            logger.error(
                f"The training size {train_size} is smaller than context size ({self.context_size}) * "
                f"batch size ({self.batch_size}). This will lead to empty batches during training!"
            )

    def _get_mlm_config(self) -> dict[str, Any]:
        return self.model_dump(
            exclude={
                "buffer_mode",
                "params",
                "component_type",
                "auto_config",
                "start_id",
                "data_use_training",
                "data_use_configure",
                "use_config_data_as_training",
                "buffer_size",
                "delta",
                "theta",
                "dim_reduciton",
                "clustering_backend",
                "layers",
            }
        )


class AlertBERTAggregation(DensityClusteringAggregation):
    """Alert Aggregation based on alert timestamps and embeddings obtained from masked-language-models as
    proposed by [AlertBERT: A noise-robust alert grouping framework for simultaneous cyber attacks]
    (https://arxiv.org/abs/2602.06534).
    The alerts will be assigned to the same group if their time-cosine-distance is below a
    certain threshold theta.
    The time-cosine-distance is the maximum of the time difference and the cosine similarity between
    the embeddings of each alert.
    """

    def __init__(
        self,
        name: str = "AlertBERTAggregation",
        config: AlertBERTAggregationConfig = AlertBERTAggregationConfig(),
    ) -> None:
        """Initialize the AlertBERTAggregation class.

        Args:
            config (AlertBERTAggregationConfig): The configuration of this method.
            name (str): The name identifying this aggregation method.
        """
        if isinstance(config, dict):
            config = AlertBERTAggregationConfig.from_dict(config, name)
        super().__init__(name=name, config=config)
        self.config: AlertBERTAggregationConfig  # ty: ignore[invalid-mutable-override]
        self.description = "Alert aggregation by the AlertBERT method."
        self.model_ready = False
        self.collected_data: list[DetectorSchema] = []
        self._set_up_mlm()
        self.timestamp_extraction_fn: Callable[[DetectorSchema], float] = lambda alert: (
            float(alert["logTimestamps"][-1])
        )
        self.last_timestamp: float = 0.0

    def aggregate_alerts(
        self, input_: list[DetectorSchema] | DetectorSchema, output_: AggregateSchema
    ) -> bool:
        """Aggregate alerts into groups using the AlertBERT method and the
        specified clustering backend.

        During the training phase there is no model yet, so no alerts
        are aggregated.

        Args:
            input_ (list[DetectorSchema] | DetectorSchema): The alerts to aggregate.
            output_ (AggregateSchema): The output schema to populate.

        Returns:
            bool: True if the alerts were aggregated, False otherwise.
        Raises:
            ValueError: If the alerts are not in order of their timestamps.
            RuntimeError: If there is no trained model outside of the training phase.
        """
        if not isinstance(input_, list):
            input_ = [input_]
        if self.timestamp_extraction_fn(input_[0]) < self.last_timestamp:
            raise ValueError("Alerts must be given in order of their timestamps!")
        else:
            self.last_timestamp = self.timestamp_extraction_fn(input_[-1])

        if not self.model_ready:
            if self.fitlogic.last_state is FitLogicState.DO_TRAIN:
                return False
            raise RuntimeError(
                "AlertBERT has no trained model: there was no training phase, or training failed. "
                "Set data_use_training to train one, or set train_model to False to load one from disk."
            )
        if self.config.clustering_backend == "detectmate":
            return super().aggregate_alerts(input_, output_)
        elif self.config.clustering_backend == "scipy":
            return self._aggregate_alerts(input_, output_)
        else:
            raise ValueError(
                f"Clustering backend '{self.config.clustering_backend}' is not supported."
            )

    @override
    def train(  # type: ignore[override]
        self, input_: list[DetectorSchema] | DetectorSchema
    ) -> None:
        """Collect alerts for training the MaskedLanguageModel.

        Args:
            input_ (list[DetectorSchema] | DetectorSchema): The alerts to collect.
        """
        if self.config.train_model:
            self.collected_data.extend(input_ if isinstance(input_, list) else [input_])

    @override
    def post_train(self) -> None:
        """Train a new MaskedLanguageModel on the collected alerts.

        An existing model is kept if no alerts were collected since its
        training.
        """
        if not self.config.train_model or (self.model_ready and not self.collected_data):
            return
        train_data, val_data = self._split_collected_data()
        logger.info("Training AlertBERT model ...")
        self.mlm = MaskedLanguageModel(self.config)  # fit() changes the model's config
        self.mlm.fit(train_data, val_data)
        logger.info("AlertBERT model training complete.")
        self.collected_data = []
        self._set_up_alertbert()

    def _split_collected_data(self) -> tuple[AlertDataset, AlertDataset]:
        """Split the collected alerts into training and validation data.

        Returns:
            tuple[AlertDataset, AlertDataset]: The training and the validation dataset.
        Raises:
            ValueError: If no alerts are left for training.
        """
        val_start = len(self.collected_data) - self.config.val_size
        if val_start <= self.config.skip_first:
            raise ValueError(
                f"Collected {len(self.collected_data)} alerts, but skip_first ({self.config.skip_first}) "
                f"and val_size ({self.config.val_size}) leave none for training."
            )
        return (
            AlertDataset(self.collected_data[self.config.skip_first:val_start]),
            AlertDataset(self.collected_data[val_start:]),
        )

    def _aggregate_alerts(
        self, input_: list[DetectorSchema], output_: AggregateSchema
    ) -> bool:
        """Aggregate alerts into groups using the AlertBERT method with the
        scipy backend.

        Args:
            input_ (list[DetectorSchema]): The alerts to aggregate.
            output_ (AggregateSchema): The output schema to populate.

        Returns:
            bool: True if the alerts were aggregated, False otherwise.
        """
        self._add_new_alerts(input_)
        labels = self.alertbert(self.relevant_alerts)

        # keep track of which labels belong to which group_id's
        label_to_group_id: dict[int, int] = {}

        # first map labels to groups
        # then assign new alerts to groups
        for alert, label in zip(self.relevant_alerts, labels, strict=True):
            # old alerts have group_id's already
            if (
                current_group_id := self.alert_id_to_group_id[alert["alertID"]]
            ) is not None:
                # check which group_id the labels belong to and merge them if the labels say so
                if label not in label_to_group_id:
                    label_to_group_id[label] = current_group_id
                else:
                    other_group_id = label_to_group_id[label]
                    if other_group_id != current_group_id:
                        self._check_and_merge_groups({other_group_id, current_group_id})
            # new alerts have no group_id's yet, assign them to the group of the label
            else:
                # a new label requires creating an new group
                if label not in label_to_group_id:
                    group_id = self._new_group(alert["alertID"])
                    label_to_group_id[label] = group_id
                # otherwise assign the new alert to the group of the label
                else:
                    self.alert_id_to_group_id[alert["alertID"]] = label_to_group_id[
                        label
                    ]

        # write results to output
        self._write_output(input_, output_)
        return True

    def metric(
        self,
        alerts: list[DetectorSchema],
        return_last_rows: int = 0,
    ) -> list[list[NonNegativeFloat]]:
        """Compute the time-cosine-distance between the embeddings of the
        alerts.

        Args:
            alerts (list[DetectorSchema]): The alerts for which to compute the metric.
            return_last_rows (int): The number of last rows to return. Defaults to 0.

        Returns:
            list[list[NonNegativeFloat]]: The time-cosine-distances between the embeddings of the alerts.
        """
        alert_emb = self.alertbert._get_embeddings(alerts)
        return cast(
            list[list[NonNegativeFloat]],
            self.alertbert.time_cosine_metric(
                alert_emb[-return_last_rows:], alert_emb
            ).tolist(),
        )

    def discard_alert_fn(self, alerts: list[DetectorSchema]) -> list[bool]:
        """Determine which alerts should be discarded based on their
        timestamps.

        Args:
            alerts (list[DetectorSchema]): The alerts to check for discarding.

        Returns:
            list[bool]: A list of booleans indicating whether each alert should be discarded.
        """
        cutoff = self.relevant_alerts[-1]["logTimestamps"][-1] - self.config.delta
        return [alert["logTimestamps"][-1] < cutoff for alert in alerts]

    def _set_up_mlm(self) -> None:
        """Set up the MaskedLanguageModel."""
        self.mlm = MaskedLanguageModel(self.config)
        if not self.config.train_model:
            logger.info("Loading AlertBERT model from disk.")
            self._set_up_alertbert()
        elif self.config.data_use_training is None:
            logger.warning(
                "AlertBERT has no training phase and no model to load. Set data_use_training to train "
                "a model, or set train_model to False to load one from disk."
            )

    def _set_up_alertbert(self) -> None:
        """Set up the AlertBERT model."""
        self.alertbert = AlertBERT(
            model=self.mlm,
            config=self.config,
        )
        self.model_ready = True
        logger.info("AlertBERT model setup complete.")
