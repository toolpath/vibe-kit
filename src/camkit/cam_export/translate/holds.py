"""3+2 holds: several export setups in one Fusion setup.

A hold names the plan setups (milling setups, by index from 0) one Fusion setup
holds, and the way that setup faces (its Z), or None for its first member's.
Each member's operations are built in a tool orientation of the member's own
WCS where that is not the Fusion setup's frame, their heights WCS z there.

Ported from vibe-kit (``tp_import/plan.py``: ``check_holds``, ``hold_frame``,
``fusion_setups``), typed.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from camkit.errors import InvalidInput
from camkit.geometry import Frame, Vec3

from .passes import direction_name, same_axis

UNIT_TOL = 1e-6
"""How far a hold's direction may stray from unit length."""
ORIGIN_TOL_MM = 1e-6
"""How far apart two origins may stand and be one point."""
HOLD_MARK = "3+2"
"""What marks a Fusion setup holding several tool orientations."""


@dataclass(frozen=True, slots=True)
class Hold:
    """The plan setups one Fusion setup holds (consecutive, ascending), and its
    Z (part coordinates), or None for its first setup's."""

    setups: tuple[int, ...]
    direction: Vec3 | None = None


@dataclass(frozen=True, slots=True)
class FusionSetupGroup:
    """One Fusion milling setup: the plan setups it holds, in order; the index
    of their hold or None; its name and WCS where a hold makes them (None: its
    one member's own); and the members whose operations need a tool
    orientation of their own WCS."""

    members: tuple[int, ...]
    hold: int | None
    name: str | None
    wcs: Frame | None
    oriented: tuple[int, ...]


def check_holds(holds: Sequence[Hold], setups: Sequence[Frame]) -> None:
    """Refuse holds that name a setup the plan has not, or one setup twice,
    whose setups are not consecutive and ascending, or whose direction is not
    of unit length (``hold_invalid``). ``setups`` are the plan setups' WCS, by
    index.

    tp-rs plans each setup on the stock the setups before it leave, so a hold
    keeps the plan's order: (1, 2, 3) is one, (3, 1) or (0, 3) is not."""
    held: dict[int, int] = {}
    for k, hold in enumerate(holds):
        if not hold.setups:
            raise InvalidInput("hold_invalid", f"hold {k} names no setups")
        for i in hold.setups:
            if not 0 <= i < len(setups):
                raise InvalidInput(
                    "hold_invalid",
                    f"hold {k} names setup {i}, and the plan has setups 0 to "
                    f"{len(setups) - 1}",
                )
            if i in held:
                raise InvalidInput(
                    "hold_invalid", f"setup {i} is in hold {held[i]} and in hold {k}"
                )
            held[i] = k
        first = hold.setups[0]
        if hold.setups != tuple(range(first, first + len(hold.setups))):
            raise InvalidInput(
                "hold_invalid",
                f"hold {k} names setups {list(hold.setups)}; a hold takes "
                "consecutive plan setups in ascending order (as tp-rs planned "
                "their stock), for example "
                f"{list(range(first, first + len(hold.setups)))}",
            )
        d = hold.direction
        if d is not None and abs(d.length() - 1) > UNIT_TOL:
            raise InvalidInput(
                "hold_invalid", f"hold {k}'s direction {d} is not of unit length"
            )


def hold_frame(hold: Hold, setups: Sequence[Frame]) -> Frame:
    """The WCS of a hold's Fusion setup: its Z the hold's direction, or its
    first setup's; its X that of a setup along that Z, or else the world axis
    least along it made square to it; its origin its first setup's."""
    wcss = [setups[i] for i in hold.setups]
    z = hold.direction or wcss[0].z_axis
    along = next((w for w in wcss if same_axis(w.z_axis, z)), None)
    if along is not None:
        return Frame(wcss[0].origin, along.x_axis, along.z_axis)
    zs = z.as_tuple()
    k = min(range(3), key=lambda i: abs(zs[i]))
    x = Vec3(*((1.0 if i == k else 0.0) - zs[k] * zs[i] for i in range(3)))
    return Frame(wcss[0].origin, x.normalized(), z.normalized())


def same_frame(a: Frame, b: Frame) -> bool:
    """Whether two WCS are one: one origin, Z and X."""
    return (
        same_axis(a.z_axis, b.z_axis)
        and same_axis(a.x_axis, b.x_axis)
        and a.origin.distance_to(b.origin) <= ORIGIN_TOL_MM
    )


def fusion_setups(
    setups: Sequence[Frame], holds: Sequence[Hold] = ()
) -> tuple[FusionSetupGroup, ...]:
    """The Fusion setups the plan setups go into with ``holds``
    (``check_holds`` first), in the order of their first members. A setup no
    hold names, or a hold of one whose frame is its WCS, is a setup of its own
    as without holds: ``name`` and ``wcs`` None."""
    check_holds(holds, setups)
    first = {hold.setups[0]: k for k, hold in enumerate(holds)}
    held = {i for hold in holds for i in hold.setups}
    out: list[FusionSetupGroup] = []
    for i in range(len(setups)):
        if i in held and i not in first:
            continue
        k = first.get(i)
        if k is None:
            out.append(FusionSetupGroup((i,), None, None, None, ()))
            continue
        members = holds[k].setups
        frame = hold_frame(holds[k], setups)
        oriented = tuple(j for j in members if not same_frame(setups[j], frame))
        if len(members) == 1 and not oriented:
            out.append(FusionSetupGroup(members, k, None, None, ()))
            continue
        # Named by its first member, not its place: a hold added before it
        # must not rename a setup Fusion already holds.
        name = f"setup {members[0]} {direction_name(frame.z_axis)} {HOLD_MARK}"
        out.append(FusionSetupGroup(members, k, name, frame, oriented))
    return tuple(out)


def group_of(groups: Sequence[FusionSetupGroup], setup: int) -> FusionSetupGroup:
    """The Fusion setup holding plan setup ``setup``."""
    for g in groups:
        if setup in g.members:
            return g
    raise InvalidInput("unknown_setup", f"no Fusion setup holds plan setup {setup}")


__all__ = [
    "HOLD_MARK",
    "ORIGIN_TOL_MM",
    "UNIT_TOL",
    "FusionSetupGroup",
    "Hold",
    "check_holds",
    "fusion_setups",
    "group_of",
    "hold_frame",
    "same_frame",
]
