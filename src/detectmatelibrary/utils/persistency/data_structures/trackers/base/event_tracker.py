"""Event data structure that tracks variable behaviors over time/events."""

import importlib
from copy import copy
from typing import Any, Callable, Dict, Self, Type

import msgpack

from detectmatelibrary.utils.preview_helpers import format_dict_repr

from .multi_tracker import MultiTracker
from .single_tracker import SingleTracker
from ...base import EventDataset


class EventTracker(EventDataset):
    """Event data structure that tracks the behavior of each event over time /
    number of events."""

    def __init__(
        self,
        single_tracker_type: Callable[[], SingleTracker] = SingleTracker,
        multi_tracker_type: Type[MultiTracker] = MultiTracker,
        converter_function: Callable[[Any], Any] = lambda x: x,
    ) -> None:
        self.single_tracker_type = single_tracker_type
        self.multi_tracker_type = multi_tracker_type
        self.converter_function = converter_function
        self.multi_tracker = self.multi_tracker_type(single_tracker_type=self.single_tracker_type)

    def _add_data(self, data_object: Any, timestamp: float | None = None) -> None:
        """Add data to the variable trackers."""
        self.multi_tracker.add_data(data_object, timestamp=timestamp)

    def get_data(self) -> Dict[str, SingleTracker]:
        """Retrieve the tracker's stored data."""
        return self.multi_tracker.get_trackers()

    def get_variables(self) -> list[str]:
        """Get the list of tracked variable names."""
        return list(self.multi_tracker.get_trackers().keys())

    def to_data(self, raw_data: Dict[str, Any]) -> Any:
        """Transform raw data into the format expected by the tracker."""
        return self.converter_function(raw_data)

    def merged(self, other: "EventTracker") -> Self:
        """Return this event tracker with the merged feature branches."""
        result = copy(self)
        result.multi_tracker = self.multi_tracker.merged(other.multi_tracker)
        return result

    def changes_since(self, previous: "EventTracker | None") -> Self | None:
        """Copy the feature state added since a previous snapshot."""
        earlier = previous.get_data() if previous is not None else {}
        updates = {}
        for name, tracker in self.get_data().items():
            baseline = earlier.get(name)
            change = tracker.copy() if baseline is None else tracker.changes_since(baseline)
            if change is not None:
                updates[name] = change
        if previous is not None and not updates:
            return None

        result = copy(self)
        result.multi_tracker = copy(self.multi_tracker)
        result.multi_tracker.single_trackers = updates
        return result

    def dump(self) -> bytes:
        """Serialize full tracker state to MessagePack bytes.

        Note: converter_function is not serialized (lambdas cannot be pickled).
        EventTracker.load() resets it to the identity default; subclasses such
        as EventStabilityTracker take it from load()'s kwargs, and _load_model
        passes the store's live tracker arguments there.
        """
        state = {
            "single_tracker_type": self.single_tracker_type.__name__,
            "single_tracker_module": self.single_tracker_type.__module__,
            "multi_tracker_type": self.multi_tracker_type.__name__,
            "multi_tracker_module": self.multi_tracker_type.__module__,
            "trackers": {
                name: tracker.to_state()
                for name, tracker in self.multi_tracker.get_trackers().items()
            },
        }
        result: bytes = msgpack.packb(state, use_bin_type=True)
        return result

    @classmethod
    def load(cls, data: bytes, **kwargs: Any) -> "EventTracker":
        """Restore tracker state from MessagePack bytes.

        Reconstruction follows two paths. When ``cls is EventTracker`` the
        legacy path runs: ``__new__`` allocates the instance and the base
        ``__init__`` is invoked directly with the ``single_tracker_type`` and
        ``multi_tracker_type`` recorded in the snapshot. For any subclass,
        ``cls(**kwargs)`` is called instead, which lets subclasses with
        closure-based factories (e.g. ``EventStabilityTracker``'s
        ``classification``) rebuild their factory so it survives load.

        Contract for subclasses: ``__init__`` must accept the kwargs forwarded
        to ``load()`` and must not require additional positional arguments.

        Note: event_id and template (base dataclass fields) are not restored;
        they remain at defaults (-1 and "") as they are managed by EventPersistency.
        """
        def _list_keys_to_tuples(pairs: list[tuple[Any, Any]]) -> dict[Any, Any]:
            """Convert list keys (from msgpack) back to tuples so they can be
            used as dict keys."""
            result: dict[Any, Any] = {}
            for k, v in pairs:
                if isinstance(k, list):
                    k = tuple(k)
                result[k] = v
            return result

        state = msgpack.unpackb(data, raw=False, strict_map_key=False,
                                object_pairs_hook=_list_keys_to_tuples)
        single_tracker_cls = getattr(
            importlib.import_module(state["single_tracker_module"]),
            state["single_tracker_type"],
        )
        multi_tracker_cls = getattr(
            importlib.import_module(state["multi_tracker_module"]),
            state["multi_tracker_type"],
        )
        if cls is EventTracker:
            instance = cls.__new__(cls)
            EventTracker.__init__(
                instance,
                single_tracker_type=single_tracker_cls,
                multi_tracker_type=multi_tracker_cls,
            )
        else:
            instance = cls(**kwargs)
        for name, tracker_state in state["trackers"].items():
            tracker_state = cls._with_store_options(tracker_state, kwargs)
            instance.multi_tracker.single_trackers[name] = single_tracker_cls.from_state(tracker_state)
        return instance

    @staticmethod
    def _with_store_options(tracker_state: Dict[str, Any], options: Dict[str, Any]) -> Dict[str, Any]:
        """Hook: adapt a saved tracker state to the loading store's options."""
        return tracker_state

    def __repr__(self) -> str:
        strs = format_dict_repr(self.multi_tracker.get_trackers(), indent="\t")
        return f"{self.__class__.__name__}(data={{\n\t{strs}\n}})"
