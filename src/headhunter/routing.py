"""Routing: what feeds each console output, and which source feeds each channel.

Each console describes its own routing in its parameter tree: the output groups under io.out
and how many outputs each has, the source groups a setting can choose from, and how many
sources each group has under io.in. Reading the structure from the console keeps the routing
page right for every model and firmware.

    io.out.<group>.<n>.grp / .in       What feeds an output: a source group and number
    <strip>.<n>.in.conn.grp / .in      A channel's main source
    <strip>.<n>.in.conn.altgrp / .altin    A channel's alt source
"""

import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from headhunter.native import DefinitionRecord, NativeClient, Value

READ_TIMEOUT = 2.0
READ_BATCH = 100
CHECK_DELAY = 0.3  # How long a console takes to report a change back
STRIP_KINDS = ("ch", "aux")

# Every setting the routing page may change
ROUTING_PATH = re.compile(r"^(io\.out\.[A-Z]+\.\d+\.(grp|in)|(ch|aux)\.\d+\.in\.conn\.(grp|in|altgrp|altin))$")

Children = Callable[[str], Awaitable[list[DefinitionRecord]]]


@dataclass
class OutputGroup:
    group: str
    count: int
    choices: list[str]  # Source groups an output can take


@dataclass
class Structure:
    """A console's routing: its outputs, its strips, and how many sources each group has."""

    outputs: list[OutputGroup] = field(default_factory=list)
    strips: dict[str, int] = field(default_factory=dict)  # Strip kind -> count
    strip_choices: list[str] = field(default_factory=list)  # Source groups a strip can take
    sources: dict[str, int] = field(default_factory=dict)  # Source group -> how many sources

    def paths(self) -> list[str]:
        """Every routing setting, and every strip's name."""
        found = [f"io.out.{o.group}.{n}.{leaf}" for o in self.outputs for n in range(1, o.count + 1) for leaf in ("grp", "in")]
        for kind, count in self.strips.items():
            for n in range(1, count + 1):
                found += [f"{kind}.{n}.in.conn.{leaf}" for leaf in ("grp", "in", "altgrp", "altin")]
                found.append(f"{kind}.{n}.name")
        return found


def _numbered(records: list[DefinitionRecord]) -> int:
    """How many numbered entries a node has."""
    return sum(1 for r in records if not r.name and r.index > 0)


def _named(records: list[DefinitionRecord]) -> list[str]:
    return [r.key for r in records if r.name and r.type == "node"]


async def discover(children: Children) -> Structure:
    """Read a console's routing structure from its parameter tree."""
    structure = Structure()
    out_groups = _named(await children("io.out"))
    in_groups = _named(await children("io.in"))

    async def count(path: str) -> int:
        try:
            return _numbered(await children(path))
        except TimeoutError:
            return 0

    out_counts, in_counts, strip_counts = await asyncio.gather(
        asyncio.gather(*(count(f"io.out.{g}") for g in out_groups)),
        asyncio.gather(*(count(f"io.in.{g}") for g in in_groups)),
        asyncio.gather(*(count(kind) for kind in STRIP_KINDS)),
    )
    structure.sources = {g: n for g, n in zip(in_groups, in_counts) if n}
    in_maximum = 0
    for group, n in zip(out_groups, out_counts):
        if not n:
            continue
        settings = await children(f"io.out.{group}.1")
        choices = next((list(r.items) for r in settings if r.key == "grp"), [])
        in_maximum = max(in_maximum, *(int(r.maximum or 0) for r in settings if r.key == "in"), 0)
        structure.outputs.append(OutputGroup(group, n, choices))
    structure.strips = {kind: n for kind, n in zip(STRIP_KINDS, strip_counts) if n}
    if structure.strips:
        conn = await children(f"{next(iter(structure.strips))}.1.in.conn")
        structure.strip_choices = next((list(r.items) for r in conn if r.key == "grp"), [])
        in_maximum = max(in_maximum, *(int(r.maximum or 0) for r in conn if r.key == "in"), 0)
    # Internal sources (buses, mains and so on) have no io.in entry; they take the highest
    # number the console allows
    for group in {c for o in structure.outputs for c in o.choices} | set(structure.strip_choices):
        if group not in structure.sources and group != "OFF" and in_maximum:
            structure.sources[group] = in_maximum
    return structure


async def read_values(client: NativeClient, paths: list[str]) -> dict[str, Value]:
    """Read many settings, a batch at a time. A setting that doesn't answer is left out."""
    values: dict[str, Value] = {}
    for start in range(0, len(paths), READ_BATCH):
        batch = paths[start:start + READ_BATCH]
        results = await asyncio.gather(*(client.get(p, READ_TIMEOUT) for p in batch), return_exceptions=True)
        values.update({p: v for p, v in zip(batch, results) if not isinstance(v, BaseException)})
    return values


def snapshot(structure: Structure, values: dict[str, Value]) -> dict:
    """A console's routing, as plain data for the page."""
    outputs = [
        {
            "group": o.group,
            "choices": o.choices,
            "rows": [
                {"n": n, "grp": values.get(f"io.out.{o.group}.{n}.grp"), "in": values.get(f"io.out.{o.group}.{n}.in")}
                for n in range(1, o.count + 1)
            ],
        }
        for o in structure.outputs
    ]
    strips = [
        {
            "kind": kind, "n": n, "name": values.get(f"{kind}.{n}.name") or "",
            **{leaf: values.get(f"{kind}.{n}.in.conn.{leaf}") for leaf in ("grp", "in", "altgrp", "altin")},
        }
        for kind, count in structure.strips.items()
        for n in range(1, count + 1)
    ]
    return {"outputs": outputs, "strips": strips, "strip_choices": structure.strip_choices, "sources": structure.sources}


def check_changes(changes: list[dict]) -> list[tuple[str, Value]]:
    """The routing changes asked for, as (path, value). Raises ValueError for anything that
    isn't a routing setting."""
    found = []
    for change in changes:
        path, value = change.get("path"), change.get("value")
        if not isinstance(path, str) or not ROUTING_PATH.match(path):
            raise ValueError(f"{path!r} is not a routing setting")
        if path.endswith((".grp", ".altgrp")):
            if not isinstance(value, str):
                raise ValueError(f"{path} needs a source group")
        elif not isinstance(value, int) or isinstance(value, bool) or value < 1:
            raise ValueError(f"{path} needs a source number")
        found.append((path, value))
    # A group goes before its number, so the number is checked against the right group
    return sorted(found, key=lambda change: not change[0].endswith("grp"))


async def apply(client: NativeClient, changes: list[tuple[str, Value]]) -> list[dict]:
    """Make routing changes on a console, then read each back. Returns those that didn't take."""
    for path, value in changes:
        client.set(path, value)
    await client.flush()
    await asyncio.sleep(CHECK_DELAY)
    after = await read_values(client, [path for path, _ in changes])
    return [
        {"path": path, "wanted": value, "got": after.get(path)}
        for path, value in changes
        if after.get(path) != value
    ]
