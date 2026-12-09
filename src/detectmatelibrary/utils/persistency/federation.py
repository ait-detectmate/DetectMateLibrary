"""Merge independent event stores across federation rounds."""

from collections.abc import Iterable
from contextlib import ExitStack
from dataclasses import dataclass
from uuid import uuid4

from .event_persistency import EventPersistency


@dataclass(frozen=True)
class FederationRound:
    """Read-only copies of the published model and its contributions."""

    model: EventPersistency
    contributions: dict[str, EventPersistency]


def _empty_model(store: EventPersistency) -> EventPersistency:
    return EventPersistency(
        variable_blacklist=store.variable_blacklist.copy(),
        event_data_kwargs=store.event_struct.data_kwargs.copy(),
    )


def _changes_since(store: EventPersistency, previous: EventPersistency | None) -> EventPersistency:
    changes = _empty_model(store)
    if previous is None:
        return changes.combine(store)

    changes.events_seen = store.events_seen - previous.events_seen
    changes.event_struct.templates = {
        event_id: template for event_id, template in store.get_event_templates().items()
        if template != previous.get_event_template(event_id)
    }
    for event_id, current in store.get_events_data().items():
        change = current.changes_since(previous[event_id])
        if change is not None:
            changes.event_struct.fast_persistency[event_id] = change
    return changes


def _merge_round(target: EventPersistency, stores: Iterable[EventPersistency]) -> FederationRound:
    previous_round = target._federation_round
    contributions = previous_round.contributions.copy() if previous_round is not None else {}
    # The target already includes its previous contributions and local updates.
    merged = _empty_model(target).combine(target)

    for store in stores:
        previous = store._federation_round
        if previous is not None and previous is not previous_round:
            for key, contribution in previous.contributions.items():
                if key not in contributions:
                    merged.combine(contribution)
                    contributions[key] = contribution

        changes = _changes_since(store, previous.model if previous is not None else None)
        if changes.events_seen or changes.event_struct or changes.event_struct.templates:
            contributions[uuid4().hex] = changes
            if store is not target:
                merged.combine(changes)

    return FederationRound(merged, contributions)


def aggregate_stores(target: EventPersistency, peers: Iterable[EventPersistency]) -> None:
    """Publish an independent copy of the merged model into each store."""
    stores = {id(store): store for store in (target, *peers)}
    if len(stores) == 1:
        return

    with ExitStack() as locks:
        for lock in sorted((store._lock for store in stores.values()), key=id):
            locks.enter_context(lock)

        merged = _merge_round(target, stores.values())
        staged = [(store, _empty_model(store).combine(merged.model)) for store in stores.values()]
        for store, model in staged:
            store.event_struct = model.event_struct
            store.events_seen = model.events_seen
            store._federation_round = merged
