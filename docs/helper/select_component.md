# Select Component [[Code](https://github.com/ait-detectmate/DetectMateLibrary/blob/main/src/detectmatelibrary/helper/select_component.py)]

Methods that make it easy to choose components solely through configuration settings.

```python title="Methods"
def selectComponent(
    config: CoreConfig | dict[str, Any],
    component_type: str,
    name: Optional[str] = None
) -> CoreComponent:
    """Select a single component"""


def selectComponents(
    configs: list[CoreConfig | dict[str, Any]],
    component_type: str,
    names: Optional[list[str | None]] = None
) -> list[CoreComponent]:
    """Select multiple components"""
```

## Usage

```python title="Example"
--8<-- "docs/examples/others/select_component.py:pickyou"
```

## Components with heavy dependencies

Some components are loaded lazily: `DeeplogDetector` and `LogBertDetector` (JAX/Flax),
`LogBatcherParser` and `AlertBERTAggregation`. `selectComponent` finds them by `method_type`
and imports their dependencies only when one of them is selected, so picking any other
component stays fast.

A new lazily exported component must be listed in its package's `LAZY_METHOD_TYPES`
(`method_type` → class name) so that `selectComponent` can find it.
