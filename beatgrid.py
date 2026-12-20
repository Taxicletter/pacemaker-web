"""
beatgrid.py - make a Pacemaker beatgrid (.str) from an audio file.

The .str format (derived from 2142 files made by the Editor):
  XML wrapper (boost_serialization, without closing tag) with normalizeFactor,
  beatStartOffset and realBeatLocations = "<n bytes>.<JUCE base64>" of
  zlib-compressed XML: <beats><beat pos="<sample>" bpm="<local>"/>...</beats>
  One <beat> per beat; exactly one has firstDownBeat="1", and beatStartOffset
  is its pos. pos is in samples at the file's own sample rate.

BPM: measured from the grid (middle part of the track); median difference from
the Editor 0.01 BPM on 40 tracks. The BPM tag is only used for comparison and
to choose the octave (x2 / ÷2) if it is exactly double or half.

Beat detection: the trained model beat_this (CPJKU), compared with analyses
made by the Editor:
  - where both are on the beat: about 7 ms apart (constant, corrected below)
  - for about 1/3 of the tracks the two grids were half a beat apart; in a small
    blind listening test (4 tracks) the beat_this grid was preferred each time
  - mp3: the Pacemaker counts the encoder delay at the start, ffmpeg cuts it
    off (ffprobe start_time) -> it is added back

Made with AI: written by Claude (Anthropic), directed and tested on a real
Pacemaker by Taxicletter. MIT licence, no warranty, no support.
"""

import json
import re
import subprocess
import threading
import zlib
from pathlib import Path

import numpy as np

# beat_this is on average this much later than the Editor (measured on 23 tracks).
BIAS_SECONDS = 0.007
# Margin for recognising a BPM tag as double/half the measured tempo (/2).
TEMPO_TOLERANCE = 0.04

_B64 = ".ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+"
_model = None
_model_lock = threading.Lock()


class BeatgridError(Exception):
    pass


# ──────────────────────────────────────────────
#  Audio
# ──────────────────────────────────────────────
def decode(path: Path) -> tuple[np.ndarray, int, float]:
    """Mono float32 at the file's own sample rate + start_time (encoder delay) in s."""
    info = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
         "stream=sample_rate,start_time", "-of", "json", str(path)],
        capture_output=True, check=True).stdout)["streams"][0]
    sr = int(info["sample_rate"])
    start = float(info.get("start_time") or 0)
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-map", "a:0", "-ac", "1",
         "-f", "f32le", "-"], capture_output=True, check=True).stdout
    return np.frombuffer(raw, dtype=np.float32), sr, start


# ──────────────────────────────────────────────
#  Beats
# ──────────────────────────────────────────────
def _detect(x: np.ndarray, sr: int) -> tuple[np.ndarray, np.ndarray]:
    global _model
    with _model_lock:
        if _model is None:
            from beat_this.inference import Audio2Beats
            _model = Audio2Beats(checkpoint_path="final0", device="cpu", dbn=False)
        beats, downbeats = _model(x, sr)
    return np.asarray(beats, float), np.asarray(downbeats, float)


def smooth(beats: np.ndarray, half: int = 8) -> np.ndarray:
    """
    beat_this works in 20 ms frames; a local linear fit over ±half beats removes
    that quantisation noise without ignoring real tempo changes.
    """
    i = np.arange(len(beats))
    out = beats.copy()
    for k in range(len(beats)):
        lo, hi = max(0, k - half), min(len(beats), k + half + 1)
        if hi - lo < 4:
            continue
        p = np.polyfit(i[lo:hi], beats[lo:hi], 1)
        resid = np.abs(beats[lo:hi] - np.polyval(p, i[lo:hi]))
        keep = resid < max(3 * np.median(resid), 0.005)
        if keep.sum() >= 4:
            p = np.polyfit(i[lo:hi][keep], beats[lo:hi][keep], 1)
        out[k] = np.polyval(p, k)
    return out


def regularize(beats: np.ndarray) -> np.ndarray:
    """
    Enforce one beat per beat. The model sometimes counts a passage at double
    tempo (e.g. a snare roll in a build-up) or skips beats in a break. Beats
    within 3/4 beat of the previous one are dropped; gaps of more than 1 1/2
    beats are filled evenly.
    """
    period = np.median(np.diff(beats))
    out = [beats[0]]
    for b in beats[1:]:
        gap = b - out[-1]
        if gap < 0.75 * period:
            continue
        n = int(round(gap / period))
        if n > 1:
            out.extend(out[-1] + gap * np.arange(1, n) / n)
        out.append(b)
    return np.array(out)


def tempo(beats: np.ndarray) -> float:
    """
    Average tempo over the middle part (without the first/last 10 %, where
    intros and outros sometimes make the model count differently).
    """
    n = len(beats)
    mid = beats[n // 10: n - n // 10] if n >= 20 else beats
    return 60 * (len(mid) - 1) / (mid[-1] - mid[0])


def scale(beats: np.ndarray, downbeats: np.ndarray, factor: float) -> np.ndarray:
    """
    Move the grid to another "octave": x0.5 -> every second beat (the series with
    the most downbeats), x2 -> add the midpoints. Apply to a regular grid,
    otherwise the choice can flip halfway (e.g. an intro at half tempo).
    """
    if factor == 1:
        return beats
    if factor == 0.5:
        near = lambda seq: sum(np.min(np.abs(seq - d)) < 0.05 for d in downbeats)
        return beats[int(np.argmax([near(beats[0::2]), near(beats[1::2])]))::2]
    if factor == 2:
        return np.sort(np.concatenate([beats, (beats[:-1] + beats[1:]) / 2]))
    raise ValueError(f"factor {factor} not supported")


def factor_for_tag(measured: float, tag: float | None) -> float:
    """
    The model's octave by default. If a BPM tag matches exactly double or half,
    that choice is followed (e.g. drum 'n' bass as 170).
    """
    if tag:
        for f in (2, 0.5):
            if abs(tag / (measured * f) - 1) <= TEMPO_TOLERANCE / 2:
                return f
    return 1


def detect(path: Path) -> dict:
    """The slow part (model, about 10 s): raw beats and downbeats in seconds."""
    x, sr, start = decode(path)
    beats, downbeats = _detect(x, sr)
    if len(beats) < 16:
        raise BeatgridError("Too few beats found")
    return {"beats": beats, "downbeats": downbeats, "sr": sr, "start": start,
            "n_samples": len(x)}


def build(det: dict, factor: float = 1) -> tuple[bytes, float]:
    """The fast part: .str contents + BPM for the chosen octave."""
    base = regularize(np.asarray(det["beats"], float))
    downbeats = np.asarray(det["downbeats"], float)
    beats = smooth(regularize(scale(base, downbeats, factor)))
    sr, start = int(det["sr"]), float(det["start"])
    pos = np.round((beats + start - BIAS_SECONDS) * sr).astype(int)
    pos = pos[(pos >= 0) & (pos < det["n_samples"] + start * sr)]
    # firstDownBeat: the model's first downbeat (the Editor took the 1st or 2nd
    # beat; a real downbeat is at least as good).
    first = 0
    if len(downbeats):
        d = round((downbeats[0] + start - BIAS_SECONDS) * sr)
        first = int(np.argmin(np.abs(pos - d)))
    return make_str(pos.tolist(), sr, first), round(tempo(base) * factor, 2)


def analyse(path: Path, tag: float | None = None) -> tuple[bytes, float]:
    """Everything in one go."""
    det = detect(path)
    return build(det, factor_for_tag(tempo(regularize(det["beats"])), tag))


# ──────────────────────────────────────────────
#  Writing and reading .str
# ──────────────────────────────────────────────
def juce_base64(data: bytes) -> str:
    """juce::MemoryBlock::toBase64Encoding: '<n>.' + 6 bits per character, LSB first."""
    bits = int.from_bytes(data, "little")
    n_chars = (len(data) * 8 + 5) // 6
    return f"{len(data)}." + "".join(_B64[(bits >> (6 * i)) & 63] for i in range(n_chars))


def juce_unbase64(s: str) -> bytes:
    n, _, enc = s.partition(".")
    bits = 0
    for i, c in enumerate(enc):
        bits |= _B64.index(c) << (6 * i)
    return (bits & ((1 << (8 * int(n))) - 1)).to_bytes(int(n), "little")


def local_bpm(beats: list[int], sr: int, i: int, half: int = 4) -> float:
    a, b = max(0, i - half), min(len(beats) - 1, i + half)
    return 60.0 * sr * (b - a) / (beats[b] - beats[a])


def make_str(beats: list[int], sr: int, first: int = 0) -> bytes:
    lines = []
    for i, p in enumerate(beats):
        fdb = ' firstDownBeat="1"' if i == first else ""
        lines.append(f'  <beat pos="{p}" bpm="{local_bpm(beats, sr, i):.6f}"{fdb}/>')
    inner = ('<?xml version="1.0" encoding="UTF-8"?>\n\n<beats>\r\n'
             + "\r\n".join(lines) + "\r\n</beats>\r\n").encode()
    blob = juce_base64(zlib.compress(inner, 9))
    return ('<?xml version="1.0" encoding="UTF-8" standalone="yes" ?>\r\n'
            '<!DOCTYPE boost_serialization>\r\n'
            '<boost_serialization signature="serialization::archive" version="4">\r\n'
            '<TrackAnalysedData class_id="0" tracking_level="0" version="0">\r\n'
            '\t<normalizeFactor>1</normalizeFactor>\r\n'
            f'\t<beatStartOffset>{beats[first]}</beatStartOffset>\r\n'
            f'\t<realBeatLocations>{blob}</realBeatLocations>\r\n'
            '</TrackAnalysedData>\r\n').encode()


def read_str(data: bytes) -> tuple[list[int], int]:
    """-> (beat positions, index of firstDownBeat)"""
    text = data.decode()
    blob = re.search(r"<realBeatLocations>(.*?)</realBeatLocations>", text, re.S).group(1)
    inner = zlib.decompress(juce_unbase64(blob.strip())).decode()
    beats = re.findall(r'<beat pos="(\d+)"[^>]*?( firstDownBeat="1")?/>', inner)
    return [int(p) for p, _ in beats], next(i for i, (_, f) in enumerate(beats) if f)
