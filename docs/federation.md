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

`CoreComponent.from_binary()` creates a component with the caller's configuration
and calls its `load_binary()` method. Call `load_binary()` directly to update an
existing component. For tracker detectors the created component has no `persist`
saver, so it never writes to the caller's `persist.path`. Loading keeps the
receiving detector's params: a remote that applies the central binary keeps its
own configuration.

`aggregate()` calls `aggregate_strategy()` with the caller and its federation
group, then returns the result of the caller's `to_binary()`. The aggregation
strategy defines how to merge state and which components receive the result.

There are two ways to form a federation group.

- **Combine first** joins local components in a shared group.
- **Stack later** collects components or serialized state at the component that will aggregate them.

For tracker snapshot and merge behavior, see [Tracker federation](auxiliar/persistency.md#tracker-federation).

## Example class

For all the examples below, we will use this code:

```python title="Component with federation implemented"
--8<-- "docs/examples/others/federation.py:example_1"
```

## Combine first

Join local components with `+`. Any member can call `aggregate()` to run the
aggregation strategy over the group.

Example 1:

```python title="Combine first example"
--8<-- "docs/examples/others/federation.py:example_2"
```

Example 2:

```python title="Combine first example"
--8<-- "docs/examples/others/federation.py:example_3"
```

## Stack later

Call `stack()` on the component that will aggregate the state. Pass compatible
components or the bytes returned by their `to_binary()` methods. For binary
inputs, `stack()` creates components with `from_binary()`.

`aggregate(unstack=True)` clears the caller's stack after aggregation. Remote
components can apply the returned binary state with `load_binary()`.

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
