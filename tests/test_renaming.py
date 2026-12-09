"""Renaming a console's Dante device, through a stand-in for netaudio's daemon."""

import asyncio

import pytest
from fakenetaudio import serving

from headhunter import renaming
from headhunter.store import SLAVE, Pairing

# The card is found by its MAC address: the name Headhunter remembers can be out of date
RACK = Pairing("rack-mac", "My-WingRCK", "wing-rack", "S1", "00:1d:c1:9f:77:fa", "OldName", "RACK", SLAVE)


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(renaming, "RETRY_SECONDS", 0.01)


def changes(fake):
    return [(path, body) for method, path, body in fake.requests if method == "POST"]


@pytest.mark.parametrize("name", ["", "-Slave", "Slave-", "Has Space", "x" * 32, "Wing_Rack"])
def test_invalid_names_are_refused(name):
    with pytest.raises(ValueError):
        renaming.check_name(name, set())


def test_names_in_use_are_refused():
    async def scenario():
        async with serving():
            with pytest.raises(ValueError, match="already in use"):
                await renaming.plan(RACK, "stagebox")

    asyncio.run(scenario())


def test_the_plan_finds_every_subscription_to_the_device():
    async def scenario():
        async with serving() as fake:
            plan = await renaming.plan(RACK, "WingSlave")
            assert plan.old_name == "WingRack"
            assert len(plan.affected) == 64
            assert {s.rx_device for s in plan.affected} == {"WingCompact"}
            assert changes(fake) == []  # Planning changes nothing

    asyncio.run(scenario())


def test_a_card_netaudio_cant_see_cant_be_renamed():
    async def scenario():
        async with serving() as fake:
            del fake.devices["WingRack.local."]
            with pytest.raises(ValueError, match="netaudio can't see RACK's Dante card"):
                await renaming.plan(RACK, "WingSlave")

    asyncio.run(scenario())


def test_renaming_moves_every_subscription():
    async def scenario():
        async with serving() as fake:
            failed = await renaming.execute(await renaming.plan(RACK, "WingSlave"))
            assert failed == []
            requests = changes(fake)
            assert requests[0] == ("/rename-device", {"device": "00:1d:c1:9f:77:fa", "name": "WingSlave"})
            assert sorted((b["rx_channel"], b["tx_channel"]) for _, b in requests[1:]) == [(n, f"{n:02}") for n in range(1, 65)]
            assert all(b["tx_device"] == "WingSlave" and b["rx_device"] == "WingCompact" for _, b in requests[1:])

    asyncio.run(scenario())


def test_refused_subscriptions_are_tried_again():
    async def scenario():
        async with serving() as fake:
            fake.refuse_subscriptions = 3
            assert await renaming.execute(await renaming.plan(RACK, "WingSlave")) == []

    asyncio.run(scenario())


def test_subscriptions_that_never_take_are_reported(monkeypatch):
    monkeypatch.setattr(renaming, "RECONNECT_SECONDS", 0.2)

    async def scenario():
        async with serving() as fake:
            fake.refuse_subscriptions = 10_000
            failed = await renaming.execute(await renaming.plan(RACK, "WingSlave"))
            assert len(failed) == 64

    asyncio.run(scenario())
