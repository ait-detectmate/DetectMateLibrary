from detectmatelibrary.common._core_op._fit_logic import FitLogicState, StatesL
from detectmatelibrary.common._core_op._schema_pipeline import SchemaPipeline
from detectmatelibrary.common._core_op._fed_component import FedOperations
from detectmatelibrary.common._core_op._basic_component import (
    Component,
    TInput,
    TOutput,
)
from detectmatelibrary.common._core_op._fit_logic import FitLogic
from detectmatelibrary.common._core_op._train_buffer import TrainBuffer

from detectmatelibrary.utils.data_buffer import DataBuffer, ArgsBuffer, BufferMode
from detectmatelibrary.utils.id_generator import SimpleIDGenerator

from detectmatelibrary.common._config import BasicConfig

from detectmatelibrary.schemas import BaseSchema

from detectmatelibrary.tools.logging import logger, setup_logging


from typing import Any, Self, Optional
from pydantic import Field
import warnings


setup_logging()

# Core component ################################################


class CoreConfig(BasicConfig):
    start_id: int = Field(
        default=10, description="Number used to start the unique ID generator."
    )
    data_use_training: Optional[int] = Field(
        default=None,
        description="Number of logs used for training. None skips training.",
    )
    data_use_configure: Optional[int] = Field(
        default=None,
        description="Number of logs used for the configuration step. None skips it.",
    )
    use_config_data_as_training: bool = Field(
        default=True,
        description="Reuse configuration records as training data.",
    )
    train_buffer_max_records: int = Field(
        default=100_000,
        ge=1,
        description=(
            "Configure records kept in memory for training (use_config_data_as_training) "
            "before the buffer spills to Parquet files on disk, in parts of this many records."
        ),
    )
    train_buffer_dir: Optional[str] = Field(
        default=None,
        description=(
            "Local directory for the spilled training buffer. None uses the system temp "
            "directory (TMPDIR). Each spill goes to a private detectmate-train-* directory, "
            "removed after training reads it; a killed process leaves it behind."
        ),
    )
    connector_name: Optional[str] = Field(
        default=None, description="Add a connector to the output schema.",
    )
    connector_url: Optional[str] = Field(
        default=None, description="Set up the URL of the connector for the output schema.",
    )


class CoreComponent(Component[TInput, TOutput], FedOperations):
    """Base class for all components in the system."""

    def __init__(
        self,
        name: str = "Component",
        type_: str = "Core",
        config: CoreConfig | dict[str, Any] = CoreConfig(),
        args_buffer: ArgsBuffer = ArgsBuffer(BufferMode.NO_BUF),
        input_schema: type[BaseSchema] = BaseSchema,
        output_schema: type[BaseSchema] = BaseSchema,
    ) -> None:
        if isinstance(config, dict):
            config = CoreConfig.from_dict(config, name)

        Component.__init__(self, name=name, type_=type_, config=config)
        FedOperations.__init__(self)
        self.config: CoreConfig
        self.input_schema, self.output_schema = input_schema, output_schema

        self.data_buffer, self.args_buffer = DataBuffer(args_buffer), args_buffer
        self.id_generator = SimpleIDGenerator(self.config.start_id, prefix=self.name)
        self.fitlogic = FitLogic(
            data_use_configure=self.config.data_use_configure,
            data_use_training=self.config.data_use_training,
        )
        self.buffer_train = TrainBuffer(
            self.input_schema,
            max_records=self.config.train_buffer_max_records,
            spill_dir=self.config.train_buffer_dir,
            window=self.data_buffer.size if self.data_buffer.mode == BufferMode.WINDOW else None,
            name=self.name,
        )

    # ------ Federation components----
    def from_binary(self, binary: bytes) -> Self:
        """Construct a component with this configuration and load its state."""
        component = self._new_for_binary()
        component.load_binary(binary)
        return component

    def _new_for_binary(self) -> Self:
        """Construct an instance with the arguments its initializer accepts."""
        return type(self)(
            name=self.name,
            type_=self.type_,
            config=self.config,
            args_buffer=self.args_buffer,
            input_schema=self.input_schema,
            output_schema=self.output_schema,
        )

    # ------ Import/Export components -----
    def export_state(
        self, path: Optional[str] = None, storage_options: Optional[dict[str, Any]] = None,
    ) -> bytes | None:
        """Save this component's state."""
        warnings.warn(f"{self.name} does not support saving state")
        return None

    def import_state(
        self, path: str | bytes, storage_options: Optional[dict[str, Any]] = None
    ) -> None:
        """Restore this component's state."""
        warnings.warn(f"{self.name} does not support load state")

    # ----- Component state methods ----
    def update_state(self, state: StatesL) -> None:
        if state == "keep_configuring" and self.config.use_config_data_as_training:
            logger.warning(
                f"<<{self.name}>> keep_configuring: the configure phase now has no end, and with "
                "use_config_data_as_training=True every configure record is kept for training. "
                "The buffer grows, in memory and then on disk, until stop_configuring."
            )
        self.fitlogic.update_state(state)

    def get_state(self) -> str:
        return self.fitlogic.get_last_state()

    # ---- Run component methods -----
    def get_window_size(self) -> int:
        return self.data_buffer.get_window_size()

    def _is_input_eligible(self, data: BaseSchema) -> bool:
        """Check if input should be filtered or not."""
        return True

    def process(self, data: BaseSchema | bytes) -> BaseSchema | bytes | None:
        is_byte, data = SchemaPipeline.preprocess(self.input_schema(), data)
        logger.debug(f"<<{self.name}>> received:\n{data}")

        if not self._is_input_eligible(data):
            return None
        if (data_buffered := self.data_buffer.add(data)) is None:  # type: ignore
            return None

        if (fit_state := self.fitlogic.run()) == FitLogicState.DO_CONFIG:
            if self.config.auto_config:
                logger.debug(f"<<{self.name}>> use data for configuration")
                self.configure(input_=data_buffered)
            if self.config.use_config_data_as_training:
                self.buffer_train.add(data_buffered)
            return None
        elif self.fitlogic.finish_config():
            if self.config.auto_config:
                logger.debug(f"<<{self.name}>> finalizing configuration")
                self.set_configuration()
            if self.config.use_config_data_as_training:
                logger.debug(f"<<{self.name}>> Adding data from config to training")
                for input_ in self.buffer_train:
                    self.train(input_)
        if fit_state == FitLogicState.DO_TRAIN:
            logger.debug(f"<<{self.name}>> use data for training")
            self.train(input_=data_buffered)
        elif self.fitlogic.finish_training():
            logger.debug(f"<<{self.name}>> finalizing training")
            self.post_train()

        output_ = self.output_schema(connector=self.config.connector_name, url=self.config.connector_url)
        logger.debug(f"<<{self.name}>> processing data")
        return_schema = self.run(input_=data_buffered, output_=output_)
        if not return_schema:
            logger.debug(f"<<{self.name}>> returns None")
            return None

        logger.debug(f"<<{self.name}>> processed:\n{output_}")
        return SchemaPipeline.postprocess(output_.store(), is_byte=is_byte)
