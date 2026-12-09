"""brcook-netaudio's devices and subscriptions, and talking to its daemon."""

import asyncio
import copy

import pytest
from fakenetaudio import load_devices, serving

from headhunter import dante
from headhunter.store import SLAVE, Pairing


def test_every_subscription_is_parsed():
    parsed = dante.subscriptions(load_devices())
    assert len(parsed) == 128
    assert all(s.connected for s in parsed)
    assert all(s.tx_channel == s.rx_channel for s in parsed)
    assert parsed[0].tx_channel_name == "01"


def test_renamed_transmit_channels_map_back_to_their_numbers():
    devices = load_devices()
    devices["WingRack.local."]["channels"]["transmitters"]["5"]["friendly_name"] = "Kick"
    devices["WingCompact.local."]["subscriptions"][4]["tx_channel"] = "Kick"
    fifth = dante.subscriptions(devices, [devices["WingCompact.local."]])[4]
    assert (fifth.tx_channel, fifth.tx_channel_name) == (5, "Kick")


def test_unknown_transmit_channels_are_not_connected():
    devices = load_devices()
    devices["WingCompact.local."]["subscriptions"][0]["tx_channel"] = "Nonexistent"
    first = dante.subscriptions(devices, [devices["WingCompact.local."]])[0]
    assert first.tx_channel is None
    assert not first.connected


def test_only_the_paired_cards_subscriptions_are_followed():
    rack = Pairing("rack-mac", "My-WingRCK", "wing-rack", "S1", "00:1d:c1:9f:77:fa", "OldName", "RACK", SLAVE)
    found = dante.paired_subscriptions(load_devices(), [rack])
    assert len(found) == 64 and {s.rx_device for s in found} == {"WingRack"}  # Found by MAC address, not name


def test_the_wing_cards_are_found_among_the_devices():
    cards = dante.wing_cards(load_devices())
    assert [(c.name, c.mac, c.model) for c in cards] == [
        ("WingCompact", "00:1d:c1:8d:5d:66", "wing64 B"), ("WingRack", "00:1d:c1:9f:77:fa", "wing64 B")]


@pytest.mark.parametrize("text, mac", [
    ("001dc1fffe9f77fa", "00:1d:c1:9f:77:fa"),
    ("001DC1FFFE8D5D66", "00:1d:c1:8d:5d:66"),
    ("00:1D:C1:9F:77:FA", "00:1d:c1:9f:77:fa"),
    ("001d.c19f.77fa", "00:1d:c1:9f:77:fa"),
    ("rack-dante", "rack-dante"),
    ("", None),
    (None, None),
])
def test_mac_addresses_are_compared_in_one_form(text, mac):
    assert dante.normal_mac(text) == mac


@pytest.mark.parametrize("raw, model", [("_77696e6736342042", "wing64 B"), ("DAI2", "DAI2"), ("_nothex", "_nothex"), (None, None)])
def test_dante_models(raw, model):
    assert dante.decode_model(raw) == model


def test_a_model_is_also_read_from_the_devices_services():
    devices = load_devices()
    record = devices["WingRack.local."]
    del record["model_id"]
    record["services"] = {"WingRack._netaudio-cmc._udp.local.": {"properties": {"model": "_77696e6736342042"}}}
    assert [c.name for c in dante.wing_cards(devices)] == ["WingCompact", "WingRack"]


def test_every_request_selects_api_version_2():
    async def scenario():
        async with serving() as fake:
            assert set(await dante.devices()) == set(load_devices())
            assert (await dante.dante_interface())["name"] == "eth0.10"
            assert [r[1] for r in fake.requests] == ["/devices", "/dante-interface"]  # The fake refuses requests without it

    asyncio.run(scenario())


def test_netaudios_refusal_is_passed_on():
    async def scenario():
        async with serving():
            with pytest.raises(dante.NetaudioError, match="device not found"):
                await dante.rename_device("00:00:00:00:00:01", "Nobody")

    asyncio.run(scenario())


def test_a_missing_socket_says_where_netaudio_was_looked_for():
    dante.configure("/tmp/no-such-netaudio/api.sock")
    try:
        with pytest.raises(dante.NetaudioError, match="Can't reach netaudio at /tmp/no-such-netaudio/api.sock"):
            asyncio.run(dante.devices())
    finally:
        dante.configure(None)
    assert dante.socket_path == dante.SOCKET


def test_following_starts_with_every_device_and_then_each_change():
    async def scenario():
        async with serving() as fake:
            stream = dante.follow()
            first = copy.deepcopy(await anext(stream))
            assert set(first) == {"WingCompact.local.", "WingRack.local.", "Stagebox.local."}
            record = copy.deepcopy(fake.devices["WingCompact.local."])
            record["subscriptions"][0]["tx_channel"] = "02"
            fake.update(record)
            assert (await anext(stream))["WingCompact.local."]["subscriptions"][0]["tx_channel"] == "02"
            fake.publish({"event": "meter_values", "server_name": "WingCompact.local."})  # Not a device change
            fake.publish({"event": "device_removed", "server_name": "Stagebox.local."})
            assert "Stagebox.local." not in await anext(stream)
            await stream.aclose()

    asyncio.run(scenario())
