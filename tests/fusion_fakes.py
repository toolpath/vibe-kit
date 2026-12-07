"""Fakes the unit tests share: Fusion's API objects as far as `tp_import` and `loader` use them,
strict where the kit could misuse the API, and a transport that runs loader calls in place of
Fusion (`FakeFusion`). Nothing here calls Fusion."""

import ast
import os
import re
import sys
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import fusion_transport as ft  # noqa: E402
from tp_import import stated  # noqa: E402


class Attributes:
    """An entity's attributes, as Fusion's `attributes` collection answers them, holding the kit's
    `values` given; `refuse` makes `add` answer None, as Fusion does where it will not take one,
    or "raise", raise."""

    def __init__(self, refuse=None, **values):
        self.values = {(stated.ATTRIBUTES, k): v for k, v in values.items()}
        self.refuse = refuse

    def itemByName(self, group, name):
        value = self.values.get((group, name))
        return None if value is None else SimpleNamespace(
            value=value, deleteMe=lambda: self.values.pop((group, name), None) is not None)

    def add(self, group, name, value):
        if self.refuse == "raise":
            raise RuntimeError("3 : attributes are not supported")
        if self.refuse:
            return None
        self.values[(group, name)] = value
        return SimpleNamespace(value=value)


class Items(list):
    """A Fusion collection: a list that also answers `count` and `item`."""

    @property
    def count(self):
        return len(self)

    def item(self, i):
        return self[i]


class Value:
    """A parameter's value; `refuse` "raise" raises on every write, as Fusion does on a selection
    it will not take, "drop" keeps a selection empty."""

    def __init__(self, value, refuse=None):
        self._value, self.refuse = value, refuse

    @property
    def value(self):
        return self._value

    @value.setter
    def value(self, value):
        if self.refuse == "raise":
            raise RuntimeError("3 : the selection is not valid")
        self._value = [] if self.refuse == "drop" and isinstance(value, list) else value


class Parameter:
    def __init__(self, value=None, expression="", refuse=None):
        self.value = Value(value, refuse)
        self.expression = expression


class Operation:
    """An operation in `holder` (its setup's operations, or a folder's), marked as the kit's where
    `made`. `cam`, where given, says what Fusion refuses: the kit's mark (`refuse_marks`) and
    deletes (`refuse_deletes`)."""

    isProtected = isSuppressed = False

    def __init__(self, name, strategy="manual", made=False, holder=None, cam=None):
        self.name, self.strategy, self.holder, self.cam = name, strategy, holder, cam
        self.attributes = Attributes(refuse=bool(cam and cam.refuse_marks), **({stated.MADE: "import"} if made else {}))
        self.gone = False

    def deleteMe(self):
        if self.cam is not None and self.cam.refuse_deletes:
            return False
        if self.holder is not None:
            self.holder.remove(self)
        self.gone = True
        return True

    @property
    def parentSetup(self):
        return self.holder.setup


CALL = re.compile(r"^    loader\.(\w+)\((.*)\)$", re.M)


def loader_args(script):
    """The loader function a `fusion_run.loader_script` script calls, and its arguments."""
    name, args = CALL.search(script).groups()
    call = ast.parse(f"f({args})").body[0].value
    return name, [ast.literal_eval(a) for a in call.args], {k.arg: ast.literal_eval(k.value) for k in call.keywords}


class FakeFusion:
    """A transport that runs each loader call as `loader(name, args, kwargs)` would: it writes the
    call's result file, then answers with `outcome` (ok by default), or with the Outcome `loader` returns."""

    def __init__(self, loader=None, outcome=None):
        self.loader = loader or (lambda name, args, kwargs: None)
        self.outcome = outcome
        self.runs = []

    def run(self, script, read_only=False, document=None, timeout=ft.CALL_S):
        self.runs.append((script, read_only))
        answer = self.loader(*loader_args(script)) if CALL.search(script) else None
        return answer or self.outcome or ft.Outcome(True, "", "fake")

    def describe(self):
        return "fake: a test"
