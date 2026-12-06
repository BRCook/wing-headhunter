"""Reading and changing a console's routing."""

import asyncio

import pytest
from fakewing import FakeWing

from headhunter import routing
from headhunter.native import DefinitionRecord, NativeClient

NODE, ENUM, INTEGER = 0x00, 0x50, 0x20


def node(name: str = "", index: int = 0) -> DefinitionRecord:
    return DefinitionRecord(0, 0, name, name.upper(), NODE, index=index)


def numbered(count: int) -> list[DefinitionRecord]:
    return [node(index=n) for n in range(1, count + 1)]


TREE = {
    "io.out": [node("LCL"), node("MOD")],
    "io.in": [node("LCL"), node("A"), node("MOD")],
    "io.out.LCL": numbered(8),
    "io.out.MOD": numbered(64),
    "io.in.LCL": numbered(24),
    "io.in.A": numbered(48),
    "io.in.MOD": numbered(64),
    "io.out.LCL.1": [DefinitionRecord(0, 0, "grp", "GROUP", ENUM, items=("OFF", "LCL", "A", "MOD", "BUS")),
                     DefinitionRecord(0, 0, "in", "IN", INTEGER, 1, 64)],
    "io.out.MOD.1": [DefinitionRecord(0, 0, "grp", "GROUP", ENUM, items=("OFF", "LCL", "A", "MOD", "BUS")),
                     DefinitionRecord(0, 0, "in", "IN", INTEGER, 1, 64)],
    "ch": numbered(40),
    "aux": numbered(8),
    "ch.1.in.conn": [DefinitionRecord(0, 0, "grp", "GROUP", ENUM, items=("OFF", "LCL", "A", "MOD")),
                     DefinitionRecord(0, 0, "in", "IN", INTEGER, 1, 64)],
}


async def tree(path: str) -> list[DefinitionRecord]:
    if path not in TREE:
        raise TimeoutError
    return TREE[path]


def test_the_structure_comes_from_the_console():
    structure = asyncio.run(routing.discover(tree))
    assert [(o.group, o.count) for o in structure.outputs] == [("LCL", 8), ("MOD", 64)]
    assert structure.outputs[0].choices == ["OFF", "LCL", "A", "MOD", "BUS"]
    assert structure.strips == {"ch": 40, "aux": 8}
    assert structure.strip_choices == ["OFF", "LCL", "A", "MOD"]
    assert structure.sources == {"LCL": 24, "A": 48, "MOD": 64, "BUS": 64}  # A bus takes the highest number allowed
    paths = structure.paths()
    assert "io.out.MOD.64.in" in paths and "aux.8.in.conn.altgrp" in paths and "ch.1.name" in paths
    assert len(paths) == (8 + 64) * 2 + (40 + 8) * 5


def test_only_routing_settings_can_be_changed():
    assert routing.check_changes([{"path": "io.out.MOD.3.in", "value": 5}, {"path": "io.out.MOD.3.grp", "value": "LCL"}]) == [
        ("io.out.MOD.3.grp", "LCL"), ("io.out.MOD.3.in", 5),  # The group goes first
    ]
    assert routing.check_changes([{"path": "ch.2.in.conn.altgrp", "value": "A"}]) == [("ch.2.in.conn.altgrp", "A")]
    for bad in (
        {"path": "io.in.LCL.1.g", "value": 40.0},  # A gain
        {"path": "ch.1.mute", "value": 1},
        {"path": "io.out.MOD.3.in", "value": 0},
        {"path": "io.out.MOD.3.in", "value": "5"},
        {"path": "io.out.MOD.3.grp", "value": 3},
        {"value": 1},
    ):
        with pytest.raises(ValueError):
            routing.check_changes([bad])


def test_changes_are_read_back(monkeypatch):
    monkeypatch.setattr(routing, "READ_TIMEOUT", 0.2)

    async def scenario():
        wing = FakeWing({"io.out.MOD.3.grp": "OFF", "io.out.MOD.3.in": 1, "ch.2.in.conn.grp": "LCL"})
        await wing.start()
        try:
            async with NativeClient("127.0.0.1", wing.port) as client:
                failed = await routing.apply(client, routing.check_changes([
                    {"path": "io.out.MOD.3.grp", "value": "LCL"}, {"path": "io.out.MOD.3.in", "value": 7},
                ]))
                assert failed == []
                values = await routing.read_values(client, ["io.out.MOD.3.grp", "io.out.MOD.3.in", "io.out.MOD.4.in"])
                assert values == {"io.out.MOD.3.grp": "LCL", "io.out.MOD.3.in": 7}  # MOD 4 doesn't answer
                # A setting the console doesn't have is reported, not assumed
                failed = await routing.apply(client, [("ch.3.in.conn.grp", "A")])
                assert failed == [{"path": "ch.3.in.conn.grp", "wanted": "A", "got": None}]
        finally:
            await wing.stop()
        return wing.writes

    writes = asyncio.run(scenario())
    assert writes[:2] == [("io.out.MOD.3.grp", "LCL"), ("io.out.MOD.3.in", 7)]


def test_a_snapshot_lists_every_output_and_strip():
    structure = routing.Structure(
        outputs=[routing.OutputGroup("MOD", 2, ["OFF", "LCL"])], strips={"ch": 1}, strip_choices=["LCL"], sources={"LCL": 24},
    )
    values = {"io.out.MOD.1.grp": "LCL", "io.out.MOD.1.in": 5, "ch.1.name": "Kick", "ch.1.in.conn.grp": "LCL", "ch.1.in.conn.in": 1}
    snap = routing.snapshot(structure, values)
    assert snap["outputs"] == [{"group": "MOD", "choices": ["OFF", "LCL"], "rows": [
        {"n": 1, "grp": "LCL", "in": 5}, {"n": 2, "grp": None, "in": None}]}]
    assert snap["strips"] == [{"kind": "ch", "n": 1, "name": "Kick", "grp": "LCL", "in": 1, "altgrp": None, "altin": None}]

