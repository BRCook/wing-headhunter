import asyncio
import functools

from fakewing import FakeWing

from headhunter import probe
from headhunter.discovery import DiscoveredConsole
from headhunter.native import NativeClient


def test_the_probe_reads_aes50_ports_and_changes_nothing(monkeypatch, capsys):
    async def scenario():
        wing = FakeWing({"io.in.A.1.g": 12.5}, ranges={"io.in.A.1.g": (-2.5, 45.0, 19)})
        await wing.start()
        console = DiscoveredConsole("127.0.0.1", "Rack", "wing-rack", "S1", "3.1.2", "mac")

        async def found():
            return [console]

        monkeypatch.setattr(probe, "discover_consoles", found)
        monkeypatch.setattr(probe, "NativeClient", functools.partial(NativeClient, port=wing.port))
        monkeypatch.setattr(probe, "TIMEOUT", 0.1)
        try:
            await probe.run_probe()
        finally:
            await wing.stop()
        return wing

    wing = asyncio.run(scenario())
    output = capsys.readouterr().out
    assert "Rack (wing-rack, serial S1" in output
    assert "AES50 A:" in output and "AES50 C:" in output
    assert "io.in.A.1.g: linear float -2.5..45 dB, 19 steps   values: 12.5" in output
    assert "io.in.A.2-48.g: (no answer)" in output
    assert wing.writes == []
