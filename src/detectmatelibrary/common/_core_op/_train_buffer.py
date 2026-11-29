"""Configure-phase records kept for training, spilled to disk when there are
many.

With ``use_config_data_as_training`` a component keeps every configure record
and replays it into ``train()`` once configuration ends. Up to ``max_records``
records stay in memory; each time that many have piled up they are written as
one Parquet part file to a private temporary directory, and replay reads the
parts back in order. The directory is removed after replay, when the buffer is
garbage collected, or at interpreter exit.

In WINDOW mode every record is a window that moves one log on from the window
before it, so only the logs are written, each once, and replay rebuilds the
windows from them.
"""
import tempfile
import pyarrow as pa
import pyarrow.parquet as pq
from collections import deque
from pathlib import Path
from typing import Iterator, cast, Any, Mapping
from detectmatelibrary.schemas import BaseSchema
from detectmatelibrary.tools.logging import logger
Record = BaseSchema | bytes


def _serialize(record: Record) -> bytes | list[bytes]:
    if isinstance(record, bytes):
        return record
    return record.serialize()


class TrainBuffer:
    """Records in insertion order: in memory up to ``max_records``, then in
    Parquet part files under ``spill_dir``.

    Iterating replays every record once, in order, and empties the
    buffer.
    """

    def __init__(
        self,
        schema_class: type[BaseSchema],
        max_records: int = 100_000,
        spill_dir: str | None = None,
        windows: Mapping[str, int | None] | None = None,
        name: str = "component",
        serialized: bool = True,
    ) -> None:
        self.schema_class = schema_class  # decodes the spilled records
        self.max_records = max_records
        self.spill_dir = spill_dir  # None: the system temp directory
        self.windows = windows  # the window sizes for all detector components
        if windows is not None and any(size is not None and size < 1 for size in windows.values()):
            raise ValueError("Window sizes must be positive or None")
        if windows is None:
            self.windows = {"ALL_COMPONENTS": None}
        self.name = name
        self.serialized = serialized
        self._memory: list[Record] = []
        self._parts: list[Path] = []
        self._tmp: tempfile.TemporaryDirectory[str] | None = None
        self._size = 0

    def add(self, record: Record) -> None:
        self._memory.append(record)
        if len(self._memory) >= self.max_records:
            self._spill()
        self._size += 1

    def __iter__(self) -> Iterator[Record | dict[str, Record | list[Record]]]:
        log_queues = {component: deque(maxlen=size) for component, size in self.windows.items()}
        for path in self._parts:
            for blob in pq.read_table(path).column("record").to_pylist():
                record = blob
                if not self.serialized:
                    record = self._decode(blob)
                yields = self.iter_record(log_queues, record)
                if yields:
                    yield yields
        for record in self._memory:
            yields = self.iter_record(log_queues, record)
            if yields:
                yield yields
        self.clear()

    def iter_record(self, log_queues: dict[Any, deque[Any]], record: Record):
        yields = {}
        minsize = 0
        for component, logs in log_queues.items():
            if self.windows[component] is not None:
                logs.append(record)
                if len(logs) == self.windows[component]:
                    minsize = min(minsize, self.windows[component])
                    yields[component] = list(logs)
            else:
                minsize = min(minsize, 1)
                yields[component] = record
        if yields:
            self._size -= minsize
            if len(yields.keys()) == 1 and "ALL_COMPONENTS" in yields.keys():
                yields = yields["ALL_COMPONENTS"]
        return yields

    def __len__(self) -> int:
        return self._size

    def clear(self) -> None:
        """Drop every record and remove the spill directory."""
        self._memory = []
        self._parts = []
        if self._tmp is not None:
            try:
                self._tmp.cleanup()
            except OSError as e:
                logger.warning(f"{self.name}: could not remove {self._tmp.name} ({e}); delete it by hand.")
            self._tmp = None
        self._size = 0

    def _spill(self) -> None:
        """Write the in-memory records as the next part file."""
        if self._tmp is None:
            if self.spill_dir is not None:
                Path(self.spill_dir).mkdir(parents=True, exist_ok=True)
            self._tmp = tempfile.TemporaryDirectory(prefix="detectmate-train-", dir=self.spill_dir)
            logger.warning(
                f"{self.name}: more than {self.max_records} configure records are kept to be read "
                f"again later, so they now go to disk in {self._tmp.name} until then. To avoid this, "
                "lower data_use_configure; to change it, set train_buffer_max_records or train_buffer_dir."
            )
        path = Path(self._tmp.name) / f"part-{len(self._parts):05d}.parquet"
        pq.write_table(pa.table({"record": self._encode()}), path, compression="zstd")
        self._parts.append(path)  # only once the part is complete
        self._memory = []

    def _encode(self) -> pa.Array | pa.ChunkedArray:
        return pa.array([_serialize(r) for r in self._memory], type=pa.large_binary())

    def _decode(self, blob: bytes) -> BaseSchema:
        record = self.schema_class()
        record.deserialize(blob)
        return record


def _serialize_old(record: BaseSchema) -> bytes | list[bytes]:
    if isinstance(record, list):  # a BATCH-mode batch
        return [r.serialize() for r in record]
    return record.serialize()

class TrainBufferOld:
    """Records in insertion order: in memory up to ``max_records``, then in
    Parquet part files under ``spill_dir``.

    Iterating replays every record once, in order, and empties the
    buffer.
    """

    def __init__(
        self,
        schema_class: type[BaseSchema],
        max_records: int = 100_000,
        spill_dir: str | None = None,
        window: int | None = None,
        name: str = "component",
    ) -> None:
        self.schema_class = schema_class  # decodes the spilled records
        self.max_records = max_records
        self.spill_dir = spill_dir  # None: the system temp directory
        self.window = window  # the window size, when records are sliding windows
        self.name = name
        self._memory: list[Record] = []
        self._parts: list[Path] = []
        self._tmp: tempfile.TemporaryDirectory[str] | None = None
        self._size = 0

    def add(self, record: Record) -> None:
        self._memory.append(record)
        if len(self._memory) >= self.max_records:
            self._spill()
        self._size += 1

    def __iter__(self) -> Iterator[Record]:
        logs: deque[BaseSchema] = deque(maxlen=self.window)
        for path in self._parts:
            for blob in pq.read_table(path).column("record").to_pylist():
                if self.window is not None:
                    logs.append(self._decode(blob))
                    if len(logs) == self.window:
                        self._size -= self.window
                        yield list(logs)
                elif isinstance(blob, list):
                    self._size -= len(blob)
                    yield [self._decode(b) for b in blob]
                else:
                    self._size -= 1
                    yield self._decode(blob)
        for record in self._memory:
            self._size -= 1
            yield record
        self.clear()

    def __len__(self) -> int:
        return self._size

    def clear(self) -> None:
        """Drop every record and remove the spill directory."""
        self._memory = []
        self._parts = []
        if self._tmp is not None:
            try:
                self._tmp.cleanup()
            except OSError as e:
                logger.warning(f"{self.name}: could not remove {self._tmp.name} ({e}); delete it by hand.")
            self._tmp = None
        self._size = 0

    def _spill(self) -> None:
        """Write the in-memory records as the next part file."""
        if self._tmp is None:
            if self.spill_dir is not None:
                Path(self.spill_dir).mkdir(parents=True, exist_ok=True)
            self._tmp = tempfile.TemporaryDirectory(prefix="detectmate-train-", dir=self.spill_dir)
            logger.warning(
                f"{self.name}: more than {self.max_records} configure records are kept to be read "
                f"again later, so they now go to disk in {self._tmp.name} until then. To avoid this, "
                "lower data_use_configure; to change it, set train_buffer_max_records or train_buffer_dir."
            )
        path = Path(self._tmp.name) / f"part-{len(self._parts):05d}.parquet"
        pq.write_table(pa.table({"record": self._encode()}), path, compression="zstd")
        self._parts.append(path)  # only once the part is complete
        self._memory = []

    def _encode(self) -> pa.Array | pa.ChunkedArray:
        if self.window is not None:
            windows = cast(list[list[BaseSchema]], self._memory)
            # The first part holds the whole first window, then each window adds its last log.
            logs = (windows[0][:-1] if not self._parts else []) + [w[-1] for w in windows]
            return pa.array([log.serialize() for log in logs], type=pa.large_binary())
        is_batch = isinstance(self._memory[0], list)
        return pa.array(
            [_serialize_old(r) for r in self._memory],
            type=pa.list_(pa.large_binary()) if is_batch else pa.large_binary(),
        )

    def _decode(self, blob: bytes) -> BaseSchema:
        record = self.schema_class()
        record.deserialize(blob)
        return record
