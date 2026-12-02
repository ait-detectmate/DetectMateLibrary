# Federation [[Code](https://github.com/ait-detectmate/DetectMateLibrary/blob/main/src/detectmatelibrary/common/_core_op/_fed_component.py)]

Components with federated state implement these hooks.

```python title="Federation methods"
def to_binary(self) -> bytes | None:
    """Serialize the component's state."""

def load_binary(self, binary: bytes) -> None:
    """Restore the received state into this component."""

def aggregate_strategy(self, components: set["FedOperations"]) -> None:
    """Aggregate the models of the supplied components."""
```

`CoreComponent.from_binary()` creates a new component and then calls its
`load_binary()` method. The factory supplies `name` and `config` to detector
constructors. Call `load_binary()` directly to update an existing detector.

All tracker detectors inherit the federation hooks from
`base_detectors.TrackerDetector`. They merge the event and variable trackers
already in memory and transfer ZIP snapshots from `export_state()`.
[Persistency](auxiliar/persistency.md#merging-tracker-state)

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
