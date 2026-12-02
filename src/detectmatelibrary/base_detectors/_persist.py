from detectmatelibrary.utils.persistency.event_persistency import EventPersistency
from detectmatelibrary.utils.persistency.persistency_saver import (
    PersistencySaver,
    PersistencySaverConfig,
    load,
    save,
)

from typing import Any
from pydantic import BaseModel, ConfigDict, Field
import ast
import io
import json
import os
import zipfile

import polars as pl


class PersistConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Default honors systemd's $STATE_DIRECTORY (set by StateDirectory= in the
    # unit file) so services persist to /var/lib/<dir> with no explicit path=.
    # Falls back to CWD-relative ./state outside systemd. Explicit path= wins.
    path: str = Field(
        default_factory=lambda: next(
            (p for p in os.environ.get("STATE_DIRECTORY", "").split(":") if p.strip()),
            "./state",
        )
    )
    interval_seconds: int = 300
    events_until_save: int | None = None
    auto_load: bool = False
    storage_options: dict[str, Any] = {}


def start_saver(
    name: str, persist: PersistConfig | None, event_persistency: EventPersistency
) -> PersistencySaver | None:
    """Build and start a PersistencySaver for `event_persistency`, or None if
    persist is disabled.

    With `auto_load`, building the saver restores the saved state.
    """
    if persist is None:
        return None
    saver = PersistencySaver(
        event_persistency,
        PersistencySaverConfig(
            path=f"{persist.path}/{name}",
            save_interval_seconds=persist.interval_seconds,
            events_until_save=persist.events_until_save,
            auto_load=persist.auto_load,
            storage_options=persist.storage_options,
        ),
    )
    saver.start()
    return saver


def save_state(
    event_persistency: EventPersistency,
    path: str | None = None,
    storage_options: dict[str, Any] | None = None,
) -> bytes | None:
    """Save `event_persistency` to an fsspec URI, or return it as bytes when
    path is None."""
    with event_persistency._lock:
        return save(event_persistency, path, storage_options)


def load_state(
    event_persistency: EventPersistency,
    path: str | bytes,
    storage_options: dict[str, Any] | None = None,
) -> None:
    """Restore `event_persistency` from an fsspec URI or from bytes returned by
    `save_state`."""
    with event_persistency._lock:
        load(event_persistency, path, storage_options)


def load_federation_state(event_persistency: EventPersistency, binary: bytes) -> None:
    """Load a tracker snapshot or convert an older federation payload."""
    if zipfile.is_zipfile(io.BytesIO(binary)):
        load_state(event_persistency, binary)
        return

    frame = pl.DataFrame.deserialize(io.BytesIO(binary))
    with event_persistency._lock:
        state = EventPersistency(
            variable_blacklist=event_persistency.variable_blacklist,
            event_data_kwargs=event_persistency.event_struct.data_kwargs,
        )
        for row in frame.iter_rows(named=True):
            state.ingest_event(
                event_id=row["EventIDs"],
                event_template=row["Templates"],
                named_variables=json.loads(ast.literal_eval(row["Vars"])),
                timestamp=row["Timestamps"],
            )
        event_persistency.event_struct = state.event_struct
        event_persistency.events_seen = state.events_seen
