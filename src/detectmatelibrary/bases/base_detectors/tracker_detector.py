from detectmatelibrary.common._core_op._fed_component import FedOperations
from detectmatelibrary.common.detector import CoreDetector, CoreDetectorConfig
from detectmatelibrary.bases.base_detectors._persist import PersistConfig, load_state, save_state, start_saver
from detectmatelibrary.bases.base_detectors._stability import StabilityAutoConfigParams, TimestampReader

from detectmatelibrary.utils.data_buffer import BufferMode
from detectmatelibrary.utils.persistency.data_structures.trackers.stability import ClassificationMethods
from detectmatelibrary.utils.persistency.event_persistency import EventPersistency
from detectmatelibrary.utils.persistency.federation import aggregate_stores
from detectmatelibrary.utils.persistency.persistency_saver import PersistencySaver
from detectmatelibrary.utils.time_format_handler import TimeFormatHandler

from detectmatelibrary.schemas import ParserSchema

from typing_extensions import Self, override
from typing import Any, Dict, Optional, cast
from pydantic import Field


class TrackerDetectorConfig(CoreDetectorConfig):
    method_type: str = Field(default="tracker_detector", description="<$IGNORE$>")
    persist: PersistConfig | None = Field(
        default=None,
        description=(
            "Periodic state saving (path, interval_seconds, events_until_save, auto_load, "
            "storage_options). None disables it. See Saving state (persist) on the Detectors page."
        ),
    )


class TrackerDetector(CoreDetector):
    """Base for detectors whose model lives in EventPersistency stores.

    Owns the stores (`persistency`, `auto_conf_persistency`), their periodic
    saving (`persist`), `export_state`/`import_state` and federation.
    Subclasses ingest with `_ingest`, read the stores' methods, build any
    extra store with `_new_store`, and rebuild derived fields in
    `_sync_from_state`. They never import `utils.persistency`.
    """

    # One handler for every tracker detector, as the old shared default was.
    _time_handler: TimeFormatHandler = TimeFormatHandler()

    def __init__(
        self,
        name: str,
        config: TrackerDetectorConfig,
        buffer_mode: BufferMode = BufferMode.NO_BUF,
        buffer_size: Optional[int] = None,
        stability_params: StabilityAutoConfigParams = StabilityAutoConfigParams(),
    ) -> None:
        CoreDetector.__init__(
            self, name=name, buffer_mode=buffer_mode, buffer_size=buffer_size, config=config
        )
        self.config: TrackerDetectorConfig
        self.config_vars = stability_params
        self._timestamps = TimestampReader(self.name, stability_params, self._time_handler)
        self.persistency = EventPersistency(event_data_kwargs=self._event_data_kwargs())
        self.auto_conf_persistency = self._new_store(self._auto_conf_kwargs(), classified=True)
        # may restore saved state (auto_load), so the sync comes after it
        self.saver: PersistencySaver | None = start_saver(self.name, config.persist, self.persistency)
        self._sync_from_state()

    # ---- stores -----------------------------------------------------------

    def _with_classification_kwargs(
        self, kwargs: Optional[Dict[str, Any]]
    ) -> Optional[Dict[str, Any]]:
        """Add the configured classification methods to tracker kwargs, unless
        they are the defaults."""
        if self.config_vars.classification == ClassificationMethods():
            return kwargs
        return {**(kwargs or {}), "classification": self.config_vars.classification.model_dump()}

    def _event_data_kwargs(self) -> Optional[Dict[str, Any]]:
        """Tracker kwargs for `persistency`, the store detection reads."""
        return None

    def _auto_conf_kwargs(self) -> Optional[Dict[str, Any]]:
        """Tracker kwargs for `auto_conf_persistency`, before the
        classification methods are added."""
        return self._event_data_kwargs()

    def _new_store(
        self, event_data_kwargs: Optional[Dict[str, Any]] = None, *, classified: bool = False
    ) -> EventPersistency:
        """Build an extra store, e.g. for a second configure pass.

        With `classified`, its trackers use the configured classification
        methods. Extra stores are neither saved nor federated.
        """
        if classified:
            event_data_kwargs = self._with_classification_kwargs(event_data_kwargs)
        return EventPersistency(event_data_kwargs=event_data_kwargs)

    def _ingest(
        self, input_: ParserSchema, variables: Dict[str, Any], event_id: Any
    ) -> None:
        """Add one event and its variables to `persistency`."""
        self.persistency.ingest_event(
            event_id=event_id,
            event_template=input_["template"],
            named_variables=variables
        )

    def _sync_from_state(self) -> None:
        """Bring fields derived from the stores back in line with them.

        Called whenever the stores change without training: at the end of
        `__init__` (after a possible `auto_load`), after `import_state` or
        `load_binary`, and on every component after
        `aggregate_strategy`. The default does nothing.

        Ordering rule: the first call runs inside `TrackerDetector.__init__`,
        so everything an override reads or writes must exist before
        `super().__init__()` returns -- as a class attribute, or assigned
        before the `super().__init__()` call.
        """

    # ---- state I/O ----------------------------------------------------------

    @override
    def export_state(
        self,
        path: str | None = None,
        storage_options: dict[str, Any] | None = None,
    ) -> bytes | None:
        """Save the state of `persistency`.

        When path is None, returns the state as bytes (zip archive).
        When path is given, writes to that fsspec URI and returns None.
        The store lock protects state while taking the snapshot.
        """
        return save_state(self.persistency, path, storage_options)

    @override
    def import_state(
        self, path: str | bytes, storage_options: dict[str, Any] | None = None
    ) -> None:
        """Restore the state of `persistency`, then `_sync_from_state`.

        path may be an fsspec URI string or bytes returned by
        export_state(). Holds the store lock while loading.
        """
        load_state(self.persistency, path, storage_options)
        self._sync_from_state()

    @override
    def __exit__(self, *_: Any) -> None:
        """Stop the periodic saver, which saves one last time."""
        if self.saver is not None:
            self.saver.stop()

    # ---- federation ---------------------------------------------------------

    @override
    def _new_for_binary(self) -> Self:
        """Build a copy for a stacked binary without persist: it must not
        start a saver on the receiver's path."""
        return type(self)(name=self.name, config=self.config.model_copy(update={"persist": None}))

    @override
    def to_binary(self) -> bytes:
        return cast(bytes, save_state(self.persistency))

    @override
    def load_binary(self, binary: bytes) -> None:
        """Update this detector with a binary tracker snapshot."""
        self.import_state(binary)

    @override
    def aggregate_strategy(self, components: set[FedOperations]) -> None:
        """Merge models, update each store, and refresh derived state."""
        trackers = cast(set["TrackerDetector"], components) | {self}
        aggregate_stores(self.persistency, (component.persistency for component in trackers))
        for component in trackers:
            component._sync_from_state()
