# Wattever - test results

All tests run on an ordinary Linux PC without radios, GNU Radio or a display:
* **Radio network:** simulated, in scaled real time. Each transmitter's frames go out one after another, with
  TX-chain latency, random frame loss per hop, and uplink collisions (overlapping uplink frames are lost, no capture
  effect).
* **GNU Radio blocks:** tested directly, with the GNU Radio runtime stubbed.
* **GUI:** logic tested with Qt stubbed.

Run them with:
```bash
python3 tests/run_all.py            # all tests, summary table
python3 tests/run_all.py --quick    # DSP + GUI tests only
```

## Final run (release v6)
```
test                       result     time
--------------------------------------------
tx_burst_test.py           PASS         0s
cfo_hub_test.py            PASS         1s
gui_logic_test.py          PASS         1s
sim_4node.py               PASS        26s
fragment_test.py           PASS       105s
sim_files.py               PASS        45s
large_file_test.py         PASS        29s
voice_quality_test.py      PASS         9s
notice_test.py             PASS         7s
--------------------------------------------
9 passed, 0 failed, 3.7 min
```

## What each test checks
| Test | Scenario | Pass criteria |
|---|---|---|
| `tx_burst_test.py` | 3 frames through the TX burst block, random `work()` sizes | output equals the reference BPSK symbols + guard + idle |
| `cfo_hub_test.py` | hub receives alternating bursts from 3 spokes with carrier offsets up to −54 kHz at 8 dB SNR | carrier offset corrected to < 100 Hz by the sync word (achieved: 7 Hz) |
| `gui_logic_test.py` | GUI driven by node events | own messages right / others left in node colours, ticks, Resend, progress + live speed + ETA, Cancel / Delete / Stop as seen by both sides, Night / Day theme saved, text size, banner, unread counter, shortcuts, long messages kept whole, over-long message refused, arecord capture |
| `sim_4node.py` | all 4 nodes send to every node and ALL at once, 0 / 10 / 25 % loss per hop | no duplicate delivery, nothing reported delivered that was not received, all delivered on a clean channel |
| `fragment_test.py` | long multi-fragment messages failing half-way at 25 % loss | the next message is always shown exactly as sent |
| `sim_files.py` | 60 kB spoke -> spoke (> 256 chunks), ALL broadcast, voice, rejection, offline node, cancel, at 0 and 10 % loss with 4 simultaneous transfers | byte-exact files, one copy per receiver, safe file names, fast rejection, offline node does not block others |
| `large_file_test.py` | 150 kB streamed from disk spoke -> spoke at 5 % loss; full disk; sparse 4 GiB file | byte-exact, live speed / ETA reported, no partial files left, disk-full rejected at once, 4 GiB limit enforced |
| `voice_quality_test.py` | synthetic speech, captured in correct and wrong sample formats, quiet hissy mic, through Opus / ADPCM and the lossy link | received voice keeps the spectral envelope of the speech (score ≥ 0.7; ≥ 0.5 for the quiet mic); silent / noise-only recordings are refused |
| `notice_test.py` | at 2 % loss: cancel half-way (unicast and ALL), delete for everyone (unicast and ALL text), receiver stop, ALL text, back-to-back frames | every receiver told with a matching message reference, no partial files, sender sees DECLINED within ~1 s, ALL text is one broadcast copy, short preamble after the first frame |

## Benchmark (simulated, 50 kBd, clean channel)
`tests/bench_voice.py` compares the first four-node version with the final version on the same simulated network:

| Transfer | First 4-node version | Wattever v6 |
|---|---|---|
| text spoke -> spoke | 1.0 s | 0.3 s |
| 7 kB voice message spoke -> spoke | 79.8 s | 2.5 s |
| 7 kB voice message spoke -> ALL | 197.8 s | 2.6 s |
| 7 kB voice message hub -> ALL | 111.9 s | 2.1 s |
| 100 kB file spoke -> spoke | not possible (100 kB limit) | 28-30 s (3.4-3.6 kB/s) |

## Stress behaviour
The `10 % loss` run of `sim_files.py` has four transfers running at once on the shared uplink. In repeated runs
(40 runs during development) one transfer was reported ✗ once: its receiver had the complete file, but all of its
acknowledgements were lost to collisions. The sender correctly reports "not delivered" in that case, and the
transfer can be resent.

## Not covered by the automated tests
* **RF behaviour:** gains, range, interference and the real latency of libiio over Ethernet. These are verified on
  the ANTSDR E200 hardware.
* **GUI on screen:** the look of the interface on a real display. The automated test checks its logic; Qt is replaced
  by stubs.
