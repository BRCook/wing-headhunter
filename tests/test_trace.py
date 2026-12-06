"""Tracing a signal across several consoles, over Dante and AES50."""

from headhunter import aes50
from headhunter.dante import Subscription
from headhunter.gain import Origin, Preamp, _follow
from headhunter.naming import plan_from_state
from headhunter.store import MASTER, SLAVE, Pairing

MIX = Pairing("mix-mac", "HighPass-WingCCT", "wing-compact", "S1", "mix-dante", "MixDante", "MIX", MASTER)
HOP = Pairing("hop-mac", "HighPass-WingCCT2", "wing-compact", "S2", "hop-dante", "HopDante", "HOP", SLAVE)
FAR = Pairing("far-mac", "HighPass-WingRCK", "wing-rack", "S3", "far-dante", "FarDante", "FAR", SLAVE)
CONSOLES = [MIX, HOP, FAR]
WING_GAIN = (-2.5, 45.0, 20)
SD8_GAIN = (-2.0, 45.5, 20)
RANGE = aes50.RANGE


def sub(rx: Pairing, rx_channel: int, tx: Pairing, tx_channel: int) -> Subscription:
    return Subscription(rx.dante_name, rx_channel, tx.dante_name, tx_channel, True)


def through_sd8(hop=None, far=None, mix=None):
    """HOP's AES50 A and FAR's AES50 B are cabled together through an SD8."""
    return {
        "mix-mac": {**(mix or {})},
        "hop-mac": {"$stat.A.stat": "OK", "$stat.A.dev": "SD8,WINGR", "$stat.rmt_a": "SD8+", **(hop or {})},
        "far-mac": {"$stat.B.stat": "OK", "$stat.B.dev": "SD8,WINGC", "$stat.rmt_b": "SD8 B+",
                    "io.in.LCL.2.g": 17.5, **(far or {})},
    }


def direct(hop=None, far=None):
    """HOP's AES50 B and FAR's AES50 A are cabled together directly."""
    return {
        "mix-mac": {},
        "hop-mac": {"$stat.B.stat": "OK", "$stat.B.dev": "WINGR", "$stat.rmt_b": "HighPass-WingRCK", **(hop or {})},
        "far-mac": {"$stat.A.stat": "OK", "$stat.A.dev": "WINGC", "$stat.rmt_a": "HighPass-WingCCT2", **(far or {})},
    }


def test_a_direct_cable_is_matched_by_name():
    found = aes50.links(CONSOLES, direct())
    assert found[("hop-mac", "B")] == aes50.Link("hop-mac", "B", "far-mac", "A")
    assert found[("far-mac", "A")] == aes50.Link("far-mac", "A", "hop-mac", "B")
    assert found[("hop-mac", "B")].shift == 0


def test_a_cable_through_a_stage_box_is_matched_by_model_and_shifted():
    found = aes50.links(CONSOLES, through_sd8())
    assert found[("hop-mac", "A")] == aes50.Link("hop-mac", "A", "far-mac", "B", ("SD8",))
    assert found[("hop-mac", "A")].shift == 8
    assert found[("far-mac", "B")].far_port == "A"


def test_two_consoles_of_the_same_model_behind_a_stage_box_are_not_guessed():
    other = Pairing("other-mac", "Another-Rack", "wing-rack", "S4", "other-dante", "OtherDante", "OTHER", SLAVE)
    states = through_sd8()
    states["other-mac"] = {"$stat.C.stat": "OK", "$stat.C.dev": "SD8,WINGC"}
    found = aes50.links([*CONSOLES, other], states)
    assert ("hop-mac", "A") not in found


def test_an_unknown_device_in_between_is_not_followed():
    states = through_sd8(hop={"$stat.A.dev": "XR18,WINGR"})
    assert ("hop-mac", "A") not in aes50.links(CONSOLES, states)


def test_two_dante_hops_reach_the_preamp_on_the_far_console():
    # MIX Dante in 20 <- HOP Dante out 7 = HOP Dante in 3 <- FAR Dante out 1 = FAR local 5
    subscriptions = [sub(MIX, 20, HOP, 7), sub(HOP, 3, FAR, 1)]
    states = {
        "mix-mac": {},
        "hop-mac": {"io.out.MOD.7.grp": "MOD", "io.out.MOD.7.in": 3},
        "far-mac": {"io.out.MOD.1.grp": "LCL", "io.out.MOD.1.in": 5, "io.in.LCL.5.g": 0.0},
    }
    half = _follow(20, MIX, CONSOLES, subscriptions, states)
    assert half.preamp == Preamp(FAR, "LCL", 5)
    assert half.origin == Origin(FAR, "LCL", 5)
    assert half.hops == ("HOP Dante output 7", "FAR Dante output 1")


def test_an_aes50_hop_through_a_stage_box_reaches_the_far_preamp():
    # MIX Dante in 1 <- HOP Dante out 1 = HOP AES50 A 11 <- SD8 <- FAR AES50 B out 3 = FAR local 2
    states = through_sd8(
        hop={"io.out.MOD.1.grp": "A", "io.out.MOD.1.in": 11, "io.in.A.11.g": 0.0, f"io.in.A.11.g{RANGE}": aes50.NO_GAIN_RANGE},
        far={"io.out.B.3.grp": "LCL", "io.out.B.3.in": 2},
    )
    half = _follow(1, MIX, CONSOLES, [sub(MIX, 1, HOP, 1)], states)
    assert half.preamp == Preamp(FAR, "LCL", 2)
    assert half.origin == Origin(FAR, "LCL", 2)
    assert half.hops == ("HOP Dante output 1", "FAR AES50 B output 3")


def test_a_stage_box_on_the_far_console_ends_the_trace_there():
    # MIX Dante in 20 <- HOP Dante out 7 = HOP AES50 B 3 <- FAR AES50 A out 3 = FAR AES50 B 5, an SD8
    states = direct(
        hop={"io.out.MOD.7.grp": "B", "io.out.MOD.7.in": 3, "io.in.B.3.g": 0.0},
        far={"io.out.A.3.grp": "B", "io.out.A.3.in": 5, "io.in.B.5.g": 10.5, "$stat.B.stat": "OK", "$stat.B.dev": "SD8"},
    )
    half = _follow(20, MIX, CONSOLES, [sub(MIX, 20, HOP, 7)], states)
    assert half.preamp == Preamp(FAR, "B", 5)
    assert half.origin == Origin(FAR, "B", 5)


def test_a_console_with_remote_control_changes_the_gain_itself():
    # HOP controls FAR's local 2 over AES50; the trace stops at HOP for gain, and names FAR
    states = through_sd8(
        hop={"io.out.MOD.1.grp": "A", "io.out.MOD.1.in": 11, "io.in.A.11.g": 17.5, f"io.in.A.11.g{RANGE}": WING_GAIN},
        far={"io.out.B.3.grp": "LCL", "io.out.B.3.in": 2, "io.in.LCL.2.$ract": 1, "io.in.LCL.2.rmt": "AES B"},
    )
    half = _follow(1, MIX, CONSOLES, [sub(MIX, 1, HOP, 1)], states)
    assert half.preamp == Preamp(HOP, "A", 11)
    assert half.origin == Origin(FAR, "LCL", 2)


def test_a_held_preamp_is_changed_on_the_console_controlling_it():
    # MIX gets FAR's local 2 straight over Dante, but HOP controls it over AES50
    far = {"io.out.MOD.2.grp": "LCL", "io.out.MOD.2.in": 2, "io.in.LCL.2.$ract": 1, "io.in.LCL.2.rmt": "AES B",
           "io.out.B.3.grp": "LCL", "io.out.B.3.in": 2}
    hop = {"io.in.A.11.g": 17.5, f"io.in.A.11.g{RANGE}": WING_GAIN}
    half = _follow(2, MIX, CONSOLES, [sub(MIX, 2, FAR, 2)], through_sd8(hop=hop, far=far))
    assert half.preamp == Preamp(HOP, "A", 11)
    assert half.origin == Origin(FAR, "LCL", 2)


def test_a_held_preamp_is_left_alone_until_the_controlling_console_matches():
    far = {"io.out.MOD.2.grp": "LCL", "io.out.MOD.2.in": 2, "io.in.LCL.2.$ract": 1, "io.in.LCL.2.rmt": "AES B",
           "io.out.B.3.grp": "LCL", "io.out.B.3.in": 2}
    for hop in (
        {"io.in.A.11.g": 20.0, f"io.in.A.11.g{RANGE}": WING_GAIN},  # A different gain
        {"io.in.A.11.g": 17.5, f"io.in.A.11.g{RANGE}": aes50.NO_GAIN_RANGE},  # No gain range
        {"io.in.A.11.g": 17.5},  # Range not read yet
    ):
        half = _follow(2, MIX, CONSOLES, [sub(MIX, 2, FAR, 2)], through_sd8(hop=hop, far=far))
        assert (half.preamp, half.problem) == (None, "unconfirmed")
        assert half.origin == Origin(FAR, "LCL", 2)


def test_stage_box_inputs_come_before_the_far_wing():
    hop = {"io.out.MOD.1.grp": "A", "io.out.MOD.1.in": 3, "io.in.A.3.g": 0.5, f"io.in.A.3.g{RANGE}": SD8_GAIN}
    half = _follow(1, MIX, CONSOLES, [sub(MIX, 1, HOP, 1)], through_sd8(hop=hop))
    assert half.preamp == Preamp(HOP, "A", 3)
    assert half.origin == Origin(HOP, "A", 3)


def test_a_loop_ends_the_trace():
    subscriptions = [sub(MIX, 1, HOP, 1), sub(HOP, 2, FAR, 2), sub(FAR, 3, HOP, 1)]
    states = {
        "mix-mac": {},
        "hop-mac": {"io.out.MOD.1.grp": "MOD", "io.out.MOD.1.in": 2},
        "far-mac": {"io.out.MOD.2.grp": "MOD", "io.out.MOD.2.in": 3},
    }
    half = _follow(1, MIX, CONSOLES, subscriptions, states)
    assert (half.preamp, half.problem, half.complete) == (None, "loop", False)


def test_an_offline_console_on_the_way_leaves_the_name_alone():
    subscriptions = [sub(MIX, 20, HOP, 7), sub(HOP, 3, FAR, 1)]
    states = {"mix-mac": {"io.in.MOD.20.name": "OLD"}, "hop-mac": {"io.out.MOD.7.grp": "MOD", "io.out.MOD.7.in": 3}}
    half = _follow(20, MIX, CONSOLES, subscriptions, states)
    assert (half.preamp, half.problem, half.complete) == (None, "offline", False)
    assert plan_from_state(CONSOLES, subscriptions, states) == []


def test_sources_are_named_after_the_console_they_come_from():
    states = through_sd8(
        hop={"io.out.MOD.1.grp": "A", "io.out.MOD.1.in": 11, "io.in.A.11.g": 17.5, f"io.in.A.11.g{RANGE}": WING_GAIN,
             "io.out.MOD.2.grp": "A", "io.out.MOD.2.in": 3, "io.in.A.3.g": 0.5},
        far={"io.out.B.3.grp": "LCL", "io.out.B.3.in": 2, "io.in.LCL.2.$ract": 1, "io.in.LCL.2.rmt": "AES B"},
    )
    plans = plan_from_state(CONSOLES, [sub(MIX, 1, HOP, 1), sub(MIX, 2, HOP, 2)], states)
    assert {p.dante_input: p.planned for p in plans} == {1: "FAR-L02-HH", 2: "HOP-A03-HH"}


def test_the_path_is_recorded_for_drawing():
    states = through_sd8(
        hop={"io.out.MOD.1.grp": "A", "io.out.MOD.1.in": 11, "io.in.A.11.g": 17.5, f"io.in.A.11.g{RANGE}": WING_GAIN},
        far={"io.out.B.3.grp": "LCL", "io.out.B.3.in": 2, "io.in.LCL.2.$ract": 1, "io.in.LCL.2.rmt": "AES B"},
    )
    half = _follow(1, MIX, CONSOLES, [sub(MIX, 1, HOP, 1)], states)
    assert list(half.chain) == [
        {"console": "MIX", "in": "Dante in 1"},
        {"console": "HOP", "out": "Dante out 1", "link": {"kind": "Dante"}, "in": "AES50 A in 11", "gain": True},
        {"console": "FAR", "out": "AES50 B out 3", "link": {"kind": "AES50", "boxes": ["SD8"], "shift": 8},
         "source": "Local 2"},
    ]


def test_a_stage_box_is_drawn_with_its_input():
    hop = {"io.out.MOD.1.grp": "A", "io.out.MOD.1.in": 3, "io.in.A.3.g": 0.5, f"io.in.A.3.g{RANGE}": SD8_GAIN}
    half = _follow(1, MIX, CONSOLES, [sub(MIX, 1, HOP, 1)], through_sd8(hop=hop))
    assert list(half.chain)[-2:] == [
        {"console": "HOP", "out": "Dante out 1", "link": {"kind": "Dante"}, "in": "AES50 A in 3"},
        {"device": "SD8", "source": "Input 3", "link": {"kind": "AES50", "port": "A"}, "gain": True},
    ]


def test_a_broken_path_ends_where_it_breaks():
    half = _follow(5, MIX, CONSOLES, [], through_sd8())
    assert list(half.chain) == [{"console": "MIX", "in": "Dante in 5"}]
    assert half.problem == "unsubscribed"
