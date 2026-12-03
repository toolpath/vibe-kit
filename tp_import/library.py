"""A Fusion tool library as the loader reads it: found by name among the libraries Fusion shows,
counted, and matched to a plan's tools by GUID so a load makes the library's own tools. No Fusion
here: `loader.read_library` and `loader.load` hand these what they read.

A library file is what `ToolLibrary.toJson()` writes: `{"data": [tool, ...], "version": n}`, each
tool with its `guid`, `type`, `description` and `post-process.number`. A plan's tools are plan.json's
`tools`, by the tool key the CAM export uses too, each with its `source` (`{"kind": "fusion",
"guid": ...}` for a library tool, `{"kind": "synthesized"}` for one the Engine made).
"""

import re

# How many library addresses an error lists at most.
MAX_CHOICES = 50


def leaf_name(name):
    """A library's name as matched: its file suffix dropped, case and spacing ignored."""
    return " ".join(re.sub(r"\.json$", "", name.strip(), flags=re.I).lower().split())


def find_libraries(name, entries):
    """The addresses among `entries`, `(url, leaf name)`, of the libraries `name` means: those of
    exactly that name where there are any, else those whose name holds it. Each address once, first
    seen first: Fusion shows some libraries under more than one location."""
    wanted = leaf_name(name)
    exact = [url for url, leaf in entries if leaf_name(leaf) == wanted]
    return list(dict.fromkeys(exact or [url for url, leaf in entries if wanted in leaf_name(leaf)]))


def library_summary(library):
    """A library's tool count, and its tools by type."""
    tools = library.get("data") or []
    kinds = {}
    for tool in tools:
        kinds[tool.get("type")] = kinds.get(tool.get("type"), 0) + 1
    return {"tools": len(tools), "kinds": dict(sorted(kinds.items(), key=lambda k: (-k[1], str(k[0]))))}


def library_tools(plan_tools, library):
    """The `library_tools` `fusion.populate` takes, `{tool key: the library's tool JSON}`, for each
    of a plan's tools whose source GUID the library holds; and what came of it, `{matched,
    rebuilt}`: how many matched, and the names of the plan's tools made from their geometry as
    without a library."""
    by_guid = {str(t["guid"]).lower(): t for t in library.get("data") or [] if t.get("guid")}
    found, rebuilt = {}, []
    for key, tool in plan_tools.items():
        guid = str((tool.get("source") or {}).get("guid") or "").lower()
        if guid in by_guid:
            found[key] = by_guid[guid]
        else:
            rebuilt.append(((tool.get("assembly") or {}).get("tool") or {}).get("name") or key)
    return found, {"matched": len(found), "rebuilt": rebuilt}
