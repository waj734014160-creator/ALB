"""Control-facing namespace for controllers, valves, and damping policies."""

from ALB.contracts.optional import import_optional_module


_EXPORTS = {
    "ControllerBlock": ("ALB.control.blocks", "ControllerBlock"),
    "ValveBlock": ("ALB.control.blocks", "ValveBlock"),
    "ALBLQGController": ("ALB.control.lqg", "ALBLQGController"),
    "RCConfig": ("ALB.control.repetitive", "RCConfig"),
    "RepetitiveController": ("ALB.control.repetitive", "RepetitiveController"),
    "TSLti": ("ALB.control.state_space", "TSLti"),
    "TSDlti": ("ALB.control.state_space", "TSDlti"),
    "second_order_servovalve": ("ALB.control.valve", "second_order_servovalve"),
    "balanced_truncation": ("ALB.control.reduction_core", "balanced_truncation"),
    "modal_truncation_by_frequency": ("ALB.control.reduction_core", "modal_truncation_by_frequency"),
    "modal_truncation_by_damping": ("ALB.control.reduction_core", "modal_truncation_by_damping"),
    "modal_truncation_by_index": ("ALB.control.reduction_core", "modal_truncation_by_index"),
    "modal_truncation_by_dominance": ("ALB.control.reduction_core", "modal_truncation_by_dominance"),
    "conservative_modal_reduction": ("ALB.control.reduction", "conservative_modal_reduction"),
    "AdaptiveDampConfig": ("ALB.core.numerics.damping", "AdaptiveDampConfig"),
    "AdaptiveDampController": (
        "ALB.core.numerics.damping",
        "AdaptiveDampController",
    ),
}


def __getattr__(name):
    """Resolve strict control blocks and typed damping policies lazily."""

    if name not in _EXPORTS:
        raise AttributeError(f"module 'ALB.control' has no attribute '{name}'")
    module_name, attribute_name = _EXPORTS[name]
    module = import_optional_module("ALB.control", module_name, "control")
    return getattr(module, attribute_name)


__all__ = list(_EXPORTS)
