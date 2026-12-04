"""What the chat add-in needs from the kit, with no imports of the kit: the loader script and the
longest command limit. Re-exported by `fusion_run`; the add-in loads this one file by its path, so
Fusion's shared module table never holds the kit's packages."""

import os

HERE = os.path.dirname(os.path.abspath(__file__))
LOAD_S = 900  # a load's, the longest any command in `fusion_run` waits: a large plan takes minutes to import


def loader_script(expression: str) -> str:
    """The script that runs `loader.<expression>` in Fusion, this kit's `loader.py` read afresh:
    the one script every caller sends to run a loader step."""
    return (
        "import importlib.util\n\n"
        "def run(_context):\n"
        f"    spec = importlib.util.spec_from_file_location('loader', {os.path.join(HERE, 'loader.py')!r})\n"
        "    loader = importlib.util.module_from_spec(spec)\n"
        "    spec.loader.exec_module(loader)\n"
        f"    loader.{expression}\n"
    )
