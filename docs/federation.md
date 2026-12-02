# Federation [[Code](https://github.com/ait-detectmate/DetectMateLibrary/blob/main/src/detectmatelibrary/common/_core_op/_fed_component.py)]

This section explains how to use the federation setup. For a component to support federation, it must implement the following methods:

```python title="Federation methods"
def to_binary(self) -> bytes | None:
    """(Federation only) Serialize to bytes for federation operations."""

def from_binary(self, binary: bytes) -> object:
    """Build a new component from the received state."""

def aggregate_strategy(self, components: set["FedOperations"]) -> None:
    """(Federation only) Define how to aggregate a set of federated components."""

def finalize_federation(self) -> None:
    """Finish the federation round."""
```

Tracker detectors inherit federation from `base_detectors.TrackerDetector`.
They merge the event and variable trackers already in memory. Binary transfers
use the ZIP snapshot format from `export_state()`. Receivers can also import
older federation payloads supported by their installed Polars version.
Tracker state is available for federation by default. Existing configurations
can still include `allow_fed`. [Persistency](auxiliar/persistency.md#merging-tracker-state)

The Bigram Frequency detector is also a tracker detector, but it disables the binary transfer: its `to_binary()` returns empty bytes. It therefore supports **Combine first** only, not **Stack later**.

`from_binary` rebuilds the detector as `type(self)(name=..., config=...)`, so a `TrackerDetector` subclass must be constructible from its name and config alone; give any other constructor argument a default.

There are two main ways to use federation:

- **Combine first**: This can only be used when all components run locally. The main idea is to simplify the process by allowing components to share memory.
- **Stack later**: A more standard federated approach where the "weights" or state of each component are combined at the end.

## Example class

For all the examples below, we will use this code:

```python title="Component with federation implemented"
--8<-- "docs/examples/others/federation.py:example_1"
```

## Combine first

The diagram below shows the workflow:

![combine](img/fed_combine_first.svg)

Example 1:

```python title="Combine first example"
--8<-- "docs/examples/others/federation.py:example_2"
```

Example 2:

```python title="Combine first example"
--8<-- "docs/examples/others/federation.py:example_3"
```

## Stack later

The diagram below shows the workflow:

![stack](img/fed_stack_later.svg)

Example 1:

```python title="Stack later example"
--8<-- "docs/examples/others/federation.py:example_4"
```

Example 2:

```python title="Stack later example"
--8<-- "docs/examples/others/federation.py:example_5"
```
