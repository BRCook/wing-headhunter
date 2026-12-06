"""AES50 links between consoles, worked out from what each console reports about its ports.

$stat.<port>.dev lists every device along the cable, nearest first, by model: "SD8,WINGR".
$stat.rmt_<port> names the nearest device: a Wing by its console name, a stage box by its
model, with " B" when the console is on the stage box's port B and "+" when more devices
lie beyond it.

A direct cable is matched by name. A cable through stage boxes is matched by model from both
ends: each console's chain ends in the other's model, with the same stage boxes in between,
in reverse order. Each stage box adds its inputs to the front of the stream in both
directions, so a Wing's AES50 output N arrives at the next Wing as input N plus the inputs
of every stage box in between.
"""

from collections.abc import Mapping
from dataclasses import dataclass

from headhunter.native import Value
from headhunter.store import Pairing

PORTS = ("A", "B", "C")
CHANNELS = 48  # In each direction

# Inputs each stage box adds to the stream
STAGE_BOX_INPUTS = {"SD8": 8, "DL8": 8, "S16": 16, "SD16": 16, "DL16": 16, "S32": 32, "DL32": 32}

# How a console reports each Wing model in $stat.<port>.dev
WING_MODELS = {"wing-rack": "WINGR", "wing-compact": "WINGC", "wing": "WING"}

# The gain range a console reports for an AES50 input it has no control over
NO_GAIN_RANGE = (-3.0, 45.5, 98)
RANGE = "#range"  # Suffix for the mirrored gain range of an input: io.in.A.9.g#range

State = Mapping[str, Value]


def chain(state: State, port: str) -> list[str]:
    """The devices along a port's cable, nearest first: ["SD8", "WINGR"]. Empty when nothing is connected."""
    if state.get(f"$stat.{port}.stat") != "OK":
        return []
    dev = state.get(f"$stat.{port}.dev")
    return [part.strip() for part in dev.split(",") if part.strip()] if isinstance(dev, str) else []


def is_wing(model: str) -> bool:
    return model.startswith("WING")


@dataclass(frozen=True)
class Link:
    """Where an AES50 port's cable leads: another console's port, past `boxes` stage boxes."""

    console_mac: str
    port: str
    far_mac: str
    far_port: str
    boxes: tuple[str, ...] = ()

    @property
    def shift(self) -> int:
        """How far channels move between the two Wings: the stage boxes' inputs."""
        return sum(STAGE_BOX_INPUTS[box] for box in self.boxes)


def links(pairings: list[Pairing], states: Mapping[str, State]) -> dict[tuple[str, str], Link]:
    """Every AES50 link between two connected consoles, keyed by (console MAC, port).

    A port is left out when its far end can't be matched to exactly one console port.
    """
    connected = [p for p in pairings if p.console_mac in states]
    chains = {(p.console_mac, port): chain(states[p.console_mac], port) for p in connected for port in PORTS}
    found = {}
    for console in connected:
        for port in PORTS:
            devices = chains[(console.console_mac, port)]
            if not devices or not is_wing(devices[-1]):
                continue
            boxes = tuple(devices[:-1])
            if any(box not in STAGE_BOX_INPUTS for box in boxes):
                continue
            own_model = WING_MODELS.get(console.console_model)
            if boxes:
                # Matched by model from both ends
                matches = [
                    (far, far_port)
                    for far in connected
                    if far is not console and WING_MODELS.get(far.console_model) == devices[-1]
                    for far_port in PORTS
                    if chains[(far.console_mac, far_port)] == [*reversed(boxes), own_model]
                ]
            else:
                # Matched by name, from both ends
                name = states[console.console_mac].get(f"$stat.rmt_{port.lower()}")
                matches = [
                    (far, far_port)
                    for far in connected
                    if far is not console and far.console_name == name
                    for far_port in PORTS
                    if chains[(far.console_mac, far_port)] == [own_model]
                    and states[far.console_mac].get(f"$stat.rmt_{far_port.lower()}") == console.console_name
                ]
            if len(matches) == 1:
                far, far_port = matches[0]
                found[(console.console_mac, port)] = Link(console.console_mac, port, far.console_mac, far_port, boxes)
    return found


def stage_box_inputs(state: State, port: str) -> int:
    """How many channels at the front of a port's stream belong to stage boxes."""
    return sum(STAGE_BOX_INPUTS.get(device, 0) for device in chain(state, port) if not is_wing(device))


def gain_range(state: State, group: str, number: int) -> tuple[float, float, int] | None:
    """An input's gain range (minimum, maximum, steps), if it has been read."""
    value = state.get(f"io.in.{group}.{number}.g{RANGE}")
    return value if isinstance(value, tuple) else None


def has_gain(state: State, group: str, number: int) -> bool | None:
    """Whether the console controls an input's gain: None when its range hasn't been read."""
    found = gain_range(state, group, number)
    if found is None:
        return None
    return found != NO_GAIN_RANGE


def remote_port(state: State, number: int) -> str | None:
    """The AES50 port controlling a local input, while another console is controlling it."""
    if state.get(f"io.in.LCL.{number}.$ract") != 1:
        return None
    setting = state.get(f"io.in.LCL.{number}.rmt")
    if isinstance(setting, str) and setting.startswith("AES "):
        return setting[4:]
    return None


def output_carrying(state: State, port: str, group: str, number: int) -> int | None:
    """The first AES50 output on a port that carries a source."""
    for channel in range(1, CHANNELS + 1):
        if state.get(f"io.out.{port}.{channel}.grp") == group and state.get(f"io.out.{port}.{channel}.in") == number:
            return channel
    return None


def paths() -> list[str]:
    """Everything AES50 tracing needs from every console, beyond preamp gains: its AES50 output
    routing, and what is on each port."""
    found = [f"$stat.rmt_{port.lower()}" for port in PORTS]
    found += [f"io.out.{port}.{n}.{leaf}" for port in PORTS for n in range(1, CHANNELS + 1) for leaf in ("grp", "in")]
    return found
