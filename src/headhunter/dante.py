"""Dante devices, subscriptions and renames, through brcook-netaudio's daemon.

The daemon serves netaudio's HTTP API on a Unix socket, /run/brcook-netaudio/api.sock by default.
Every request selects API version 2. Headhunter never starts the daemon: it waits for the socket and
retries.

The daemon answers from what it already knows about the devices. GET /events streams a snapshot of
every device, then each change: a device announces changes to its channels and subscriptions, and
the daemon reads it again. Headhunter follows that stream and sends nothing to the Dante devices
itself.

Devices are selected by MAC address, which survives renames. Subscriptions name their transmit
channel, so the transmitter's channel list turns each name back into a channel number; that keeps
working when someone renames channels in Dante Controller.
"""

from __future__ import annotations

import contextlib
import json
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import TYPE_CHECKING

import aiohttp

if TYPE_CHECKING:
    from headhunter.store import Pairing  # store imports discovery, which imports this

SOCKET = "/run/brcook-netaudio/api.sock"
API_VERSION = "2"
HEADERS = {"NetAudio-API-Version": API_VERSION}
REQUEST_SECONDS = 30.0  # A rename answers once netaudio has read the new name back
WING_DANTE_MODEL = "wing64 B"
RUNS = 0  # How many requests have gone to netaudio, for the stats

socket_path = SOCKET


UPGRADE_COMMAND = "sudo brcook-netaudio upgrade"


class NetaudioError(RuntimeError):
    """netaudio couldn't be reached, refused a request, or answered with something unexpected.
    status is the HTTP status of a refusal."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Subscription:
    """One Dante receive channel and what it is subscribed to."""

    rx_device: str
    rx_channel: int
    tx_device: str | None
    tx_channel: int | None
    connected: bool
    tx_channel_name: str | None = None  # The name the subscription uses, which a new one needs


@dataclass(frozen=True)
class Card:
    """A Wing Dante card in netaudio's device list."""

    name: str
    ip: str | None
    mac: str | None
    model: str


def configure(path: str | None) -> None:
    """Use another socket, or the default one with None."""
    global socket_path
    socket_path = path or SOCKET


# --- Talking to the daemon -----------------------------------------------------------------------

def _session(timeout: float | None) -> aiohttp.ClientSession:
    return aiohttp.ClientSession(
        connector=aiohttp.UnixConnector(path=socket_path), headers=HEADERS,
        timeout=aiohttp.ClientTimeout(total=timeout))


async def _error(response: aiohttp.ClientResponse) -> NetaudioError:
    """netaudio's own words for a refusal, or the HTTP status."""
    try:
        body = await response.json(content_type=None)
    except (ValueError, aiohttp.ClientError):
        body = None
    detail = body.get("error") if isinstance(body, dict) else None
    return NetaudioError(detail or f"HTTP {response.status} {response.reason}", response.status)


async def request(method: str, path: str, body: dict | None = None) -> object:
    """Send one request to netaudio and return its JSON."""
    global RUNS
    RUNS += 1
    try:
        async with _session(REQUEST_SECONDS) as session:
            async with session.request(method, f"http://localhost{path}", json=body) as response:
                if response.status >= 400:
                    raise await _error(response)
                try:
                    return await response.json(content_type=None)
                except ValueError:
                    raise NetaudioError(f"netaudio answered {method} {path} with something that isn't JSON") from None
    except (aiohttp.ClientError, OSError) as error:
        raise NetaudioError(f"Can't reach netaudio at {socket_path}: {error}") from error
    except TimeoutError:
        raise NetaudioError(f"netaudio didn't answer {method} {path} in {REQUEST_SECONDS:.0f} seconds") from None


async def devices() -> dict:
    """netaudio's devices, keyed by server name."""
    found = await request("GET", "/devices")
    if not isinstance(found, dict):
        raise NetaudioError("netaudio's device list isn't a JSON object")
    return found


async def dante_interface() -> dict:
    """The interface netaudio watches: name, address, state, and where the choice comes from."""
    found = await request("GET", "/dante-interface")
    if not isinstance(found, dict):
        raise NetaudioError("netaudio's Dante interface isn't a JSON object")
    return found


async def updates() -> dict | None:
    """What netaudio knows about newer releases: available, latest, url, running, checked, error.
    None from a netaudio too old to say."""
    try:
        found = await request("GET", "/updates")
    except NetaudioError as error:
        if error.status == 404:
            return None
        raise
    if not isinstance(found, dict):
        raise NetaudioError("netaudio's update information isn't a JSON object")
    return found


async def _events(content: aiohttp.StreamReader) -> AsyncIterator[dict]:
    """The JSON objects in a server-sent event stream."""
    data: list[str] = []
    while line := await content.readline():
        text = line.decode(errors="replace").rstrip("\r\n")
        if text.startswith("data:"):
            data.append(text[5:].lstrip(" "))
        elif not text and data:
            with contextlib.suppress(ValueError):
                event = json.loads("\n".join(data))
                if isinstance(event, dict):
                    yield event
            data = []


async def follow() -> AsyncIterator[dict]:
    """netaudio's devices, keyed by server name: once when the stream starts, then after every change.

    Ends when the daemon closes the stream, as it does when it restarts its services. Raises
    NetaudioError when the daemon can't be reached.
    """
    global RUNS
    RUNS += 1
    found: dict = {}
    try:
        async with _session(None) as session:
            params = {"meters": "0", "telemetry": "none"}
            async with session.get("http://localhost/events", params=params) as response:
                if response.status >= 400:
                    raise await _error(response)
                async for event in _events(response.content):
                    kind = event.get("event")
                    if kind == "snapshot" and isinstance(event.get("devices"), dict):
                        found = dict(event["devices"])
                    elif kind in ("device_discovered", "device_updated") and isinstance(event.get("device"), dict):
                        found[event.get("server_name")] = event["device"]
                    elif kind == "device_removed":
                        found.pop(event.get("server_name"), None)
                    else:
                        continue
                    yield found
    except (aiohttp.ClientError, OSError) as error:
        raise NetaudioError(f"Can't reach netaudio at {socket_path}: {error}") from error


async def rename_device(dante_mac: str, new_name: str) -> None:
    """Rename a Dante device. netaudio answers once it has read the new name back."""
    await request("POST", "/rename-device", {"device": dante_mac, "name": new_name})


async def subscribe(tx_device: str, tx_channel: str, rx_device: str, rx_channel: int) -> None:
    """Subscribe a receive channel, by number, to a transmit channel, by name."""
    await request("POST", "/subscribe", {"rx_device": rx_device, "rx_channel": rx_channel,
                                         "tx_device": tx_device, "tx_channel": tx_channel})


# --- Reading device records ----------------------------------------------------------------------

def normal_mac(text: object) -> str | None:
    """A MAC address as aa:bb:cc:dd:ee:ff, from any common form or a Dante ID such as 001dc1fffe9f77fa.

    Anything else comes back lowercased, as it was.
    """
    if not isinstance(text, str) or not text:
        return None
    digits = re.sub(r"[^0-9a-f]", "", text.lower())
    if len(digits) == 16 and digits[6:10] == "fffe" and re.fullmatch(r"[0-9a-f :.-]+", text.lower()):
        digits = digits[:6] + digits[10:]
    if len(digits) == 12 and re.fullmatch(r"[0-9a-f :.-]+", text.lower()):
        return ":".join(digits[i:i + 2] for i in range(0, 12, 2))
    return text.lower()


def decode_model(raw: object) -> str | None:
    """A Dante model property. A Wing Dante card hex-encodes its model: "_77696e6736342042" is "wing64 B"."""
    if not isinstance(raw, str) or not raw:
        return None
    if raw.startswith("_"):
        with contextlib.suppress(ValueError, UnicodeDecodeError):
            return bytes.fromhex(raw[1:]).decode("ascii")
    return raw


def _model(record: dict) -> str | None:
    model = decode_model(record.get("model_id"))
    if model:
        return model
    for service in (record.get("services") or {}).values():
        properties = service.get("properties") if isinstance(service, dict) else None
        if isinstance(properties, dict) and (model := decode_model(properties.get("model"))):
            return model
    return None


def wing_cards(found: dict) -> list[Card]:
    """The Wing Dante cards among netaudio's devices."""
    cards = []
    for record in found.values():
        if isinstance(record, dict) and (model := _model(record)) == WING_DANTE_MODEL:
            cards.append(Card(record.get("name") or "", record.get("ipv4"), normal_mac(record.get("mac_address")), model))
    return sorted(cards, key=lambda card: card.name)


def _transmit_numbers(found: dict) -> dict[str, dict[str, int]]:
    """Device name -> transmit channel name -> channel number."""
    numbers: dict[str, dict[str, int]] = {}
    for record in found.values():
        if not isinstance(record, dict) or not record.get("name"):
            continue
        names = numbers.setdefault(record["name"], {})
        for number, channel in ((record.get("channels") or {}).get("transmitters") or {}).items():
            with contextlib.suppress(ValueError, TypeError):
                for name in {channel.get("name"), channel.get("friendly_name")}:
                    if name:
                        names[name] = int(number)
    return numbers


def subscriptions(found: dict, records: list[dict] | None = None) -> list[Subscription]:
    """The subscriptions on the given device records, or on every device."""
    numbers = _transmit_numbers(found)
    parsed = []
    for record in found.values() if records is None else records:
        for entry in (record.get("subscriptions") or []) if isinstance(record, dict) else []:
            if not isinstance(entry, dict) or not isinstance(entry.get("rx_channel_number"), int):
                continue
            tx_device, tx_name = entry.get("tx_device"), entry.get("tx_channel")
            tx_channel = numbers.get(tx_device, {}).get(tx_name) if tx_device and tx_name else None
            status = entry.get("status") or {}
            parsed.append(Subscription(
                rx_device=entry.get("rx_device") or record.get("name") or "",
                rx_channel=entry["rx_channel_number"],
                tx_device=tx_device,
                tx_channel=tx_channel,
                connected=status.get("state") == "connected" and tx_channel is not None,
                tx_channel_name=tx_name,
            ))
    return parsed


def card_record(found: dict, pairing: Pairing) -> dict | None:
    """A paired console's Dante card among netaudio's devices, found by its MAC address."""
    mac = normal_mac(pairing.dante_mac)
    if mac is None:
        return None
    return next((r for r in found.values() if isinstance(r, dict) and normal_mac(r.get("mac_address")) == mac), None)


def paired_subscriptions(found: dict, pairings: list[Pairing]) -> list[Subscription]:
    """The subscriptions on the paired consoles' Dante cards."""
    records = [record for p in pairings if (record := card_record(found, p)) is not None]
    return subscriptions(found, records)


async def read_all_subscriptions() -> list[Subscription]:
    """Every subscription on every Dante device netaudio knows."""
    return subscriptions(await devices())


async def read_subscriptions(pairings: list[Pairing]) -> list[Subscription]:
    """The subscriptions on the paired consoles' Dante cards."""
    return paired_subscriptions(await devices(), pairings)
