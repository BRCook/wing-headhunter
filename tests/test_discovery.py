"""Parsing what consoles and Dante cards report about themselves."""

import pytest

from headhunter.discovery import parse_reply


def test_a_discovery_reply():
    console = parse_reply(b"WING,10.0.0.2,My-WingRCK,wing-rack,S1,3.1.1-0-g054c7f4b:release", "10.0.0.2")
    assert (console.name, console.model, console.serial, console.firmware) == (
        "My-WingRCK", "wing-rack", "S1", "3.1.1-0-g054c7f4b:release",
    )


def test_a_console_name_with_commas():
    assert parse_reply(b"WING,10.0.0.2,Slave, left, rack,wing-rack,S1,3.1.1", "10.0.0.2").name == "Slave, left, rack"


def test_the_address_the_reply_came_from_wins():
    assert parse_reply(b"WING,192.168.1.99,N,wing-rack,S1,3.1.1", "10.0.0.2").ip == "10.0.0.2"


@pytest.mark.parametrize("reply", [b"", b"WING?", b"NOTWING,1,2,3,4,5", b"WING,too,short", b"\xff\xfe"])
def test_anything_else_is_ignored(reply):
    assert parse_reply(reply, "10.0.0.2") is None


def test_the_wing_cards_come_from_netaudio(monkeypatch):
    import asyncio

    from fakenetaudio import serving

    from headhunter.discovery import discover_dante_devices

    async def scenario():
        async with serving():
            cards = await discover_dante_devices()
        assert [(c.name, c.mac) for c in cards] == [("WingCompact", "00:1d:c1:8d:5d:66"), ("WingRack", "00:1d:c1:9f:77:fa")]

    asyncio.run(scenario())


def test_without_netaudio_no_cards_are_found(monkeypatch):
    import asyncio

    from headhunter import dante
    from headhunter.discovery import discover_dante_devices

    monkeypatch.setattr(dante, "socket_path", "/tmp/no-such-netaudio/api.sock")
    assert asyncio.run(discover_dante_devices()) == []


def test_discovery_broadcasts_on_every_network(monkeypatch):
    import asyncio

    from headhunter import discovery

    # A console listening on the loopback network, standing in for one on the consoles' network
    async def scenario():
        loop = asyncio.get_running_loop()
        heard = []

        class Console(asyncio.DatagramProtocol):
            def connection_made(self, transport):
                self.transport = transport

            def datagram_received(self, data, addr):
                heard.append(data)
                self.transport.sendto(b"WING,127.0.0.1,Rack,wing-rack,S1,3.1.2", addr)

        listener, _ = await loop.create_datagram_endpoint(Console, local_addr=("127.0.0.1", 0))
        port = listener.get_extra_info("sockname")[1]
        monkeypatch.setattr(discovery, "WING_PORT", port)
        monkeypatch.setattr(discovery, "broadcast_addresses", lambda: ["127.0.0.1", discovery.BROADCAST_ADDRESS])
        try:
            found = await discovery.discover_consoles(timeout=0.3)
        finally:
            listener.close()
        return found, heard

    found, heard = asyncio.run(scenario())
    assert [c.name for c in found] == ["Rack"]
    assert heard and all(message == b"WING?" for message in heard)


def test_the_broadcast_addresses_end_with_the_limited_broadcast():
    from headhunter.discovery import BROADCAST_ADDRESS, broadcast_addresses

    addresses = broadcast_addresses()
    assert addresses[-1] == BROADCAST_ADDRESS
    assert len(addresses) == len(set(addresses))
