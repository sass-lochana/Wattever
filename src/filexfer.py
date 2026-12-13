"""File / voice-message helpers: transfer header, audio conversion and codecs.

Wire format of a transfer (carried in TYPE_FILE packets, each one ACKed like a text fragment):
    first packet  (FLAG_START set) payload = HEADER  + first data bytes
    other packets                  payload = data bytes
    last packet   (FLAG_MORE clear)
HEADER (little overhead, 10 bytes + name):
    kind   1 byte   KIND_FILE | KIND_AUDIO
    codec  1 byte   CODEC_RAW (data is the file as-is) | CODEC_ADPCM (8 kHz mono IMA-ADPCM,
                    receiver converts it to a .wav) -- only meaningful for KIND_AUDIO
    size   4 bytes  total number of data bytes that follow (big endian)
    crc32  4 bytes  CRC-32 of all data bytes (end-to-end integrity check, on top of per-frame CRC-16)
    nlen   1 byte   length of the file name in bytes
    name   nlen     UTF-8 file name (no path)
"""
import array
import os
import re
import shutil
import struct
import subprocess
import wave
import zlib

KIND_FILE, KIND_AUDIO, KIND_TEXT = 1, 2, 3        # KIND_TEXT: a chat message to ALL (one broadcast copy)
CODEC_RAW, CODEC_ADPCM = 0, 1
HEADER_FIXED = 11
MAX_NAME_BYTES = 60

VOICE_RATE = 8000


class TransferError(Exception):
    pass


# ----------------------------------------------------------------------------- header
def safe_name(name: str) -> str:
    """Strip any path and unsafe characters; keep it short enough for the header."""
    name = os.path.basename(name.replace("\\", "/")) or "file"
    name = re.sub(r"[^\w.\- ()\[\]]", "_", name, flags=re.UNICODE).strip(" .") or "file"
    while len(name.encode("utf-8")) > MAX_NAME_BYTES:
        stem, ext = os.path.splitext(name)
        name = (stem[:-1] + ext) if len(stem) > 1 else name[:-1]
    return name


def pack_header(kind: int, codec: int, data: bytes, name: str) -> bytes:
    nb = safe_name(name).encode("utf-8")
    return struct.pack(">BBIIB", kind, codec, len(data), zlib.crc32(data) & 0xFFFFFFFF, len(nb)) + nb


def parse_header(payload: bytes):
    """-> (kind, codec, size, crc32, name, header_len)"""
    if len(payload) < HEADER_FIXED:
        raise TransferError("header too short")
    kind, codec, size, crc, nlen = struct.unpack(">BBIIB", payload[:HEADER_FIXED])
    if kind not in (KIND_FILE, KIND_AUDIO, KIND_TEXT) or codec not in (CODEC_RAW, CODEC_ADPCM):
        raise TransferError("bad header (kind=%d codec=%d)" % (kind, codec))
    if len(payload) < HEADER_FIXED + nlen:
        raise TransferError("header name truncated")
    name = payload[HEADER_FIXED:HEADER_FIXED + nlen].decode("utf-8", errors="replace")
    return kind, codec, size, crc, safe_name(name), HEADER_FIXED + nlen


MAX_FILE_BYTES = 0xFFFFFFFF            # the transfer header's size field is 32 bits: 4 GiB - 1


def pack_header_meta(kind: int, codec: int, size: int, crc: int, name: str) -> bytes:
    nb = safe_name(name).encode("utf-8")
    return struct.pack(">BBIIB", kind, codec, size, crc & 0xFFFFFFFF, len(nb)) + nb


class ChunkSource:
    """The chunks of one transfer (header + data), produced on demand.

    Large files are NOT loaded into memory: chunks are read from disk when (re)sent, so the size limit is
    the protocol's 4 GiB (32-bit size field), not the laptop's RAM.  prepare() computes the CRC-32 in one
    streaming pass; it runs in the ARQ thread, never in the GUI thread.  Supports len() and [i] like the
    plain chunk lists used for text."""

    def __init__(self, kind, codec, name, max_payload, data=None, path=None):
        self.kind, self.codec, self.name, self.p = kind, codec, safe_name(name), int(max_payload)
        self.data, self.path = data, path
        self.size = len(data) if data is not None else os.path.getsize(path)
        if self.size > MAX_FILE_BYTES:
            raise TransferError("file larger than 4 GiB (protocol limit)")
        self.header = None
        self._fh = None

    @property
    def blob_len(self):
        return len(self._head()) + self.size

    def _head(self):
        if self.header is None:
            # length only (CRC filled in by prepare); the name length decides the header size
            return pack_header_meta(self.kind, self.codec, self.size, 0, self.name)
        return self.header

    def prepare(self):
        if self.header is not None:
            return
        if self.data is not None:
            crc = zlib.crc32(self.data)
        else:
            crc = 0
            with open(self.path, "rb") as f:
                while True:
                    block = f.read(1 << 20)
                    if not block:
                        break
                    crc = zlib.crc32(block, crc)
            if os.path.getsize(self.path) != self.size:
                raise TransferError("file changed while it was being queued")
        self.header = pack_header_meta(self.kind, self.codec, self.size, crc, self.name)

    def __len__(self):
        return (self.blob_len + self.p - 1) // self.p

    def data_bytes(self, n_chunks: int) -> int:
        """File bytes contained in the first n_chunks chunks (for progress / speed)."""
        return max(0, min(self.size, n_chunks * self.p - len(self._head())))

    def __getitem__(self, i: int) -> bytes:
        self.prepare()
        h = self.header
        a, b = i * self.p, min((i + 1) * self.p, self.blob_len)
        if a < 0 or a >= b:
            raise IndexError(i)
        out = h[a:b] if a < len(h) else b""
        da, db = max(0, a - len(h)), b - len(h)
        if db > da:
            if self.data is not None:
                out += self.data[da:db]
            else:
                if self._fh is None:
                    self._fh = open(self.path, "rb")
                self._fh.seek(da)
                out += self._fh.read(db - da)
        return out

    def close(self):
        if self._fh is not None:
            self._fh.close()
            self._fh = None


def build_stream(kind: int, codec: int, data: bytes, name: str, max_payload: int):
    """Header + data split into <= max_payload chunks (first chunk starts with the header)."""
    blob = pack_header(kind, codec, data, name) + data
    return [blob[i:i + max_payload] for i in range(0, len(blob), max_payload)]


def unique_path(directory: str, name: str) -> str:
    os.makedirs(directory, exist_ok=True)
    stem, ext = os.path.splitext(safe_name(name))
    path, n = os.path.join(directory, stem + ext), 1
    while os.path.exists(path):
        path = os.path.join(directory, "%s_%d%s" % (stem, n, ext))
        n += 1
    return path


# ----------------------------------------------------------------------------- IMA ADPCM
_STEP = (7, 8, 9, 10, 11, 12, 13, 14, 16, 17, 19, 21, 23, 25, 28, 31, 34, 37, 41, 45, 50, 55, 60, 66,
         73, 80, 88, 97, 107, 118, 130, 143, 157, 173, 190, 209, 230, 253, 279, 307, 337, 371, 408,
         449, 494, 544, 598, 658, 724, 796, 876, 963, 1060, 1166, 1282, 1411, 1552, 1707, 1878, 2066,
         2272, 2499, 2749, 3024, 3327, 3660, 4026, 4428, 4871, 5358, 5894, 6484, 7132, 7845, 8630,
         9493, 10442, 11487, 12635, 13899, 15289, 16818, 18500, 20350, 22385, 24623, 27086, 29794,
         32767)
_INDEX = (-1, -1, -1, -1, 2, 4, 6, 8)


def adpcm_encode(pcm: bytes) -> bytes:
    """16-bit LE mono PCM -> 4-bit IMA ADPCM.  Stream starts with predictor(int16) + index(u8)."""
    samples = array.array("h")
    samples.frombytes(pcm[:len(pcm) // 2 * 2])
    pred, idx = (samples[0] if samples else 0), 0
    out = bytearray(struct.pack("<hB", pred, idx))
    nib = []
    for s in samples:
        step = _STEP[idx]
        diff = s - pred
        code = 0
        if diff < 0:
            code, diff = 8, -diff
        d = step >> 3
        if diff >= step:
            code |= 4; diff -= step; d += step
        if diff >= step >> 1:
            code |= 2; diff -= step >> 1; d += step >> 1
        if diff >= step >> 2:
            code |= 1; d += step >> 2
        pred = max(-32768, min(32767, pred - d if code & 8 else pred + d))
        idx = max(0, min(88, idx + _INDEX[code & 7]))
        nib.append(code)
        if len(nib) == 2:
            out.append(nib[0] | (nib[1] << 4))
            nib = []
    if nib:
        out.append(nib[0])
    return bytes(out)


def adpcm_decode(data: bytes) -> bytes:
    if len(data) < 3:
        return b""
    pred, idx = struct.unpack("<hB", data[:3])
    idx = min(idx, 88)
    out = array.array("h")
    for byte in data[3:]:
        for code in (byte & 15, byte >> 4):
            step = _STEP[idx]
            d = step >> 3
            if code & 4:
                d += step
            if code & 2:
                d += step >> 1
            if code & 1:
                d += step >> 2
            pred = max(-32768, min(32767, pred - d if code & 8 else pred + d))
            idx = max(0, min(88, idx + _INDEX[code & 7]))
            out.append(pred)
    return out.tobytes()


# ----------------------------------------------------------------------------- audio conversion
def _fft_filter(x, h):
    """Linear convolution via FFT, output aligned with x (h is symmetric, odd length)."""
    import numpy as np
    n = len(x) + len(h) - 1
    nfft = 1 << (n - 1).bit_length()
    y = np.fft.irfft(np.fft.rfft(x, nfft) * np.fft.rfft(h, nfft), nfft)[:n]
    d = (len(h) - 1) // 2
    return y[d:d + len(x)]


def _decode_samples(raw: bytes, channels: int, sample_format: str):
    import numpy as np
    if sample_format == "int16":
        a = np.frombuffer(raw[:len(raw) // 2 * 2], "<i2").astype(np.float64) / 32768.0
    elif sample_format == "float32":
        with np.errstate(invalid="ignore", over="ignore"):
            a = np.frombuffer(raw[:len(raw) // 4 * 4], "<f4").astype(np.float64)
    elif sample_format == "int32":
        a = np.frombuffer(raw[:len(raw) // 4 * 4], "<i4").astype(np.float64) / 2147483648.0
    elif sample_format == "int24":
        b = np.frombuffer(raw[:len(raw) // 3 * 3], np.uint8).reshape(-1, 3).astype(np.int32)
        v = b[:, 0] | (b[:, 1] << 8) | (b[:, 2] << 16)
        a = np.where(v >= 1 << 23, v - (1 << 24), v).astype(np.float64) / 8388608.0
    elif sample_format == "uint8":
        a = (np.frombuffer(raw, np.uint8).astype(np.float64) - 128.0) / 128.0
    else:
        raise TransferError("unsupported sample format %s" % sample_format)
    channels = max(1, int(channels))
    if channels > 1:
        a = a[:len(a) // channels * channels].reshape(-1, channels).mean(axis=1)
    return a


FORMATS = ("int16", "float32", "int32")


def _audio_likeness(x) -> float:
    """Lag-1 autocorrelation: real microphone audio sampled at >= 8 kHz is strongly correlated sample to
    sample (> 0.5); bytes decoded with the WRONG sample format look like white noise (~0 or negative)."""
    import numpy as np
    x = x[:200000]
    if len(x) < 64 or not np.all(np.isfinite(x)):
        return -1.0
    x = x - x.mean()
    den = float((x * x).sum())
    return float((x[1:] * x[:-1]).sum() / den) if den > 0 else 0.0


def detect_sample_format(raw: bytes, channels: int, declared: str) -> str:
    """VOICE FIX ("only hissing, no voice"): the audio system can deliver a different sample format than the
    one requested (typically float32 instead of int16 on PipeWire / PulseAudio).  Decoding with the wrong
    format turns the voice into pure noise.  Decision rules:
      * bytes of real int16/int32 audio always contain negative samples whose bytes decode as NaN / huge
        values when read as float32 - so "valid as float32 AND more audio-like than the declared format"
        means the data is float32;
      * declared float32 but the bytes are not valid floats -> integer data (int16 unless int32 is clearly
        more audio-like).
    A silent / noise-only capture is left alone (prepare_voice then refuses to send it)."""
    import numpy as np

    def score(f):
        try:
            x = _decode_samples(raw, channels, f)
        except TransferError:
            return None
        if f == "float32":
            head = x[:200000]
            if len(head) == 0 or not np.all(np.isfinite(head)) or np.abs(head).max() > 1.5 or \
                    np.abs(head).max() < 1e-6:
                return None                # not float audio
        return _audio_likeness(x)

    if declared not in FORMATS:
        return declared
    sc = {f: score(f) for f in FORMATS}
    if declared == "float32":
        if sc["float32"] is not None:
            return "float32"
        i16, i32 = sc["int16"] or -1.0, sc["int32"] or -1.0
        return "int32" if i32 > i16 + 0.15 else "int16"
    if sc["float32"] is not None and sc["float32"] > (sc[declared] or -1.0) + 0.05:
        return "float32"
    other = "int32" if declared == "int16" else "int16"
    if (sc[declared] or -1.0) < 0.3 and (sc[other] or -1.0) > 0.6:
        return other
    return declared


def _frame_db(x, f=160):
    import numpy as np
    nf = len(x) // f
    if nf == 0:
        return np.zeros(0)
    return 10 * np.log10((x[:nf * f].reshape(nf, f) ** 2).mean(axis=1) + 1e-12)


def denoise(x, fs: int = VOICE_RATE):
    """Remove steady background hiss (laptop microphone self-noise, fans): spectral Wiener-type gain with
    the noise spectrum estimated from the quietest frames.  Low-bit-rate Opus otherwise spends its bits
    on the hiss, which then dominates what the listener hears."""
    import numpy as np
    n, hop = 256, 128
    if len(x) < 8 * n:
        return x
    w = np.sqrt(0.5 - 0.5 * np.cos(2 * np.pi * np.arange(n) / n))      # sqrt periodic Hann: w*w overlap-adds to 1
    pad = np.concatenate([np.zeros(n), x, np.zeros(n)])
    nf = (len(pad) - n) // hop + 1
    idx = np.arange(n)[None, :] + hop * np.arange(nf)[:, None]
    X = np.fft.rfft(pad[idx] * w, axis=1)
    P = np.abs(X) ** 2
    Ps = P.copy()
    for t in range(1, nf):                                              # light time smoothing
        Ps[t] = 0.5 * Ps[t - 1] + 0.5 * P[t]
    N = np.percentile(Ps, 10, axis=0) + 1e-12                           # noise floor per frequency bin
    G = np.clip(1.0 - 1.5 * N / (Ps + 1e-12), 0.12, 1.0)                # over-subtract x1.5, floor -18 dB
    G = (np.pad(G, ((0, 0), (1, 1)), mode="edge")[:, :-2] + G + np.pad(G, ((0, 0), (1, 1)), mode="edge")[:, 2:]) / 3
    y = np.fft.irfft(X * G, n, axis=1) * w
    out = np.zeros(len(pad))
    np.add.at(out, idx, y)
    return out[n:n + len(x)]


def prepare_voice(raw: bytes, rate: int, channels: int, sample_format: str = "int16"):
    """Microphone capture -> clean 16-bit mono 8 kHz PCM for a voice message.
    Returns (pcm, info, problem): problem is None, or a message explaining why the capture is not speech
    (silent / muted microphone, or only noise) - such a recording must not be sent."""
    import numpy as np
    info = {"format": sample_format}
    fmt = detect_sample_format(raw, channels, sample_format)
    if fmt != sample_format:
        info["format"] = "%s (audio system said %s)" % (fmt, sample_format)
    x = _to_8k_float(raw, rate, channels, fmt)
    if len(x) < VOICE_RATE // 3:
        return b"", info, "recording too short"
    db = _frame_db(x)
    peak = 20 * np.log10(np.abs(x).max() + 1e-12)
    floor, loud = float(np.percentile(db, 10)), float(np.percentile(db, 97))
    info.update(peak_dbfs=round(float(peak), 1), noise_dbfs=round(floor, 1), contrast_db=round(loud - floor, 1))
    if peak < -50:
        return b"", info, ("microphone is silent (peak %.0f dBFS): it is muted, turned down, or the wrong input "
                           "device is selected" % peak)
    if loud - floor < 8:
        return b"", info, ("the recording is only noise, no speech (level varies by just %.0f dB): wrong input "
                           "device (choose another microphone), muted microphone, or an audio-format problem"
                           % (loud - floor))
    x = denoise(x)
    x = _trim(x)
    pk = float(np.abs(x).max())
    if pk > 1e-4:
        x = x * min(10.0, 0.7 / pk)                                     # to -3 dBFS, at most +20 dB
    return _to_pcm16(x), info, None


def _to_pcm16(x) -> bytes:
    import numpy as np
    return (np.clip(x, -1.0, 32767 / 32768.0) * 32768.0).round().astype("<i2").tobytes()


def _trim(x):
    import numpy as np
    if len(x) <= VOICE_RATE // 2:
        return x
    f = 160                                                  # 20 ms frames
    nf = len(x) // f
    rms = np.sqrt((x[:nf * f].reshape(nf, f) ** 2).mean(axis=1) + 1e-12)
    thr = max(rms.max() * 0.04, 10 ** (-48 / 20.0))          # -28 dB below the loudest frame, >= -48 dBFS
    loud = np.nonzero(rms > thr)[0]
    if len(loud):
        a = max(0, (loud[0] - 8) * f)                        # keep 160 ms before / after the speech
        b = min(len(x), (loud[-1] + 9) * f)
        x = x[a:b]
    return x


def to_mono_8k(raw: bytes, rate: int, channels: int, sample_format: str = "int16",
               trim_silence: bool = False, normalize: bool = False) -> bytes:
    """Raw capture (int16 / int24 / int32 / float32 / uint8, any channel count and rate) -> 16-bit mono 8 kHz PCM.
    (Voice messages use prepare_voice(), which adds format checking, a speech check and hiss removal.)"""
    import numpy as np
    x = _to_8k_float(raw, rate, channels, sample_format)
    if len(x) == 0:
        return b""
    if trim_silence:
        x = _trim(x)
    if normalize and len(x):
        peak = float(np.abs(x).max())
        if peak > 1e-4:
            x = x * min(10.0, 0.7 / peak)
    return _to_pcm16(x)


def _to_8k_float(raw: bytes, rate: int, channels: int, sample_format: str):
    """Decode, mix to mono, remove DC / hum and resample to 8 kHz with a proper anti-alias filter.

    VOICE FIX: the old converter averaged blocks of samples ("box filter"), which is a very poor
    anti-alias filter (4-8 kHz content folded back into the speech band) and was pure Python."""
    import numpy as np
    rate = int(rate)
    x = _decode_samples(raw, channels, sample_format)
    if len(x) == 0 or rate <= 0:
        return np.zeros(0)
    x = np.clip(np.nan_to_num(x, nan=0.0, posinf=0.0, neginf=0.0), -1.0, 1.0)
    x = x - x.mean()
    # DC / rumble / mains hum: high-pass (x minus its 70 Hz windowed-sinc low-pass), flat above ~250 Hz
    if len(x) > rate // 10:
        n = int(rate * 0.02) | 1
        t = np.arange(n) - (n - 1) / 2.0
        h = 2 * (70.0 / rate) * np.sinc(2 * (70.0 / rate) * t) * np.kaiser(n, 6.0)
        x = x - _fft_filter(x, h / h.sum())
    if rate != VOICE_RATE:
        # anti-alias low-pass: cutoff 3.4 kHz, Kaiser window, ~ 5 ms long at the input rate
        ntaps = int(rate * 0.005) | 1
        t = np.arange(ntaps) - (ntaps - 1) / 2.0
        fc = min(3400.0, 0.45 * VOICE_RATE) / rate
        h = 2 * fc * np.sinc(2 * fc * t) * np.kaiser(ntaps, 8.0)
        h /= h.sum()
        if rate > VOICE_RATE:
            x = _fft_filter(x, h)
        if rate % VOICE_RATE == 0:
            x = x[::rate // VOICE_RATE]
        else:
            n_out = int(len(x) * VOICE_RATE / rate)
            x = np.interp(np.arange(n_out) * (rate / VOICE_RATE), np.arange(len(x)), x)
            if rate < VOICE_RATE:
                x = _fft_filter(x, _lowpass_8k())
    return x


def _lowpass_8k():
    import numpy as np
    ntaps = 41
    t = np.arange(ntaps) - (ntaps - 1) / 2.0
    fc = 3400.0 / VOICE_RATE
    h = 2 * fc * np.sinc(2 * fc * t) * np.kaiser(ntaps, 8.0)
    return h / h.sum()


def read_wav(path: str):
    """WAV file -> (raw bytes, rate, channels, sample_format) for to_mono_8k (console /voice command)."""
    with wave.open(path, "rb") as w:
        width, ch, rate = w.getsampwidth(), w.getnchannels(), w.getframerate()
        raw = w.readframes(w.getnframes())
    fmt = {1: "uint8", 2: "int16", 3: "int24", 4: "int32"}.get(width)
    if fmt is None:
        raise TransferError("unsupported WAV sample width %d" % width)
    return raw, rate, ch, fmt


def pcm_to_wav(pcm: bytes, path: str, rate: int = VOICE_RATE):
    with wave.open(path, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate)
        w.writeframes(pcm)


def _ffmpeg_opus(ff, pcm8k, args):
    try:
        r = subprocess.run([ff, "-v", "error", "-f", "s16le", "-ar", str(VOICE_RATE), "-ac", "1", "-i", "-"] + args +
                           ["-f", "ogg", "-"], input=pcm8k, capture_output=True, timeout=60)
        if r.returncode == 0 and len(r.stdout) > 100:
            return r.stdout
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def encode_voice(pcm8k: bytes, bitrate: str = "12k"):
    """16-bit mono 8 kHz PCM -> (data, codec, extension).  Opus via ffmpeg if installed (about
    0.8 kB/s at 6 kbit/s), otherwise 4-bit ADPCM (4 kB/s, 5x more air time) so it works with no extra
    software.  ffmpeg builds without libopus fall back to ffmpeg's own Opus encoder before ADPCM."""
    ff = shutil.which("ffmpeg")
    if ff and pcm8k:
        out = _ffmpeg_opus(ff, pcm8k, ["-c:a", "libopus", "-b:a", bitrate, "-application", "voip"])
        if out is None:                     # ffmpeg without libopus: built-in encoder (48 kHz only)
            out = _ffmpeg_opus(ff, pcm8k, ["-ar", "48000", "-c:a", "opus", "-strict", "-2", "-b:a", bitrate])
        if out is not None:
            return out, CODEC_RAW, ".ogg"
    return adpcm_encode(pcm8k), CODEC_ADPCM, ".wav"


def finalize_received(kind: int, codec: int, data: bytes, name: str, directory: str) -> str:
    """Write a completed, CRC-checked transfer to disk; returns the path."""
    if kind == KIND_AUDIO and codec == CODEC_ADPCM:
        path = unique_path(directory, os.path.splitext(name)[0] + ".wav")
        pcm_to_wav(adpcm_decode(data), path)
        return path
    path = unique_path(directory, name)
    with open(path, "wb") as f:
        f.write(data)
    return path


def human_size(n: int) -> str:
    return "%d B" % n if n < 1024 else "%.1f kB" % (n / 1024.0) if n < 1048576 else "%.2f MB" % (n / 1048576.0)
