from detectmatelibrary.common.core import CoreConfig, CoreComponent
from detectmatelibrary import detectors, parsers, alert_aggregation
from detectmatelibrary.schemas import BaseSchema

from types import ModuleType
from typing import Optional, Any, Iterator

ComponentClass = type[CoreComponent[BaseSchema, BaseSchema]]

# --------------------- Auxiliar
__types = {
    "parsers": parsers,
    "detectors": detectors,
    "alert_aggregators": alert_aggregation
}


def _find_lazy_component(method_type: str, module: ModuleType) -> Optional[ComponentClass]:
    """Import a lazily exported component (e.g. JAX based) only when it is the
    one requested."""
    class_name = module.LAZY_METHOD_TYPES.get(method_type)
    return None if class_name is None else getattr(module, class_name)


def _default_instances(module: ModuleType) -> Iterator[tuple[str, Any]]:
    """Yield a default instance of every eager export.

    Lazy components are skipped: once imported they show up in
    ``dir()``, but some cannot be built with default arguments.
    """
    lazy_components = set(module.LAZY_METHOD_TYPES.values())
    for attr in (attr for attr in dir(module) if attr not in lazy_components):
        try:
            yield attr, getattr(module, attr)()
        except TypeError:
            continue


def _find_eager_component(method_type: str, module: ModuleType) -> Optional[ComponentClass]:
    config = next((
        obj for _, obj in _default_instances(module)
        if isinstance(obj, CoreConfig) and obj.method_type == method_type
    ), None)
    if config is None:
        return None

    for attr, obj in _default_instances(module):
        if isinstance(obj, CoreComponent) and type(obj.config) is type(config):
            return getattr(module, attr)  # type: ignore[no-any-return]
    return None


def _find_component_from_type(method_type: str, component_type: str) -> Optional[ComponentClass]:
    module = __types[component_type]
    return _find_lazy_component(method_type, module) or _find_eager_component(method_type, module)


# --------------------------------- Main methods
def selectComponent(
    config: CoreConfig | dict[str, Any], component_type: str, name: Optional[str] = None
) -> CoreComponent:
    """Component, I pick you!!!

    If name=None, it will check in the config
    """

    if isinstance(config, CoreConfig):
        method_type = config.method_type
        name = name if name is not None else "pickedComponent"

    else:
        if name is None:
            name = list(config[component_type].keys())[0]

        method_type = config[component_type][name]["method_type"]

    component = _find_component_from_type(method_type, component_type=component_type)
    if component is None:
        raise ValueError(f"Unknown method type {method_type!r} for {component_type}.")

    return component(config=config)


def selectComponents(
    configs: list[CoreConfig | dict[str, Any]],
    component_type: str,
    names: Optional[list[str | None]] = None
) -> list[CoreComponent]:

    if names is None:
        names = [None for _ in configs]

    return [
        selectComponent(config=config, component_type=component_type, name=name)
        for config, name in zip(configs, names)
    ]
