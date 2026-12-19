"""JAX and Flax are heavy: only the deep learning detectors may load them."""
import subprocess
import sys

_SCRIPT = """
import sys
import detectmatelibrary.detectors
import detectmatelibrary.bases.base_detectors
from detectmatelibrary.helper.select_component import selectComponent

selectComponent(
    {"detectors": {"NewValueDetector": {"method_type": "new_value_detector", "auto_config": True}}},
    component_type="detectors",
)
print(sorted({m.split(".")[0] for m in sys.modules} & {"jax", "flax", "optax"}))
"""


def test_non_deep_learning_usage_does_not_load_jax_or_flax() -> None:
    result = subprocess.run(  # nosec B603
        [sys.executable, "-c", _SCRIPT], capture_output=True, text=True, check=True
    )
    assert result.stdout.strip() == "[]"
