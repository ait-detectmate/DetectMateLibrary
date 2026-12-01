# Federation [[Code](https://github.com/ait-detectmate/DetectMateLibrary/blob/main/src/detectmatelibrary/common/_core_op/_fed_component.py)]

This section explains how to use the federation setup. For a component to support federation, it must implement the following methods:

```python title="Federation methods"
def to_binary(self) -> bytes | None:
    """(Federation only) Serialize to bytes for federation operations."""

def load_binary(self, binary: bytes) -> None:
    """(Federation only) Deserialize from bytes and update instance for federation operations."""

def aggregate_strategy(self, components: set["FedOperations"]) -> None:
    """(Federation only) Define how to aggregate a set of federated components."""

def finalize_federation(self) -> None:
    """Release resources used during federation."""
```

The tracker detectors (subclasses of `base_detectors.TrackerDetector`: New Event, New Value, New Value Combo, Missing Value, Value Range, Charset, Event Sequence, SCVS and ECVC) implement all four in `TrackerDetector`, which is the reference implementation. Set `allow_fed: true` in their `params` to enable it.

The Bigram Frequency detector is also a tracker detector, but it disables the binary transfer: its `to_binary()` returns empty bytes. It therefore supports **Combine first** only, not **Stack later**.

The Missing Value detector transfers its learned values but not the last-seen and realert times it keeps with them: a detector rebuilt by `from_binary` checks a value only once it has seen that value itself.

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
