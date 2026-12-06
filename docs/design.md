# How Headhunter Works

This document explains how Headhunter works and why it was designed this way. It's written for anyone who wants to understand what Headhunter does on the network and on the consoles.

To install and use Headhunter, see the [README](../README.md).

## Contents

- [Terms](#terms)
- [Tracing](#tracing)

## Terms

| Term | Meaning |
|---|---|
| **Master console** | The console you mix on, where all control happens. There is exactly one. |
| **Slave console** | Any other console Headhunter knows. A slave console can own preamps, pass signals on to another console, or both. |
| **Preamp** | An input with adjustable gain: a Wing local input, or a stage box input reached over AES50. |
| **Hop** | One link a signal crosses between two consoles: a Dante subscription or an AES50 cable. |
| **Trace** | The path from a Dante input on the master console back to where its signal comes from. |

## Tracing

Headhunter traces every Dante input on the master console back to its source, one hop at a time. The source is named after the console it comes from, and gain changes go to the console that controls its preamp. A trace stops if it reaches a console it has already passed through.

### Following a Source

At each step, Headhunter looks at what the current console routes to the output the signal left on:

| Source | Next step |
|---|---|
| Local input (`LCL`) | A preamp on this console. The trace ends. |
| AES50 input with a gain range | A preamp this console controls: a stage box, or another Wing's preamp under [remote control](#remote-preamp-control). The trace ends for gain. |
| AES50 input without a gain range, with a Wing at the far end | Hop to that Wing's AES50 output, when the [link](#aes50-links) and [channel shift](#channel-shift) are known. Otherwise the trace ends. |
| Dante input (`MOD`) | Hop through the Dante subscription to the sending console's output. |
| User patch | Its source on the same console. |
| Anything else | The trace ends, and trim works as normal. |

An AES50 input without a gain range is one where the console reports −3 to +45.5 dB in 98 steps.

### AES50 Links

Each console reports what's at the other end of each AES50 port:

| Parameter | Value | Example |
|---|---|---|
| `$stat.<port>.dev` | Every device along the cable, nearest first, by model | `SD8,WINGR` |
| `$stat.rmt_<port>` | The nearest device. A Wing is given by its console name. A stage box is given by its model, with ` B` when the console is on the stage box's port B, and `+` when more devices lie beyond it. | `HighPass-WingRCK`, `SD8+`, `SD8 B+` |

Headhunter works out each link from these:

- **Direct cable:** `rmt_` names the console at the other end.
- **Through stage boxes:** each console's `dev` chain ends in the other console's model, with the same stage boxes in between, in reverse order. When exactly one pair of known consoles matches, that's the link.
- **Anything else,** such as two Wings of the same model behind stage boxes: the Setup page asks which console is at the other end.

### Channel Shift

AES50 carries 48 channels in each direction. A stage box adds its inputs to the front of the stream in both directions. It sends the channels addressed to its outputs to its analog outputs, and also passes them on down the chain.

An AES50 output N on one Wing therefore arrives at the next Wing as input N plus the shift, where the shift is the total inputs of the stage boxes between them. A direct cable has no shift.

| Stage box | Inputs | Outputs |
|---|---|---|
| SD8, DL8 | 8 | 8 |
| S16, SD16, DL16 | 16 | 8 |
| S32, DL32 | 32 | 16 |

Headhunter follows hops through these devices only.

### Remote Preamp Control

A Wing can control another Wing's preamps over AES50. Each preamp has two settings for this:

| Parameter | Meaning |
|---|---|
| `io.in.LCL.N.rmt` | The AES50 port allowed to control this preamp: `OFF`, `AES A`, `AES B` or `AES C` |
| `io.in.LCL.N.$ract` | `1` while another console is controlling it |

While `$ract` is `1`, the console that owns the preamp ignores changes to its gain, from its own screen or from the network. Only the controlling console can change it, where the preamp appears as an AES50 input with a gain range.

### Where Gain Changes

When a trace reaches a preamp, Headhunter changes its gain:

1. **On the console that owns it**, when its `$ract` is `0`.
2. **On the controlling console**, when its `$ract` is `1`. That's the console at the far end of the port named in `rmt`, on the AES50 input numbered the owner's AES50 output plus the shift.
3. **Only after a check**, in step 2: the input must show a gain range and the same gain the owner reports. Until it does, the channel keeps trim only.

When the trace reaches the controlling console first, the preamp shows there as an AES50 input with a gain range, and Headhunter changes it on that console.
