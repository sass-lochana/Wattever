<p align="center"><img src="assets/logo.png" alt="Wattever" width="560"></p>

<h1 align="center">Wattever</h1>
<p align="center"><b>Reliable text, file and voice messaging between four laptops over BPSK radio</b><br>
ANTSDR E200 (AD9361) · GNU Radio 3.10 · Python / PySide6 · 1.4 GHz FDD hub-and-spoke network</p>

---

## Contents
1. [Overview](#1-overview)
2. [System architecture](#2-system-architecture)
3. [Requirements](#3-requirements)
4. [Installation](#4-installation)
5. [Network and ANTSDR E200 setup](#5-network-and-antsdr-e200-setup)
6. [Configuration](#6-configuration)
7. [Running Wattever](#7-running-wattever)
8. [Using the application](#8-using-the-application)
9. [Communication protocol](#9-communication-protocol)
10. [Voice messages](#10-voice-messages)
11. [GNU Radio flowgraph](#11-gnu-radio-flowgraph)
12. [Performance](#12-performance)
13. [Testing](#13-testing)
14. [Troubleshooting](#14-troubleshooting)
15. [Limitations](#15-limitations)
16. [Safety and regulatory notes](#16-safety-and-regulatory-notes)
17. [Project structure](#17-project-structure)

---

## 1. Overview
Wattever connects **four laptops**, each driving its own **ANTSDR E200** software-defined radio over Ethernet, into
a small radio network for chat, files and voice messages. All signal processing runs in GNU Radio on the laptops
(BPSK, root-raised-cosine pulse shaping, carrier / timing recovery, frame synchronisation); a Python link layer adds
addressing, CRC, acknowledgements, retransmission and relaying; a PySide6 desktop application provides the chat.

| Feature | Details |
|---|---|
| Text chat | to one node or to ALL; delivery ticks per node; long messages shown in full |
| Files | any file up to **4 GiB** (protocol limit), streamed from / to disk, CRC-32 checked end to end |
| Voice messages | record, clean (format check, anti-alias filter, hiss removal), Opus 12 kbit/s, play back |
| Reliability | CRC-16 per frame, ACK + retransmission, duplicate suppression, selective-repeat windowed ARQ for files |
| Network | 4 nodes, hub / repeater topology on two frequencies (FDD), spoke-to-spoke traffic relayed by the hub |
| Live feedback | progress bar with **live speed and time left**, radio TX / RX rate, online state and SNR of every node |
| Sender / receiver control | cancel a transfer, **delete a message for everyone**, receiver can stop an incoming transfer - the other side is always told |
| Speed | windowed bursts, one broadcast copy for ALL, short preamble for back-to-back frames, low-latency TX chain, optional 100 / 125 kBd modes |
| Interface | chat bubbles (own messages right, others left), one colour per node, Night / Day themes, keyboard shortcuts, drag & drop |

## 2. System architecture

### Network topology
NODE_A is the **hub (repeater)**: it transmits on the downlink f1 and receives the uplink f2. NODE_B, NODE_C and
NODE_D are **spokes**: they transmit on f2 and receive f1. Spokes cannot hear each other, so the hub repeats every
uplink frame that is not addressed to itself onto the downlink.
```
                 downlink f1 = 1395.0 MHz (only the hub transmits here)
          +------------------------------------------------------------+
          |                       |                      |             v
     [NODE_A hub] <------------ [NODE_B]            [NODE_C]       [NODE_D]
          ^          uplink f2 = 1396.2 MHz (shared by B, C, D) |        |
          +-----------------------------------------------------+--------+
```
* Spoke <-> hub: one hop. Spoke -> spoke (e.g. B -> C): B -> hub -> C; acknowledgements are end to end.
* The hub keeps no state for relayed frames; the sender's retransmissions recover a loss on either hop.
* The uplink is shared by three spokes (random access). Collisions are avoided by staggered ACK slots,
  "carrier sense through the repeater" (a spoke waits while it hears the hub repeating another spoke's burst) and
  random back-off, and recovered by retransmission.

### Signal chain (on every laptop)
```
TX: GUI -> link layer (packets, ARQ) -> ZeroMQ -> GNU Radio [burst source -> RRC -> PlutoSDR Sink] -> E200
RX: GUI <- link layer (CRC, ACK, dedup) <- ZeroMQ <- GNU Radio [PlutoSDR Source -> LPF -> coarse CFO -> AGC
                                                    -> RRC matched filter -> symbol sync -> Costas -> frame sync]
```
Each laptop runs one Python process (`run_node.py`: GUI + link layer) and a GNU Radio flowgraph subprocess compiled
from `gnuradio/bpsk_duplex_node.grc`. Nothing runs on the E200 except its stock firmware.

### Software modules (`src/`)
| Module | Responsibility |
|---|---|
| `main.py` | command line, starts the node, GUI or console mode |
| `node.py` | loads / validates the JSON configuration, wires everything together, event queue for the GUI |
| `modem.py` | validates radio parameters, compiles and runs the GNU Radio flowgraph |
| `transmitter.py` / `receiver.py` | frames to / from GNU Radio over ZeroMQ |
| `packet.py`, `crc.py` | frame format, CRC-16/CCITT |
| `protocol.py` | link layer: addressing, hub relay, text ARQ, windowed file ARQ, broadcast, notices, speed features |
| `filexfer.py` | file transfer header, disk streaming, voice processing (format check, filters, hiss removal), codecs |
| `gui.py` | Wattever desktop application (PySide6) |
| `logger.py` | communication log `logs/communication.log` |

## 3. Requirements
**Hardware (per node):** ANTSDR E200 (Zynq-7020 + AD9361/AD9363), Linux laptop, Ethernet cable, power supply,
antennas for ~1.4 GHz on the TX and RX ports (or cables with fixed attenuators for a bench setup).
AD9361: 70 MHz - 6 GHz; AD9363: 325 MHz - 3.8 GHz - both cover 1.4 GHz.

**Software:** Ubuntu 22.04 / 24.04 (or similar), Python 3.10+, GNU Radio **3.10.x** with gr-iio, libiio, libad9361,
pyzmq, NumPy (< 2 with distribution GNU Radio packages), PySide6 ≥ 6.5. For voice messages: `alsa-utils`
(arecord) and `ffmpeg` (Opus codec).

## 4. Installation
```bash
sudo apt update
sudo apt install -y gnuradio gr-iio libiio-utils libiio-dev libad9361-dev python3-zmq python3-yaml \
                    python3-numpy python3-pip alsa-utils ffmpeg
python3 -m pip install --user --break-system-packages "PySide6>=6.5"
# alternative: python3 -m venv --system-site-packages .venv && .venv/bin/pip install -r requirements.txt
```
Check: `python3 -c "from gnuradio import iio, zeromq, digital; import pmt, zmq; print('ok')"` and `which grcc`.
If gr-iio is not packaged for your distribution, build libiio, libad9361-iio and gr-iio from the Analog Devices
sources. No udev rules are needed for Ethernet-attached IIO devices.

## 5. Network and ANTSDR E200 setup
The E200 with the IIO (PlutoSDR-compatible) firmware boots from the vendor's SD-card image and has the static IP
**192.168.1.10**. Put each laptop's Ethernet port in the same subnet:
```bash
nmcli con add type ethernet ifname <eth-iface> con-name e200 ip4 192.168.1.100/24
nmcli con up e200
ping -c3 192.168.1.10
iio_info -u ip:192.168.1.10        # must list ad9361-phy, cf-ad9361-lpc, cf-ad9361-dds-core-lpc
```
All four laptops can use the same addresses because each has a private cable to its own board. (If several boards
share one switch, give them different IPs and set `pluto_uri` per node.) IIO uses TCP 30431 to the board; ZeroMQ
uses localhost ports 5555 / 5556 only. Wait ~30-60 s after power-up before `ping`.

PlutoSDR block settings used by the flowgraph (both blocks, `uri = pluto_uri`):

| Parameter | PlutoSDR Source (RX) | PlutoSDR Sink (TX) |
|---|---|---|
| Centre frequency | `rx_frequency_hz` | `tx_frequency_hz` |
| Sample rate / RF bandwidth | 1 MS/s / 400 kHz | 1 MS/s / 400 kHz |
| Buffer | 8192 samples | 8192 samples |
| Gain | manual 40 dB | attenuation 30 dB |
| Tracking | quadrature, RF DC, BB DC on | - |
| Filter / channel | Auto (AD9361 FIR) / channel 0 | Auto / channel 0 |

## 6. Configuration
One JSON file per node: `config/node_a.json` … `config/node_d.json`. B, C and D differ only in `node_id`.

| Parameter | NODE_A (hub) | NODE_B/C/D (spokes) |
|---|---|---|
| `role` / `hub_node_id` | hub / NODE_A | spoke / NODE_A |
| TX / RX frequency | 1395.0 / 1396.2 MHz | 1396.2 / 1395.0 MHz |
| `ack_timeout_s` | 1.0 s | 2.0 s (spoke -> spoke is two hops) |
| Sample rate / symbol rate | 1 MS/s / 50 kBd (20 samples/symbol) | same |
| RRC roll-off / occupied bandwidth | 0.35 / 67.5 kHz | same |
| `max_cfo_hz` (carrier offset range) | 80 kHz | 80 kHz |
| TX attenuation / RX gain | 30 dB / 40 dB | same |
| Max payload per frame | 200 bytes | same |
| Addresses | NODE_A = 1 | NODE_B = 2, NODE_C = 3, NODE_D = 4 (255 = broadcast) |

**Why these values:** FDD with 1.2 MHz spacing keeps a node's receiver away from its own transmitter. Two crystals of
±20 ppm can differ by up to ~±56 kHz at 1.4 GHz, so the coarse carrier-offset corrector searches ±80 kHz and the
RX low-pass edge is 0.5·Rs·(1+α) + max_cfo + 5 kHz = 152.5 kHz; `src/modem.py` checks every combination against
the RF bandwidth and sample rate. Tune `tx_attenuation_db` / `rx_gain_db` for your distance.

**Other settings** (defaults in brackets): `default_destination` [ALL], `received_dir` [received], `sent_dir` [sent],
`max_file_bytes` [4294967295 = 4 GiB - 1], `file_window` / `file_window_max` [8 / 32 chunks per burst],
`ack_slot_s` [0.06], `file_max_retries` [15], `max_retries` [5, text], `heartbeat_interval_s` [3],
`short_preamble_bytes` [16; 64 = off], `voice_bitrate` [12k], `max_voice_seconds` [20],
`voice_input` [auto | arecord | qt], `speed` [normal | fast | turbo], `pluto_buffer_samples` [8192],
`zmq_tx_port` / `zmq_rx_port` [5555 / 5556].

## 7. Running Wattever
```bash
cd Wattever
python3 run_node.py --node A        # laptop A (hub) - spokes need it to reach each other
python3 run_node.py --node B        # laptop B
python3 run_node.py --node C        # laptop C
python3 run_node.py --node D        # laptop D
python3 run_node.py --node C --no-gui        # console mode
python3 run_node.py --node B --speed fast    # faster symbol rate - use the SAME --speed on all four nodes
```
The first start compiles the flowgraph into `build/` with `grcc` (automatically again whenever the `.grc` changes).
Start order does not matter.

**Speed modes** (all nodes must use the same one; a node on another symbol rate shows as offline):

| `--speed` | Symbol rate | Samples/symbol | Occupied bandwidth | File throughput (simulated) | Extra SNR needed |
|---|---|---|---|---|---|
| normal (default) | 50 kBd | 20 | 68 kHz | 3.4-3.6 kB/s | - |
| fast | 100 kBd | 10 | 135 kHz | ~4.8 kB/s | +3 dB |
| turbo | 125 kBd | 8 | 169 kHz | ~5.2 kB/s | +4 dB |

Use fast / turbo on a strong link; if CRC errors or retries increase, return to normal on all nodes.

## 8. Using the application
Your own messages appear on the **right**, the other nodes' on the **left**; every node has its own colour (A electric
blue, B cyan, C violet, D mint) for its bubbles, name, destination chip and delivery ticks. The **Night** theme
(default) uses the Wattever navy / neon blue look; **Day** is the light version (🌙 / ☀ button, Ctrl+T). Theme and
text size (A− / A+) are remembered in `~/.config/wattever.json`. ❓ Help (F1) and ⓘ About are in the header.

* **Header:** CONNECTED / NO SIGNAL, live radio rate `📡 TX x kbit/s · RX y kbit/s`, frequencies and speed mode.
  A yellow banner explains connection problems in plain words.
* **Send to:** click ALL or a node chip (Ctrl+1 … Ctrl+5). ● heard recently / ○ not heard, last-hop SNR.
* **Writing:** the message box grows with the text; **Enter** sends, **Shift+Enter** starts a new line. Long
  messages are shown **in full** in the bubbles (long words and links wrap). Up to 64 kB per message.
* **Delivery ticks:** … waiting · ➤ sending · ⟳ retrying · ✓ delivered · ✗ not delivered (↻ Resend) · ✕ cancelled ·
  ⊘ stopped by the receiver. Messages to ALL show one coloured tick per node.
* **Files:** 📎 File (Ctrl+O) or drag & drop. The bubble shows percent, **live speed and time left** on the sender and
  the receiver, then `120 kB in 0:41 · avg 2.9 kB/s`. Large files ask first with the estimated time. Received files:
  Open / 📁 Folder (saved in `received/`).
* **Voice:** 🎤 Voice (Ctrl+R) records with a level meter; click again to send, Esc discards. Received voice: ▶ Play.
  Own voice: ▶ Play what was sent (copy in `sent/`).
* **Cut-off is always visible to the other side:** ✕ Cancel stops a running transfer and every receiver sees
  "✕ NODE_B cancelled this file" (the partial file is removed). 🗑 deletes a message for everyone (asks first):
  receivers see "🚫 NODE_B deleted this message", the sender sees `removed at C✓ D✓`. A receiver can ✕ Stop an
  incoming transfer; the sender sees ⊘ "Stopped by the receiver".
* 📊 Statistics (packets, ACKs, CRC errors, retransmissions, dropped, duplicates, relayed, overheard, SNR, bytes) and
  📜 Log can be shown below the chat. Status-bar notifications, unread counter in the window title.

**Console mode** (`--no-gui`): `hello` (to the default destination), `@C hello`, `@ALL hello`, `/file [@C] path`,
`/voice [@C] recording.wav`, `/cancel N`, `/delete N`.

## 9. Communication protocol
### Frame format
```
PREAMBLE 0xAA x 64 (16 when back-to-back) | SYNC 0x1ACFFC1D | TYPE | SRC | DST | SEQ | LEN | PAYLOAD (0-200) | CRC-16
```
| TYPE (low nibble) | Meaning |
|---|---|
| 1 DATA | text fragment (stop-and-wait, every frame ACKed) |
| 2 ACK | acknowledgement; for files it carries status, transfer id, poll seq and a bitmap of held chunks |
| 3 CTRL | cancel / delete notice (reliable, ACKed): operation + reference to the message |
| 4 HEARTBEAT | broadcast every 3 s (±20 %) for online detection |
| 8 FILE | file / voice / ALL-text chunk (windowed ARQ) |

Flags in the TYPE byte: bit 4 more fragments, bit 5 GROUP (sent to ALL), bit 6 START (first chunk / fragment),
bit 7 POLL (last frame of a burst - answer now). CRC-16/CCITT-FALSE covers TYPE … PAYLOAD (error detection;
damaged frames are dropped and recovered by retransmission). Destination 0xFF = broadcast.

### Text messages
Messages are split into 200-byte UTF-8-safe fragments and sent stop-and-wait (timeout `ack_timeout_s`, up to 5
retries). The receiver ACKs every valid frame, ignores repeated (SRC, SEQ) pairs for 60 s and starts a new message
on the START fragment (a half-failed message can never corrupt the next one). A message to **ALL** is sent once as a
broadcast and acknowledged by every node in its own time slot.

### Files and voice: windowed selective-repeat ARQ
* A header (kind, codec, size, CRC-32 of the whole file, name) starts the first chunk; data follows in 200-byte chunks.
* The sender transmits a **burst** of chunks back to back (8, growing to 16 and 32 while the receivers keep
  answering; at most 16 while other spokes share the uplink). Only the last frame carries POLL.
* The receiver answers each POLL with **one ACK**: the last chunk received in order plus a bitmap of the chunks it
  already holds after a gap. The next burst contains only what is missing.
* The ACK timeout adapts to the measured round trip (smoothed RTT + 4 × variation, capped at `ack_timeout_s`,
  doubled after unanswered bursts).
* **To ALL**, a transfer is sent **once** as a broadcast; each receiver keeps its own state and spokes ACK in staggered
  60 ms slots. A silent receiver does not hold the others back and is reported ✗ after a timeout without progress.
* The receiver writes chunks to a partial file with a running CRC-32 (no file is held in memory), checks size and
  CRC-32 at the end, sanitises the name and never overwrites existing files. It rejects a transfer that is too large
  or does not fit on the disk at once.

### Cancel, delete and stop notices
Every message has a reference (sequence number of its first fragment + CRC-32 of the text, or transfer id + CRC-32 of
the first chunk). **CTRL** frames carry *cancel* or *delete* with that reference; they are acknowledged, retried,
relayed by the hub and sent ahead of other queued traffic. A receiver that stops a transfer answers with a
*declined* ACK status, so the sender learns it immediately.

### Speed features
* **Low-latency TX chain:** the burst source outputs BPSK symbols directly with a 512-symbol buffer (it used to keep
  ~165 ms of idle samples in front of every frame).
* **Short preamble:** a frame queued while the transmitter is still busy follows without a gap; the receiver loops
  are still locked, so 16 preamble bytes suffice (the frame sync needs only the last 2 + the sync word).
* **One broadcast copy** for ALL messages, files and voice; **bursts** instead of one chunk per round trip.

## 10. Voice messages
```
microphone -> arecord (16 kHz, mono, int16) or Qt (actual stream format) -> sample-format check
   -> DC / hum high-pass -> 3.4 kHz anti-alias low-pass -> resample to 8 kHz -> speech check
   -> background-hiss removal (spectral gain) -> silence trim -> level normalisation
   -> Opus 12 kbit/s (ffmpeg) or 4-bit IMA-ADPCM -> file transfer -> receiver -> ▶ Play
```
* A recording that is silent (muted microphone) or only noise (wrong input device) is **not sent**; the reason is
  shown in the chat. The level meter on the 🎤 button shows "NO MIC SIGNAL" if nothing arrives.
* Voice is a store-and-forward message, not a live call. An analog receiver tuned to the channel hears only noise
  (the data is digital BPSK); listen with ▶ Play on the receiving node.
* A 10 s message is about 15 kB (Opus 12 kbit/s).

## 11. GNU Radio flowgraph
`gnuradio/bpsk_duplex_node.grc` (regenerate with `python3 gnuradio/build_grc.py`); parameters are passed on the
command line by `src/modem.py` from the JSON configuration.

| TX block | Type | Parameters |
|---|---|---|
| zmq_tx_in | ZMQ PULL Message Source | `tcp://127.0.0.1:tx_port` |
| tx_burst | Embedded Python | frames -> BPSK symbols (0 -> −1, 1 -> +1, idle -> 0), 32 guard symbols, maxoutbuf 512 |
| tx_rrc | Interpolating FIR | RRC, α = 0.35, interpolation = samples/symbol, 11·sps+1 taps |
| tx_scale | Multiply Const | 0.7 |
| pluto_sink | PlutoSDR Sink | see section 5 |

| RX block | Type | Parameters |
|---|---|---|
| pluto_source | PlutoSDR Source | see section 5 |
| rx_lpf | FIR low-pass | 0.5·Rs·(1+α) + max_cfo + 5 kHz, 60 kHz transition |
| rx_cfo | Embedded Python | coarse carrier offset: squaring + 4096-point FFT, ±max_cfo, holds estimate between bursts |
| rx_agc | AGC2 | attack 5e-2, decay 5e-4 |
| rx_matched | FIR | RRC matched filter |
| rx_timing | Symbol Sync | Mueller & Müller, loop BW 0.03, MMSE 8-tap interpolator |
| rx_costas | Costas Loop | order 2, BW 0.05 |
| rx_slicer | Binary Slicer | |
| rx_frame_sync | Embedded Python | 48-bit pattern AAAA1ACFFC1D, ≤ 4 bit errors, both polarities, reads LEN, SNR estimate |
| zmq_rx_out | ZMQ PUSH Message Sink | `tcp://127.0.0.1:rx_port` |

## 12. Performance
Measured in the off-hardware simulation of the four-node network (`tests/bench_voice.py`, `tests/large_file_test.py`;
50 kBd, clean channel unless stated). Real radios add their own latency and losses - measure on your setup.

| Transfer | First 4-node version | Wattever |
|---|---|---|
| text spoke -> spoke | 1.0 s | 0.3 s |
| text spoke -> ALL | 3 separate copies, one after another | 0.4 s (one broadcast copy) |
| 7 kB voice message (≈5 s of speech) spoke -> spoke | 79.8 s | 2.5 s |
| 7 kB voice message spoke -> ALL (3 receivers) | 197.8 s | 2.6 s |
| 7 kB voice message hub -> ALL | 111.9 s | 2.1 s |
| 100 kB file spoke -> spoke | (not practical, 100 kB limit) | 28-30 s (3.4-3.6 kB/s) |
| 150 kB file spoke -> spoke, 5 % frame loss per hop | - | ~85 s (~1.8 kB/s) |
| max. file size | 100 kB | 4 GiB |

The raw channel at 50 kBd carries at most ~5.4 kB/s of file data (200-byte payload, 16-byte preamble); bursts reach
about two thirds of that over two hops. A 4 MB file takes roughly 20 minutes at 50 kBd.

## 13. Testing
All tests run without radios, GNU Radio or a display (the radio network is simulated: per-transmitter
serialisation, TX latency, random loss per hop, uplink collisions without capture effect).
```bash
python3 tests/run_all.py            # everything, with a summary table (about 5 minutes)
python3 tests/run_all.py --quick    # DSP + GUI tests only (< 1 min)
```
| Test | Checks |
|---|---|
| `tx_burst_test.py` | the low-latency TX block produces exactly the reference BPSK symbols |
| `cfo_hub_test.py` | hub receiver corrects alternating spoke carrier offsets (±55 kHz) to < 100 Hz by the sync word |
| `gui_logic_test.py` | GUI logic with Qt stubbed: layout, colours, ticks, progress / speed, cancel / delete / stop, themes, long messages |
| `sim_4node.py` | text chat between 4 nodes at 0 / 10 / 25 % loss: no duplicates, no false "delivered" |
| `fragment_test.py` | a half-failed long message never corrupts the next one |
| `sim_files.py` | files + voice: windowed ARQ, broadcast, > 256 chunks, reject, cancel, offline node, 10 % loss stress |
| `large_file_test.py` | disk streaming, live speed / ETA, no partial files, disk-full rejection, 4 GiB limit |
| `voice_quality_test.py` | synthetic speech through capture formats, codecs and the lossy link is still recognisable |
| `notice_test.py` | cancel / delete reach every receiver, receiver stop, one-copy ALL text, short preamble |

Results of the final run are in [docs/TESTING.md](docs/TESTING.md).

## 14. Troubleshooting
| Symptom | What to check |
|---|---|
| `STARTUP FAILED: flowgraph exited` | `ping 192.168.1.10`, `iio_info -u ip:192.168.1.10`, `GNURADIO` lines in `logs/communication.log` |
| Banner "Can't hear the hub" | NODE_A running; hub TX 1395.0 / RX 1396.2, spokes TX 1396.2 / RX 1395.0; antennas on the right ports |
| Many CRC errors / retries | lower RX gain if too close (saturation), lower TX attenuation if far; all nodes on the same `--speed`; CPU load |
| Underruns on Ethernet | raise `pluto_buffer_samples` (e.g. 16384) at the cost of latency |
| Nodes always offline | same software version and same `--speed` on all nodes |
| Voice is only hiss | ▶ Play what was sent on the sender: if that is noise too, choose another microphone, unmute it (`pavucontrol`), watch the level meter |
| Frames decode only after a few bursts | the carrier-offset estimate needs one clean burst; heartbeats keep it fresh. If never, measure the real offset and raise `max_cfo_hz` (up to 120000) |
| Spoke <-> spoke fails, spoke <-> hub works | the hub's "Relayed" counter must grow; place the hub centrally |
| ZMQ port in use | change `zmq_tx_port` / `zmq_rx_port` |

## 15. Limitations
* The hub is a single point of failure for spoke-to-spoke traffic; spoke-to-spoke traffic needs two hops.
* The shared uplink has no true carrier sense (spokes cannot hear each other); heavy simultaneous traffic from
  several spokes causes collisions and retries. Under extreme load a transfer can be reported ✗ although the data
  arrived (only its acknowledgements were lost) - inherent to any ARQ.
* No forward error correction: range and robustness are limited by SNR.
* Own-TX leakage into the RX port can desensitise the receiver if the antennas are very close.
* libiio over Ethernet adds latency (tens of ms); timeouts adapt to the measured round trip.
* Simultaneous TX and RX through two PlutoSDR blocks on one E200, and E200 boot without an SD card (QSPI), depend on
  the vendor firmware.

## 16. Safety and regulatory notes
1400-1427 MHz is a passive radio-astronomy band where all emissions are prohibited (ITU RR 5.340), so Wattever uses
1395.0 / 1396.2 MHz. 1350-1400 MHz is **not** a licence-free band in most countries: operate only with a licence or
test authorisation from your national regulator (in Sri Lanka: TRCSL), or use cabled links with attenuators. Change
`tx_frequency_hz` / `rx_frequency_hz` in all four configuration files to your authorised frequencies (hub TX = spokes'
RX, hub RX = spokes' TX, spacing ≥ 800 kHz). Never connect TX to RX directly without ≥ 40 dB attenuation; keep
antennas or terminations on the ports whenever TX is enabled.

## 17. Project structure
```
Wattever/
├── run_node.py               launcher (--node A|B|C|D, --speed, --no-gui)
├── requirements.txt
├── assets/                   logo and application icon
├── config/                   node_a.json (hub) … node_d.json (spokes)
├── gnuradio/
│   ├── bpsk_duplex_node.grc  flowgraph (PlutoSDR Source / Sink)
│   ├── build_grc.py          regenerates the .grc from the embedded blocks
│   └── epy/                  embedded blocks: TX burst source, coarse CFO, frame sync
├── src/                      application and link layer (see section 2)
├── tests/                    off-hardware tests, run_all.py, bench_voice.py
├── docs/
│   ├── CHANGELOG.md          development history and design decisions
│   └── TESTING.md            final test results
└── logs/                     communication.log (created at run time)
```
Received files are stored in `received/`, copies of sent voice messages in `sent/` (both created at run time).

## 18. License
Released under the MIT License. See [LICENSE](LICENSE) for the full text.

## Team Members
Pasindu Abeysingha
Nawam Hapuarachchi
Sasanak Lochana
Thisara Adhikarinayake

