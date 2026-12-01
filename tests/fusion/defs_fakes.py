"""A small fake of Fusion's API definition files (``defs/adsk/*.py``), in
the generated shape the real ones have, and of the add-in's ``kit_helpers.py``."""

from __future__ import annotations

from pathlib import Path

INIT = '''
def doEvents():
    """Process any pending system events or messages."""
    pass
'''
CORE = '''
from __future__ import annotations
from collections.abc import Iterator

class Base():
    """The base class of all API objects."""
    def __init__(self):
        pass
    @staticmethod
    def cast(arg) -> Base:
        return Base()
    @property
    def objectType(self) -> str:
        """The object's type name."""
        return str()

class Application(Base):
    """The top-level object of the Fusion API."""
    @staticmethod
    def get() -> Application:
        """Access to the root Application object."""
        return Application()
    @property
    def activeDocument(self) -> Document:
        """The active document."""
        return Document()
    @property
    def userInterface(self) -> UserInterface:
        return UserInterface()

class Document(Base):
    @property
    def name(self) -> str:
        """The document name."""
        return str()
    @property
    def isModified(self) -> bool:
        return bool()

class UserInterface(Base):
    def messageBox(self, text: str) -> int:
        """Shows a modal message box."""
        return int()
    def terminateActiveCommand(self) -> bool:
        return bool()

class Appearances(Base):
    @property
    def count(self) -> int:
        return int()
    def item(self, index: int) -> Appearance:
        return Appearance()

class Appearance(Base):
    @property
    def name(self) -> str:
        return str()
    def deleteMe(self) -> bool:
        return bool()

class ObjectCollection(Base):
    @staticmethod
    def create() -> ObjectCollection:
        return ObjectCollection()
    def add(self, item: Base) -> bool:
        return bool()
    def __iter__(self) -> Iterator[Base]:
        return None
'''
CAM = '''
from __future__ import annotations
from collections.abc import Iterator
from . import core

class CAM(core.Base):
    """The Manufacture product of a document."""
    @property
    def setups(self) -> Setups:
        """All setups."""
        return Setups()
    @property
    def allOperations(self) -> core.ObjectCollection:
        return core.ObjectCollection()
    def generateToolpath(self, operations: core.Base) -> GenerateToolpathFuture:
        """Generate toolpaths for operations."""
        return GenerateToolpathFuture()
    def generateAllToolpaths(self, skipValid: bool) -> GenerateToolpathFuture:
        return GenerateToolpathFuture()

class CAMManager(core.Base):
    @staticmethod
    def get() -> CAMManager:
        """Access to the root CAMManager object."""
        return CAMManager()
    @property
    def libraryManager(self) -> CAMLibraryManager:
        return CAMLibraryManager()

class CAMLibraryManager(core.Base):
    @property
    def toolLibraries(self) -> ToolLibraries:
        return ToolLibraries()
    @property
    def machineLibrary(self) -> MachineLibrary:
        return MachineLibrary()

class MachineLibrary(core.Base):
    def createQuery(self, location: int) -> MachineQuery:
        return MachineQuery()
    def childAssetURLs(self, url: core.Base) -> list[core.Base]:
        return [core.Base()]

class MachineQuery(core.Base):
    def execute(self) -> list[core.Base]:
        return [core.Base()]

class ToolLibraries(core.Base):
    pass

class ToolLibrary(core.Base):
    @staticmethod
    def createFromJson(json: str) -> ToolLibrary:
        return ToolLibrary()

class Setups(core.Base):
    def __iter__(self) -> Iterator[Setup]:
        return None
    def item(self, index: int) -> Setup:
        return Setup()

class OperationBase(core.Base):
    @property
    def name(self) -> str:
        """The name."""
        return str()
    @name.setter
    def name(self, value: str):
        pass
    @property
    def operationId(self) -> int:
        """The operation id."""
        return int()
    @property
    def isSuppressed(self) -> bool:
        return bool()
    @isSuppressed.setter
    def isSuppressed(self, value: bool):
        pass
    def deleteMe(self) -> bool:
        return bool()

class Setup(OperationBase):
    @property
    def operations(self) -> Operations:
        return Operations()
    def createNewPocketRecognitionSelection(self) -> core.Base:
        return core.Base()

class Operation(OperationBase):
    @property
    def isGenerating(self) -> bool:
        return bool()
    @property
    def strategy(self) -> str:
        return str()
    @property
    def messageLog(self) -> str:
        return str()

class Operations(core.Base):
    pass

class GenerateToolpathFuture(core.Base):
    @property
    def isGenerationCompleted(self) -> bool:
        """Returns true if all operations are generated."""
        return bool()

class CAMTemplate(core.Base):
    @staticmethod
    def createFromFile(path: str) -> CAMTemplate:
        return CAMTemplate()

class OperationStates():
    """Operation states."""
    def __init__(self):
        pass
    IsValidOperationState = 0
    IsInvalidOperationState = 1
'''
FUSION = """
from __future__ import annotations
from collections.abc import Iterator
from . import core

class Design(core.Base):
    @property
    def rootComponent(self) -> Component:
        return Component()
    @property
    def appearances(self) -> core.Appearances:
        return core.Appearances()
    @property
    def pmiSettings(self) -> core.Base:
        return core.Base()

class Component(core.Base):
    @property
    def sketches(self) -> Sketches:
        return Sketches()
    @property
    def bRepBodies(self) -> BRepBodies:
        return BRepBodies()

class Sketches(core.Base):
    def add(self, planarEntity: core.Base) -> Sketch:
        return Sketch()

class Sketch(core.Base):
    def deleteMe(self) -> bool:
        return bool()

class BRepBodies(core.Base):
    def item(self, index: int) -> BRepBody:
        return BRepBody()

class BRepBody(core.Base):
    def deleteMe(self) -> bool:
        return bool()

class DXFSketchExportOptions(core.Base):
    @property
    def units(self) -> int:
        return int()
"""


def write_defs(root: Path) -> Path:
    """Write the fake definitions under ``root`` and return the folder."""
    folder = root / "defs" / "adsk"
    folder.mkdir(parents=True, exist_ok=True)
    for name, text in (
        ("__init__", INIT),
        ("core", CORE),
        ("cam", CAM),
        ("fusion", FUSION),
    ):
        (folder / f"{name}.py").write_text(text.lstrip(), encoding="utf-8")
    return folder


HELPERS = '''
from __future__ import annotations
from collections.abc import Sequence
import adsk.cam


class Kit:
    """Helpers for Fusion code run through ``kit_python``."""

    def remaining(self) -> float:
        """Seconds left before this call's ``timeout_s`` stops it."""
        return 0.0

    def pump(self, timeout_s: float = 0.1) -> None:
        """Let Fusion process pending UI and background events."""

    def wait(
        self, future: adsk.cam.GenerateToolpathFuture, timeout_s: float | None = None
    ) -> dict[str, object]:
        """Wait on ``future.isGenerationCompleted`` for a toolpath generation
        started with ``cam.generateToolpath(...)``."""
        return {}

    def generate(
        self,
        operations: Sequence[adsk.cam.Operation] | adsk.cam.Setup | None = None,
        timeout_s: float | None = None,
    ) -> dict[str, object]:
        """Generate toolpaths one operation at a time and judge each."""
        return {}

    def status(self, op: adsk.cam.Operation) -> dict[str, object]:
        """One operation's toolpath verdict without generating."""
        return {}

    def mm(self, cm: float) -> float:
        """Centimetres to millimetres."""
        return cm * 10.0

    def _private(self) -> None:
        pass
'''


def write_helpers(root: Path) -> Path:
    """Write the fake ``kit_helpers.py`` under ``root`` and return its path."""
    path = root / "camkit_host" / "kit_helpers.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(HELPERS.lstrip(), encoding="utf-8")
    return path
