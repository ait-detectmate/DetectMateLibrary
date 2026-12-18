import atexit
import io
import json
import signal
import threading
import zipfile
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from hashlib import sha256
from typing import Any, Callable, cast

import fsspec
import msgpack

from detectmatelibrary.utils.persistency.data_structures.base import EventDataset
from detectmatelibrary.utils.persistency.data_structures.trackers import (
    EventTracker,
    EventStabilityTracker,
)
from detectmatelibrary.utils.persistency.data_structures.trackers.stability.stability_tracker import (
    restore_tracker_options,
)
from detectmatelibrary.utils.persistency.event_persistency import EventPersistency
from detectmatelibrary.utils.persistency.federation import FederationRound
from detectmatelibrary.tools.logging import logger

_FEDERATION_FILE = "federation.msgpack"
_BACKEND_REGISTRY: dict[str, type[EventDataset]] = {
    "EventTracker": EventTracker,
    "EventStabilityTracker": EventStabilityTracker,
}


def _get_backend_cls(name: str) -> type[EventDataset]:
    if name in _BACKEND_REGISTRY:
        return _BACKEND_REGISTRY[name]
    raise PersistencyLoadError(f"Unknown backend '{name}' — cannot restore event")


_EXTENSION_MAP: dict[str, str] = {
    "EventTracker": "msgpack",
    "EventStabilityTracker": "msgpack",
}


def _coerce_event_id(k: str) -> int | str:
    try:
        return int(k)
    except ValueError:
        return k


def _safe_event_data_kwargs(ep: EventPersistency) -> dict[str, Any]:
    safe = {}
    for k, v in ep.event_struct.data_kwargs.items():
        try:
            json.dumps(v)
            safe[k] = v
        except (TypeError, ValueError):
            logger.debug("Skipping non-JSON-serializable event_data_kwargs[%r]", k)
    return safe


def _serialize_model(
    ep: EventPersistency, extra_metadata: dict[str, Any] | None = None
) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    event_backends: dict[str, str] = {}
    event_extensions: dict[str, str] = {}

    for event_id, data_structure in ep.event_struct.fast_persistency.items():
        backend_name = type(data_structure).__name__
        ext = _EXTENSION_MAP.get(backend_name, "bin")
        event_backends[str(event_id)] = backend_name
        event_extensions[str(event_id)] = ext
        files[f"events/{event_id}.{ext}"] = data_structure.dump()

    metadata = {
        **(extra_metadata or {}),
        "events_seen": list(ep.get_events_seen()),
        "event_templates": {str(k): v for k, v in ep.event_struct.templates.items()},
        "event_backends": event_backends,
        "event_extensions": event_extensions,
        "event_data_kwargs": _safe_event_data_kwargs(ep),
    }
    files["metadata.json"] = json.dumps(metadata, indent=2).encode()
    return files


def _serialize_round(round_: FederationRound) -> bytes:
    data: bytes = msgpack.packb({
        "model": _serialize_model(round_.model),
        "contributions": {
            key: _serialize_model(store) for key, store in round_.contributions.items()
        },
    }, use_bin_type=True)
    return data


def _serialize(ep: EventPersistency) -> dict[str, bytes]:
    """Serialize the live model and its federation history."""
    metadata = {"version": 1, "saved_at": datetime.now(timezone.utc).isoformat()}
    files: dict[str, bytes] = {}
    if ep._federation_round is not None:
        lineage = _serialize_round(ep._federation_round)
        files[_FEDERATION_FILE] = lineage
        metadata["federation_checksum"] = sha256(lineage).hexdigest()
    files.update(_serialize_model(ep, metadata))
    return files


def _write(fs: Any, root: str, files: dict[str, bytes]) -> None:
    """Write serialized files to storage.

    Pure I/O.
    """
    fs.makedirs(f"{root}/events", exist_ok=True)
    for rel, data in files.items():
        fs.pipe(f"{root}/{rel}", data)


def _save(ep: EventPersistency, fs: Any, root: str) -> None:
    # No counter reset here — that is a PersistencySaver concern (see save()).
    _write(fs, root, _serialize(ep))


class PersistencyLoadError(Exception):
    """Raised when restoring persisted state fails."""


class PersistencySaveError(Exception):
    """Raised when writing persisted state fails."""


def _load_model(
    read_file: Callable[[str], bytes], metadata: dict[str, Any], runtime_kwargs: dict[str, Any]
) -> EventPersistency:
    # The receiver's options win: it keeps its own detector params and its
    # converter. The snapshot only fills options the receiver does not set.
    data_kwargs = restore_tracker_options({**metadata.get("event_data_kwargs", {}), **runtime_kwargs})
    model = EventPersistency(event_data_kwargs=data_kwargs)
    model.events_seen = set(metadata["events_seen"])
    event_struct = model.event_struct
    event_struct.templates = {
        _coerce_event_id(k): v for k, v in metadata["event_templates"].items()
    }
    for event_id_str, backend_name in metadata["event_backends"].items():
        event_id = _coerce_event_id(event_id_str)
        ext = metadata["event_extensions"][event_id_str]
        data = read_file(f"events/{event_id_str}.{ext}")
        backend_cls = _get_backend_cls(backend_name)
        event_struct.fast_persistency[event_id] = backend_cls.load(data, **data_kwargs)  # type: ignore
    return model


def _load_round(data: bytes, checksum: str, runtime_kwargs: dict[str, Any]) -> FederationRound:
    if sha256(data).hexdigest() != checksum:
        raise PersistencyLoadError("Federation history does not match the snapshot metadata")
    lineage = msgpack.unpackb(data, raw=False)

    def restore_model(files: dict[str, bytes]) -> EventPersistency:
        return _load_model(files.__getitem__, json.loads(files["metadata.json"]), runtime_kwargs)

    return FederationRound(
        model=restore_model(lineage["model"]),
        contributions={key: restore_model(files) for key, files in lineage["contributions"].items()},
    )


def _load(ep: EventPersistency, fs: Any, root: str) -> None:
    def read_file(path: str) -> bytes:
        with fs.open(f"{root}/{path}", "rb") as f:
            return cast(bytes, f.read())

    meta_path = f"{root}/metadata.json"
    if not fs.exists(meta_path):
        raise PersistencyLoadError(
            f"No saved state found at '{root}' (metadata.json missing)"
        )
    try:
        metadata = json.loads(read_file("metadata.json"))
        runtime_kwargs = ep.event_struct.data_kwargs
        model = _load_model(read_file, metadata, runtime_kwargs)
        checksum = metadata.get("federation_checksum")
        round_ = None
        if checksum is not None:
            round_ = _load_round(read_file(_FEDERATION_FILE), checksum, runtime_kwargs)
    except PersistencyLoadError:
        raise
    except Exception as e:
        raise PersistencyLoadError(f"Failed to restore state: {e}") from e

    ep.event_struct = model.event_struct
    ep.events_seen = model.events_seen
    ep._federation_round = round_


def _save_to_bytes(ep: EventPersistency) -> bytes:
    """Serialize EP state to a zip archive in memory."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel, data in _serialize(ep).items():
            zf.writestr(rel, data)
    return buf.getvalue()


def _load_from_bytes(ep: EventPersistency, data: bytes) -> None:
    """Restore EP state from a zip archive in memory."""
    try:
        with closing(fsspec.filesystem("zip", fo=io.BytesIO(data), skip_instance_cache=True)) as fs:
            _load(ep, fs, "")
    except zipfile.BadZipFile as exc:
        raise PersistencyLoadError("Persisted state must be a ZIP archive") from exc


@dataclass
class PersistencySaverConfig:
    path: str
    save_interval_seconds: int = 300
    events_until_save: int | None = None
    auto_load: bool = False
    storage_options: dict[str, Any] = field(default_factory=dict)


class _SaveTimer(threading.Thread):
    """Daemon thread that calls callback every interval seconds."""

    def __init__(self, interval: float, callback: Callable[[], None]) -> None:
        super().__init__(daemon=True)
        self._interval = interval
        self._callback = callback
        self._stop_event = threading.Event()

    def run(self) -> None:
        while not self._stop_event.wait(self._interval):
            self._callback()

    def stop(self) -> None:
        self._stop_event.set()


class PersistencySaver:
    """Saves and restores EventPersistency state to/from configurable storage
    via fsspec."""

    def __init__(self, persistency: EventPersistency, config: PersistencySaverConfig) -> None:
        self._persistency = persistency
        self._config = config
        self._fs, self._root = fsspec.url_to_fs(config.path, **config.storage_options)
        # Share the EventPersistency lock so save/load are mutually exclusive
        # with ingest_event (which holds the same lock).
        self._lock = persistency._lock
        self._timer: _SaveTimer | None = None
        # events_since_save at the last failed save (0 after a success). The
        # count trigger measures from here, so failing storage is retried every
        # events_until_save events rather than on every ingest.
        self._count_trigger_base = 0

        if config.events_until_save is not None:
            persistency.register_on_ingest(self._check_event_count)

        if config.auto_load:
            try:
                self.load()
            except PersistencyLoadError as e:
                logger.info(f"PersistencySaver: auto_load enabled but no state found, start fresh.({e})")

    def save(self) -> None:
        """Write full EventPersistency state to storage.

        Thread-safe. Serialization runs under the shared lock (reads
        live state); the file write runs outside it so ingest_event
        isn't blocked on I/O.

        Raises PersistencySaveError if the write fails; the save counter
        is then left untouched.
        """
        with self._lock:
            files = _serialize(self._persistency)
            # Captured atomically with the snapshot so a successful write
            # clears exactly the events it contains.
            snapshot_count = self._persistency.events_since_save
        try:
            _write(self._fs, self._root, files)
        except Exception as e:
            with self._lock:
                self._count_trigger_base = snapshot_count
            raise PersistencySaveError(
                f"could not write state to '{self._config.path}': {e}"
            ) from e
        with self._lock:
            # Reset here, not in _serialize: module-level save()/export must
            # not touch the save counter.
            self._persistency.reset_events_since_save(snapshot_count)
            self._count_trigger_base = 0

    def load(self) -> None:
        """Restore EventPersistency state from storage.

        Raises PersistencyLoadError on failure.
        """
        with self._lock:
            _load(self._persistency, self._fs, self._root)

    def start(self) -> None:
        """Start the background save timer and register process-exit hooks."""
        atexit.register(self.stop)
        try:
            signal.signal(signal.SIGTERM, lambda *_: self.stop())
        except (OSError, ValueError):
            pass  # not the main thread or signal not available

        self._timer = _SaveTimer(
            interval=self._config.save_interval_seconds,
            callback=self._tick,
        )
        self._timer.start()

    def stop(self) -> None:
        """Stop the timer and do a final save.

        Raises PersistencySaveError if the final save fails.
        """
        if self._timer is None:
            return
        self._timer.stop()
        self._timer.join(timeout=5.0)
        self._timer = None
        atexit.unregister(self.stop)
        self.save()

    def get_status(self) -> dict[str, Any]:
        """Return a snapshot of the current persistency state.

        Reads last_saved_at from metadata.json if present. A missing or
        unreadable metadata file is tolerated
        """
        ep = self._persistency
        last_saved_at: str | None = None
        try:
            meta_path = f"{self._root}/metadata.json"
            if self._fs.exists(meta_path):
                with self._fs.open(meta_path, "r") as f:
                    meta = json.load(f)
                last_saved_at = meta.get("saved_at")
        except Exception as e:
            logger.warning(f"PersistencySaver.get_status: could not read metadata.json — {e}")
        return {
            "path": self._config.path,
            "save_interval_seconds": self._config.save_interval_seconds,
            "events_until_save": self._config.events_until_save,
            "auto_load": self._config.auto_load,
            "events_seen_count": len(ep.get_events_seen()),
            "events_with_data_count": len(ep.get_events_data()),
            "events_since_save": ep.events_since_save,
            "last_saved_at": last_saved_at,
        }

    @contextmanager
    def locked(self) -> Any:
        """Context manager that acquires the internal save lock."""
        with self._lock:
            yield

    def _check_event_count(self) -> None:
        """Trigger a save when ingested-event count reaches
        events_until_save."""
        # ponytail: this runs OUTSIDE the ingest lock (callbacks fire after the
        # lock releases) so save()'s file I/O never stalls ingest. The counter
        # read is intentionally lock-free — a TOCTOU race here only ever causes a
        # slightly-late or redundant save, never a missed save or lost event
        # (events stay in memory until persisted). Do NOT re-add a lock around
        # this: it would put save's I/O back under the ingest lock.
        if (
            self._config.events_until_save is not None
            and self._persistency._events_since_save - self._count_trigger_base
            >= self._config.events_until_save
        ):
            self._background_save("count-triggered")

    def _tick(self) -> None:
        """Called by the timer thread each interval."""
        self._background_save("periodic")

    def _background_save(self, trigger: str) -> None:
        """Save from the timer or ingest path, where no caller can handle a
        failure: raising would kill the timer thread or propagate out of
        ingest_event."""
        try:
            self.save()
        except PersistencySaveError as e:
            logger.error(f"PersistencySaver: {trigger} save failed — {e}")


def save(
    ep: EventPersistency,
    path: str | None = None,
    storage_options: dict[str, Any] | None = None,
) -> bytes | None:
    """Save EventPersistency state to an fsspec URI or return bytes.

    When path is None, serialises state to a zip archive and returns the
    bytes — no filesystem I/O occurs.  When path is given, writes to
    that URI and returns None.

    Not thread-safe when called concurrently with a running
    PersistencySaver on the same ep. Use TrackerDetector.export_state()
    in that case.
    """
    if path is None:
        return _save_to_bytes(ep)
    fs, root = fsspec.url_to_fs(path, **(storage_options or {}))
    _save(ep, fs, root)
    return None


def load(
    ep: EventPersistency,
    path: str | bytes,
    storage_options: dict[str, Any] | None = None,
) -> None:
    """Restore EventPersistency state from an fsspec URI or bytes.

    When path is bytes (a zip archive returned by save()), state is
    restored directly from memory — no filesystem I/O occurs.  When path
    is a string URI, state is read from that location.

    Raises PersistencyLoadError if no saved state exists at path. Not
    thread-safe when called concurrently with a running PersistencySaver
    on the same ep. Use TrackerDetector.import_state() in that case.
    """
    if isinstance(path, bytes):
        _load_from_bytes(ep, path)
        return
    fs, root = fsspec.url_to_fs(path, **(storage_options or {}))
    _load(ep, fs, root)
