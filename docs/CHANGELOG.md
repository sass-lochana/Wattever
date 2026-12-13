# Wattever - development history

Wattever grew in steps from a two-node BPSK text chat to the four-node text / file / voice system it is now.
Each step was tested off-hardware (see `TESTING.md`) and on the ANTSDR E200 radios by the project team.

| Version | Main change |
|---|---|
| v6 - Wattever | final release: name and logo, logo-matched Night / Day themes, long messages shown in full, multi-line input, test runner, documentation |
| v5 | the receiver is told when the sender cancels / deletes; receiver can stop a transfer; themes; one-copy ALL text; short preamble; speed modes |
| v4 | chat-bubble interface with node colours; live speed / ETA; files up to 4 GiB streamed from disk |
| v3 | speed-up (windowed ARQ, broadcast to ALL, low-latency TX chain) and voice-message fixes |
| v2.1 | file transfer and voice messages |
| v2 | four nodes (hub / repeater topology), 1.4 GHz |
| v1 | two-node BPSK text chat (433 MHz) |

---

## v6 - Wattever (final release)
* **Name and look:** the application is now **Wattever**. It has the logo (`assets/logo.png`, shown in ⓘ About and
  the README), an application icon (`assets/icon.png`) and a header in the logo's blue -> cyan gradient with a cyan
  glow.
* **Themes matching the logo:**
  * **Night** (default) is the logo's navy (#0a2035) with neon blue / cyan accents.
  * **Day** is the same palette on white.
  * Node colours come from the logo: A electric blue, B cyan, C violet, D mint.
  * Settings are kept in `~/.config/wattever.json`.
* **Long messages are shown in full.** The bubble text is now a self-sizing text view that is exactly as tall as its
  text, with no scroll bar and nothing clipped. Long words and links wrap anywhere, and text can be selected and
  copied. (The previous word-wrapped label could cut off the last lines of long messages.)
* **Message box:** it grows to six lines (then scrolls). Enter sends, Shift+Enter starts a new line, and a counter
  appears for long texts. Messages over 64 kB are refused with a hint to send them as a file.
* **Packaging:**
  * `tests/run_all.py` runs every test and prints a summary.
  * `cfo_hub_test.py` now reports PASS/FAIL.
  * The README is rewritten and the history is consolidated here.
  * Names are updated in the launcher, logger and flowgraph metadata.

---

## v5 - notices, themes, more speed
All four laptops need this version: the cancel / delete notices are a new packet type (CTRL = 3).

### The receiver knows when the sender cuts something off
| Sender does | Receiver sees | Sender sees |
|---|---|---|
| ✕ Cancel on a file / voice message that is being sent (to one node or ALL) | "✕ NODE_B cancelled this file"; the partial file is deleted | ✕ Cancelled, then `cancelled at C✓` |
| 🗑 Delete for everyone (any message, asks first) | "🚫 NODE_B deleted this message" in place of the message | "🚫 You deleted this message", then `removed at C✓ D✓` |
| (receiver) ✕ Stop on an incoming transfer | "✕ You stopped receiving …" | ⊘ Stopped by the receiver (↻ Resend offered) |

* The notices are **reliable** (ACKed, retried, duplicates ignored), are relayed by the hub, and jump the send
  queue.
* Every message has a reference: the sequence number of the first fragment plus the CRC-32 of the text, or the
  transfer id plus the CRC-32 of the START chunk. So the receiver can find exactly the bubble to change.
* Queued messages that never went out need no notice.
* A deleted file stays in the receiver's `received/` folder; only the chat entry is replaced.
* New statuses `CANCELLED` and `DECLINED` (`protocol.FINAL_STATES`).
* Console: `/cancel N`, `/delete N`.

### Friendlier interface + theme
* **Light and dark themes** (Ctrl+T), text size A−/A+ (Ctrl+= / Ctrl+-), both remembered
  (then `~/.config/antsdr_bpsk_chat.json`; `wattever.json` since v6). The Fusion style makes it look the same on every Linux desktop, and the
  header uses a gradient in your node's colour.
* Plain-language statuses ("Waiting to be sent", "Retrying", "Not delivered", "Stopped by the receiver").
* A yellow banner explains connection problems ("Can't hear the hub (NODE_A)…", "The radio has stopped…").
* A friendly empty-chat hint, status-bar notifications ("✓ Delivered to C", "Voice message from C received"), an
  unread counter in the window title, and ❓ Help (F1).
* **Keyboard shortcuts:** Ctrl+O file, Ctrl+R record/send voice, Esc discard recording, Ctrl+1…5 destination,
  Ctrl+T theme, F1 help.

### More speed
* **Short preamble for back-to-back frames:** a frame queued while the transmitter is still busy (the rest of a
  burst, or the hub relaying one) uses 16 preamble bytes instead of 64 (`short_preamble_bytes`). After a gap the
  full preamble is used.
* **ALL text = one broadcast copy** instead of one stop-and-wait copy per node: B -> ALL text **0.8 s -> 0.4 s**.
  Fewer frames on the air: the text simulation went from 191 to 105 frames for the same messages.
* **Speed modes** `--speed normal | fast | turbo` = 50 / 100 / 125 kBd. All pass the radio checks (sample rate,
  RF bandwidth, CFO filter); the simulation gives ~1.4x / ~1.5x on files and voice. Faster modes need ~3-4 dB more
  SNR, and all nodes must use the same mode.
* Fairness: while other spokes are using the uplink, bursts stay at 16 chunks or fewer.

Simulated, clean channel (100 kB file / 10 s voice, spoke -> spoke):

| | v4 | v5 normal | v5 fast | v5 turbo |
|---|---|---|---|---|
| text B -> ALL | 0.8 s | 0.4 s | 0.4 s | 0.4 s |
| 100 kB B -> C | 3.2-3.3 kB/s | 3.4-3.6 kB/s | 4.75 kB/s | 5.15 kB/s |
| voice (15 kB) B -> C | 5.3 s | 5.5 s | 3.8 s | 3.4 s |

### Tests
New `tests/notice_test.py` (13 checks over the simulated radio). Extended `tests/gui_logic_test.py` (delete,
cancel / stop as seen by the receiver, theme, zoom, banner, unread, shortcuts). All earlier tests still pass. As
before, the GUI was checked with Qt stubbed; it has not been run on a real display here.

---

## v4 - bubble interface, live speed, 4 GiB files

Builds on v3.

### Interface (`src/gui.py`, rewritten)
* Chat bubbles: **your node's messages on the right, other nodes on the left**.
* **One colour per node**, in address order: A blue, B green, C orange, D purple (more nodes cycle through 8
  colours). Used for bubbles, names, destination chips, the SEND button and the per-node delivery ticks of ALL
  messages. The header uses your own node's colour.
* **Send to:** chips replace the drop-down. Click to choose; each shows online/offline and SNR live.
* Buttons in the bubbles: ✕ Cancel (one transfer), ↻ Resend (after ✗, to the nodes that missed it), ▶ Play,
  ▶ Play what was sent, Open, Folder.
* Drag & drop files onto the window. A file that would take over a minute asks first, with the estimated time.
* The task bar flashes on new messages when the window is in the background. The voice button turns red with a
  level meter while recording.
* Statistics and the log are behind 📊 / 📜 toggle buttons (plus a new "Bytes TX / RX" counter).

### Real-time speed
* Sender: `45 % · 2.9 kB/s · 1:20 left` in the bubble, updated live, then `120 kB in 0:41 · avg 2.9 kB/s`.
* Receiver: live progress bubble with percent, speed and time left while the file / voice arrives.
* Header: live radio rate `📡 TX x kbit/s · RX y kbit/s` (all frames, including ACKs and relays).
* Console mode prints progress with speed and ETA every 2 s.
* Protocol callbacks: `on_progress(msg_id, dest, bytes_done, bytes_total, bytes_per_s, eta_s)` and
  `on_file_progress(src, kind, name, bytes_done, bytes_total, bytes_per_s)`. Receiver events are throttled to
  4/s, since a big file has hundreds of thousands of chunks.

### File size: 4 GiB - 1 (protocol maximum)
* `max_file_bytes` now defaults to 4294967295, the 32-bit size field of the transfer header (was 100 kB).
* Sender: `filexfer.ChunkSource` reads chunks from disk while sending, and the CRC-32 is computed in a streaming
  pass in the ARQ thread. Nothing is loaded into memory.
* Receiver: chunks are written to `received/.part_*.tmp` with a running CRC-32 and renamed when complete. Partial
  files are removed on failure, abandon or shutdown. A receiver without enough free disk space (+20 MB margin)
  sends REJECT at once.
* Throughput for big files: bursts grow 8 -> 16 -> 32 chunks (`file_window_max`) while the receivers keep
  answering, and drop back after an unanswered burst. Simulated 100 kB, clean channel: spoke->spoke 2.75 kB/s,
  hub->spoke 3.55 kB/s, spoke->hub 3.43 kB/s, hub->ALL 3.25 kB/s (the channel maximum is ~4.4 kB/s). 150 kB
  spoke->spoke at 5 % loss: 0.75 -> about 1.5 kB/s. The 10 s voice message spoke->spoke: 3.3 -> 2.6 s.
* Be realistic: 4 MB takes about 20-25 minutes and 1 GB about four days at this radio's 50 kbit/s.

### Bug fixed (also in the original code)
If a long text message (several 200-byte fragments) failed half-way, the receiver kept its fragments and glued
them in front of the sender's **next** message, which then appeared corrupted although it was "✓ Delivered".
In a heavy-loss simulation, 14 of 36 short messages were affected; now 0. The first fragment now carries the
START flag and resets reassembly (`tests/fragment_test.py`).

### Tests
New: `tests/large_file_test.py`, `tests/fragment_test.py`. Rewritten: `tests/gui_logic_test.py` (bubble GUI driven
by node events with Qt stubbed). The GUI could not be launched here (no PySide6 / display in the build
environment), but every Qt call it uses is standard PySide6 6.5+ API.

---

## v3 - speed-up and voice-message fixes

Use this version on **all four** laptops. Text chat still interoperates with the previous build, but
file and voice transfers do not.

### Measured (off-hardware simulation, `tests/bench_voice.py`)

10 s voice message (Opus 6 kbit/s, 6961 bytes), simulated 4-node medium with uplink collisions.
These numbers come from a simulation, not the radios, so measure on your hardware. The ratios are what
to expect.

| Clean channel | Original | New |
|---|---|---|
| text B -> C (spoke -> spoke) | 1.0 s | **0.3 s** |
| voice B -> C (spoke -> spoke) | 75-79 s | **3.3 s** |
| voice B -> ALL (spoke -> 3 nodes) | 197-204 s | **3.6 s** |
| voice A -> ALL (hub -> 3 spokes) | 113-115 s | **2.9 s** |

| 5 % frame loss per hop | Original | New |
|---|---|---|
| voice B -> C | 102-119 s | **3.6 s** |
| voice B -> ALL | 324-390 s | **8-12 s** |
| voice A -> ALL | 166-169 s | **3-8 s** |

The new protocol with the **old** flowgraph latency (0.2 s per transmission) gives about 6.5 s / 7.4 s /
4.6 s for the three clean-channel voice cases, so both parts matter. Text-chat simulation
(`tests/sim_4node.py`): copies lost at 10 % / 25 % loss per hop went from 2 / 7 to 0 / 2-3.

### 1. TX latency (GNU Radio flowgraph)
`tx_burst` emits idle symbols continuously, so every buffer after it is always full and each new frame
waits behind them. The old chain had a uint8 bit buffer (at least 4096 items = 82 ms at 50 kBd) and then a
Chunks-to-Symbols complex buffer (another 4096 symbols = 82 ms), i.e. **~165 ms of extra delay on every
transmission**. A spoke -> spoke text message and its ACK cross a transmitter 4 times.
* `gnuradio/epy/epy_tx_burst.py` now maps bits to BPSK symbols itself (complex output); the `bpsk_mapper`
  block is gone and `tx_burst` has `maxoutbuf = 512` (~10 ms). The on-air waveform is identical
  (`tests/tx_burst_test.py`).
* `gnuradio/build_grc.py` + regenerated `bpsk_duplex_node.grc`. `build/` is recompiled automatically.

### 2. Files / voice: windowed burst ARQ (`src/protocol.py`, `src/packet.py`)
The old code sent one 96-byte chunk and then waited a full round trip for its ACK, so the radio sat idle
most of the time. A message to ALL was also sent three times, once per node.
* **Bursts of `file_window` (8) chunks** back to back. Only the last frame carries the new **POLL** flag
  (TYPE bit 7), and the receiver sends **one ACK per burst**.
* **Selective repeat:** the ACK carries the last chunk received in order plus a bitmap of the chunks held
  after a gap. The next burst carries only what is missing, so a lost chunk costs one frame, not a timeout.
* **Adaptive timeout** (TCP-style SRTT + 4 x RTTVAR, capped at `ack_timeout_s`, exponential back-off).
  A lost POLL costs about 1.5 s instead of 3+ s.
* **One broadcast copy for ALL** (DST 0xFF): the hub's downlink reaches every spoke at once. Each receiver
  has its own ACK state, and spokes answer in **staggered ACK slots** (`ack_slot_s` 60 ms). When the first
  ACK is in, the sender waits only for the remaining slots. A silent / offline receiver no longer holds the
  others back. The last receiver still missing data is switched to unicast, so it answers without a slot.
* **Uplink contention** (spokes can't hear each other): a spoke defers its burst / ACK while it hears the
  hub repeating another spoke's burst, keeps the ACK slots after a POLL free, and backs off randomly after an
  unanswered burst.
* **REJECT ACK** for oversized / bad-header transfers and CRC-32 mismatches. The sender fails immediately
  (was 15 retries x 3 s).
* File frames use their **own sequence counter**, so a fast transfer of 256+ chunks can't make a later text
  message look like a duplicate and get silently dropped.
* Per-receiver failure after ~1.5 x (`file_max_retries`+1) x `ack_timeout_s` without progress (about the
  old worst case). A node that was already silent before the transfer started gets the shorter text limit.

### 3. Bigger frames, shorter text timeouts (`config/*.json`)
* `max_payload_bytes` 96 -> **200** (the frame-sync limit). The 68-byte preamble + sync is now 25 % of a full
  frame instead of 40 %.
* `ack_timeout_s` hub 1.5 -> **1.0 s**, spokes 3.0 -> **2.0 s** (the round trip is much shorter now).
* New keys: `file_window` 8, `ack_slot_s` 0.06 (defaults also apply if absent).

### 4. Voice-message fixes
| Bug | Effect | Fix |
|---|---|---|
| `gui.render()` read `e["text"]` before handling received-file entries (they have no `text`) | **after the first received voice message or file, every refresh raised KeyError, so the chat window stopped updating** | file entries handled first (`src/gui.py`) |
| resampler averaged blocks of samples (box filter) | 4-8 kHz content folded into the speech band (a 5 kHz tone came out at 3 kHz only 6 dB down): harsh / hissy voice | numpy windowed-sinc 3.4 kHz anti-alias filter (alias rejection >= 83 dB), DC/hum high-pass (`src/filexfer.py`) |
| resampling + ffmpeg encoding ran in the GUI thread | window froze for seconds after "Stop & send" | done in a worker thread; button shows "Encoding…" (status updates that arrive before the chat entry exists are buffered) |
| `play:<path>` link | ▶ Play broke for paths with `%`, `#`, spaces, Windows drives | link holds the entry index |
| no silence trim / level control | dead air at start/end sent over the radio; quiet laptop mics | silence trimmed (160 ms margin), level normalised to -3 dBFS (max +20 dB) |
| microphone detected only once | unplugged USB headset broke recording | re-detected for each recording |
| oversized ADPCM message (no ffmpeg) | generic "file too large" | clear message ("record a shorter message or install ffmpeg") |
| ffmpeg without libopus | silently fell back to 5x larger ADPCM | tries ffmpeg's built-in Opus encoder first |
* Console: `/voice [@C] recording.wav` sends a WAV file as a voice message.

### 4b. "Only hissing, no voice" fix (second round)
The radio link delivers voice files byte-exact (CRC-32 end to end), so the hiss came from the recording
side. Tested with synthetic speech (voice score: 1.0 = same voice, 0.05 = white noise):

| Capture | Before | Now |
|---|---|---|
| float audio but the audio system reported int16 (common with PipeWire / PulseAudio) | **0.06-0.09 (pure hiss)** | 0.87 (format detected and corrected) |
| int16 audio reported as float32 | 0.07-0.12 (pure hiss) | 0.83 |
| quiet, hissy laptop microphone | 0.33 (Opus 6k) | 0.60 (hiss removal + Opus 12k) |
| muted mic / wrong input device | sent as hiss | **refused, with the reason shown in the chat** |

* **Recording:** `arecord` (alsa-utils) is the default, with the format fixed on the command line. The Qt recorder
  now uses `QAudioSource.format()` (the format actually opened) instead of the requested one.
* **Format check:** `filexfer.detect_sample_format()` checks that the bytes decode to audio. Real int16 audio always
  has negative samples whose bytes are NaN / huge as float32, so float and int16 are told apart reliably
  (384/384 test cases).
* **Speech check:** `filexfer.prepare_voice()` refuses silent captures (peak below -50 dBFS) and noise-only
  captures (less than 8 dB level variation).
* **Hiss removal:** `filexfer.denoise()` is a spectral Wiener-type gain with the noise floor taken from the quietest
  frames. It never hurts clean speech (0.98 -> 0.98).
* **Opus 12 kbit/s by default** (6 kbit/s is hissy on noisy microphones). 10 s is about 15 kB instead of 7.5 kB.
* **GUI:** microphone list, level meter + "NO MIC SIGNAL" while recording, "Voice message NOT sent: <reason>" in
  the chat, and **▶ Play what was sent** on your own voice messages (copy kept in `sent/`).
* **Note:** an analog radio or SDR tuned to the channel only ever hears hiss (it is digital BPSK). Listen with
  ▶ Play on the receiving node.
* New test: `tests/voice_quality_test.py`.

### 5. Tests
* `tests/sim_4node.py`: the medium now serialises each transmitter (back-to-back frames used to "collide"
  with themselves) and models TX-chain latency.
* `tests/sim_files.py`: + spoke -> ALL voice, > 256 chunks at 200 B, REJECT fail-fast, offline node in an ALL
  transfer, cancel, text right after a fast transfer, received voice decodes to the right length.
* New: `tests/tx_burst_test.py`, `tests/bench_voice.py`.

### Not verified on hardware
All of this was tested off-hardware only (no SDR, GNU Radio or Qt in the build environment). Things to check
on the E200s: the GUI (it could not be launched here, but its logic was exercised with Qt stubbed), the
regenerated flowgraph compiling with your GNU Radio 3.10 `grcc`, and real round-trip times. If spokes report
many file retries, raise `ack_slot_s` (e.g. 0.1) or lower `file_window` (e.g. 4).

---

## v2.1 - file transfer and voice messages

| File | Change |
|---|---|
| `src/filexfer.py` | **new** - transfer header (kind/codec/size/CRC-32/name), chunking, name sanitising, audio resample, Opus (ffmpeg) / IMA-ADPCM voice codecs |
| `src/packet.py` | + `TYPE_FILE = 8`, `FLAG_START` (TYPE bit 6), `Packet.start`. Frame layout unchanged |
| `src/protocol.py` | `send_file()`, `cancel()`; FILE chunks use the same ARQ (higher `file_max_retries`); per-source reassembly, duplicate suppression that survives seq wrap-around, end-to-end CRC-32, save to `received_dir`; callbacks `on_file`, `on_progress`, `on_file_progress` (all optional, existing callers unchanged) |
| `src/node.py` | `send_file(path, dest)`, `send_voice(pcm, dest)`, `cancel(msg_id)`; new events `("file", ...)`, `("progress", ...)`, `("file_progress", ...)`; new optional config keys with defaults |
| `src/gui.py` | 📎 File and 🎤 Voice buttons (Qt Multimedia recorder), progress bars + Cancel, received-file entries with Open / Play links |
| `src/main.py` | console `/file [@dest] path`, notice on received files |
| `tests/sim_files.py` | **new** - byte-exact delivery, ALL, spoke-to-spoke via hub, >256-chunk seq wrap, oversize rejection, path traversal, voice, 10 % loss |
| `README.md` | new section 12b |

Unchanged: GNU Radio flowgraph, modem, transmitter, receiver, CRC, logger, text chat behaviour, all existing configs (new keys are optional).

---

## v2 - four nodes (hub / repeater), 1.4 GHz

Goal: 4 nodes with the minimum change, then (second step) both links moved to ~1.4 GHz.
The DSP chain is the same; the only flowgraph change is that the coarse-CFO range is now a
parameter (`max_cfo_hz`) instead of a fixed 40 kHz, because carrier offsets are ~3x larger at 1.4 GHz.

### Unchanged (byte-for-byte identical)
* `gnuradio/epy/*` (TX burst, CFO, frame sync blocks)
* `src/transmitter.py`, `src/receiver.py`, `src/crc.py`, `src/logger.py`, `src/__init__.py`
* `requirements.txt`; rates, gains, RRC, RF bandwidth, buffer, payload size, ports

### Topology
NODE_A = hub/repeater: TX 1395.0 / RX 1396.2 MHz (was 433.3 / 434.5).
NODE_B, NODE_C, NODE_D = spokes: TX 1396.2 / RX 1395.0 MHz (was 434.5 / 433.3).
The hub repeats on 1395.0 MHz every frame it hears on 1396.2 MHz that is not addressed to itself.

### Changed files
| File | Change |
|---|---|
| all `config/node_*.json` | **1.4 GHz:** `tx_frequency_hz`/`rx_frequency_hz` 1395.0 / 1396.2 MHz; + `max_cfo_hz: 80000` |
| `gnuradio/build_grc.py`, `bpsk_duplex_node.grc` | **1.4 GHz:** new flowgraph parameter `max_cfo` (`--max-cfo`, default 40000 = old behaviour) used by `rx_cfo` and the `rx_lpf` cutoff (0.5*Rs*(1+a)+max_cfo+5000; was +45000) |
| `src/modem.py` | **1.4 GHz:** passes `--max-cfo` from `max_cfo_hz`; validates it against sample rate and `rf_bandwidth_hz` |
| `config/node_a.json` | + `role: hub`, `hub_node_id`, `default_destination`; 4-entry `address_book`; `remote_node_id` removed |
| `config/node_b.json` | same keys, `role: spoke`, `ack_timeout_s` 1.5 -> 3.0 (spoke-to-spoke is 2 hops) |
| `config/node_c.json`, `node_d.json` | **new**, copies of node_b with a different `node_id` |
| `run_node.py` | `--node` accepts A, B, C, D |
| `src/packet.py` | + `FLAG_GROUP` (TYPE bit 5), `ADDR_BROADCAST` (0xFF), `Packet.group` field. Frame layout unchanged |
| `src/protocol.py` | multi-peer `ReliableLink`: per-destination send (`ALL` = one reliable copy per node); hub relay; ACK matched on (src, seq); duplicate detection and fragment reassembly per source; broadcast heartbeat with +-20 % jitter; per-peer online/SNR; stats `relayed`, `overheard` |
| `src/node.py` | config validation for role/hub/addresses; `send(text, dest)`; `status()` adds per-peer info; events carry sender / destination |
| `src/gui.py` | "To:" destination drop-down (ALL / node), per-node online row, per-destination ✓/⟳/✗ for ALL messages, "NODE_B -> ALL" for group messages, 2 new statistics |
| `src/main.py` | console: `@B text`, `@ALL text`, or plain text to `default_destination` |
| `README.md` | 4-node topology, configs, running, protocol, troubleshooting |
| `tests/` | **new** off-hardware tests (link-layer simulation, hub CFO check) |

### Event / API changes (only relevant if you have your own code using Node)
* `node.send(text, dest=None)` - `dest` is `"ALL"` or a node id; `None` uses `default_destination`.
* `("rx", ts, src, text, group)` (was `("rx", ts, who, text)`)
* `("status", msg_id, dest, status, text, ts)` (was `("status", msg_id, status, text, ts)`)

### Compatibility
The 4-node build does not interoperate with a 2-node build (heartbeats now go to address 0xFF and
the 2-node code drops them). Run the same version on all four laptops.

---

## v1 - two-node BPSK text chat
* Two laptops, two ANTSDR E200, FDD on 433.3 / 434.5 MHz, 50 kBd BPSK with RRC pulse shaping.
* GNU Radio flowgraph with PlutoSDR Source / Sink, coarse CFO correction, AGC, symbol sync, Costas loop and frame
  sync.
* Python link layer with CRC-16, ACK, retransmission and duplicate detection, plus a PySide6 chat window.
