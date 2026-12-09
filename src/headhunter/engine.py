"""The long-running Headhunter program.

Keeps one connection to every paired console, each with a mirror of the
parameters Headhunter depends on. Mirrors are read in full when a console
connects, then kept current from the console's own change reports. Dante
subscriptions are kept current from brcook-netaudio's event stream. Whenever
anything relevant changes, source names are recalculated; they are only written
if asked to.

In gain mode, trim movement on the selected channel is turned into whole gain
steps on the remote preamp feeding it, and once the trim knob has been still
for a few seconds, trim is put back where it was. Holding the phantom power
button toggles 48V on the same preamp. Gain, trim and phantom power are only
changed if asked to; otherwise Headhunter reports what it would do.

If a console disappears, its connection is retried until it comes back, at
whatever IP address it turns up at.
"""

import asyncio
import contextlib
import json
import logging
import os
import secrets
import shutil
import sys
from collections.abc import Callable
from pathlib import Path

from headhunter.consoles import locate
from headhunter import aes50, controls, dante, gain, network, renaming, root, routing, virgil
from headhunter.buttons import flash, gpio_name
from headhunter.dante import NetaudioError, Subscription
from headhunter.naming import PlannedName, apply_names, paths_for, plan_from_state
from headhunter.native import NATIVE_PORT, DefinitionRecord, NativeClient, Value, wing_hash
from headhunter.discovery import DiscoveredConsole, DiscoveredDanteDevice, discover_all
from headhunter.pairing import default_display_name, suggest_card
from headhunter.store import MASTER, SLAVE, Pairing, Settings, Store

log = logging.getLogger(__name__)

RETRY_SECONDS = 5.0  # Between attempts to find or reconnect to a console
READ_BATCH = 100  # Parameters read at once when a console connects
READ_TIMEOUT, SLOW_READ_TIMEOUT = 2.0, 5.0  # A second, slower try for anything that did not answer
CONFIG_POLL_SECONDS = 2.0  # How often to check the database for configuration changes
RENAMES_LOGGED_SEPARATELY = 4  # More renames than this at once are summed up in one line
NETAUDIO_RETRY_SECONDS = 2.0  # Between attempts to reach netaudio
UPDATE_CHECK_SECONDS = 3600.0  # netaudio checks GitHub once a day; asking it hourly is enough
UPDATE_FIRST_CHECK_SECONDS = 90.0  # netaudio makes its first check a minute after starting
RANGE_SECONDS = 5.0  # How often AES50 inputs' gain ranges are read again
INTERFACE_SECONDS = 2.0  # How often the network interfaces are read again
SETTLE_SECONDS = 0.5  # Wait for a burst of changes to finish before recalculating
FOLLOW_SECONDS = 0.1  # Same, for following the selected channel
RESTORE_SECONDS = 2.0  # How long the trim knob must be still before trim is restored
PHANTOM_HOLD_SECONDS = 2.0  # How long the phantom power button must be held, as on the console itself
DISPLAY_SECONDS = 3.0  # How long gain stays on the scribble strip after the last change
LIGHT_FLASHES, LIGHT_FLASH_SECONDS = 3, 0.25  # Strip lights flashing for gain mode and phantom power

OnChange = Callable[["ConsoleLink", str | None, Value, Value], None]


_MISSING = object()


class ConsoleLink:
    """A self-healing connection to one paired console, with a mirror of its state."""

    def __init__(
        self,
        pairing: Pairing,
        paths: list[str],
        on_change: OnChange,
        port: int = NATIVE_PORT,
    ) -> None:
        self.pairing = pairing
        self.port = port
        self.paths = paths
        self.on_change = on_change
        self.state: dict[str, Value] = {}
        self.client: NativeClient | None = None
        self._by_hash = {wing_hash(path): path for path in paths}

    @property
    def name(self) -> str:
        return self.pairing.display_name

    @property
    def connected(self) -> bool:
        return self.client is not None and not self.client.closed.is_set()

    async def run(self) -> None:
        """Connect, mirror, and reconnect whenever the connection drops. Runs until cancelled."""
        while True:
            ip = await self._find()
            client = NativeClient(ip, self.port, label=self.name, source=network.plan.mgmt_ip())
            try:
                if network.plan.chosen and client.source is None:
                    raise ConnectionError(f"the management interface {network.plan.mgmt} has no address")
                await client.connect()
                state = await self._read_all(client)
            except (OSError, TimeoutError, ConnectionError) as error:
                log.warning("Could not connect to %s at %s: %s", self.name, ip, error or type(error).__name__)
                await client.close()
                await asyncio.sleep(RETRY_SECONDS)
                continue

            self.state = state
            self.client = client
            log.info("Connected to %s at %s", self.name, ip)
            self._notify(None, None, None)
            try:
                async for event in client.events():
                    path = self._by_hash.get(event.hash)
                    # Button reports always count, even if they repeat: Headhunter's own flashes
                    # change a button's state without being reported, so a repeat can be a new press
                    if path is not None and (self.state.get(path) != event.value or path.endswith((".gpstate", ".gpio"))):
                        old = self.state.get(path)
                        self.state[path] = event.value
                        self._notify(path, old, event.value)
            finally:
                self.client = None
                await client.close()
            log.warning("Lost connection to %s; retrying", self.name)
            self._notify(None, None, None)
            await asyncio.sleep(RETRY_SECONDS)

    def _notify(self, path: str | None, old: Value, new: Value) -> None:
        """Report a change; a problem handling one change must never stop the connection."""
        try:
            self.on_change(self, path, old, new)
        except Exception:
            log.exception("Error handling a change to %s on %s", path, self.name)

    async def _read_all(self, client: NativeClient) -> dict[str, Value]:
        """Read every mirrored parameter, in batches. Anything that does not answer gets a
        second, slower try; anything still missing is logged and left out of the mirror."""
        state: dict[str, Value] = {}
        missing: list[str] = []
        for timeout, paths in ((READ_TIMEOUT, self.paths), (SLOW_READ_TIMEOUT, None)):
            paths = paths if paths is not None else missing
            missing = []
            for start in range(0, len(paths), READ_BATCH):
                batch = paths[start : start + READ_BATCH]
                values = await asyncio.gather(*(self._read(client, path, timeout) for path in batch))
                for path, value in zip(batch, values):
                    if value is _MISSING:
                        missing.append(path)
                    else:
                        state[path] = value
            if not missing:
                break
        if missing:
            log.warning("%s did not report %d parameters, e.g. %s", self.name, len(missing), ", ".join(missing[:3]))
        return state

    def watch(self, hash_: int, name: str) -> None:
        """Also report changes to a setting reached only by its address, under a made-up name."""
        self._by_hash[hash_] = name

    @staticmethod
    async def _read(client: NativeClient, path: str, timeout: float) -> Value:
        try:
            return await client.get(path, timeout)
        except TimeoutError:
            return _MISSING

    async def _find(self) -> str:
        """Discover the console's current IP, retrying until it answers."""
        while True:
            ips = await locate([self.pairing])
            if self.pairing.console_mac in ips:
                return ips[self.pairing.console_mac]
            log.warning("%s did not answer discovery; retrying", self.name)
            await asyncio.sleep(RETRY_SECONDS)


class Engine:
    """Everything Headhunter does while running."""

    def __init__(
        self,
        pairings: list[Pairing],
        write_names: bool = False,
        ports: dict[str, int] | None = None,
        write_gain: bool = False,
        restore_after: float | None = None,
        overrides: set[str] | None = None,
        store_path=None,
    ) -> None:
        """overrides names settings given on the command line, which configuration changes leave alone.
        With store_path, the database there is watched, and configuration changes applied while running."""
        self.pairings = list(pairings)
        self.write_names = write_names
        self.netaudio_error: str | None = "Not connected yet"  # Why netaudio can't be followed, if it can't
        self.netaudio_interface: dict | None = None  # What netaudio says about its Dante interface
        self._netaudio_task: asyncio.Task | None = None
        self.netaudio_update: dict | None = None  # A newer brcook-netaudio release, while there is one
        self._check_updates_now = asyncio.Event()
        self.dante_no_gateway = True
        self.follow_virgil = False
        self.web_password = ""  # The web page's password hash; empty while none is set
        self.netaudio_ui_port = 8743
        self.settings_listeners: list = []  # Called with the settings whenever they're applied, such as the web page's
        self.virgil: virgil.VirgilNetwork | None = None  # Virgil's choices, as last read
        self.virgil_problem: str | None = None  # Why they can't be followed right now
        self._manual = Settings()  # The interfaces chosen in Headhunter's own Setup
        self.route_note: str | None = None  # What happened when the Dante interface's default route was last removed
        self.write_gain = write_gain
        self.restore_after = RESTORE_SECONDS if restore_after is None else restore_after
        self._overrides = set(overrides or ())
        self._store_path = store_path
        self._ports = ports or {}
        self._running = False
        self.links: dict[str, ConsoleLink] = {}
        self._found_consoles: dict[str, DiscoveredConsole] = {}  # From the last search on the Setup page
        self._found_cards: dict[str, DiscoveredDanteDevice] = {}
        self._link_tasks: dict[str, asyncio.Task] = {}
        self.subscriptions: list[Subscription] = []
        self._dirty = asyncio.Event()
        self._reported: dict[tuple[str, int], tuple] = {}
        self._summaries: dict[str, str] = {}
        # Gain mode, per master console. Always off at startup (see the README's Startup section)
        self.gain_mode: dict[str, bool] = {}
        self._connected_before: set[str] = set()
        self.targets: dict[str, gain.Target | None] = {}
        self._follow_dirty = asyncio.Event()
        self._described: dict[str, str] = {}
        self._definitions: dict[tuple, DefinitionRecord] = {}
        self._ranges_dirty = asyncio.Event()  # A port changed somewhere; read gain ranges again now
        self._renaming = asyncio.Lock()  # One Dante card rename at a time
        self._routing_structures: dict[str, routing.Structure] = {}  # Per console MAC, read once per connection
        self._accumulators: dict[str, gain.Accumulators] = {}
        # Work for the gain worker, in order: ("trim", master, strip, delta) or ("restore", master, strip, None)
        self._work: asyncio.Queue[tuple[str, Pairing, gain.Strip, float | None]] = asyncio.Queue()
        self._dry_gains: dict[tuple[str, str], float] = {}  # What gain would be, in dry-run mode
        # Trim snapshots, per master console: what each strip's trim is put back to
        self._snapshots: dict[str, dict[str, float]] = {}
        # The strip being adjusted on each master console, and its restore timer
        self._adjusting: dict[str, gain.Strip] = {}
        # The slave consoles each adjustment and gain display depends on, so that losing one
        # slave console only stops what it feeds
        self._adjusting_consoles: dict[str, set[str]] = {}
        self._shown_consoles: dict[tuple[str, str], set[str]] = {}
        self._restore_timers: dict[str, asyncio.TimerHandle] = {}
        # Phantom power button holds in progress, and flashes being shown
        self._phantom_holds: dict[str, asyncio.TimerHandle] = {}
        self._flashes: set[asyncio.Task] = set()
        self._button_flashes: dict[str, asyncio.Task] = {}  # The phantom power button flash on each console
        # The custom control buttons using the phantom power GPIO, whether they can be used
        # (they must be push buttons), and the label last written to them
        self._phantom_buttons: dict[str, list[controls.Button]] = {}
        self._gain_buttons: dict[str, list[controls.Button]] = {}
        self._phantom_usable: dict[str, bool] = {}
        self._labels: dict[tuple[str, str], str] = {}  # (console, "gain" or "phantom") -> label last written
        self._scans: dict[str, asyncio.Task] = {}
        # Strip light flashes on a console take turns, so one never saves another's colours as the real ones
        self._light_locks: dict[str, asyncio.Lock] = {}

        # Gain displays on scribble strips: per master console, name path -> (real name, text shown, real icon)
        self._shown: dict[str, dict[str, tuple[Value, str, Value]]] = {}
        self._display_timers: dict[tuple[str, str], asyncio.TimerHandle] = {}
        for pairing in self.pairings:
            self._add(pairing)

    # --- Status, for the web page --------------------------------------------------------------

    def status(self) -> dict:
        """Everything the status page shows, as plain data."""
        consoles = []
        for pairing in self.pairings:
            mac = pairing.console_mac
            link = self.links.get(mac)
            connected = link is not None and link.connected
            entry = {
                "name": pairing.display_name,
                "console_name": pairing.console_name,
                "model": pairing.console_model,
                "role": pairing.role,
                "dante_name": pairing.dante_name,
                "connected": connected,
                "ip": link.client.host if connected else None,
            }
            if pairing.is_master:
                summary = self._summaries.get(mac, "")
                entry.update(
                    gain_button=gpio_name(pairing.gain_gpio) if pairing.gain_gpio else None,
                    phantom_button=gpio_name(pairing.phantom_gpio) if pairing.phantom_gpio else None,
                    gain_mode=self.gain_mode.get(mac, False),
                    names=summary.split(": ", 1)[1] if ": " in summary else summary,
                    selected=self._selected_status(pairing) if connected else None,
                )
            consoles.append(entry)
        return {
            "consoles": consoles,
            "writing": {"names": self.write_names, "gain": self.write_gain},
            "network": {
                "chosen": network.plan.chosen, "dante": network.plan.dante, "mgmt": network.plan.mgmt,
                "dante_default_route": network.plan.dante_has_default_route(), "route_note": self.route_note,
            },
            "netaudio_update": self.netaudio_update,
        }

    def _selected_status(self, master: Pairing) -> dict:
        selidx = self.links[master.console_mac].state.get("$ctl.$stat.selidx")
        target = self.targets.get(master.console_mac)
        status = {"strip": gain.strip_full_label(target.strip.label if target else gain.strip_label(selidx))}
        if target is None or not target.halves:
            # Not a Dante input at all, or a strip with no source
            status["reason"] = target.explanation if target else "It has no source."
            return status
        halves = target.halves
        status["stereo"] = len(halves) == 2
        status["sides"] = []
        for side, half in zip(("Left", "Right") if len(halves) == 2 else ("",), halves):
            entry = {"side": side, "source": half.source, "through": half.through, "chain": list(half.chain)}
            if half.preamp is None:
                entry["problem"] = half.problem
                entry["explanation"] = half.explanation
            else:
                slave = self.links[half.preamp.console.console_mac].state
                level = slave.get(f"{half.preamp.path}.g")
                entry["gain"] = level if isinstance(level, (int, float)) else None
                entry["phantom"] = bool(slave.get(f"{half.preamp.path}.vph"))
            status["sides"].append(entry)
        return status

    # --- Setup, for the web page ---------------------------------------------------------------

    def _master_by_name(self, name: str) -> tuple[Pairing, NativeClient]:
        """A master console by display name, and its connection. Raises ValueError if there is none."""
        pairing = next((p for p in self.pairings if p.display_name.lower() == name.lower()), None)
        if pairing is None or not pairing.is_master:
            raise ValueError(f"No master console called {name!r}")
        client = self.links[pairing.console_mac].client
        if client is None:
            raise ValueError(f"{pairing.display_name} is not connected")
        return pairing, client

    async def button_setup(self, name: str) -> dict:
        """A master console's custom control buttons, and which are Headhunter's."""
        pairing, client = self._master_by_name(name)
        buttons = await controls.survey(client, pairing)
        return {
            "console": pairing.display_name,
            "pages": controls.pages(pairing),
            "rows": list(controls.rows(pairing)),
            "gain_gpio": gpio_name(pairing.gain_gpio) if pairing.gain_gpio else None,
            "phantom_gpio": gpio_name(pairing.phantom_gpio) if pairing.phantom_gpio else None,
            "buttons": [
                {
                    "page": s.button.page, "number": s.button.number, "row": s.button.row,
                    "label": s.button.label, "mode": s.setup.mode, "name": s.setup.name,
                    "flag": s.setup.flag, "function": s.function,
                }
                for s in buttons
            ],
        }

    async def assign_button(self, name: str, role: str, button: controls.Button, gpio: int) -> None:
        """Make a custom control button Headhunter's gain mode or phantom power button, and save it.

        Gain mode is always a toggle and phantom power always a push button, since nothing else works.
        """
        if role not in ("gain", "phantom"):
            raise ValueError("The role must be gain or phantom")
        pairing, client = self._master_by_name(name)
        if button not in controls.all_buttons(pairing):
            raise ValueError(f"{pairing.display_name} has no {button.label}")
        gain_gpio = gpio if role == "gain" else pairing.gain_gpio
        phantom_gpio = gpio if role == "phantom" else pairing.phantom_gpio
        if gain_gpio is not None and gain_gpio == phantom_gpio:
            raise ValueError("Gain mode and phantom power need different GPIOs")
        label = controls.gain_label(False) if role == "gain" else controls.LABEL_DISABLED
        await controls.assign(client, button, gpio, push=role == "phantom", name=label)
        updated = Pairing(**{**pairing.__dict__, "gain_gpio": gain_gpio, "phantom_gpio": phantom_gpio})
        if self._store_path is not None:
            with Store(self._store_path) as store:
                store.set_buttons(pairing.console_mac, gain_gpio, phantom_gpio)
        await self.reconfigure([updated if p.console_mac == pairing.console_mac else p for p in self.pairings])
        self._scan_buttons(updated)
        log.info("%s: %s is now the %s button, on GPIO %s", pairing.display_name, button.label,
                 "gain mode" if role == "gain" else "phantom power", gpio_name(gpio))

    async def console_setup(self) -> dict:
        """Search the network, and list every console and Dante card found or remembered,
        with the current arrangement and recent history."""
        store_path = self._require_store()
        found_consoles, found_cards = await discover_all()
        self._found_consoles = {c.mac: c for c in found_consoles if c.mac}
        self._found_cards = {d.mac: d for d in found_cards if d.mac}
        with Store(store_path) as store:
            remembered = {p.console_mac: p for p in store.consoles()}
            master, slaves = store.arrangement()
            history = store.history(10)
        cards = {mac: {"mac": mac, "name": d.name, "found": True} for mac, d in self._found_cards.items()}
        for p in remembered.values():
            if p.dante_mac:
                cards.setdefault(p.dante_mac, {"mac": p.dante_mac, "name": p.dante_name, "found": False})
        consoles = []
        for mac in dict.fromkeys([*self._found_consoles, *remembered]):
            found, known = self._found_consoles.get(mac), remembered.get(mac)
            if known is not None:
                card, name = known.dante_mac, known.display_name
            else:
                paired = {p.dante_mac for p in remembered.values()}
                suggested = suggest_card(found, [d for d in found_cards if d.mac not in paired])
                card, name = (suggested.mac if suggested else None), default_display_name(found)
            consoles.append({
                "mac": mac,
                "console_name": found.name if found else known.console_name,
                "model": found.model if found else known.console_model,
                "ip": found.ip if found else None,
                "found": found is not None,
                "dante_mac": card,
                "display_name": name,
                "saved": known is not None,
            })
        return {"consoles": consoles, "cards": list(cards.values()), "master": master, "slaves": slaves, "history": history}

    async def save_arrangement(self, master: dict | None, slaves: list[dict]) -> bool:
        """Remember the master console and the slave consoles chosen, with their Dante cards and
        names, and make them the current arrangement. Each is a dict of console_mac, dante_mac
        and display_name; master can be None, and so can a dante_mac, for a console with no
        Dante card. Returns False if nothing changed."""
        store_path = self._require_store()
        picked = ([master] if master else []) + list(slaves)
        for key, what in (("console_mac", "console"), ("dante_mac", "Dante card"), ("display_name", "name")):
            values = [str(slot[key]).strip().lower() for slot in picked if slot.get(key)]
            if len(values) != len(set(values)):
                raise ValueError(f"Every console needs a different {what}")
        with Store(store_path) as store:
            remembered = {p.console_mac: p for p in store.consoles()}
            before = (store.arrangement(), {p.console_mac: (p.dante_mac, p.display_name) for p in remembered.values()})
            for slot in picked:
                store.remember(self._console(slot["console_mac"], remembered), self._card(slot["dante_mac"], remembered),
                               slot["display_name"])
            store.arrange(master["console_mac"] if master else None, [slot["console_mac"] for slot in slaves])
            changed = before != (store.arrangement(), {p.console_mac: (p.dante_mac, p.display_name) for p in store.consoles()})
            pairings, settings = store.pairings(), store.settings()
        if changed:
            await self.reconfigure(pairings, settings)
            log.info("Consoles saved: master %s, slaves %s",
                     next((p.display_name for p in pairings if p.role == MASTER), "none"),
                     ", ".join(p.display_name for p in pairings if p.role == SLAVE) or "none")
        return changed

    # --- Routing, for the web page ---------------------------------------------------------------

    def routing_consoles(self) -> list[dict]:
        """The consoles whose routing the page can show."""
        return [
            {"mac": p.console_mac, "name": p.display_name, "role": p.role,
             "connected": bool(self.links.get(p.console_mac) and self.links[p.console_mac].connected)}
            for p in self.pairings
        ]

    def _routing_link(self, console_mac: str) -> tuple[Pairing, NativeClient]:
        pairing = next((p for p in self.pairings if p.console_mac == console_mac), None)
        link = self.links.get(console_mac)
        if pairing is None or link is None:
            raise ValueError("No such console")
        if not link.connected or link.client is None:
            raise ValueError(f"{pairing.display_name} is not connected")
        return pairing, link.client

    async def console_routing(self, console_mac: str) -> dict:
        """A console's outputs and channel sources, as the console reports them now."""
        pairing, client = self._routing_link(console_mac)
        structure = self._routing_structures.get(console_mac)
        if structure is None:
            try:
                structure = await routing.discover(client.children)
            except TimeoutError as error:
                raise ValueError(f"{pairing.display_name} didn't describe its routing") from error
            self._routing_structures[console_mac] = structure
        values = await routing.read_values(client, structure.paths())
        return {"console": pairing.display_name, **routing.snapshot(structure, values)}

    async def change_routing(self, console_mac: str, changes: list[dict]) -> dict:
        """Change a console's routing. Returns the changes that didn't take."""
        pairing, client = self._routing_link(console_mac)
        checked = routing.check_changes(changes)
        for path, value in checked:
            log.info("Routing on %s: %s = %r", pairing.display_name, path, value)
        failed = await routing.apply(client, checked)
        for change in failed:
            log.warning("Routing on %s: %s stayed %r, not %r", pairing.display_name, change["path"], change["got"],
                        change["wanted"])
        # The console doesn't report Headhunter's own changes back to it, so the mirror is updated
        # here; naming and gain mode then follow the new routing, as they would a change on the console
        link = self.links[console_mac]
        refused = {change["path"] for change in failed}
        for path, value in checked:
            if path not in refused and path in link.state and link.state[path] != value:
                old = link.state[path]
                link.state[path] = value
                self._changed(link, path, old, value)
        return {"failed": failed}

    def _card_owner(self, dante_mac: str) -> Pairing:
        with Store(self._require_store()) as store:
            owner = next((p for p in store.consoles() if p.dante_mac == dante_mac), None)
        if owner is None:
            raise ValueError("Save the console with this Dante card first")
        return owner

    async def plan_dante_rename(self, dante_mac: str, new_name: str) -> dict:
        """What renaming a saved console's Dante card would move, without changing anything."""
        try:
            plan = await renaming.plan(self._card_owner(dante_mac), new_name.strip())
        except NetaudioError as error:
            raise ValueError(f"Could not read the Dante network: {error}") from error
        return {
            "old": plan.old_name,
            "new": plan.new_name,
            "affected": [
                {"device": device, "channels": sorted(s.rx_channel for s in plan.affected if s.rx_device == device)}
                for device in sorted({s.rx_device for s in plan.affected})
            ],
        }

    async def rename_dante(self, dante_mac: str, new_name: str) -> dict:
        """Rename a saved console's Dante card, move every subscription to the new name, and
        remember it. Returns the subscriptions that did not reconnect."""
        if self._renaming.locked():
            raise ValueError("Another Dante card is being renamed")
        async with self._renaming:
            owner = self._card_owner(dante_mac)
            try:
                plan = await renaming.plan(owner, new_name.strip())
                log.info("Renaming Dante card %s to %s, moving %d subscriptions", plan.old_name, plan.new_name,
                         len(plan.affected))
                failed = await renaming.execute(plan)
            except NetaudioError as error:
                raise ValueError(f"Could not rename {owner.dante_name}: {error}") from error
            with Store(self._require_store()) as store:
                store.set_dante_name(owner.console_mac, plan.new_name)
                pairings, settings = store.pairings(), store.settings()
            await self.reconfigure(pairings, settings)
        if failed:
            log.warning("Renamed Dante card to %s; %d subscriptions did not reconnect", plan.new_name, len(failed))
        else:
            log.info("Renamed Dante card to %s; every subscription reconnected", plan.new_name)
        return {
            "new": plan.new_name,
            "failed": [{"device": s.rx_device, "channel": s.rx_channel, "tx_channel": s.tx_channel} for s in failed],
        }

    async def use_arrangement(self, arrangement_id: int) -> None:
        with Store(self._require_store()) as store:
            changed = store.use_arrangement(arrangement_id)
            pairings, settings = store.pairings(), store.settings()
        if changed:
            await self.reconfigure(pairings, settings)
            log.info("Arrangement %d is in use again", arrangement_id)

    def _require_store(self):
        if self._store_path is None:
            raise ValueError("Console setup needs Headhunter's database")
        return self._store_path

    def _console(self, mac: str, remembered: dict[str, Pairing]) -> DiscoveredConsole:
        if mac in self._found_consoles:
            return self._found_consoles[mac]
        if mac in remembered:
            p = remembered[mac]
            return DiscoveredConsole("", p.console_name, p.console_model, p.console_serial, "", mac)
        raise ValueError("That console was not found; search again")

    def _card(self, mac: str | None, remembered: dict[str, Pairing]) -> DiscoveredDanteDevice | None:
        if not mac:
            return None  # No Dante card
        if mac in self._found_cards:
            return self._found_cards[mac]
        known = next((p for p in remembered.values() if p.dante_mac == mac), None)
        if known is not None:
            return DiscoveredDanteDevice(known.dante_name, None, mac, "")
        raise ValueError("That Dante card was not found; search again")

    async def clear_button(self, name: str, button: controls.Button) -> None:
        pairing, client = self._master_by_name(name)
        if button not in controls.all_buttons(pairing):
            raise ValueError(f"{pairing.display_name} has no {button.label}")
        await controls.clear(client, button)
        self._scan_buttons(pairing)
        log.info("%s: %s cleared", pairing.display_name, button.label)

    # --- Configuration --------------------------------------------------------------------------

    def _add(self, pairing: Pairing) -> None:
        """Start looking after a console."""
        mac = pairing.console_mac
        self.links[mac] = ConsoleLink(pairing, self._paths(pairing), self._changed, self._ports.get(mac, NATIVE_PORT))
        if pairing.is_master:
            self.gain_mode.setdefault(mac, False)
            self._accumulators.setdefault(mac, gain.Accumulators())
            self._snapshots.setdefault(mac, {})
            self._light_locks.setdefault(mac, asyncio.Lock())
            self._shown.setdefault(mac, {})
        if self._running:
            self._link_tasks[mac] = asyncio.create_task(self.links[mac].run(), name=f"link {pairing.display_name}")

    async def _drop(self, mac: str) -> None:
        """Stop looking after a console."""
        task = self._link_tasks.pop(mac, None)
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self.links.pop(mac, None)

    async def reconfigure(self, pairings: list[Pairing], settings: Settings | None = None) -> None:
        """Apply new configuration while running.

        A console whose configuration changes is treated like gain mode being turned off:
        anything in progress on it is stopped. A console that changes role is reconnected,
        since Headhunter watches different things on master and slave consoles.
        """
        old = {p.console_mac: p for p in self.pairings}
        new = {p.console_mac: p for p in pairings}
        for mac, before in old.items():
            after = new.get(mac)
            if after == before:
                continue
            if before.is_master and self.links.get(mac) is not None:
                self._stop_gain_mode(before)
            if after is None:
                await self._drop(mac)
                log.info("%s is no longer paired", before.display_name)
            elif (after.role, after.console_model) != (before.role, before.console_model):
                await self._drop(mac)
                self._add(after)
                log.info("%s is now %s; reconnecting", after.display_name, after.role)
            else:
                self.links[mac].pairing = after
                log.info("%s: configuration changed", after.display_name)
        for mac, after in new.items():
            if mac not in old:
                self._add(after)
                log.info("%s paired", after.display_name)
        self.pairings = list(pairings)
        if settings is not None:
            self._apply_settings(settings)
        self._changed()

    async def save_setting(self, key: str, text: str) -> None:
        """Save one setting, and apply it."""
        with Store(self._require_store()) as store:
            store.set_setting(key, text)
            settings = store.settings()
        self._apply_settings(settings)

    async def set_writing(self, names: bool | None = None, gain: bool | None = None) -> dict:
        """Turn writing names or changing gain on or off, now and from now on. This replaces a
        command-line choice made for this run."""
        store_path = self._require_store()
        with Store(store_path) as store:
            for key, value in (("write_names", names), ("write_gain", gain)):
                if value is not None:
                    store.set_setting(key, "on" if value else "off")
                    self._overrides.discard(key)
            settings = store.settings()
        self._apply_settings(settings)
        self._changed()
        return {"names": self.write_names, "gain": self.write_gain}

    def _apply_settings(self, settings: Settings) -> None:
        self.web_password = settings.web_password
        self.netaudio_ui_port = settings.netaudio_ui_port
        for listener in self.settings_listeners:
            listener(settings)
        if (settings.netaudio_socket or dante.SOCKET) != dante.socket_path:
            dante.configure(settings.netaudio_socket or None)
            if self._netaudio_task is not None:
                self._netaudio_task.cancel()  # Following starts again on the new socket
                self._netaudio_task = asyncio.create_task(self._follow_netaudio(), name="netaudio")
        self._manual = settings
        if settings.follow_virgil != self.follow_virgil:
            self.follow_virgil = settings.follow_virgil
            self.route_note = None
            if settings.follow_virgil:
                log.info("Following Virgil's network choices")
                from headhunter import root

                if root.has_block():
                    asyncio.ensure_future(self.restore_dante_route())  # Virgil looks after DHCP from now on
                asyncio.ensure_future(self._follow_virgil())
            else:
                log.info("Using the interfaces chosen in Headhunter's Setup again")
                self.virgil, self.virgil_problem = None, None
                self.dante_no_gateway = not settings.dante_no_gateway  # Applied below
        if self.follow_virgil:
            return self._apply_writing(settings)
        if settings.dante_no_gateway != self.dante_no_gateway:
            self.dante_no_gateway = settings.dante_no_gateway
            self.route_note = None
            if not settings.dante_no_gateway:
                asyncio.ensure_future(self.restore_dante_route())
            elif network.plan.dante_has_default_route():
                asyncio.ensure_future(self.fix_dante_route())
        chosen = (settings.dante_interface, settings.mgmt_interface, settings.web_interfaces)
        if chosen != (network.plan.dante, network.plan.mgmt, network.plan.web):
            old_mgmt = network.plan.mgmt
            network.configure(*chosen)
            log.info("Interfaces: Dante %s, management %s, web page on %s", settings.dante_interface or "not chosen",
                     settings.mgmt_interface or "not chosen",
                     settings.web_interfaces if isinstance(settings.web_interfaces, str) else ", ".join(settings.web_interfaces))
            if settings.mgmt_interface != old_mgmt:
                self._reconnect_all()
            self.route_note = None
            if self.dante_no_gateway and network.plan.dante_has_default_route():
                asyncio.ensure_future(self.fix_dante_route())
        self._apply_writing(settings)

    def _apply_writing(self, settings: Settings) -> None:
        for name in ("write_names", "write_gain", "restore_after"):
            value = getattr(settings, name)
            if name in self._overrides or getattr(self, name) == value:
                continue
            setattr(self, name, value)
            log.info("Setting %s is now %s", name, value)
            if name == "write_gain":
                for pairing in self.pairings:
                    if pairing.is_master:
                        self._stop_gain_mode(pairing)

    def _stop_gain_mode(self, master: Pairing) -> None:
        """Turn gain mode off on a console, as if its button had been pressed."""
        mac = master.console_mac
        if not self.gain_mode.get(mac):
            return
        self.gain_mode[mac] = False
        self._accumulators[mac].reset()
        self._restore_now(master)
        self._cancel_phantom_hold(master)
        self._unshow_all(master)
        log.info("%s: gain mode off", master.display_name)

    async def _watch_config(self) -> None:
        """Apply configuration changes made elsewhere, such as from another headhunter command."""
        with Store(self._store_path) as store:
            version = store.data_version()
            while True:
                await asyncio.sleep(CONFIG_POLL_SECONDS)
                try:
                    current = store.data_version()
                    if current != version:
                        version = current
                        await self.reconfigure(store.pairings(), store.settings())
                except Exception:
                    log.exception("Error applying configuration changes")

    @staticmethod
    def _paths(pairing: Pairing) -> list[str]:
        paths = paths_for(pairing) + gain.preamp_paths(pairing)
        if pairing.is_master:
            paths += gain.master_paths(pairing) + controls.mode_paths(pairing)
        return list(dict.fromkeys(paths))  # Without duplicates, in order

    def _changed(
        self, link: ConsoleLink | None = None, path: str | None = None, old: Value = None, new: Value = None
    ) -> None:
        self._dirty.set()
        self._follow_dirty.set()
        if link is not None and (path is None or path.startswith("$stat.") or path.endswith(".$ract")):
            self._ranges_dirty.set()  # A connection, a port or remote control changed
        if link is not None and path is None:
            self._routing_structures.pop(link.pairing.console_mac, None)  # Read it again after a reconnect
        if link is not None and path is None and link.pairing.is_master:
            if link.connected:
                self._fresh_connection(link)
                self._scan_buttons(link.pairing)
            else:
                self._forget(link.pairing)
        if link is not None and path is not None and link.pairing.is_master and path.startswith("$ctl.user."):
            self._scan_buttons(link.pairing)  # A button's function changed
        if link is not None and path is not None and link.pairing.is_master:
            self._button_changed(link.pairing, path, old, new)
            self._trim_changed(link, path, old, new)
        if link is not None and path is None and not link.connected:
            # A console dropped out: stop the adjustments and gain displays that depend on it
            lost = link.pairing.console_mac
            for master_mac in list(self._adjusting):
                if lost in self._adjusting_consoles.get(master_mac, set()):
                    self._restore_now(self.links[master_mac].pairing)
            for (master_mac, name_path), consoles in list(self._shown_consoles.items()):
                if lost in consoles and name_path in self._shown.get(master_mac, {}):
                    kind, number = name_path.split(".")[:2]
                    self._work.put_nowait(("unshow", self.links[master_mac].pairing, gain.Strip(kind, int(number)), None))

    def _trim_changed(self, link: ConsoleLink, path: str, old: Value, new: Value) -> None:
        """In gain mode, turn trim movement on the selected strip into gain; any other
        trim change is a real trim change, so it updates the snapshot instead."""
        master = link.pairing
        if path == "$ctl.$stat.selidx":
            self._accumulators[master.console_mac].reset()  # Never carry movement over to another channel
            self._restore_now(master)
            self._cancel_phantom_hold(master)  # A hold applies to the channel it started on
            return
        if not self.gain_mode[master.console_mac] or not path.endswith(".in.set.trim"):
            return
        if not isinstance(new, (int, float)):
            return
        snapshot = self._snapshots[master.console_mac]
        strip = gain.strip_from_selidx(link.state.get("$ctl.$stat.selidx"))
        preamps = []
        if strip is not None and path == f"{strip.kind}.{strip.number}.in.set.trim" and isinstance(old, (int, float)):
            preamps = self._resolve(master, strip).preamps
        if not preamps:
            snapshot[path] = float(new)  # A real trim change; never undo it
            return
        snapshot.setdefault(path, float(old))
        self._adjusting[master.console_mac] = strip
        self._adjusting_consoles[master.console_mac] = {p.console.console_mac for p in preamps}
        self._work.put_nowait(("trim", master, strip, float(new) - float(old)))
        self._schedule_restore(master, strip)

    def _resolve(self, master: Pairing, strip: gain.Strip) -> gain.Target:
        states = {mac: l.state for mac, l in self.links.items() if l.connected}
        if master.console_mac not in states:
            return gain.Target(strip, None, f"{master.display_name} is not connected")
        return gain.resolve(strip, master, self.pairings, self.subscriptions, states)

    def _schedule_restore(self, master: Pairing, strip: gain.Strip) -> None:
        """(Re)start the countdown to restoring a strip's trim."""
        timer = self._restore_timers.pop(master.console_mac, None)
        if timer is not None:
            timer.cancel()
        self._restore_timers[master.console_mac] = asyncio.get_running_loop().call_later(
            self.restore_after, self._work.put_nowait, ("restore", master, strip, None)
        )

    def _restore_now(self, master: Pairing) -> None:
        """Restore the strip being adjusted straight away, if there is one."""
        strip = self._adjusting.get(master.console_mac)
        if strip is None:
            return
        timer = self._restore_timers.pop(master.console_mac, None)
        if timer is not None:
            timer.cancel()
        self._work.put_nowait(("restore", master, strip, None))

    def _scan_buttons(self, master: Pairing) -> None:
        """Look up which custom control buttons are Headhunter's, in the background."""
        previous = self._scans.pop(master.console_mac, None)
        if previous is not None:
            previous.cancel()
        self._scans[master.console_mac] = self._start_flash(self._scan(master))

    async def _scan(self, master: Pairing) -> None:
        mac = master.console_mac
        client = self.links[mac].client
        if client is None:
            return
        try:
            buttons = await controls.gpio_buttons(client, master)
        except (ConnectionError, TimeoutError):
            return
        # Watch every GPIO button's flag, so that changing one (say, from push to toggle) is noticed
        for button, setup in buttons:
            if setup.flag_address is not None:
                self.links[mac].watch(setup.flag_address, f"{button.path}.gpio")
        on_gpio = lambda gpio: [(b, s.gpio[1]) for b, s in buttons if s.gpio is not None and s.gpio[0] == gpio]
        if master.gain_gpio is not None:
            for button, push in on_gpio(master.gain_gpio):
                if push:
                    log.warning("%s: %s is a push button on the gain mode GPIO; gain mode needs a toggle",
                                master.display_name, button.label)
            self._gain_buttons[mac] = [button for button, _ in on_gpio(master.gain_gpio)]
        self._clear_labels(mac)  # Write labels again, to buttons that may be new
        if master.phantom_gpio is None:
            self._update_label(master)
            return
        found = on_gpio(master.phantom_gpio)
        self._phantom_buttons[mac] = [button for button, _ in found]
        toggles = [button for button, push in found if not push]
        usable = not toggles
        if toggles:
            log.warning("%s: %s is a toggle on the phantom power GPIO; phantom power is off until it is a push button",
                        master.display_name, ", ".join(button.label for button in toggles))
            self._cancel_phantom_hold(master)
        elif self._phantom_usable.get(mac) is False:
            log.info("%s: the phantom power button is a push button again; phantom power is back on", master.display_name)
        elif not found:
            log.info("%s: no custom control button uses GPIO %s, the phantom power GPIO",
                     master.display_name, gpio_name(master.phantom_gpio))
        self._phantom_usable[mac] = usable
        self._update_label(master)

    def _clear_labels(self, mac: str) -> None:
        for which in ("gain", "phantom"):
            self._labels.pop((mac, which), None)

    def _update_label(self, master: Pairing) -> None:
        """Label the gain mode button with whether gain mode is on, and the phantom power button
        with what pressing it will do now."""
        mac = master.console_mac
        link = self.links.get(mac)
        if not self.write_gain or link is None or link.client is None:
            return
        gain_mode = self.gain_mode.get(mac, False)
        self._write_label(link.client, mac, "gain", self._gain_buttons.get(mac), controls.gain_label(gain_mode))
        if not self._phantom_usable.get(mac):
            return
        target = self.targets.get(mac)
        phantoms = None
        if target is not None and target.preamps:
            phantoms = [bool(self.links[p.console.console_mac].state.get(f"{p.path}.vph")) for p in target.preamps]
        self._write_label(link.client, mac, "phantom", self._phantom_buttons.get(mac), controls.phantom_label(gain_mode, phantoms))

    def _write_label(self, client: NativeClient, mac: str, which: str, buttons, label: str) -> None:
        if not buttons or self._labels.get((mac, which)) == label:
            return
        for button in buttons:
            client.set(f"{button.path}.name", label)
        self._labels[(mac, which)] = label

    def _fresh_connection(self, link: ConsoleLink) -> None:
        """Every connection to a master console starts from a blank slate, as at startup:
        a gain mode button that is already on is noted, and ignored."""
        master = link.pairing
        when = "reconnect" if master.console_mac in self._connected_before else "boot"
        self._connected_before.add(master.console_mac)
        if master.gain_gpio is not None and link.state.get(f"$ctl.gpio.{master.gain_gpio}.gpstate"):
            log.info("%s: gain mode toggle ON at %s; ignoring", master.display_name, when)

    def _forget(self, master: Pairing) -> None:
        """A master console dropped off the network: abandon everything in progress on it.
        Nothing is finished or restored when it comes back."""
        mac = master.console_mac
        self._clear_labels(mac)
        if self.gain_mode[mac]:
            log.warning("%s: gain mode off; everything in progress is abandoned", master.display_name)
        self.gain_mode[mac] = False
        self._accumulators[mac].reset()
        self._adjusting.pop(mac, None)
        self._adjusting_consoles.pop(mac, None)
        for key in [key for key in self._shown_consoles if key[0] == mac]:
            del self._shown_consoles[key]
        self._snapshots[mac] = {}
        self._shown[mac] = {}
        self._cancel_phantom_hold(master)
        for timers in (self._restore_timers, self._phantom_holds):
            timer = timers.pop(mac, None)
            if timer is not None:
                timer.cancel()
        for key in [key for key in self._display_timers if key[0] == mac]:
            self._display_timers.pop(key).cancel()

    def _button_changed(self, master: Pairing, path: str, old: Value, new: Value) -> None:
        """Turn gain mode on or off when its button changes, and time holds of the phantom
        power button. Only a change counts, never a button's state at startup, so a
        gain mode button left on needs pressing twice."""
        if master.phantom_gpio is not None and path == f"$ctl.gpio.{master.phantom_gpio}.gpstate":
            self._phantom_button(master, old, new)
            return
        if master.gain_gpio is None or path != f"$ctl.gpio.{master.gain_gpio}.gpstate":
            return
        link = self.links[master.console_mac]
        if not old and new:
            self.gain_mode[master.console_mac] = True
            self._accumulators[master.console_mac].reset()
            # Snapshot every trim; adjustments are made relative to these, and they are restored to them
            self._snapshots[master.console_mac] = {
                path: float(value)
                for path, value in link.state.items()
                if path.endswith(".in.set.trim") and isinstance(value, (int, float))
            }
            log.info("%s: gain mode on", master.display_name)
            if self.write_gain:
                self._start_flash(self._flash_layer(master))
        elif old and not new:
            if not self.gain_mode[master.console_mac]:
                return  # The button was on at startup, so gain mode was never on: nothing has changed
            self._stop_gain_mode(master)  # An adjustment in progress is cancelled, and trim restored
            if self.write_gain:
                self._start_flash(self._flash_layer(master))

    def _phantom_button(self, master: Pairing, old: Value, new: Value) -> None:
        """Pressing starts the countdown to toggling phantom power; releasing early cancels it.
        A press always stops a confirmation flash still running on the button, so the flash can
        never get in the way of switching phantom power straight back."""
        if new:
            flashing = self._button_flashes.pop(master.console_mac, None)
            if flashing is not None:
                flashing.cancel()
            # Every press report starts a hold, whatever Headhunter last heard: a release during
            # a flash may never be reported, so the button's previous state cannot be trusted
            if master.console_mac in self._phantom_holds or not self.gain_mode[master.console_mac]:
                return  # Already timing this press, or outside gain mode, where the button does nothing
            if self._phantom_usable.get(master.console_mac) is False:
                log.warning("%s: phantom power button ignored; it must be a push button", master.display_name)
                return
            strip = gain.strip_from_selidx(self.links[master.console_mac].state.get("$ctl.$stat.selidx"))
            if strip is None:
                return
            self._phantom_holds[master.console_mac] = asyncio.get_running_loop().call_later(
                PHANTOM_HOLD_SECONDS, self._phantom_held, master, strip
            )
        else:
            self._cancel_phantom_hold(master)

    def _phantom_held(self, master: Pairing, strip: gain.Strip) -> None:
        self._phantom_holds.pop(master.console_mac, None)
        self._work.put_nowait(("phantom", master, strip, None))

    def _cancel_phantom_hold(self, master: Pairing) -> None:
        timer = self._phantom_holds.pop(master.console_mac, None)
        if timer is not None:
            timer.cancel()

    async def run(self) -> None:
        if not any(p.is_master for p in self.pairings):
            log.warning("There is no master console, so no sources will be named")
        self._running = True
        for mac, link in self.links.items():
            self._link_tasks[mac] = asyncio.create_task(link.run(), name=f"link {link.name}")
        tasks = []
        for pairing in self.pairings:
            if pairing.is_master and pairing.gain_gpio is None:
                log.warning("%s has no gain mode button; choose one with: headhunter buttons %s --gain <A-D>",
                            pairing.display_name, pairing.display_name)
        self._netaudio_task = asyncio.create_task(self._follow_netaudio(), name="netaudio")
        tasks += [
            asyncio.create_task(self._watch_netaudio_updates(), name="netaudio updates"),
            asyncio.create_task(self._naming(), name="naming"),
            asyncio.create_task(self._following(), name="following"),
            asyncio.create_task(self._gain_worker(), name="gain"),
            asyncio.create_task(self._ranges(), name="ranges"),
            asyncio.create_task(self._watch_interfaces(), name="interfaces"),
        ]
        if self._store_path is not None:
            tasks.append(asyncio.create_task(self._watch_config(), name="configuration"))
        try:
            # Waiting this way, rather than with gather(), means stopping Headhunter does not
            # cancel the console connections before the finally block has used them
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
            for task in done:
                task.result()  # Re-raise whatever stopped it
        finally:
            # Put real channel names back before disconnecting, so a clean exit leaves nothing behind
            for pairing in self.pairings:
                if pairing.is_master:
                    with contextlib.suppress(ConnectionError, TimeoutError):
                        await self._unshow_now(pairing)
                        self.gain_mode[pairing.console_mac] = False
                        self._update_label(pairing)
                        if (client := self.links[pairing.console_mac].client) is not None:
                            await client.flush()
            netaudio, self._netaudio_task = self._netaudio_task, None
            tasks.append(netaudio)
            for task in [*tasks, *self._link_tasks.values()]:
                task.cancel()
            self._running = False
            for task in tasks:
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    # --- Network interfaces, for the web page ------------------------------------------------------

    async def network_setup(self) -> dict:
        """The machine's interfaces, and which ones Headhunter uses for what."""
        await asyncio.to_thread(network.refresh)
        plan = network.plan
        return {
            "interfaces": [i.describe() for i in plan.interfaces if not i.loopback],
            "dante": plan.dante, "mgmt": plan.mgmt, "web": plan.web, "chosen": plan.chosen,
            "netaudio": self._netaudio_status(),
            "dante_no_gateway": self.dante_no_gateway,
            "follow_virgil": self.follow_virgil,
            "virgil": None if self.virgil is None else {
                "manages_gateway": self.virgil.manages_gateway, "manages_lease_names": self.virgil.manages_lease_names},
            "virgil_problem": self.virgil_problem,
            "manual": {"dante": self._manual.dante_interface, "mgmt": self._manual.mgmt_interface,
                       "web": self._manual.web_interfaces, "dante_no_gateway": self._manual.dante_no_gateway},
            "dante_default_route": plan.dante_has_default_route(),
            "route_note": self.route_note,
            "route_command": self.route_command() if plan.chosen else None,
        }

    async def save_network(self, dante: str, mgmt: str, web: str | list[str], no_gateway: bool = True) -> dict:
        """Choose the Dante, management and web interfaces."""
        store_path = self._require_store()
        await asyncio.to_thread(network.refresh)
        known = {i.name for i in network.plan.interfaces}
        dante, mgmt = network.parse_interface(dante), network.parse_interface(mgmt)
        if bool(dante) != bool(mgmt):
            raise ValueError("Choose both the Dante and the management interface")
        if dante and dante == mgmt:
            raise ValueError("The Dante and management interfaces must be different")
        names = web if isinstance(web, list) else []
        for name in (dante, mgmt, *names):
            if name and name not in known:
                raise ValueError(f"There is no interface called {name}")
        if dante in names:
            raise ValueError("The page is never offered on the Dante interface")
        with Store(store_path) as store:
            store.set_setting("dante_interface", dante)
            store.set_setting("mgmt_interface", mgmt)
            store.set_setting("web_interfaces", ",".join(names) if isinstance(web, list) else "all")
            store.set_setting("dante_no_gateway", "on" if no_gateway else "off")
            settings = store.settings()
        self._apply_settings(settings)
        self._changed()
        return await self.network_setup()

    @staticmethod
    def _root_helper() -> list[str]:
        """How to run headhunter-root: where the service says it is, from beside this Python, as in
        a venv, or from the PATH."""
        if os.environ.get("HEADHUNTER_ROOT_HELPER"):
            return [os.environ["HEADHUNTER_ROOT_HELPER"]]
        beside = Path(sys.executable).parent / "headhunter-root"
        return [str(beside) if beside.exists() else (shutil.which("headhunter-root") or "headhunter-root")]

    def route_command(self, restore: bool = False) -> str:
        """The command headhunter-root needs, to run by hand."""
        job = ["dante-route-restore"] if restore else ["dante-route", network.plan.dante, network.plan.mgmt]
        return " ".join(["sudo", *self._root_helper(), *job])

    async def fix_dante_route(self) -> dict:
        """Keep the Dante interface from being a default route, with headhunter-root."""
        if not network.plan.chosen:
            raise ValueError("Choose the Dante and management interfaces first")
        return await self._run_root(["dante-route", network.plan.dante, network.plan.mgmt], restore=False)

    async def restore_dante_route(self) -> dict:
        """Take Headhunter's nogateway block out of dhcpcd.conf, with headhunter-root."""
        return await self._run_root(["dante-route-restore"], restore=True)

    async def _run_root(self, job: list[str], restore: bool) -> dict:
        """Run headhunter-root. The service asks headhunter-root.service, named in
        HEADHUNTER_ROOT_UNIT; otherwise it runs through sudo, without asking for a password.
        Where neither is allowed, the note says what to run."""
        unit = os.environ.get("HEADHUNTER_ROOT_UNIT")
        ok, text, answered = await (self._ask_root_unit(unit, job) if unit else self._ask_sudo(job))
        if ok:
            self.route_note = text or "Nothing to change"
            log.info("Dante interface's default route: %s", self.route_note.replace("\n", "; "))
        elif answered:
            self.route_note = f"headhunter-root: {text}"
            log.warning("headhunter-root couldn't change the Dante interface's default route: %s", text)
        else:
            self.route_note = f"Headhunter can't do this itself here. Run: {self.route_command(restore)}"
            log.warning("Could not change the Dante interface's default route (%s). Run: %s", text,
                        self.route_command(restore))
        await asyncio.to_thread(network.refresh)
        self._changed()
        return {"ok": ok, "note": self.route_note}

    async def _ask_sudo(self, job: list[str]) -> tuple[bool, str, bool]:
        """Run headhunter-root through sudo. Returns whether it worked, what it said, and whether
        headhunter-root itself answered."""
        command = ["sudo", "-n", *self._root_helper(), *job]
        try:
            process = await asyncio.create_subprocess_exec(
                *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            out, err = await asyncio.wait_for(process.communicate(), 30)
        except (OSError, TimeoutError) as error:
            return False, str(error), False
        return process.returncode == 0, (out or err).decode(errors="replace").strip(), False

    async def _ask_root_unit(self, unit: str, job: list[str]) -> tuple[bool, str, bool]:
        """Write the request for headhunter-root, start its unit, and read its result."""
        request = {"id": secrets.token_hex(8), "job": job[0]}
        if job[0] == "dante-route":
            request.update(dante=job[1], mgmt=job[2])
        try:
            await asyncio.to_thread(root.write_atomically, root.REQUEST, json.dumps(request) + "\n", False)
            process = await asyncio.create_subprocess_exec(
                "systemctl", "start", unit, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            _, err = await asyncio.wait_for(process.communicate(), 60)
        except (OSError, TimeoutError) as error:
            return False, str(error), False
        try:
            result = json.loads(await asyncio.to_thread(root.RESULT.read_text))
        except (OSError, ValueError):
            result = None
        if isinstance(result, dict) and result.get("id") == request["id"]:
            return bool(result.get("ok")), "\n".join(map(str, result.get("lines") or [])), True
        return False, err.decode(errors="replace").strip() or f"{unit} gave no result", False

    async def _follow_virgil(self) -> bool:
        """Read Virgil's network choices and use them. When they can't be trusted, the last ones
        stay in use. Returns whether anything changed."""
        try:
            found = await asyncio.to_thread(virgil.read)
        except virgil.NotAvailable as error:
            changed = self.virgil_problem != str(error)
            if changed:
                log.warning("%s; keeping the interfaces in use", error)
            self.virgil_problem = str(error)
            return changed
        changed = found != self.virgil or self.virgil_problem is not None
        self.virgil, self.virgil_problem = found, None
        if (found.dante, found.mgmt, found.web) != (network.plan.dante, network.plan.mgmt, network.plan.web):
            old_mgmt = network.plan.mgmt
            network.configure(found.dante, found.mgmt, found.web)
            log.info("Interfaces from Virgil: Dante %s, management %s", found.dante, found.mgmt)
            if found.mgmt != old_mgmt:
                self._reconnect_all()
            changed = True
        if changed:
            self._changed()
        return changed

    async def set_follow_virgil(self, on: bool) -> dict:
        await self.save_setting("follow_virgil", "on" if on else "off")
        if on:
            await self._follow_virgil()
        return await self.network_setup()

    def _reconnect_all(self) -> None:
        """Drop every console connection, so each reconnects from the management interface."""
        for link in self.links.values():
            if link.client is not None:
                asyncio.ensure_future(link.client.close())

    async def _watch_interfaces(self) -> None:
        """Read the network interfaces regularly. Reconnect consoles when the management
        interface's address changes."""
        address = network.plan.mgmt_ip()
        if self.follow_virgil:
            await self._follow_virgil()
        elif self.dante_no_gateway and network.plan.dante_has_default_route():
            await self.fix_dante_route()
        while True:
            await asyncio.sleep(INTERFACE_SECONDS)
            changed = await asyncio.to_thread(network.refresh)
            if self.follow_virgil:
                changed |= await self._follow_virgil()
            if not changed:
                continue
            self._changed()
            if network.plan.mgmt_ip() != address:
                address = network.plan.mgmt_ip()
                self._reconnect_all()

    async def _ranges(self) -> None:
        """Keep every connected console's AES50 input gain ranges in its mirror. A range shows
        whether the console controls that input's gain, and in what steps. Ranges change with
        what is connected, and with remote control on another console, so they are read again
        regularly, and straight away when a port or a connection changes."""
        while True:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._ranges_dirty.wait(), RANGE_SECONDS)
            self._ranges_dirty.clear()
            changed = False
            for link in list(self.links.values()):
                if link.connected and link.client is not None:
                    with contextlib.suppress(ConnectionError):
                        changed |= await self._read_ranges(link)
            if changed:
                self._changed()

    @staticmethod
    async def _read_ranges(link: ConsoleLink) -> bool:
        """Read one console's AES50 input gain ranges into its mirror. Returns whether any changed."""
        changed = False
        for port in aes50.PORTS:
            keys = [f"io.in.{port}.{n}.g{aes50.RANGE}" for n in range(1, aes50.CHANNELS + 1)]
            if link.state.get(f"$stat.{port}.stat") != "OK":
                for key in keys:
                    changed |= link.state.pop(key, None) is not None
                continue
            definitions = await asyncio.gather(
                *(link.client.define(wing_hash(key.removesuffix(aes50.RANGE)), READ_TIMEOUT) for key in keys),
                return_exceptions=True,
            )
            for key, definition in zip(keys, definitions):
                if isinstance(definition, DefinitionRecord) and definition.steps:
                    found = (float(definition.minimum), float(definition.maximum), int(definition.steps))
                    if link.state.get(key) != found:
                        link.state[key] = found
                        changed = True
        return changed

    def _netaudio_status(self) -> dict:
        """Whether netaudio is being followed, and whether it watches Headhunter's Dante interface."""
        watched = (self.netaudio_interface or {}).get("name")
        mismatch = None
        if self.netaudio_error is None and network.plan.chosen and watched != network.plan.dante:
            mismatch = (f"netaudio watches {watched or 'every interface'}, and Headhunter's Dante interface is "
                        f"{network.plan.dante}")
        return {"socket": dante.socket_path, "error": self.netaudio_error, "interface": self.netaudio_interface,
                "mismatch": mismatch}

    async def _check_netaudio_updates(self) -> bool:
        """Ask netaudio whether a newer release is out. Returns whether netaudio has checked GitHub yet."""
        try:
            found = await dante.updates()
        except NetaudioError:
            return False  # Following netaudio reports why
        if (found and found.get("checked") is None and self.netaudio_update
                and found.get("running") == self.netaudio_update["running"]):
            return False  # Restarted, not upgraded: the notice stands until netaudio checks again
        update = None
        if found and found.get("available") is True and found.get("latest"):
            update = {"latest": str(found["latest"]), "running": str(found.get("running") or ""),
                      "url": found.get("url") if isinstance(found.get("url"), str) else None,
                      "command": dante.UPGRADE_COMMAND}
        if update != self.netaudio_update:
            if update:
                log.info("brcook-netaudio %s is available (this machine runs %s). Upgrade with: %s",
                         update["latest"], update["running"] or "an older release", dante.UPGRADE_COMMAND)
            elif self.netaudio_update:
                log.info("brcook-netaudio is up to date")
            self.netaudio_update = update
            self._changed()
        return found is None or found.get("checked") is not None

    async def _watch_netaudio_updates(self) -> None:
        """Ask netaudio about newer releases hourly, and soon after it starts or comes back."""
        while True:
            checked = await self._check_netaudio_updates()
            wait = UPDATE_CHECK_SECONDS if checked else UPDATE_FIRST_CHECK_SECONDS
            self._check_updates_now.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._check_updates_now.wait(), wait)

    async def _follow_netaudio(self) -> None:
        """Follow netaudio's devices, keeping the paired cards' subscriptions current. netaudio
        restarts its services when its interface changes, which ends the stream: it's followed again."""
        while True:
            try:
                self.netaudio_interface = await dante.dante_interface()
                if self.netaudio_interface.get("state") == "waiting_for_address":
                    raise NetaudioError(f"netaudio is waiting for an address on {self.netaudio_interface.get('name')}")
                async for found in dante.follow():
                    if self.netaudio_error is not None:
                        self.netaudio_error = None
                        log.info("Following netaudio at %s", dante.socket_path)
                        self._check_updates_now.set()  # netaudio may have just been upgraded
                        if mismatch := self._netaudio_status()["mismatch"]:
                            log.warning("%s", mismatch)
                        self._changed()
                    subscriptions = dante.paired_subscriptions(found, self.pairings)
                    if subscriptions != self.subscriptions:
                        if self.subscriptions:
                            log.info("Dante subscriptions changed")
                        self.subscriptions = subscriptions
                        self._changed()
                error = "netaudio closed the event stream"
            except NetaudioError as failure:
                error = str(failure)
            except Exception as failure:
                log.exception("Error following netaudio")
                error = f"Error following netaudio: {failure}"
            if error != self.netaudio_error:
                log.warning("%s; trying again every %.0f seconds", error, NETAUDIO_RETRY_SECONDS)
                self.netaudio_error = error
                self._changed()
            await asyncio.sleep(NETAUDIO_RETRY_SECONDS)

    async def _naming(self) -> None:
        while True:
            await self._dirty.wait()
            await asyncio.sleep(SETTLE_SECONDS)
            self._dirty.clear()
            try:
                await self._update_names()
            except Exception:
                log.exception("Error updating source names")

    def plans(self) -> list[PlannedName]:
        """The names Headhunter wants right now, from connected consoles only."""
        states = {mac: link.state for mac, link in self.links.items() if link.connected}
        return plan_from_state(self.pairings, self.subscriptions, states)

    async def _update_names(self) -> None:
        plans = self.plans()
        self._report(plans)
        if not self.write_names:
            return
        to_write = [p for p in plans if p.needs_writing]
        if not to_write:
            return
        clients = {mac: link.client for mac, link in self.links.items() if link.client is not None}
        try:
            failed = await apply_names(to_write, clients)
        except (ConnectionError, TimeoutError) as error:
            log.warning("Could not write names: %s", error or type(error).__name__)
            return
        written = [plan for plan in to_write if plan not in failed]
        for plan in written:
            # The console never reports our own writes back, so update the mirror ourselves
            self.links[plan.console.console_mac].state[f"io.in.MOD.{plan.dante_input}.name"] = plan.planned
        for console in {plan.console.console_mac: plan.console for plan in written}.values():
            mine = [plan for plan in written if plan.console is console]
            if len(mine) > RENAMES_LOGGED_SEPARATELY:
                log.info("%s: renamed %d Dante inputs", console.display_name, len(mine))
                continue
            for plan in mine:
                log.info("%s MOD %d: %r -> %r", console.display_name, plan.dante_input, plan.current, plan.planned)
        for plan in failed:
            log.warning("%s MOD %d: wanted %r, reads back differently", plan.console.display_name, plan.dante_input, plan.planned)
        self._changed()  # Recalculate, so the summary reflects what is now on the console

    async def _gain_worker(self) -> None:
        """Do queued gain changes and trim restores one at a time, in order, so they never overlap."""
        while True:
            kind, master, strip, delta = await self._work.get()
            try:
                if kind == "trim":
                    await self._apply_trim(master, strip, delta)
                elif kind == "restore":
                    await self._restore_trim(master, strip)
                elif kind == "unshow":
                    await self._unshow(master, strip)
                else:
                    await self._toggle_phantom(master, strip)
            except (ConnectionError, TimeoutError) as error:
                self._accumulators[master.console_mac].reset()
                action = {"trim": "change gain", "restore": "restore trim", "phantom": "change 48V",
                          "unshow": "restore a channel name"}[kind]
                log.warning("Could not %s: %s", action, error or type(error).__name__)
            except Exception:
                self._accumulators[master.console_mac].reset()
                log.exception("Error handling %s on %s", kind, master.display_name)

    async def _toggle_phantom(self, master: Pairing, strip: gain.Strip) -> None:
        """Toggle phantom power on a strip's remote preamp, and confirm it by flashing the button."""
        if not self.gain_mode[master.console_mac]:
            return
        target = self._resolve(master, strip)
        preamps = target.preamps
        if not preamps:
            log.info("%s %s: no 48V: %s", master.display_name, strip.label, target.reason)
            return
        # On a stereo strip both sides switch together: off if both are on, otherwise on
        wanted = 0 if all(self.links[p.console.console_mac].state.get(f"{p.path}.vph") for p in preamps) else 1
        labels = " + ".join(p.label for p in preamps)
        if not self.write_gain:
            log.info("%s %s: would turn %s 48V %s", master.display_name, strip.label, labels, "on" if wanted else "off")
            return
        confirmed = True
        for preamp in preamps:
            link = self.links[preamp.console.console_mac]
            if link.client is None:
                raise ConnectionError(f"Not connected to {preamp.console.display_name}")
            link.client.set(f"{preamp.path}.vph", wanted)
            actual = await link.client.get(f"{preamp.path}.vph")
            link.state[f"{preamp.path}.vph"] = actual  # Never reported back to us
            if actual != wanted:
                confirmed = False
                log.warning("%s: 48V did not turn %s", preamp.label, "on" if wanted else "off")
        self._described[master.console_mac] = await self._description(master)
        if not confirmed:
            return  # No flash: not everything changed
        log.info("%s %s: %s 48V %s", master.display_name, strip.label, labels, "on" if wanted else "off")
        self._update_label(master)
        await self._show(master, strip, preamps)
        master_client = self.links[master.console_mac].client
        if master_client is not None and master.phantom_gpio is not None:
            previous = self._button_flashes.pop(master.console_mac, None)
            if previous is not None:
                previous.cancel()
            self._button_flashes[master.console_mac] = self._start_flash(
                self._flash(master_client, master.phantom_gpio, "on" if wanted else "off")
            )
        self._start_flash(self._flash_lights(master, [f"{strip.kind}.{strip.number}"], gain.RED))

    def _start_flash(self, coroutine) -> asyncio.Task:
        """Run a flash alongside everything else, keeping hold of it until it finishes."""
        task = asyncio.create_task(coroutine)
        self._flashes.add(task)
        task.add_done_callback(self._flashes.discard)
        return task

    async def _layer_strips(self, master: Pairing) -> list[str]:
        """The strips on the faders right now, across every fader section, as path prefixes like ch.13."""
        client = self.links[master.console_mac].client
        strips = []
        for section, faders in gain.layer_sections(master):
            layer = await self._maybe(client, f"$ctl.layer.{section}.sel")
            if layer is None:
                continue
            offset = await self._maybe(client, f"$ctl.layer.{section}.{layer}.ofs") or 0
            for position in range(offset + 1, offset + faders + 1):
                base = f"$ctl.layer.{section}.{layer}.{position}"
                strip = gain.layer_strip(await self._maybe(client, f"{base}.type"), await self._maybe(client, f"{base}.i"))
                if strip is not None and strip not in strips:
                    strips.append(strip)
        return strips

    @staticmethod
    async def _maybe(client: NativeClient | None, path: str) -> Value:
        """Read a parameter that may not exist on every console; None if it does not answer."""
        if client is None:
            return None
        try:
            return await client.get(path, timeout=1.0)
        except TimeoutError:
            return None

    async def _flash_layer(self, master: Pairing) -> None:
        """Flash every channel on the faders white, to show gain mode turning on or off."""
        try:
            strips = await self._layer_strips(master)
        except ConnectionError:
            return
        await self._flash_lights(master, strips, gain.WHITE)

    async def _flash_lights(self, master: Pairing, strips: list[str], colour: int) -> None:
        """Flash strip lights in one colour: save each strip's colour and light, turn the lights
        on in that colour, flash them off and on three times, ending off, then put everything back.

        strips are path prefixes such as "ch.13". A colour or light someone changes meanwhile is kept:
        Headhunter's own flash writes never reach the mirror, but other changes do, so each light is
        put back to what the mirror says, which is the original unless someone changed it.
        """
        if not strips:
            return
        link = self.links[master.console_mac]
        async with self._light_locks[master.console_mac]:
            client = link.client
            if client is None:
                return
            try:
                # Read every colour and light at once, so the flash starts without waiting
                paths = [f"{base}.{setting}" for base in strips for setting in ("col", "led")]
                values = await asyncio.gather(*(self._maybe(client, path) for path in paths))
                original = {path: value for path, value in zip(paths, values) if value is not None}
                lights = [path for path in original if path.endswith(".led")]
                # Each step goes in one message, so every light changes together
                try:
                    client.set_many((path, colour if path.endswith(".col") else 1) for path in original)
                    for _ in range(LIGHT_FLASHES):
                        await asyncio.sleep(LIGHT_FLASH_SECONDS)
                        self._set_lights(client, lights, 0)
                        await asyncio.sleep(LIGHT_FLASH_SECONDS)
                        self._set_lights(client, lights, 1)
                    await asyncio.sleep(LIGHT_FLASH_SECONDS)
                    self._set_lights(client, lights, 0)  # End dark
                    await asyncio.sleep(LIGHT_FLASH_SECONDS)
                finally:
                    client.set_many((path, link.state.get(path, value)) for path, value in original.items())
                    await client.flush()
            except ConnectionError:
                pass  # The console went away; nothing is restored when it comes back

    @staticmethod
    def _set_lights(client: NativeClient, lights: list[str], on: int) -> None:
        client.set_many((path, on) for path in lights)

    @staticmethod
    async def _flash(client: NativeClient, gpio: int, pattern: str) -> None:
        try:
            await flash(client, gpio, pattern)
        except ConnectionError:
            pass  # The console went away; nothing to confirm to

    async def _restore_trim(self, master: Pairing, strip: gain.Strip) -> None:
        """Put a strip's trim back to its snapshot, and discard any leftover movement."""
        if self._adjusting.get(master.console_mac) == strip:
            del self._adjusting[master.console_mac]
            self._adjusting_consoles.pop(master.console_mac, None)
        self._accumulators[master.console_mac].reset()
        path = f"{strip.kind}.{strip.number}.in.set.trim"
        snapshot = self._snapshots[master.console_mac].get(path)
        link = self.links[master.console_mac]
        current = link.state.get(path)
        if snapshot is None or not isinstance(current, (int, float)) or abs(current - snapshot) < 0.05:
            return
        if not self.write_gain:
            log.info("%s %s: would put trim back %+.1f -> %+.1f dB", master.display_name, strip.label, current, snapshot)
            return
        if link.client is None:
            raise ConnectionError(f"Not connected to {master.display_name}")
        link.client.set(path, float(snapshot))
        actual = await link.client.get(path)
        link.state[path] = actual  # Never reported back to us, so update the mirror ourselves
        if not isinstance(actual, (int, float)) or abs(actual - snapshot) > 0.05:
            log.warning("%s %s: trim not back to %+.1f dB, reads %s", master.display_name, strip.label, snapshot, actual)
            return
        log.info("%s %s: trim back to %+.1f dB", master.display_name, strip.label, actual)

    async def _apply_trim(self, master: Pairing, strip: gain.Strip, delta: float) -> None:
        if not self.gain_mode[master.console_mac] or self._adjusting.get(master.console_mac) != strip:
            return  # Turned off, or interrupted, since this was queued
        target = self._resolve(master, strip)
        preamps = target.preamps
        if not preamps:
            return  # Trim is just trim on this channel
        changed = False
        for preamp in preamps:  # Both sides of a stereo strip, each in its own steps
            changed |= await self._move_preamp(master, strip, preamp, delta)
        if changed and self.write_gain:
            self._described[master.console_mac] = await self._description(master)  # So the change is not logged twice
            await self._show(master, strip, preamps)

    async def _move_preamp(self, master: Pairing, strip: gain.Strip, preamp: gain.Preamp, delta: float) -> bool:
        """Add trim movement to one preamp's total, applying any whole steps. Returns whether gain changed."""
        accumulators = self._accumulators[master.console_mac]
        definition = await self._definition(preamp)
        if definition is None or not definition.steps or definition.steps < 2:
            log.warning("%s: range unknown, not changing", preamp.label)
            return False
        steps = gain.Steps(definition.minimum, definition.maximum, definition.steps)
        key = (preamp.console.console_mac, preamp.path)
        moved = accumulators.add(key, delta, steps.step)
        if moved == 0:
            return False

        link = self.links[preamp.console.console_mac]
        current = self._dry_gains.get(key, link.state.get(f"{preamp.path}.g")) if not self.write_gain \
            else link.state.get(f"{preamp.path}.g")
        if not isinstance(current, (int, float)):
            return False
        wanted = steps.move(current, moved)
        if wanted == current:
            log.info("%s %s: %s at %+.1f dB, end of range", master.display_name, strip.label, preamp.label, current)
            return False

        if not self.write_gain:
            self._dry_gains[key] = wanted
            log.info("%s %s: would set %s %+.1f -> %+.1f dB", master.display_name, strip.label, preamp.label, current, wanted)
            return False

        if link.client is None:
            raise ConnectionError(f"Not connected to {preamp.console.display_name}")
        link.client.set(f"{preamp.path}.g", float(wanted))
        actual = await link.client.get(f"{preamp.path}.g")
        link.state[f"{preamp.path}.g"] = actual  # The console never reports our own changes back
        if not isinstance(actual, (int, float)) or abs(actual - wanted) > 0.01:
            accumulators.reset()  # Never build on a change we could not confirm
            log.warning("%s: wanted %+.1f dB, reads %s", preamp.label, wanted, actual)
            return True
        log.info("%s %s: %s %+.1f -> %+.1f dB", master.display_name, strip.label, preamp.label, current, actual)
        return True

    async def _show(self, master: Pairing, strip: gain.Strip, preamps: list[gain.Preamp]) -> None:
        """Show a preamp's gain and phantom power on a strip's scribble strip, for a few seconds.

        The channel's icon is hidden meanwhile, so the text has the whole scribble strip.
        """
        link = self.links[master.console_mac]
        base = f"{strip.kind}.{strip.number}"
        if link.state.get(f"{base}.clink") or link.client is None:
            return  # A linked channel shows its source's name, so the display would never be seen
        states = [self.links[p.console.console_mac].state for p in preamps]
        text = gain.display_text(
            [state.get(f"{p.path}.g") for p, state in zip(preamps, states)],
            [state.get(f"{p.path}.vph") for p, state in zip(preamps, states)],
        )
        name_path, icon_path = f"{base}.name", f"{base}.icon"
        shown = self._shown[master.console_mac]
        if name_path in shown:
            real_name, _, real_icon = shown[name_path]
        else:
            real_name, real_icon = link.state.get(name_path, ""), link.state.get(icon_path, gain.NO_ICON)
        link.client.set(name_path, text)
        link.state[name_path] = text  # Never reported back to us
        if link.state.get(icon_path, gain.NO_ICON) != gain.NO_ICON:
            link.client.set(icon_path, gain.NO_ICON)
            link.state[icon_path] = gain.NO_ICON
        shown[name_path] = (real_name, text, real_icon)
        self._shown_consoles[(master.console_mac, name_path)] = {p.console.console_mac for p in preamps}
        key = (master.console_mac, name_path)
        timer = self._display_timers.pop(key, None)
        if timer is not None:
            timer.cancel()
        self._display_timers[key] = asyncio.get_running_loop().call_later(
            DISPLAY_SECONDS, self._work.put_nowait, ("unshow", master, strip, None)
        )

    async def _unshow(self, master: Pairing, strip: gain.Strip) -> None:
        """Put a strip's real name and icon back, unless someone has changed them in the meantime."""
        name_path = f"{strip.kind}.{strip.number}.name"
        icon_path = f"{strip.kind}.{strip.number}.icon"
        timer = self._display_timers.pop((master.console_mac, name_path), None)
        if timer is not None:
            timer.cancel()
        entry = self._shown[master.console_mac].get(name_path)
        if entry is None:
            return
        real_name, text, real_icon = entry
        link = self.links[master.console_mac]
        if not link.connected:
            return  # Forgotten when the connection drops; nothing is restored when it comes back
        # Each is only put back if it is still as Headhunter left it; a change made meanwhile stays
        if link.state.get(name_path) == text:
            link.client.set(name_path, real_name)
            link.state[name_path] = real_name
        if real_icon != gain.NO_ICON and link.state.get(icon_path) == gain.NO_ICON:
            link.client.set(icon_path, real_icon)
            link.state[icon_path] = real_icon
        self._shown[master.console_mac].pop(name_path, None)
        self._shown_consoles.pop((master.console_mac, name_path), None)

    def _unshow_all(self, master: Pairing) -> None:
        """Queue every gain display on a console to be taken down straight away."""
        for name_path in list(self._shown[master.console_mac]):
            kind, number = name_path.split(".")[:2]
            self._work.put_nowait(("unshow", master, gain.Strip(kind, int(number)), None))

    async def _unshow_now(self, master: Pairing) -> None:
        """Take down every gain display on a console immediately, bypassing the queue."""
        for name_path in list(self._shown[master.console_mac]):
            kind, number = name_path.split(".")[:2]
            await self._unshow(master, gain.Strip(kind, int(number)))
        client = self.links[master.console_mac].client
        if client is not None:
            await client.flush()

    async def _following(self) -> None:
        while True:
            await self._follow_dirty.wait()
            await asyncio.sleep(FOLLOW_SECONDS)
            self._follow_dirty.clear()
            for pairing in self.pairings:
                if pairing.is_master:
                    try:
                        await self._follow(pairing)
                    except (ConnectionError, TimeoutError):
                        pass  # Followed again when the console reconnects
                    except Exception:
                        log.exception("Error following %s", pairing.display_name)

    async def _follow(self, master: Pairing) -> None:
        """Work out what the trim knob on the selected channel would control, and report it if that changed."""
        if not self.links[master.console_mac].connected:
            self.targets[master.console_mac] = None
            return
        description = await self._description(master)
        self._update_label(master)
        if self._described.get(master.console_mac) != description:
            self._described[master.console_mac] = description
            log.info("%s", description)

    async def _description(self, master: Pairing) -> str:
        """What the trim knob on a master console's selected strip controls, in words; updates self.targets."""
        selidx = self.links[master.console_mac].state.get("$ctl.$stat.selidx")
        strip = gain.strip_from_selidx(selidx)
        if strip is None:
            self.targets[master.console_mac] = None
            return f"{master.display_name} {gain.strip_label(selidx)}: trim only: {gain.no_source_reason(selidx)}"
        target = self._resolve(master, strip)
        self.targets[master.console_mac] = target
        if not target.preamps:
            return f"{master.display_name} {strip.label}: trim only: {target.reason}"
        described = [await self._describe(preamp) for preamp in target.preamps]
        stereo = " (stereo)" if len(target.halves) == 2 else ""
        return f"{master.display_name} {strip.label}{stereo} -> " + " + ".join(described)

    async def _describe(self, preamp: gain.Preamp) -> str:
        """A preamp's gain, phantom power and range, e.g. for the log."""
        link = self.links[preamp.console.console_mac]
        level = link.state.get(f"{preamp.path}.g")
        phantom = "on" if link.state.get(f"{preamp.path}.vph") else "off"
        text = f"{preamp.label}: {level:+.1f} dB, 48V {phantom}"
        definition = await self._definition(preamp)
        if definition is not None and definition.steps and definition.steps > 1:
            step = (definition.maximum - definition.minimum) / (definition.steps - 1)
            device = link.state.get(f"$stat.{preamp.group}.dev") if preamp.group in gain.AES50_PORTS else ""
            text += f" ({device + ', ' if device else ''}{definition.minimum:+g} to {definition.maximum:+g}, {step:g} dB steps)"
        return text

    async def _definition(self, preamp: gain.Preamp) -> DefinitionRecord | None:
        """A preamp's range and step size. An AES50 input's come from the mirror, which keeps
        them current; a local input's are read once and cached."""
        link = self.links[preamp.console.console_mac]
        mirrored = aes50.gain_range(link.state, preamp.group, preamp.number)
        if mirrored is not None:
            minimum, maximum, steps = mirrored
            return DefinitionRecord(0, 0, "g", "", 0x11, minimum, maximum, steps)
        device = link.state.get(f"$stat.{preamp.group}.dev") if preamp.group in gain.AES50_PORTS else None
        key = (preamp.console.console_mac, preamp.group, device, preamp.number if device else None)
        if key not in self._definitions:
            if link.client is None:
                return None
            try:
                self._definitions[key] = await link.client.define(wing_hash(f"{preamp.path}.g"))
            except (TimeoutError, ConnectionError):
                return None
        return self._definitions[key]

    def _waiting(self, receiver: Pairing) -> dict[str, int]:
        """Dante inputs on a console fed by paired consoles that are not connected, by sender."""
        by_dante_name = {p.dante_name: p for p in self.pairings}
        waiting: dict[str, int] = {}
        for sub in self.subscriptions:
            if sub.rx_device != receiver.dante_name or not sub.connected:
                continue
            sender = by_dante_name.get(sub.tx_device)
            if sender is not None and sender is not receiver and not self.links[sender.console_mac].connected:
                waiting[sender.display_name] = waiting.get(sender.display_name, 0) + 1
        return waiting

    def _report(self, plans: list[PlannedName]) -> None:
        """Log what each Dante input should be called, but only when that changes."""
        for pairing in self.pairings:
            if not pairing.is_master or not self.links[pairing.console_mac].connected:
                continue
            mine = [p for p in plans if p.console is pairing]
            summary = (
                f"{pairing.display_name}: {len(mine) + sum(self._waiting(pairing).values())} Dante inputs "
                f"from paired consoles; {sum(not p.skipped and p.current == p.planned for p in mine)} named "
                f"correctly, {sum(p.needs_writing for p in mine)} to rename, {sum(p.skipped for p in mine)} skipped"
            )
            for sender, count in sorted(self._waiting(pairing).items()):
                summary += f", {count} waiting for {sender}"
            if self._summaries.get(pairing.console_mac) != summary:
                self._summaries[pairing.console_mac] = summary
                log.info("%s", summary)
        for plan in plans:
            key = (plan.console.console_mac, plan.dante_input)
            summary = (plan.current, plan.planned, plan.linked, plan.paired_with)
            if self._reported.get(key) == summary:
                continue
            self._reported[key] = summary
            where = f"{plan.console.display_name} MOD {plan.dante_input}"
            if plan.paired_with is not None:
                log.info("%s: not named, stereo with MOD %d", where, plan.paired_with)
            elif plan.linked:
                log.info("%s: %r skipped, linked on %s", where, plan.planned, ", ".join(plan.linked))
            elif plan.current != plan.planned and not self.write_names:
                log.info("%s: would rename %r -> %r", where, plan.current, plan.planned)


async def run(
    write_names: bool | None = None,
    write_gain: bool | None = None,
    restore_after: float | None = None,
    stats_minutes: float | None = None,
    port: int | None = None,
) -> None:
    """Run Headhunter. Settings come from the database; any given here override them for this run."""
    with Store() as store:
        pairings = store.pairings()
        settings = store.settings()
        path = store.path
    network.configure(settings.dante_interface, settings.mgmt_interface, settings.web_interfaces)
    if not network.plan.chosen:
        log.warning("Choose the Dante and management interfaces in Setup; until then Headhunter uses every interface")
    given = {"write_names": write_names, "write_gain": write_gain, "restore_after": restore_after,
             "stats_minutes": stats_minutes}
    overrides = {name for name, value in given.items() if value is not None}
    value = {name: given[name] if name in overrides else getattr(settings, name) for name in given}
    log.info("Starting with %d paired consoles; names will %sbe written; gain will %sbe changed",
             len(pairings), "" if value["write_names"] else "not ", "" if value["write_gain"] else "not ")
    engine = Engine(
        pairings, value["write_names"], write_gain=value["write_gain"], restore_after=value["restore_after"],
        overrides=overrides, store_path=path,
    )
    engine._apply_settings(settings)  # The network, polling and Virgil settings
    stats_minutes = value["stats_minutes"]

    from headhunter.web import LogBuffer, WebServer

    logs = LogBuffer()
    logging.getLogger("headhunter").addHandler(logs)
    web = WebServer(engine, port or settings.web_port, logs=logs, tls_dir=path.parent / "tls",
                    https=settings.web_https, web_name=settings.web_name)
    try:
        await web.start()
    except OSError as error:
        raise SystemExit(
            f"Could not start the web page on port {web.port}: {error.strerror or error}. "
            "Choose another with --port, or: headhunter settings web_port <port>"
        ) from None
    from headhunter.mdns import Advertiser

    advertiser = Advertiser(settings.web_name, web.port, network.plan.web_addresses())
    try:
        await advertiser.start()
    except OSError as error:
        log.warning("Could not advertise the status page on the network: %s", error)
    if advertiser.host:
        log.info("Status page at %s://%s:%d", web.scheme, advertiser.host, web.port)
    else:
        log.info("Status page on port %d", web.port)
    if not pairings:
        log.info("No consoles are set up yet; choose them on the status page's Setup tab")

    async def follow_web_interfaces() -> None:
        """Advertise the page again when the web interfaces or their addresses change."""
        while True:
            await asyncio.sleep(INTERFACE_SECONDS)
            wanted = network.plan.web_addresses()
            if wanted != advertiser.addresses:
                await advertiser.stop()
                advertiser.addresses = wanted
                with contextlib.suppress(OSError):
                    await advertiser.start()

    following = asyncio.create_task(follow_web_interfaces())
    try:
        await _run(engine, stats_minutes)
    finally:
        following.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await following
        await advertiser.stop()
        await web.stop()
        logging.getLogger("headhunter").removeHandler(logs)


async def _run(engine: Engine, stats_minutes: float) -> None:
    if not stats_minutes:
        await engine.run()
        return
    from headhunter.stats import report

    reporter = asyncio.create_task(report(engine, stats_minutes))
    try:
        await engine.run()
    finally:
        reporter.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await reporter
