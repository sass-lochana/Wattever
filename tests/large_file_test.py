"""Usage: python3 tests/large_file_test.py

Large files without hardware: a file on disk is streamed spoke -> spoke through the hub (5 % loss) and must
arrive byte-exact; the sender reports live speed / ETA, the receiver reports live speed (throttled events),
no partial file is left behind, a receiver without enough disk space rejects at once, and the 4 GiB protocol
limit is enforced (sparse 4 GiB file, nothing is actually sent)."""
import collections
import os
import random
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import sim_4node as sim  # noqa: E402
import sim_files  # noqa: E402
from src import filexfer, protocol  # noqa: E402
from src.node import load_config  # noqa: E402
from src.protocol import DELIVERED, FAILED  # noqa: E402


def main():
    errs = []
    random.seed(4)
    with tempfile.TemporaryDirectory() as tmp:
        m, links, got, status = sim_files.build(0.05, tmp)
        B, C = "NODE_B", "NODE_C"
        for l in links.values():
            l.max_file_bytes = filexfer.MAX_FILE_BYTES
        tx_prog, rx_prog = [], []
        links[B].on_progress = lambda *a: tx_prog.append((time.time(),) + a)
        links[C].on_file_progress = lambda *a: rx_prog.append((time.time(),) + a)
        src = os.path.join(tmp, "big_upload.bin")
        blob = random.randbytes(150000)                      # 750 chunks, streamed from disk
        with open(src, "wb") as f:
            f.write(blob)
        t0 = time.time()
        mid = links[B].send_path(src, dest=C)
        sim_files.wait(status, [(B, (mid, C))], 900)
        secs = (time.time() - t0) / sim.SCALE
        rx = [x for x in got[C] if x[2] == "big_upload.bin"]
        if status[B].get((mid, C)) != DELIVERED or len(rx) != 1 or open(rx[0][3], "rb").read() != blob:
            errs.append("150 kB file not delivered byte-exact (%s)" % status[B].get((mid, C)))
        leftovers = [f for f in os.listdir(os.path.join(tmp, C)) if f.startswith(".part")]
        if leftovers:
            errs.append("partial files left: %s" % leftovers)
        rates = [p[5] for p in tx_prog if p[3] < p[4]]
        etas = [p[6] for p in tx_prog if p[6] is not None and p[3] < p[4]]
        if not tx_prog or tx_prog[-1][3] != tx_prog[-1][4] or not rates or max(rates) <= 0 or not etas:
            errs.append("sender progress missing speed / ETA / final 100 %%: %r" % tx_prog[-3:])
        rx_rates = [p[6] for p in rx_prog if p[6] > 0]
        if not rx_prog or rx_prog[-1][4] != len(blob) or not rx_rates:
            errs.append("receiver progress missing speed / final 100 %%")
        if len(rx_prog) > 4 * secs * sim.SCALE + 10:
            errs.append("receiver progress not throttled: %d events" % len(rx_prog))
        avg = len(blob) / secs
        print("  150 kB spoke->spoke, 5%% loss: %.0f s (real-time equivalent), %.2f kB/s average, "
              "%d sender / %d receiver progress events, live speed %.2f..%.2f kB/s (sim-time)" % (
                  secs, avg / 1024, len(tx_prog), len(rx_prog), min(rates) / 1024, max(rates) / 1024))
        # receiver with a full disk rejects immediately
        real = protocol.shutil.disk_usage
        protocol.shutil.disk_usage = lambda p: collections.namedtuple("du", "total used free")(10 ** 9, 10 ** 9, 5 * 10 ** 6)
        t0 = time.time()
        mid = links[B].send_file(random.randbytes(30000), "nospace.bin", dest=C)
        sim_files.wait(status, [(B, (mid, C))], 120)
        protocol.shutil.disk_usage = real
        dt = (time.time() - t0) / sim.SCALE
        if status[B].get((mid, C)) != FAILED or dt > 8:
            errs.append("disk-full receiver: %s after %.1f s" % (status[B].get((mid, C)), dt))
        for l in links.values():
            l.stop()
        # 4 GiB protocol limit (sparse files take no disk space)
        sparse = os.path.join(tmp, "sparse.bin")
        with open(sparse, "wb") as f:
            f.truncate(filexfer.MAX_FILE_BYTES)
        cs = filexfer.ChunkSource(1, 0, "sparse.bin", 200, path=sparse)
        if cs.size != filexfer.MAX_FILE_BYTES or cs.data_bytes(len(cs)) != cs.size:
            errs.append("4 GiB - 1 file not representable")
        with open(sparse, "wb") as f:
            f.truncate(filexfer.MAX_FILE_BYTES + 1)
        try:
            filexfer.ChunkSource(1, 0, "sparse.bin", 200, path=sparse)
            errs.append("file > 4 GiB accepted")
        except filexfer.TransferError:
            pass
        cfg = load_config(os.path.join(sim.ROOT, "config", "node_b.json"))
        if cfg["max_file_bytes"] != filexfer.MAX_FILE_BYTES:
            errs.append("config max_file_bytes is %s" % cfg["max_file_bytes"])
    print("  disk-full rejection, 4 GiB limit, config limit:", "ok" if not errs else "see errors")
    print("errors:", errs or "none")
    print("RESULT:", "PASS" if not errs else "FAIL")
    return 1 if errs else 0


if __name__ == "__main__":
    sys.exit(main())
