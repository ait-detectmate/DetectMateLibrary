from .basic_persistency import EventPersistencyBase

from typing import Any, Callable, Dict, List, Optional, Self, TYPE_CHECKING
import threading

if TYPE_CHECKING:
    from .federation import FederationRound


class EventPersistency(EventPersistencyBase):
    """Store and merge in-memory trackers by event ID."""

    def __init__(
        self,
        *,
        variable_blacklist: Optional[List[str | int]] = ["Content"],
        event_data_kwargs: Optional[dict[str, Any]] = None,
    ):
        super().__init__(
            variable_blacklist=variable_blacklist,
            event_data_kwargs=event_data_kwargs
        )
        self._on_ingest_callbacks: list[Callable[[], None]] = []
        self._federation_round: FederationRound | None = None
        # The saver shares this lock with ingest and merge operations.
        self._lock = threading.RLock()

    def ingest_event(
        self,
        event_id: int | str,
        event_template: str,
        variables: list[Any] = [],
        named_variables: Dict[str, Any] = {},
        timestamp: float | None = None,
    ) -> None:
        """Ingest event data into the appropriate EventData store."""
        with self._lock:
            super().ingest_event(
                event_id=event_id,
                event_template=event_template,
                variables=variables,
                named_variables=named_variables,
                timestamp=timestamp
            )
        # ponytail: fire callbacks outside the lock so a count-triggered save
        # doesn't hold the ingest lock across serialize + file I/O.
        for _cb in self._on_ingest_callbacks:
            _cb()

    def register_on_ingest(self, callback: Callable[[], None]) -> None:
        """Register a callback invoked after every ingest_event call."""
        self._on_ingest_callbacks.append(callback)

    def combine(self, other: "EventPersistency") -> Self:
        """Merge the source's event and variable trackers into this store."""
        if self is other:
            return self

        # Acquire both locks in the same order for concurrent merges.
        first_lock, second_lock = sorted((self._lock, other._lock), key=id)
        with first_lock, second_lock:
            self.event_struct.merge(other.event_struct)
            self.events_seen.update(other.events_seen)
        return self
