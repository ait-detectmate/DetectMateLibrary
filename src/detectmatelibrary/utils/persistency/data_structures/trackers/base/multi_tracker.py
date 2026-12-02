from copy import copy
from typing import Any, Callable, Dict, Self

from detectmatelibrary.utils.preview_helpers import format_dict_repr

from .single_tracker import SingleTracker, Classification


class MultiTracker:
    """Tracks multiple features (e.g. variables or variable combos) using
    individual trackers."""

    def __init__(self, single_tracker_type: Callable[[], SingleTracker] = SingleTracker) -> None:
        self.single_trackers: Dict[str, SingleTracker] = {}
        self.single_tracker_type: Callable[[], SingleTracker] = single_tracker_type

    def add_data(self, data_object: Dict[str, Any], timestamp: float | None = None) -> None:
        """Add data to the appropriate feature trackers."""
        for name, value in data_object.items():
            if name not in self.single_trackers:
                self.single_trackers[name] = self.single_tracker_type()
            self.single_trackers[name].add_value(value, timestamp=timestamp)

    def get_trackers(self) -> Dict[str, SingleTracker]:
        """Get the current feature trackers."""
        return self.single_trackers

    def merged(self, other: "MultiTracker") -> Self:
        """Merge the feature branches, copying any state from the source."""
        result = copy(self)
        result.single_trackers = self.single_trackers.copy()
        for name, incoming in other.single_trackers.items():
            current = self.single_trackers.get(name)
            result.single_trackers[name] = incoming.copy() if current is None else current.merged(incoming)
        return result

    def classify(self) -> Dict[str, Classification]:
        """Classify all tracked features."""
        classifications = {}
        for name, tracker in self.single_trackers.items():
            classifications[name] = tracker.classify()
        return classifications

    def __repr__(self) -> str:
        strs = format_dict_repr(self.single_trackers, indent="\t")
        return f"{self.__class__.__name__}{{\n\t{strs}\n}}\n"
