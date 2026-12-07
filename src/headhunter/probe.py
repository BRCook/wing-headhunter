"""Print what each console on the network reports about its AES50 ports.

Read-only: nothing is changed on any console. The output shows which device each
console sees on each AES50 port, which decides whether Headhunter can follow a
signal across an AES50 cable to another Wing.
"""

import asyncio

from headhunter import network
from headhunter.discovery import DiscoveredConsole, discover_consoles
from headhunter.native import DefinitionRecord, NativeClient, wing_hash

PORTS = ("A", "B", "C")
TIMEOUT = 2.0
MAX_DEPTH = 3
CHANNELS = 48  # Channels in each direction on an AES50 port


async def _value(client: NativeClient, record: DefinitionRecord) -> str:
    try:
        return repr(await client.get_hash(record.hash, TIMEOUT))
    except TimeoutError:
        return "(no answer)"


async def _tree(client: NativeClient, path: str, depth: int = 1) -> list[str]:
    """Every parameter under a node, with its value and definition."""
    try:
        children = await client.children(path, TIMEOUT * 2)
    except TimeoutError:
        return [f"{'  ' * depth}{path}: (no answer)"]
    lines = []
    for child in children:
        child_path = f"{path}.{child.key}"
        if child.type == "node":
            if depth < MAX_DEPTH:
                lines += await _tree(client, child_path, depth + 1)
            else:
                lines.append(f"{'  ' * depth}{child_path}: (node)")
        else:
            lines.append(f"{'  ' * depth}{child_path} = {await _value(client, child)}   [{child.describe()}]")
    return lines


async def _gain(client: NativeClient, port: str, channel: int) -> tuple[str, str]:
    """A channel's gain definition and value. The range shows what the console offers on that channel."""
    path = f"io.in.{port}.{channel}.g"
    try:
        definition, value = await asyncio.gather(client.define(wing_hash(path), TIMEOUT), client.get(path, TIMEOUT))
    except TimeoutError:
        return "(no answer)", ""
    return definition.describe(), f"{value:g}" if isinstance(value, (int, float)) else repr(value)


async def _gain_runs(client: NativeClient, port: str) -> list[str]:
    """Every channel's gain range on a port, with neighbouring channels of the same range grouped together."""
    gains = await asyncio.gather(*(_gain(client, port, channel) for channel in range(1, CHANNELS + 1)))
    lines = []
    first = 1
    for channel in range(1, CHANNELS + 1):
        described = gains[channel - 1][0]
        if channel < CHANNELS and gains[channel][0] == described:
            continue
        values = ", ".join(value for _, value in gains[first - 1:channel])
        span = f"{first}" if first == channel else f"{first}-{channel}"
        lines.append(f"    io.in.{port}.{span}.g: {described}   values: {values}")
        first = channel + 1
    return lines


async def _probe_console(console: DiscoveredConsole) -> list[str]:
    lines = [f"{console.name} ({console.model}, serial {console.serial}, firmware {console.firmware}, {console.ip})"]
    try:
        async with NativeClient(console.ip, label=console.name, source=network.plan.mgmt_ip()) as client:
            try:
                stat = await client.children("$stat", TIMEOUT * 2)
                lines.append(f"  $stat holds: {', '.join(child.key for child in stat)}")
            except TimeoutError:
                stat = []
                lines.append("  $stat: (no answer)")
            by_key = {child.key: child for child in stat}
            for port in PORTS:
                lines.append(f"  AES50 {port}:")
                lines += await _tree(client, f"$stat.{port}", 2)
                remote = f"rmt_{port.lower()}"
                record = by_key.get(remote)
                if record is not None and record.type == "node":
                    lines += await _tree(client, f"$stat.{remote}", 2)
                elif record is not None:
                    lines.append(f"    $stat.{remote} = {await _value(client, record)}   [{record.describe()}]")
                lines += await _gain_runs(client, port)
    except OSError as error:
        lines.append(f"  Could not connect: {error}")
    return lines


async def run_probe() -> None:
    consoles = await discover_consoles()
    if not consoles:
        print("No consoles found.")
        return
    for console in consoles:
        print("\n".join(await _probe_console(console)))
        print()
