"""Validate untyped JSON once at a boundary, and produce canonical JSON.

Wire data enters as ``object`` and leaves these helpers typed. ``path`` names the
field in errors, e.g. ``data.features[3].diameter``.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable, Mapping, Sequence

from camkit.errors import CamKitError

type JSONValue = (
    bool | int | float | str | list[JSONValue] | dict[str, JSONValue] | None
)


class DecodeError(CamKitError):
    """A payload did not have the expected shape."""

    def __init__(self, path: str, expected: str) -> None:
        super().__init__("decode_failed", f"{path}: expected {expected}")
        self.path = path


def obj(value: object, path: str) -> Mapping[str, object]:
    if not isinstance(value, dict):
        raise DecodeError(path, "an object")
    return {str(k): v for k, v in value.items()}


def arr(value: object, path: str) -> Sequence[object]:
    if not isinstance(value, list):
        raise DecodeError(path, "an array")
    return list(value)


def string(value: object, path: str) -> str:
    if not isinstance(value, str):
        raise DecodeError(path, "a string")
    return value


def integer(value: object, path: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise DecodeError(path, "an integer")
    return value


def number(value: object, path: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise DecodeError(path, "a number")
    f = float(value)
    if not math.isfinite(f):
        raise DecodeError(path, "a finite number")
    return f


def boolean(value: object, path: str) -> bool:
    if not isinstance(value, bool):
        raise DecodeError(path, "a boolean")
    return value


def field[T](
    d: Mapping[str, object], key: str, path: str, conv: Callable[[object, str], T]
) -> T:
    """Required field."""
    if key not in d:
        raise DecodeError(f"{path}.{key}", "a value (missing)")
    return conv(d[key], f"{path}.{key}")


def opt[T](
    d: Mapping[str, object], key: str, path: str, conv: Callable[[object, str], T]
) -> T | None:
    """Optional field: absent or null gives None."""
    v = d.get(key)
    return None if v is None else conv(v, f"{path}.{key}")


def items[T](
    value: object, path: str, conv: Callable[[object, str], T]
) -> tuple[T, ...]:
    return tuple(conv(v, f"{path}[{i}]") for i, v in enumerate(arr(value, path)))


def to_json_value(value: object, path: str = "$") -> JSONValue:
    """Check that ``value`` is plain JSON data (finite numbers, string keys)."""
    if value is None or isinstance(value, bool | str):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise DecodeError(path, "a finite number")
        return value
    if isinstance(value, list | tuple):
        return [to_json_value(v, f"{path}[{i}]") for i, v in enumerate(value)]
    if isinstance(value, dict):
        out: dict[str, JSONValue] = {}
        for k, v in value.items():
            if not isinstance(k, str):
                raise DecodeError(path, "string keys")
            out[k] = to_json_value(v, f"{path}.{k}")
        return out
    raise DecodeError(path, "JSON data")


def canonical_json(value: object) -> bytes:
    """Deterministic JSON: sorted object keys, array order kept, no NaN."""
    return json.dumps(
        to_json_value(value), sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def fingerprint(value: object) -> str:
    """SHA-256 of the canonical JSON of ``value``."""
    return sha256_hex(canonical_json(value))


def loads(text: str | bytes, path: str = "$") -> JSONValue:
    """Parse JSON, refusing NaN and Infinity."""

    def bad_constant(name: str) -> float:
        raise DecodeError(path, f"finite numbers (got {name})")

    try:
        return to_json_value(json.loads(text, parse_constant=bad_constant), path)
    except json.JSONDecodeError as e:
        raise DecodeError(path, f"valid JSON ({e.msg})") from e
    except (ValueError, RecursionError) as e:  # invalid UTF-8, deep nesting
        raise DecodeError(path, f"valid JSON ({type(e).__name__})") from e
