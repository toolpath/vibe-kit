import hashlib
import math

import pytest

from camkit import _json
from camkit._json import DecodeError


def test_bool_is_not_an_integer_or_number() -> None:
    assert _json.integer(3, "$.n") == 3
    with pytest.raises(DecodeError, match=r"\$\.n: expected an integer"):
        _json.integer(True, "$.n")
    with pytest.raises(DecodeError, match="expected a number"):
        _json.number(False, "$.n")
    assert _json.number(2, "$.n") == 2.0
    assert isinstance(_json.number(2, "$.n"), float)


def test_nonfinite_numbers_are_refused() -> None:
    for bad in (math.nan, math.inf, -math.inf):
        with pytest.raises(DecodeError, match="a finite number"):
            _json.number(bad, "$.x")
        with pytest.raises(DecodeError, match="a finite number"):
            _json.to_json_value(bad)
        with pytest.raises(DecodeError):
            _json.canonical_json({"x": bad})


def test_loads_refuses_nan_and_infinity() -> None:
    for text in ("NaN", "Infinity", "-Infinity", '{"a": [1, NaN]}'):
        with pytest.raises(DecodeError, match="finite numbers"):
            _json.loads(text)
    assert _json.loads('{"a": [1, 2.5, null]}') == {"a": [1, 2.5, None]}
    with pytest.raises(DecodeError, match="valid JSON"):
        _json.loads("{nope")


@pytest.mark.parametrize(
    "data",
    [b'{"a": "\xff\xfe"}', b"[" * 100_000 + b"]" * 100_000],
    ids=["invalid-utf8", "deep-nesting"],
)
def test_loads_turns_unreadable_bytes_into_a_decode_error(data: bytes) -> None:
    # A stale discovery record whose port answers junk must be skipped, not crash.
    with pytest.raises(DecodeError, match="valid JSON"):
        _json.loads(data)


def test_scalar_helpers_name_the_field() -> None:
    assert _json.string("a", "$.s") == "a"
    assert _json.boolean(True, "$.b") is True
    with pytest.raises(DecodeError, match=r"\$\.s: expected a string"):
        _json.string(1, "$.s")
    with pytest.raises(DecodeError, match="expected a boolean"):
        _json.boolean(1, "$.b")
    with pytest.raises(DecodeError, match="expected an object"):
        _json.obj([], "$")
    with pytest.raises(DecodeError, match="expected an array"):
        _json.arr({}, "$")


def test_decode_error_has_stable_code_and_path() -> None:
    with pytest.raises(DecodeError) as e:
        _json.integer("x", "data.features[3].diameter")
    assert e.value.code == "decode_failed"
    assert e.value.path == "data.features[3].diameter"


def test_field_opt_and_items() -> None:
    d = _json.obj({"a": 1, "b": None}, "$")
    assert _json.field(d, "a", "$", _json.integer) == 1
    with pytest.raises(DecodeError, match=r"\$\.missing: expected a value"):
        _json.field(d, "missing", "$", _json.integer)
    assert _json.opt(d, "b", "$", _json.integer) is None
    assert _json.opt(d, "absent", "$", _json.integer) is None
    assert _json.opt(d, "a", "$", _json.integer) == 1
    assert _json.items([1, 2, 3], "$.xs", _json.integer) == (1, 2, 3)
    with pytest.raises(DecodeError, match=r"\$\.xs\[1\]: expected an integer"):
        _json.items([1, "2"], "$.xs", _json.integer)


def test_to_json_value_requires_string_keys_and_plain_data() -> None:
    assert _json.to_json_value((1, (2, 3))) == [1, [2, 3]]
    with pytest.raises(DecodeError, match="string keys"):
        _json.to_json_value({1: "a"})
    with pytest.raises(DecodeError, match=r"\$\.x: expected JSON data"):
        _json.to_json_value({"x": object()})


def test_canonical_json_sorts_keys_but_keeps_array_order() -> None:
    assert _json.canonical_json({"b": 1, "a": [3, 1, 2]}) == b'{"a":[3,1,2],"b":1}'
    nested = {"z": {"b": 1, "a": 2}, "y": [{"d": 1, "c": 2}]}
    assert _json.canonical_json(nested) == b'{"y":[{"c":2,"d":1}],"z":{"a":2,"b":1}}'
    assert _json.canonical_json([2, 1]) != _json.canonical_json([1, 2])


def test_canonical_json_is_compact_and_ascii() -> None:
    # Non-ASCII text is \u-escaped, so the bytes do not depend on a locale.
    assert _json.canonical_json({"k": "é"}) == b'{"k":"\\u00e9"}'
    assert _json.canonical_json([True, None, 1.5]) == b"[true,null,1.5]"


def test_fingerprint_is_stable_and_order_sensitive_for_arrays() -> None:
    a = {"x": 1, "y": [1, 2]}
    b = {"y": [1, 2], "x": 1}
    assert _json.fingerprint(a) == _json.fingerprint(b)
    assert _json.fingerprint(a) == hashlib.sha256(b'{"x":1,"y":[1,2]}').hexdigest()
    assert _json.fingerprint({"x": 1, "y": [2, 1]}) != _json.fingerprint(a)
    assert _json.fingerprint({"x": 1.0}) != _json.fingerprint({"x": 2.0})
    assert len(_json.fingerprint(a)) == 64


def test_sha256_hex() -> None:
    assert _json.sha256_hex(b"") == hashlib.sha256(b"").hexdigest()
