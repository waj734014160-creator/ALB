"""Read-only configuration descriptions for editors and engineering tools."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

from ._config_fields import BEARING_FIELD_GROUPS, SIMULATION_FIELD_GROUPS
from .config import SCHEMA_VERSION, _load_bearing_document, _read_json5
from .errors import ConfigurationError


def get_configuration_schema(
    kind: Literal["bearing", "simulation"],
) -> dict[str, Any]:
    """Return an independent JSON-compatible configuration field description.

    The result contains ``schema_version``, ``kind`` and named ``groups``.
    Each field describes its type, unit, applicability, default, choices and
    human-readable constraints. ``has_default`` distinguishes an unspecified
    default from an explicit null. Descriptions do not replace validation by
    the configuration constructors and builders. Mutating a returned object
    never changes the package's canonical field definitions.
    """
    if kind not in {"bearing", "simulation"}:
        raise ConfigurationError("configuration kind must be bearing or simulation")
    groups = BEARING_FIELD_GROUPS if kind == "bearing" else SIMULATION_FIELD_GROUPS
    surface = {
        group: {
            name: {
                "unit": field.unit,
                "description": field.description,
                "applicability": field.applicability,
                "has_default": field.has_default,
                "default": field.default if field.has_default else None,
                "default_description": field.default_description,
                "required": field.required,
                "choices": field.choices,
                "constraint": field.constraint,
                "value_type": field.value_type,
            }
            for name, field in fields.items()
        }
        for group, fields in groups.items()
    }
    return json.loads(json.dumps({
        "schema_version": SCHEMA_VERSION, "kind": kind, "groups": surface,
    }))  # type: ignore[no-any-return]


def read_configuration_document(path: str | Path) -> dict[str, Any]:
    """Read and expand a configuration without materializing numerical models.

    Parameters
    ----------
    path
        UTF-8 bearing or simulation JSON5 document. Includes use the existing
        containment, duplicate-key and cycle checks.

    Returns
    -------
    dict
        ``schema_version``, ``kind`` and the expanded requested ``spec``, plus
        absolute ``source`` and ``resource_root`` editor metadata. The two
        metadata keys must be removed when exporting a native ALB document.
        No rotor is constructed or retimed. Full semantic validation remains
        the responsibility of the corresponding configuration constructor.
    """
    source = Path(path).resolve()
    payload = _read_json5(source)
    kind = payload.get("kind")
    if kind == "bearing":
        _, spec = _load_bearing_document(
            source, root=source.parent, stack=(), included=set(), top_level=True,
        )
    elif kind == "simulation":
        from .simulation import _load_simulation_document

        spec = _load_simulation_document(
            source, root=source.parent, stack=(), included=set(), top_level=True,
        )
    else:
        raise ConfigurationError("top-level kind must be bearing or simulation")
    return {
        "schema_version": SCHEMA_VERSION, "kind": kind, "spec": spec,
        "source": str(source), "resource_root": str(source.parent),
    }


__all__ = ["get_configuration_schema", "read_configuration_document"]
