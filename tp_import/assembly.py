"""The open document as the loader reads it: which design a part belongs to, whether the active
document changed under a call, a part named by its path from the root, and the capped picture
`loader.look` gives of it. No Fusion here: `loader` and `fusion` hand these the names, objects
and accessors they read from Fusion.

A part path names a body by the occurrences it is seen through, from the root:

    part      := segment ("/" segment)*
    segment   := an occurrence's or a body's name as Fusion shows it, without "/"

Every segment but the last is an occurrence, each a child of the one before (the first a child
of the root component). The last is an occurrence where one of that name is there, else a body
of the occurrence before it (of the root component where it is the only segment). A path ending
at an occurrence names that occurrence's one solid body, its child occurrences' included.
Spaces around a segment are dropped. `Bracket:1/Body1`, `Fixture:1/Jaw:2`, `Body1`.
"""

import re
from collections import deque

# What `look` lists at most, and how deep it follows occurrences.
MAX_NODES = 200
MAX_DEPTH = 6
MAX_BODIES = 200
MAX_HINTS = 50
# What an error lists at most of the parts to choose from.
MAX_CHOICES = 50
# Names `look` reports as hints, never as meaning: a body named for stock, an occurrence named
# for workholding or an operation ("Op1", "OP 2", not "Top").
STOCK_WORDS = ("stock",)
FIXTURE_PATTERNS = {"fixture": r"fixture", "vise": r"vise", "jaw": r"jaw", "op": r"(?<![a-z])op(?![a-z])"}
SEPARATOR = "/"


def foreign_design(part_name, active, native, linked):
    """Why the part named `part_name` cannot be programmed in the active document, or None. `active`
    and `native` are `(identity, name)` of the active document and of the document whose design
    the part's body or component belongs to; `linked` whether the part is seen through an
    occurrence (a proxy) or is itself an externally referenced occurrence."""
    if native[0] == active[0]:
        return None
    if linked:
        return (
            f"'{part_name}' is in the linked design '{native[1]}', not in '{active[1]}'. Copy it into this "
            "design first (loader.export_step and loader.load do not write into a linked design): pass "
            "local_copy=True to copy it into this design."
        )
    return (
        f"'{part_name}' is in the document '{native[1]}', not in the active document '{active[1]}'. "
        f"Make '{native[1]}' active yourself, or copy the part into '{active[1]}': the loader does not "
        "switch documents."
    )


def same_document(a, b):
    """Whether two document names are one document's, its version suffix (" v3") aside."""
    return re.sub(r" v\d+$", "", a or "") == re.sub(r" v\d+$", "", b or "")


def document_change(before, after):
    """What a result carries where the active document was `before` at a call's start and `after`
    at its end and they differ: `documentChanged` and an `error` that stops the agent. None
    where they are one document."""
    if same_document(before, after):
        return None
    return {
        "documentChanged": {"from": before, "to": after},
        "error": (
            f"The active document changed from '{before}' to '{after}' during this call. Stop: check "
            f"which document the work went into, and make '{before}' active again before going on."
        ),
    }


def in_scratch_document(original, scratch, work):
    """`work()`'s value, done while the `scratch` document is open, and then whether `original` is
    the active document again: None, or why not in words, for the result's `error`. Closing
    `scratch` unsaved and activating `original` are each tried whatever went before, so a failed
    close still makes `original` active again. A failure of `work` or of the close is raised
    after both, with a failed activation said in it too."""
    name = original.name
    value, failure, error = None, None, None
    try:
        value = work()
    except Exception as e:
        failure = e
    try:
        scratch.close(False)
    except Exception as e:
        failure = failure or e
    try:
        original.activate()
    except Exception as e:
        error = f"Fusion did not make '{name}' active again ({e}). Make it active before going on."
    if failure is not None:
        if error:
            raise RuntimeError(f"{failure} {error}") from failure
        raise failure
    return value, error


def parse_part(text):
    """The segments of a part path (module docstring). Raises ValueError for an empty path or
    segment."""
    segments = [s.strip() for s in (text or "").split(SEPARATOR)]
    if not any(segments):
        raise ValueError("the part path is empty: name an occurrence path from the root, then a body, "
                         "as 'Occurrence:1/Body1'")
    if not all(segments):
        raise ValueError(f"the part path {text!r} has an empty segment: separate names with one '/'")
    return segments


def resolve_part(segments, root, children, bodies):
    """The solid body a part path's `segments` name, from `root`. `children(node)` are a node's
    child occurrences, `bodies(node, deep)` its solid bodies, with `deep` those of its child
    occurrences too; each has a `name`. Raises ValueError saying what is there instead."""
    node, path = root, []
    for i, segment in enumerate(segments):
        last = i == len(segments) - 1
        child = next((c for c in children(node) if c.name == segment), None)
        if child is not None:
            node = child
            path.append(segment)
            continue
        where = SEPARATOR.join(path) or "the root"
        if last:
            found = [b for b in bodies(node, False) if b.name == segment]
            if len(found) == 1:
                return found[0]
            if found:
                raise ValueError(f"{where} holds {len(found)} solid bodies named '{segment}': rename one")
        names = [c.name for c in children(node)] + ([b.name for b in bodies(node, False)] if last else [])
        raise ValueError(f"{where} holds no {'occurrence or solid body' if last else 'occurrence'} named "
                         f"'{segment}'; it holds: {', '.join(names[:MAX_CHOICES]) or 'nothing'}")
    solids = bodies(node, True)
    if len(solids) != 1:
        raise ValueError(f"{SEPARATOR.join(path)} holds {len(solids)} solid bodies: name one, as "
                         f"'{SEPARATOR.join(path)}/<body>' ({', '.join(b.name for b in solids[:MAX_CHOICES])})")
    return solids[0]


def find_occurrence(segments, root, children):
    """The occurrence a part path's `segments` name, every segment an occurrence, each a child of
    the one before; None where the path does not end at one."""
    node = root
    for segment in segments:
        node = next((c for c in children(node) if c.name == segment), None)
        if node is None:
            return None
    return node


def part_path(occurrence, body_name=None):
    """A part path from an occurrence (None for the root), and a body's name where it names a body
    seen through it. Built from the names up the occurrence's `assemblyContext` chain, never from
    Fusion's `fullPathName`, which joins them with "+" and so mangles a name holding one."""
    names = []
    while occurrence is not None:
        names.append(occurrence.name)
        occurrence = occurrence.assemblyContext
    return SEPARATOR.join(names[::-1] + ([body_name] if body_name else []))


def bare_value(expression):
    """A text parameter's expression without one pair of matching quotes around it ("'axesZX'")."""
    if expression and len(expression) >= 2 and expression[0] == expression[-1] and expression[0] in "'\"":
        return expression[1:-1]
    return expression


def mm_box(box):
    """A Fusion bounding box, in cm, as `{lower, upper}` in mm."""
    return {
        "lower": [round(c * 10, 4) for c in (box.minPoint.x, box.minPoint.y, box.minPoint.z)],
        "upper": [round(c * 10, 4) for c in (box.maxPoint.x, box.maxPoint.y, box.maxPoint.z)],
    }


def capped(items, limit):
    """The first `limit` of `items` (any iterable) and how many more there were."""
    kept, more = [], 0
    for item in items:
        if len(kept) < limit:
            kept.append(item)
        else:
            more += 1
    return kept, more


def occurrence_tree(roots, children, describe, max_nodes=MAX_NODES, max_depth=MAX_DEPTH):
    """Occurrences as nested dicts, breadth first from `roots`, so a large assembly shows every
    top-level occurrence before any deep one: `describe(occ)` of each, its `children` below it,
    at most `max_nodes` of them and `max_depth` levels. Returns the tree and how many were listed;
    a node whose children were left out says how many (`childrenNotListed`)."""
    tree = []
    queue = deque((occ, tree, 1) for occ in roots)
    listed = 0
    while queue:
        occ, siblings, depth = queue.popleft()
        if listed >= max_nodes:
            continue
        node = describe(occ)
        siblings.append(node)
        listed += 1
        below = list(children(occ))
        if not below:
            continue
        if depth >= max_depth:
            node["childrenNotListed"] = len(below)
            continue
        node["children"] = []
        queue.extend((c, node["children"], depth + 1) for c in below)
    return tree, listed


def named_hints(bodies, occurrences):
    """What names suggest, never what they mean: bodies whose name holds "stock", occurrences whose
    name holds "fixture", "vise", "jaw" or "op" (as a word's start, "Op1", not "Top"). `bodies`
    and `occurrences` are `(name, path)`; each hint names the word that matched."""
    hints = []
    for name, path in bodies:
        for word in STOCK_WORDS:
            if word in name.lower():
                hints.append({"kind": "stock", "body": path, "matched": word})
                break
    for name, path in occurrences:
        for word, pattern in FIXTURE_PATTERNS.items():
            if re.search(pattern, name.lower()):
                hints.append({"kind": "fixture", "occurrence": path, "matched": word})
                break
    kept, more = capped(hints, MAX_HINTS)
    return {"named": kept, "notListed": more}


def open_part_verdict(candidates):
    """What `loader.open_part` would pick, given the names of its candidates: the root's solid
    bodies and its occurrences that hold a part."""
    if len(candidates) == 1:
        return {"picks": candidates[0]}
    if not candidates:
        return {"picks": None, "why": "the root holds no solid body and no occurrence with one"}
    shown, more = capped(candidates, MAX_CHOICES)
    return {"picks": None, "why": f"the root holds {len(candidates)} candidates, and open_part takes only one: "
                                  + ", ".join(shown) + (f" and {more} more" if more else "")}
