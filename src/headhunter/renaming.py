"""Renaming a console's Dante device, and re-pointing every subscription to it.

Dante subscriptions refer to the transmitting device by name, so renaming a device breaks every
subscription to it, on every device on the network. This finds them all first, renames the device,
then subscribes each one again under the new name. netaudio answers a rename once it has read the
new name back, so the new subscriptions go out straight away.
"""

import asyncio
import re
from dataclasses import dataclass

from headhunter import dante
from headhunter.dante import Subscription
from headhunter.store import Pairing

# Dante device names: letters, digits and hyphens, not starting or ending with a hyphen
DANTE_NAME = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,29}[A-Za-z0-9])?$")
RECONNECT_SECONDS = 20.0
RETRY_SECONDS = 1.0


@dataclass(frozen=True)
class RenamePlan:
    pairing: Pairing
    old_name: str  # The card's name now, as netaudio knows it
    new_name: str
    affected: list[Subscription]  # Every subscription to the device, which must be re-pointed


def check_name(new_name: str, taken: set[str]) -> None:
    """Raise ValueError if a name is not a valid, unused Dante device name."""
    if not DANTE_NAME.match(new_name):
        raise ValueError(
            "Dante names are 1 to 31 letters, digits and hyphens, and cannot start or end with a hyphen"
        )
    if new_name.lower() in {name.lower() for name in taken}:
        raise ValueError(f"{new_name} is already in use on the network")


async def plan(pairing: Pairing, new_name: str) -> RenamePlan:
    """Work out what renaming a console's Dante device would affect, without changing anything."""
    if pairing.dante_mac is None:
        raise ValueError(f"{pairing.display_name} has no Dante card")
    found = await dante.devices()
    card = dante.card_record(found, pairing)
    if card is None:
        raise ValueError(f"netaudio can't see {pairing.display_name}'s Dante card")
    old_name = card.get("name") or pairing.dante_name or ""
    taken = {r.get("name") for r in found.values() if isinstance(r, dict) and r.get("name")}
    taken.discard(old_name)
    check_name(new_name, taken)
    affected = [s for s in dante.subscriptions(found) if s.tx_device == old_name and s.tx_channel_name]
    return RenamePlan(pairing, old_name, new_name, affected)


def _receiver(rename: RenamePlan, sub: Subscription) -> str:
    """A subscription's receiver, by its name after the rename: the card can subscribe to itself."""
    return rename.new_name if sub.rx_device == rename.old_name else sub.rx_device


async def execute(rename: RenamePlan) -> list[Subscription]:
    """Rename the device, re-point every affected subscription, and wait for them to reconnect.

    Returns the subscriptions that did not reconnect in time.
    """
    await dante.rename_device(rename.pairing.dante_mac, rename.new_name)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + RECONNECT_SECONDS

    pending = list(rename.affected)
    while pending:
        still_pending = []
        for sub in pending:
            try:
                await dante.subscribe(rename.new_name, sub.tx_channel_name, _receiver(rename, sub), sub.rx_channel)
            except dante.NetaudioError:
                still_pending.append(sub)
        pending = still_pending
        if pending and loop.time() >= deadline:
            return pending
        if pending:
            await asyncio.sleep(RETRY_SECONDS)

    # netaudio's records show each one connecting. Reading them sends nothing to the devices.
    while True:
        current = {(s.rx_device, s.rx_channel): s for s in await dante.read_all_subscriptions()}
        unconnected = [
            sub for sub in rename.affected
            if not ((now := current.get((_receiver(rename, sub), sub.rx_channel)))
                    and now.tx_device == rename.new_name and now.connected)
        ]
        if not unconnected or loop.time() >= deadline:
            return unconnected
        await asyncio.sleep(RETRY_SECONDS)
