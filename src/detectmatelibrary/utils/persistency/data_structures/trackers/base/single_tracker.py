"""Tracks whether a variable is converging to a constant value."""

from copy import deepcopy
from typing import Any, Dict, Self
from dataclasses import dataclass
from abc import ABC, abstractmethod


@dataclass
class Classification:
    type: str = ""
    reason: str = ""


class SingleTracker(ABC):
    """Tracks whether a single variable is converging to a constant value."""

    @abstractmethod
    def add_value(self, value: Any, timestamp: float | None = None) -> None:
        """Add a new value to the tracker."""

    @abstractmethod
    def classify(self) -> Classification:
        """Classify the tracker based on the current data."""
        pass

    @abstractmethod
    def __repr__(self) -> str:
        pass

    @abstractmethod
    def to_state(self) -> Dict[str, Any]:
        """Serialize tracker state to a plain dict (must be msgpack-
        compatible)."""
        ...

    def copy(self) -> Self:
        """Copy the stored state and rebuild the tracker around it."""
        return self.from_state(deepcopy(self.to_state()))

    def changes_since(self, previous: "SingleTracker") -> Self | None:
        """Return the change to merge since a previous snapshot.

        The default uses the entire updated state. Trackers that merge
        by addition return just the added state.
        """
        return None if self.to_state() == previous.to_state() else self.copy()

    def merged(self, other: "SingleTracker") -> Self:
        """Return the combined tracker state for compatible trackers."""
        raise ValueError(
            f"Cannot merge incompatible tracker types {type(self).__name__} and {type(other).__name__}"
        )

    @classmethod
    @abstractmethod
    def from_state(cls, state: Dict[str, Any]) -> Self:
        """Restore tracker from a state dict produced by to_state()."""
        ...
