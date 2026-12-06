"""Gain mode: working out which remote preamp the trim knob controls.

For the selected channel on a master console, Headhunter follows its active
source (main or alt) to a Dante input, then hop by hop back to where the signal
comes from: across Dante subscriptions and AES50 cables, through each console's
routing, to a preamp. Every way that trace can break has a reason, so Headhunter
can always say why trim is not controlling gain. The same trace tells naming which
console and source a signal comes from.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field

from headhunter import aes50
from headhunter.dante import Subscription
from headhunter.native import Value
from headhunter.store import GPIO_COUNT, Pairing

State = Mapping[str, Value]

# Source groups with preamps Headhunter can control
PREAMP_GROUPS = ("LCL", "A", "B", "C")
AES50_PORTS = ("A", "B", "C")
AES50_INPUTS = 48

# Local inputs by console model; the full-size Wing has 8, the Rack and Compact 24
LOCAL_INPUTS = {"wing-rack": 24, "wing-compact": 24}
LOCAL_INPUTS_DEFAULT = 8

# Short preamp names, matching the abbreviations in source names: RACK L1, RACK A8
PREAMP_ABBREVIATIONS = {"LCL": "L", "A": "A", "B": "B", "C": "C"}
STEREO_GROUPS = {"BUS", "MAIN", "MTX", "SEND", "MON"}


# Full names, for the status page
GROUP_FULL_NAMES = {
    "LCL": "Local", "A": "AES50 A", "B": "AES50 B", "C": "AES50 C", "AUX": "Aux",
    "SC": "StageConnect", "USB": "USB", "CRD": "Card", "MOD": "Dante", "PLAY": "USB player",
    "AES": "AES/EBU", "USR": "User signal", "OSC": "Oscillator", "BUS": "Bus", "MAIN": "Main",
    "MTX": "Matrix", "SEND": "FX send", "MON": "Monitor",
}
STRIP_FULL_NAMES = {"CH": "Channel", "AUX": "Aux", "BUS": "Bus", "MAIN": "Main", "MTX": "Matrix"}


USER_SIGNALS = 24  # USR entries 1-24 are user signals; 25-56 are user patches
USER_ENTRIES = 56


def user_entry(number: int, mode: Value) -> tuple[str, int, str]:
    """How the console names a user signal or patch entry: ("US" or "UP", number, side).

    Patches are numbered from 1 (entry 25 is patch 1). Each entry is mono, but an odd
    entry and the next one can be linked as a stereo pair, which takes the odd entry's
    number, with L and R; side is "" for a mono entry.
    """
    patch = number > USER_SIGNALS
    index = number - USER_SIGNALS if patch else number
    kind = "UP" if patch else "US"
    if mode in ("ST", "M/S"):
        return kind, index if index % 2 else index - 1, "L" if index % 2 else "R"
    return kind, index, ""


def user_full_label(number: int, mode: Value) -> str:
    kind, index, side = user_entry(number, mode)
    name = "User patch" if kind == "UP" else "User signal"
    return f"{name} {index}" + {"L": " left", "R": " right", "": ""}[side]


# Groups that can be switched to mono, and the node holding each one's switch
MONO_SWITCHES = {"BUS": "bus", "MAIN": "main", "MTX": "mtx"}
MONO_SWITCH_COUNTS = {"BUS": 16, "MAIN": 4, "MTX": 8}


def is_mono(group: Value, number: Value, state: State | None) -> bool:
    """Whether a bus, main or matrix source is mono. Its two source entries then carry the
    same signal, and are named without a side."""
    if group not in MONO_SWITCHES or not isinstance(number, int) or state is None:
        return False
    return bool(state.get(f"{MONO_SWITCHES[group]}.{(number + 1) // 2}.busmono"))


def mono_switch_paths() -> list[str]:
    return [f"{node}.{n}.busmono" for group, node in MONO_SWITCHES.items() for n in range(1, MONO_SWITCH_COUNTS[group] + 1)]


def source_full_label(group: Value, number: Value, state: State | None = None) -> str:
    """A source's full name, with the side for stereo halves: USB 3, Bus 1 right, or Bus 1 when mono."""
    name = GROUP_FULL_NAMES.get(group, str(group))
    if is_mono(group, number, state):
        return f"{name} {(number + 1) // 2}"
    if group in STEREO_GROUPS and isinstance(number, int):
        return f"{name} {(number + 1) // 2} {'left' if number % 2 else 'right'}"
    return f"{name} {number}"


def strip_full_label(label: str) -> str:
    """CH 13 -> Channel 13, AUX 2 -> Aux 2, and so on."""
    kind, _, rest = label.partition(" ")
    return f"{STRIP_FULL_NAMES.get(kind, kind)} {rest}".strip()


def source_label(group: Value, number: Value, state: State | None = None) -> str:
    """A short name for a source, with the side for stereo halves: USB 3, BUS 1R, or BUS 1 when mono."""
    if is_mono(group, number, state):
        return f"{group} {(number + 1) // 2}"
    if group in STEREO_GROUPS and isinstance(number, int):
        return f"{group} {(number + 1) // 2}{'L' if number % 2 else 'R'}"
    return f"{group} {number}"


@dataclass(frozen=True)
class Strip:
    """A channel strip with a source: an input channel or an aux channel."""

    kind: str  # "ch" or "aux"
    number: int

    @property
    def label(self) -> str:
        return f"{self.kind.upper()} {self.number}"


def strip_from_selidx(selidx: Value) -> Strip | None:
    """The strip for a $ctl.$stat.selidx value: 1-40 are channels, 41-48 aux channels.

    Buses, mains and so on have no source, so they have no strip here.
    """
    if not isinstance(selidx, int):
        return None
    if 1 <= selidx <= 40:
        return Strip("ch", selidx)
    if 41 <= selidx <= 48:
        return Strip("aux", selidx - 40)
    return None


# What the selected strip index means beyond input and aux channels
OTHER_STRIPS = [("BUS", 49, 16), ("MAIN", 65, 4), ("MTX", 69, 8)]


def strip_label(selidx: Value) -> str:
    """A label for any selected strip, such as CH 3, AUX 1 or BUS 16."""
    strip = strip_from_selidx(selidx)
    if strip is not None:
        return strip.label
    if isinstance(selidx, int):
        for kind, first, count in OTHER_STRIPS:
            if first <= selidx < first + count:
                return f"{kind} {selidx - first + 1}"
    return f"strip {selidx}"


def no_source_reason(selidx: Value) -> str:
    """Why a selected strip that is not an input or aux channel has no remote gain:
    buses, mains and matrices have no source."""
    return "no source"


@dataclass(frozen=True)
class Preamp:
    """A preamp on a paired console."""

    console: Pairing
    group: str
    number: int

    @property
    def path(self) -> str:
        return f"io.in.{self.group}.{self.number}"

    @property
    def label(self) -> str:
        return f"{self.console.display_name} {PREAMP_ABBREVIATIONS[self.group]}{self.number}"

    @property
    def full_label(self) -> str:
        return f"{self.console.display_name} {GROUP_FULL_NAMES[self.group]} {self.number}"


@dataclass(frozen=True)
class Steps:
    """A preamp's range: valid gains are minimum, minimum + step, ... up to maximum."""

    minimum: float
    maximum: float
    count: int

    @property
    def step(self) -> float:
        return (self.maximum - self.minimum) / (self.count - 1)

    def move(self, gain: float, steps: int) -> float:
        """The gain `steps` whole steps away from `gain`, kept within the range.

        Steps count from the bottom of the range, not from zero, so the
        result is always a value the preamp can really be set to.
        """
        index = round((gain - self.minimum) / self.step)
        index = max(0, min(self.count - 1, index + steps))
        return round(self.minimum + index * self.step, 3)


@dataclass(frozen=True)
class Target:
    """What the trim knob on a strip would control: a preamp, or the reason there is none."""

    strip: Strip
    preamp: Preamp | None
    reason: str | None = None  # Short, for the log
    explanation: str | None = None  # In full, for the status page
    through: str | None = None  # The user patch in between, if any, e.g. "user patch 1 left"
    halves: tuple = ()  # For each Dante input the strip takes: one, or two for a stereo strip

    @property
    def preamps(self) -> list["Preamp"]:
        """Every preamp the trim knob controls: one, or two on a stereo strip."""
        if self.halves:
            return [half.preamp for half in self.halves if half.preamp is not None]
        return [self.preamp] if self.preamp is not None else []


def local_inputs(pairing: Pairing) -> int:
    return LOCAL_INPUTS.get(pairing.console_model, LOCAL_INPUTS_DEFAULT)


def master_paths(pairing: Pairing) -> list[str]:
    """Everything gain mode needs from a master console, beyond what naming already mirrors."""
    paths = ["$ctl.$stat.selidx"] + [f"$ctl.gpio.{n}.gpstate" for n in range(1, GPIO_COUNT + 1)]
    for kind, count in (("ch", 40), ("aux", 8)):
        for n in range(1, count + 1):
            paths += [
                f"{kind}.{n}.in.set.trim", f"{kind}.{n}.in.set.altsrc",
                f"{kind}.{n}.name", f"{kind}.{n}.icon", f"{kind}.{n}.col", f"{kind}.{n}.led",
            ]
    return paths


NO_ICON = 0
RED = 9  # From the colour chart in Behringer's protocol document
WHITE = 18  # The nearest to white in the same chart

# Fader sections by console model, and how many strips each shows at once. Each
# section can be on its own layer; the console reports what is on each layer, so
# this is all Headhunter needs to know about a model.
LAYER_SECTIONS = {
    "wing-compact": [("CMPCT", 12)],
    "wing-rack": [("RCK", 4)],
}
LAYER_SECTIONS_DEFAULT = [("L", 12), ("C", 8), ("R", 4)]  # The full-size Wing's three fader banks


def layer_sections(pairing: Pairing) -> list[tuple[str, int]]:
    return LAYER_SECTIONS.get(pairing.console_model, LAYER_SECTIONS_DEFAULT)


def layer_strip(kind: Value, index: Value) -> str | None:
    """The strip at a layer position, as a path prefix such as ch.13.

    CH positions are numbered like the selected channel (41-48 are aux channels).
    SENDS positions are sends on fader, numbered the same way; each fader's
    scribble strip shows the channel it sends from. BUS positions run through
    buses 1-16, then mains 1-4 (17-20) and matrices 1-8 (21-28). DCA positions
    are DCAs 1-16.
    """
    if not isinstance(index, int):
        return None
    if kind in ("CH", "SENDS"):
        strip = strip_from_selidx(index)
        return f"{strip.kind}.{strip.number}" if strip else None
    if kind == "BUS":
        if 1 <= index <= 16:
            return f"bus.{index}"
        if 17 <= index <= 20:
            return f"main.{index - 16}"
        if 21 <= index <= 28:
            return f"mtx.{index - 20}"
        return None
    if kind == "DCA" and 1 <= index <= 16:
        return f"dca.{index}"
    return None


NAME_MAX = 16


def display_text(levels, phantoms) -> str:
    """What the scribble strip shows while gain is being adjusted: 27.5dB, or 27.5dB ! 48V !.

    levels and phantoms are lists, one for each preamp on the strip (two on a stereo strip),
    or single values. Scribble strips are narrow, so positive gains have no plus sign. There
    is no padding: a space starts a new line on a scribble strip, and the console draws other
    space characters with no width. Phantom power is surrounded by exclamation marks so it
    stands out; on a stereo strip with phantom on one side only, the side is named.
    """
    if not isinstance(levels, (list, tuple)):
        levels, phantoms = [levels], [phantoms]
    shown = [f"{level:.1f}" if isinstance(level, (int, float)) else "?" for level in levels]
    numbers = shown[0] if len(set(shown)) == 1 else "/".join(shown)
    on = [bool(phantom) for phantom in phantoms]
    if all(on):
        marker = "48V"
    elif any(on):
        marker = "48V " + ("L" if on[0] else "R")
    else:
        return f"{numbers}dB"
    tight = marker.replace(" ", "")
    for text in (f"{numbers}dB ! {marker} !", f"{numbers}dB !{marker}!", f"{numbers} !{marker}!", f"{numbers} !{tight}!"):
        if len(text) <= NAME_MAX:
            return text
    return f"{numbers}!{marker.replace(' ', '')}"[:NAME_MAX]


def preamp_paths(pairing: Pairing) -> list[str]:
    """Every preamp's gain and phantom power on a console, who controls each local input,
    and its AES50 ports' status and routing."""
    paths = []
    for group, count in (("LCL", local_inputs(pairing)), *((port, AES50_INPUTS) for port in AES50_PORTS)):
        for n in range(1, count + 1):
            paths += [f"io.in.{group}.{n}.g", f"io.in.{group}.{n}.vph"]
    paths += [f"io.in.LCL.{n}.{leaf}" for n in range(1, local_inputs(pairing) + 1) for leaf in ("rmt", "$ract")]
    for port in AES50_PORTS:
        paths += [f"$stat.{port}.stat", f"$stat.{port}.dev"]
    return paths + aes50.paths()


def active_source(strip: Strip, state: State) -> tuple[Value, Value]:
    """The (group, number) a strip is currently listening to: its alt source if switched to it."""
    base = f"{strip.kind}.{strip.number}.in"
    if state.get(f"{base}.set.altsrc"):
        return state.get(f"{base}.conn.altgrp"), state.get(f"{base}.conn.altin")
    return state.get(f"{base}.conn.grp"), state.get(f"{base}.conn.in")


STEREO_MODES = ("ST", "M/S")


@dataclass(frozen=True)
class Origin:
    """Where a signal comes from: the console and source a trace ends at, for naming."""

    console: Pairing
    group: str
    number: Value


@dataclass(frozen=True)
class Half:
    """One Dante input of a strip's source, followed back to its preamp if it has one."""

    dante_input: int
    preamp: Preamp | None
    reason: str | None = None
    explanation: str | None = None
    through: str | None = None
    source: str | None = None  # What is on the other end, in full, e.g. "RACK Aux 1"
    problem: str | None = None  # Why there is no preamp, in a word or two, e.g. "no preamp"
    origin: Origin | None = None  # Where the signal comes from; None when that isn't known
    complete: bool = True  # False when a console on the way is offline
    hops: tuple[str, ...] = ()  # Every output the signal left on, from the first hop, e.g. "RACK Dante output 6"
    # The signal's path for drawing, from the master console outwards: one dict per console or
    # stage box, with where the signal enters ("in") and leaves ("out") it, its source, the
    # link back towards the master, and whether the gain changes there
    chain: tuple = field(default=(), compare=False, hash=False)


def strip_inputs(number: int, master_state: State) -> list[int]:
    """The Dante inputs a strip with source MOD `number` takes: two if that input is half of a
    stereo pair (an odd input and the next), otherwise one."""
    if number % 2 and master_state.get(f"io.in.MOD.{number}.mode") in STEREO_MODES:
        return [number, number + 1]
    if not number % 2 and master_state.get(f"io.in.MOD.{number - 1}.mode") in STEREO_MODES:
        return [number - 1, number]
    return [number]


def resolve(
    strip: Strip,
    master: Pairing,
    pairings: list[Pairing],
    subscriptions: list[Subscription],
    states: Mapping[str, State],
) -> Target:
    """Follow a strip on a master console back to the remote preamp, or preamps, feeding it.

    A stereo strip takes two Dante inputs, and each is followed on its own.
    states maps console MAC to the mirrored state of every connected console.
    """
    group, number = active_source(strip, states[master.console_mac])
    if group in (None, "OFF"):
        return Target(strip, None, "no source", "It has no source.")
    if group != "MOD":
        return Target(strip, None, f"source is {source_label(group, number)}",
                      f"Its source is {source_full_label(group, number)}, not a Dante input.")
    if not isinstance(number, int):
        return Target(strip, None, "source not understood", "Its source is not understood.")

    inputs = strip_inputs(number, states[master.console_mac])
    links = aes50.links(pairings, states)
    halves = tuple(_follow(n, master, pairings, subscriptions, states, links) for n in inputs)
    found = [half for half in halves if half.preamp is not None]
    if len(halves) == 1:
        half = halves[0]
        return Target(strip, half.preamp, half.reason, half.explanation, half.through, halves)
    if not found:
        return Target(
            strip, None,
            f"L: {halves[0].reason}; R: {halves[1].reason}",
            f"Left: {halves[0].explanation} Right: {halves[1].explanation}",
            halves=halves,
        )
    return Target(strip, found[0].preamp, through=found[0].through, halves=halves)


def _follow(
    number: int,
    master: Pairing,
    pairings: list[Pairing],
    subscriptions: list[Subscription],
    states: Mapping[str, State],
    links: Mapping[tuple[str, str], aes50.Link] | None = None,
) -> Half:
    """Follow one Dante input on a master console back to where its signal comes from, and to
    the preamp feeding it, if any."""
    if links is None:
        links = aes50.links(pairings, states)
    return _Tracer(number, master, pairings, subscriptions, states, links).dante_input(master, number)


class _Tracer:
    """Follows one signal hop by hop: across Dante subscriptions and AES50 cables, through each
    console's routing, to a preamp or to the end of the trace."""

    def __init__(self, number, master, pairings, subscriptions, states, links) -> None:
        self.number = number
        self.master = master
        self.pairings = pairings
        self.subscriptions = subscriptions
        self.states = states
        self.links = links
        self.hops: list[str] = []
        self.visited: set[tuple[str, str, int]] = set()
        self.nodes: list[dict] = [{"console": master.display_name, "in": f"Dante in {number}"}]

    def half(self, preamp: Preamp | None, **fields) -> Half:
        nodes = [dict(node) for node in self.nodes]
        if preamp is not None:
            # Gain changes on the stage box holding the preamp, or on the console that controls it
            box = next((n for n in nodes if n.get("box_of") == preamp.console.display_name
                        and n.get("channel") == preamp.number and n.get("port") == preamp.group), None)
            target = box or next((n for n in reversed(nodes) if n.get("console") == preamp.console.display_name), None)
            if target is not None:
                target["gain"] = True
        for node in nodes:
            node.pop("box_of", None), node.pop("channel", None), node.pop("port", None)
        return Half(self.number, preamp, hops=tuple(self.hops), chain=tuple(nodes), **fields)

    def stage_box(self, console: Pairing, port: str, number: int) -> None:
        """Add the stage box an AES50 input comes from to the path, with its input number."""
        first = 0
        for device in aes50.chain(self.states[console.console_mac], port):
            inputs = aes50.STAGE_BOX_INPUTS.get(device)
            if inputs is None:
                break
            if number <= first + inputs:
                self.nodes.append({"device": device, "source": f"Input {number - first}",
                                   "link": {"kind": "AES50", "port": port},
                                   "box_of": console.display_name, "channel": number, "port": port})
                return
            first += inputs

    def by_mac(self, mac: str) -> Pairing | None:
        return next((p for p in self.pairings if p.console_mac == mac), None)

    def dante_input(self, console: Pairing, number: int) -> Half:
        """Follow a Dante input on a console to the output it is subscribed to."""
        first = console is self.master
        label = "" if first else f"{console.display_name} "
        here = None if first else Origin(console, "MOD", number)  # Where naming stops if the trace does
        dante = f"{label}Dante input {number}"
        sub = next(
            (s for s in self.subscriptions
             if console.dante_name and s.rx_device == console.dante_name and s.rx_channel == number and s.connected),
            None,
        )
        if not first:
            self.nodes[-1]["in"] = f"Dante in {number}"
        if sub is None:
            return self.half(None, reason=f"{label}Dante in {number} unsubscribed",
                             explanation=f"{dante} is not subscribed to anything.",
                             source=dante, problem="unsubscribed", origin=here)
        sender = next((p for p in self.pairings if p.dante_name == sub.tx_device), None)
        if sender is None or sender is console:
            return self.half(None, reason=f"{label}Dante in {number} is from {sub.tx_device}, not paired",
                             explanation=f"{dante} comes from {sub.tx_device}, which is not paired.",
                             source=f"{sub.tx_device} Dante output {sub.tx_channel}", problem="not paired", origin=here)
        if sender.console_mac not in self.states:
            return self.half(None, reason=f"{sender.display_name} offline",
                             explanation=f"{sender.display_name} is not connected.",
                             source=f"{sender.display_name} Dante output {sub.tx_channel}", problem="offline",
                             complete=False)
        return self.output(sender, "MOD", sub.tx_channel)

    def output(self, sender: Pairing, kind: str, channel: int, link: aes50.Link | None = None) -> Half:
        """Follow a console's Dante (kind MOD) or AES50 output to whatever is routed to it."""
        state = self.states[sender.console_mac]
        if kind == "MOD":
            self.nodes.append({"console": sender.display_name, "out": f"Dante out {channel}", "link": {"kind": "Dante"}})
        else:
            self.nodes.append({
                "console": sender.display_name, "out": f"AES50 {kind} out {channel}",
                "link": {"kind": "AES50", "boxes": list(link.boxes) if link else [], "shift": link.shift if link else 0},
            })
        if kind == "MOD":
            where, where_full = f"{sender.display_name} out {channel}", f"{sender.display_name} Dante output {channel}"
        else:
            where = f"{sender.display_name} {kind} out {channel}"
            where_full = f"{sender.display_name} AES50 {kind} output {channel}"
        if (sender.console_mac, kind, channel) in self.visited:
            return self.half(None, reason=f"{where} loops back", explanation=f"{where_full} leads back to itself.",
                             source=where_full, problem="loop", complete=False)
        self.visited.add((sender.console_mac, kind, channel))
        self.hops.append(where_full)
        group = state.get(f"io.out.{kind}.{channel}.grp")
        number = state.get(f"io.out.{kind}.{channel}.in")
        if group in (None, "OFF"):
            return self.half(None, reason=f"{where} not patched", explanation=f"Nothing is patched to {where_full}.",
                             source=where_full, problem="not patched",
                             origin=Origin(sender, "OFF", number) if group == "OFF" else None,
                             complete=group is not None)

        # A user patch carries one input; follow it there. Naming keeps the user patch,
        # unless the signal goes on to another console.
        through = None
        patch = None
        if group == "USR" and isinstance(number, int) and USER_SIGNALS < number <= USER_ENTRIES:
            patch = Origin(sender, "USR", number)
            through = user_full_label(number, state.get(f"io.in.USR.{number}.mode"))
            where, where_full = f"{where} via {through.replace('User patch', 'UP')}", f"{where_full}, through {through.lower()},"
            group = state.get(f"io.in.USR.{number}.user.grp")
            number = state.get(f"io.in.USR.{number}.user.in")
            if group in (None, "OFF"):
                return self.half(None, reason=f"{where}, empty", explanation=f"{through} has no source.",
                                 source=f"{sender.display_name} {through}", problem="empty", origin=patch)
            self.nodes[-1]["through"] = user_full_label(patch.number, state.get(f"io.in.USR.{patch.number}.mode"))
            through = through.lower()
        if group == "MOD" and isinstance(number, int):
            return self.dante_input(sender, number)  # Another hop, over Dante
        if group not in PREAMP_GROUPS:
            if group == "USR" and isinstance(number, int):
                mode = state.get(f"io.in.USR.{number}.mode")
                kind_, index, side = user_entry(number, mode)
                full = user_full_label(number, mode)
                self.nodes[-1]["source"] = full
                return self.half(None, reason=f"{where} is {kind_} {index}{side}",
                                 explanation=f"{where_full} carries {full}, which has no preamp.",
                                 source=f"{sender.display_name} {full}", through=through, problem="no preamp",
                                 origin=patch or Origin(sender, "USR", number))
            full = source_full_label(group, number, state)
            self.nodes[-1]["source"] = full
            return self.half(None, reason=f"{where} is {source_label(group, number, state)}",
                             explanation=f"{where_full} carries {full}, which has no preamp.",
                             source=f"{sender.display_name} {full}", through=through, problem="no preamp",
                             origin=patch or Origin(sender, str(group), number))
        if not isinstance(number, int):
            return self.half(None, reason=f"{where} is {group} {number!r}, not understood",
                             explanation=f"{where_full} reports a source Headhunter does not understand.",
                             source=where_full, through=through, problem="not understood")
        if group == "LCL":
            return self.local(sender, number, through, patch)
        return self.aes50_input(sender, str(group), number, through, patch)

    def local(self, console: Pairing, number: int, through: str | None, patch: Origin | None) -> Half:
        """A local input: a preamp on this console, or on the console controlling it over AES50."""
        state = self.states[console.console_mac]
        own = Preamp(console, "LCL", number)
        origin = patch or Origin(console, "LCL", number)
        self.nodes[-1]["source"] = f"Local {number}"
        if f"{own.path}.g" not in state:
            return self.half(None, reason=f"{console.display_name} has no L{number}",
                             explanation=f"{console.display_name} has no Local {number}.",
                             source=own.full_label, through=through, problem="does not exist", origin=origin)
        port = aes50.remote_port(state, number)
        if port is None:
            return self.half(own, through=through, source=own.full_label, origin=origin)

        # Another console controls this preamp; only that console can change it
        held = f"{own.label} held over AES50 {port}"
        link = self.links.get((console.console_mac, port))
        controller = self.by_mac(link.far_mac) if link else None
        channel = aes50.output_carrying(state, port, "LCL", number)
        if controller is None or channel is None:
            return self.half(None, reason=held,
                             explanation=f"{own.full_label} is controlled over AES50 {port} by a console Headhunter can't identify.",
                             source=own.full_label, through=through, problem="held", origin=origin)
        far_state = self.states[controller.console_mac]
        remote = Preamp(controller, link.far_port, channel + link.shift)
        mine, theirs = state.get(f"{own.path}.g"), far_state.get(f"{remote.path}.g")
        matches = (
            aes50.has_gain(far_state, remote.group, remote.number) is True
            and isinstance(mine, (int, float)) and isinstance(theirs, (int, float)) and abs(mine - theirs) < 0.01
        )
        if not matches:
            return self.half(None, reason=f"{held}, unconfirmed",
                             explanation=f"{own.full_label} is controlled by {controller.display_name}, "
                                         f"and {remote.full_label} doesn't match it yet.",
                             source=own.full_label, through=through, problem="unconfirmed", origin=origin)
        return self.half(remote, through=through, source=own.full_label, origin=origin)

    def aes50_input(self, console: Pairing, port: str, number: int, through: str | None, patch: Origin | None) -> Half:
        """An AES50 input: a stage box preamp, a preamp this console controls on another Wing,
        or another hop to the Wing it comes from."""
        state = self.states[console.console_mac]
        here = Preamp(console, port, number)
        origin = patch or Origin(console, port, number)
        self.nodes[-1]["in"] = f"AES50 {port} in {number}"
        if state.get(f"$stat.{port}.stat") != "OK":
            return self.half(None, reason=f"{console.display_name} AES50 {port} empty",
                             explanation=f"Nothing is connected to {console.display_name} AES50 {port}.",
                             source=here.full_label, through=through, problem="nothing connected", origin=origin)
        if f"{here.path}.g" not in state:
            return self.half(None, reason=f"{console.display_name} has no {here.label.split()[-1]}",
                             explanation=f"{console.display_name} has no {GROUP_FULL_NAMES[port]} {number}.",
                             source=here.full_label, through=through, problem="does not exist", origin=origin)
        devices = aes50.chain(state, port)
        controls = aes50.has_gain(state, port, number)
        from_wing = devices and aes50.is_wing(devices[-1]) and number > aes50.stage_box_inputs(state, port)
        if not from_wing:
            # A stage box input
            self.stage_box(console, port, number)
            if controls is False:
                return self.half(None, reason=f"{here.label} has no gain",
                                 explanation=f"{console.display_name} doesn't control the gain of {here.full_label}.",
                                 source=here.full_label, through=through, problem="no preamp", origin=origin)
            return self.half(here, through=through, source=here.full_label, origin=origin)

        link = self.links.get((console.console_mac, port))
        far = self.by_mac(link.far_mac) if link else None
        if controls is True:
            # This console controls the far Wing's preamp. Naming goes on to where it comes from.
            if far is not None:
                beyond = self.output(far, link.far_port, number - link.shift, link)
                if beyond.origin is not None:
                    origin = patch or beyond.origin
            return self.half(here, through=through, source=here.full_label, origin=origin)
        if far is None:
            return self.half(None, reason=f"{here.label} is from a {devices[-1]} Headhunter can't identify",
                             explanation=f"{here.full_label} comes from a {devices[-1]} Headhunter can't identify.",
                             source=here.full_label, through=through, problem="unknown link", origin=origin)
        return self.output(far, link.far_port, number - link.shift, link)  # Another hop, over AES50


class Accumulators:
    """One Accumulator per preamp, so the two sides of a stereo strip each move in their own steps."""

    def __init__(self) -> None:
        self._each: dict[tuple, Accumulator] = {}

    def add(self, key: tuple, delta: float, step: float) -> int:
        return self._each.setdefault(key, Accumulator()).add(delta, step)

    def reset(self) -> None:
        self._each.clear()


class Accumulator:
    """Turns trim movement into whole gain steps, 1:1 in dB, carrying the remainder."""

    def __init__(self) -> None:
        self.total = 0.0

    def add(self, delta: float, step: float) -> int:
        """Add trim movement; return how many whole steps it has made up (negative for down)."""
        self.total = round(self.total + delta, 3)
        steps = int(self.total / step)  # Towards zero, so 2.4 dB of a 2.5 dB step does nothing
        self.total = round(self.total - steps * step, 3)
        return steps

    def reset(self) -> None:
        self.total = 0.0
