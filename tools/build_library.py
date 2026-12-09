#!/usr/bin/env python3
"""
Builds library.json - the song list Ro-MIDI reads in game.

Runs automatically on GitHub every time something in midis/ or credits.txt changes
(see .github/workflows/build-library.yml). You never need to run it yourself.

For every MIDI in midis/ (also .zip / .rar / .7z holding a MIDI) it records:
name, credit, file size, note count, length, peak + average notes per second,
track count, and the download link the game loads from.

Songs that haven't changed are not read again (matched by their file hash), so
adding one song to a big library only takes a few seconds.
"""
import datetime
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
import zipfile

import numpy as np

try:
    from numba import njit
except Exception:  # no numba: same code runs as plain Python (slow, fine for small files)
    def njit(*a, **k):
        if a and callable(a[0]):
            return a[0]
        return lambda f: f

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MIDI_DIR = os.path.join(ROOT, "midis")
OUT = os.path.join(ROOT, "library.json")
CREDITS = os.path.join(ROOT, "credits.txt")

REPO = os.environ.get("GITHUB_REPOSITORY", "M7xt719/RoMidi-Library")
BRANCH = os.environ.get("LIBRARY_BRANCH", "main")
RAW_BASE = f"https://raw.githubusercontent.com/{REPO}/{BRANCH}/"

MIDI_EXT = (".mid", ".midi", ".kar", ".rmi")
ARCHIVE_EXT = (".zip", ".rar", ".7z")
BUILDER_VERSION = 2      # bump to make every song be read again (2: adds the notes graph)
GRAPH_BARS = 40          # bars in each song's notes graph
GRAPH_CHARS = "0123456789abcdefghijklmnopqrstuvwxyz"   # one character per bar, 0 = no notes


# ───────────────────────────── MIDI reading (fast) ─────────────────────────────

@njit(cache=True)
def _vlq(data, i, end):
    v = 0
    for _ in range(4):
        if i >= end:
            return v, i
        b = np.int64(data[i])
        i += 1
        v = (v << 7) | (b & 0x7F)
        if b < 0x80:
            return v, i
    return v, i


@njit(cache=True)
def _grow(arr, n):
    if n < arr.shape[0]:
        return arr
    out = np.zeros(arr.shape[0] * 2, dtype=arr.dtype)
    out[: arr.shape[0]] = arr
    return out


@njit(cache=True)
def _pass1(data, starts, ends):
    """Count notes, find the last note tick and collect every tempo change."""
    t_ticks = np.zeros(64, dtype=np.int64)
    t_vals = np.zeros(64, dtype=np.int64)
    nt = 0
    notes = 0
    max_tick = 0
    for k in range(starts.shape[0]):
        i = starts[k]
        end = ends[k]
        tick = 0
        status = 0
        while i < end:
            d, i = _vlq(data, i, end)
            tick += d
            if i >= end:
                break
            b = data[i]
            if b >= 0x80:
                i += 1
                if b == 0xFF:
                    if i >= end:
                        break
                    mtype = data[i]
                    i += 1
                    ln, i = _vlq(data, i, end)
                    if mtype == 0x51 and ln == 3 and i + 3 <= end:
                        t_ticks = _grow(t_ticks, nt)
                        t_vals = _grow(t_vals, nt)
                        t_ticks[nt] = tick
                        t_vals[nt] = (np.int64(data[i]) << 16) | (np.int64(data[i + 1]) << 8) | np.int64(data[i + 2])
                        nt += 1
                    if mtype == 0x2F:
                        break
                    i += ln
                    continue
                if b == 0xF0 or b == 0xF7:
                    ln, i = _vlq(data, i, end)
                    i += ln
                    continue
                status = b
            if status == 0:      # data byte with no status to run on: skip it
                i += 1
                continue
            hi = status & 0xF0
            if hi == 0xC0 or hi == 0xD0:
                i += 1
            else:
                if i + 1 >= end:
                    break
                if hi == 0x90 and data[i + 1] > 0:
                    notes += 1
                    if tick > max_tick:
                        max_tick = tick
                elif hi == 0x80 or hi == 0x90:
                    if tick > max_tick:
                        max_tick = tick
                i += 2
    return notes, max_tick, t_ticks[:nt], t_vals[:nt]


@njit(cache=True)
def _pass2(data, starts, ends, seg_tick, seg_sec, seg_rate, bins_per_sec, nbins):
    """Put every note into a 1/bins_per_sec-second bucket (for notes per second)."""
    hist = np.zeros(nbins, dtype=np.int64)
    nseg = seg_tick.shape[0]
    for k in range(starts.shape[0]):
        i = starts[k]
        end = ends[k]
        tick = 0
        status = 0
        p = 0
        while i < end:
            d, i = _vlq(data, i, end)
            tick += d
            if i >= end:
                break
            b = data[i]
            if b >= 0x80:
                i += 1
                if b == 0xFF:
                    if i >= end:
                        break
                    mtype = data[i]
                    i += 1
                    ln, i = _vlq(data, i, end)
                    if mtype == 0x2F:
                        break
                    i += ln
                    continue
                if b == 0xF0 or b == 0xF7:
                    ln, i = _vlq(data, i, end)
                    i += ln
                    continue
                status = b
            if status == 0:
                i += 1
                continue
            hi = status & 0xF0
            if hi == 0xC0 or hi == 0xD0:
                i += 1
            else:
                if i + 1 >= end:
                    break
                if hi == 0x90 and data[i + 1] > 0:
                    while p + 1 < nseg and seg_tick[p + 1] <= tick:
                        p += 1
                    sec = seg_sec[p] + (tick - seg_tick[p]) * seg_rate[p]
                    bi = int(sec * bins_per_sec)
                    if bi >= nbins:
                        bi = nbins - 1
                    if bi < 0:
                        bi = 0
                    hist[bi] += 1
                i += 2
    return hist


def notes_graph(hist, seconds, bps):
    """The song squeezed into GRAPH_BARS bars of how busy it is, as a short string.
    Each bar is the notes per second in that slice of the song, scaled so the busiest bar is the
    top character. A square-root scale keeps quiet parts visible next to huge black-MIDI walls."""
    used = max(1, min(hist.shape[0], int(np.ceil(seconds * bps)) + 1))
    edges = np.linspace(0, used, GRAPH_BARS + 1).astype(np.int64)
    c = np.concatenate(([0], np.cumsum(hist[:used])))
    sums = c[edges[1:]] - c[edges[:-1]]
    widths = np.maximum(1, edges[1:] - edges[:-1])
    rate = sums / widths
    top = float(rate.max())
    if top <= 0:
        return GRAPH_CHARS[0] * GRAPH_BARS
    out = []
    hi = len(GRAPH_CHARS) - 1
    for v in rate:
        if v <= 0:
            out.append(GRAPH_CHARS[0])
        else:
            out.append(GRAPH_CHARS[max(1, min(hi, int(round((v / top) ** 0.5 * hi))))])
    return "".join(out)


def midi_stats(data):
    """data: numpy uint8 array (or memmap) of a whole .mid file."""
    n = data.shape[0]
    if n < 14 or bytes(data[0:4]) != b"MThd":
        # some files have junk before the header (e.g. RIFF .rmi): look for it
        raw = bytes(data[: min(n, 4096)])
        at = raw.find(b"MThd")
        if at < 0:
            raise ValueError("not a MIDI file")
        data = data[at:]
        n = data.shape[0]
    hlen = int.from_bytes(bytes(data[4:8]), "big")
    fmt = int.from_bytes(bytes(data[8:10]), "big")
    division = int.from_bytes(bytes(data[12:14]), "big")
    pos = 8 + hlen
    starts, ends = [], []
    while pos + 8 <= n:
        cid = bytes(data[pos:pos + 4])
        clen = int.from_bytes(bytes(data[pos + 4:pos + 8]), "big")
        body = pos + 8
        stop = min(n, body + clen)
        if cid == b"MTrk":
            starts.append(body)
            ends.append(stop)
        pos = body + clen
        if clen == 0 and cid != b"MTrk":
            break
    if not starts:
        raise ValueError("no tracks")
    starts = np.array(starts, dtype=np.int64)
    ends = np.array(ends, dtype=np.int64)

    notes, max_tick, t_ticks, t_vals = _pass1(data, starts, ends)

    if division & 0x8000:      # SMPTE timing: ticks per second is fixed
        fps = 256 - (division >> 8)
        tpf = division & 0xFF
        tps = max(1.0, float(fps * tpf))
        seg_tick = np.array([0], dtype=np.int64)
        seg_sec = np.array([0.0])
        seg_rate = np.array([1.0 / tps])
    else:
        ppq = max(1, division)
        order = np.argsort(t_ticks, kind="stable")
        ticks = [0]
        tempos = [500000]
        for j in order:
            tk, tv = int(t_ticks[j]), int(t_vals[j])
            if tv <= 0:
                continue
            if tk == ticks[-1]:
                tempos[-1] = tv
            else:
                ticks.append(tk)
                tempos.append(tv)
        seg_tick = np.array(ticks, dtype=np.int64)
        seg_rate = np.array([t / 1e6 / ppq for t in tempos])
        seg_sec = np.zeros(len(ticks))
        for j in range(1, len(ticks)):
            seg_sec[j] = seg_sec[j - 1] + (ticks[j] - ticks[j - 1]) * seg_rate[j - 1]

    p = int(np.searchsorted(seg_tick, max_tick, side="right") - 1)
    p = max(p, 0)
    seconds = float(seg_sec[p] + (max_tick - seg_tick[p]) * seg_rate[p])

    peak = 0
    graph = ""
    if notes > 0:
        bps = 10                                  # 0.1 s buckets, peak = busiest 1 s window
        nbins = int(seconds * bps) + 12
        nbins = min(nbins, 50_000_000)
        hist = _pass2(data, starts, ends, seg_tick, seg_sec, seg_rate, bps, nbins)
        if hist.shape[0] >= bps:
            c = np.cumsum(hist)
            win = c[bps - 1:] - np.concatenate(([0], c[:-bps]))
            peak = int(win.max())
        else:
            peak = int(hist.sum())
        graph = notes_graph(hist, seconds, bps)
    return {
        "notes": int(notes),
        "seconds": round(seconds, 2),
        "peakNps": int(peak),
        "avgNps": int(round(notes / seconds)) if seconds > 0 else int(notes),
        "tracks": int(starts.shape[0]),
        "format": int(fmt),
        "graph": graph,
    }


def stats_for_path(path):
    data = np.memmap(path, dtype=np.uint8, mode="r")
    try:
        return midi_stats(data)
    finally:
        del data


# ───────────────────────────── archives ─────────────────────────────

def archive_midis(path):
    """(member name, size) of every MIDI inside a zip / rar / 7z."""
    low = path.lower()
    if low.endswith(".zip"):
        with zipfile.ZipFile(path) as z:
            return [(i.filename, i.file_size) for i in z.infolist()
                    if not i.is_dir() and i.filename.lower().endswith(MIDI_EXT)]
    if not shutil.which("bsdtar"):
        raise RuntimeError("bsdtar is needed to read .rar / .7z")
    out = subprocess.run(["bsdtar", "-tvf", path], capture_output=True, text=True, check=True).stdout
    found = []
    for line in out.splitlines():
        parts = line.split(None, 8)
        if len(parts) < 9 or line.startswith("d"):
            continue
        name = parts[8]
        if name.lower().endswith(MIDI_EXT):
            try:
                size = int(parts[4])
            except ValueError:
                size = 0
            found.append((name, size))
    return found


def extract_member(path, member, dest):
    low = path.lower()
    if low.endswith(".zip"):
        with zipfile.ZipFile(path) as z, z.open(member) as src, open(dest, "wb") as dst:
            shutil.copyfileobj(src, dst, 16 * 1024 * 1024)
        return
    with open(dest, "wb") as dst:
        subprocess.run(["bsdtar", "-xOf", path, member], stdout=dst, check=True)


# ───────────────────────────── library ─────────────────────────────

def sha1_of(path):
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(8 * 1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def load_credits():
    credits = {}
    if not os.path.exists(CREDITS):
        return credits
    with open(CREDITS, encoding="utf-8-sig") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            credits[k.strip().lower()] = v.strip()
    return credits


def pretty_name(filename):
    stem = os.path.splitext(os.path.basename(filename))[0]
    stem = stem.replace("_", " ").strip()
    return " ".join(stem.split()) or filename


def main():
    old = {}
    if os.path.exists(OUT):
        try:
            with open(OUT, encoding="utf-8") as f:
                for s in json.load(f).get("songs", []):
                    old[s.get("file")] = s
        except Exception as e:
            print("old library.json unreadable, rebuilding:", e)

    credits = load_credits()
    today = datetime.date.today().isoformat()
    songs, problems = [], []
    files = []
    for dirpath, dirnames, filenames in os.walk(MIDI_DIR):
        dirnames.sort()
        for fn in sorted(filenames):
            if fn.lower().endswith(MIDI_EXT + ARCHIVE_EXT):
                files.append(os.path.join(dirpath, fn))

    for full in files:
        rel = os.path.relpath(full, ROOT).replace(os.sep, "/")
        size = os.path.getsize(full)
        digest = sha1_of(full)
        prev = old.get(rel)
        credit = credits.get(os.path.basename(full).lower(), "")
        if prev and prev.get("sha1") == digest and prev.get("v") == BUILDER_VERSION:
            entry = dict(prev)
            entry["credit"] = credit or prev.get("credit", "")
            songs.append(entry)
            print(f"  same      {rel}")
            continue
        try:
            is_archive = rel.lower().endswith(ARCHIVE_EXT)
            midi_bytes = size
            parts = 1
            if is_archive:
                members = archive_midis(full)
                if not members:
                    raise ValueError("no MIDI inside the archive")
                parts = len(members)
                member, msize = max(members, key=lambda m: m[1])
                tmp = tempfile.NamedTemporaryFile(suffix=".mid", delete=False)
                tmp.close()
                try:
                    extract_member(full, member, tmp.name)
                    midi_bytes = os.path.getsize(tmp.name)
                    st = stats_for_path(tmp.name)
                finally:
                    os.unlink(tmp.name)
            else:
                st = stats_for_path(full)
            entry = {
                "id": digest[:10],
                "name": pretty_name(full),
                "credit": credit,
                "file": rel,
                "url": RAW_BASE + urllib.parse.quote(rel),
                "bytes": size,
                "midiBytes": midi_bytes,
                "archive": is_archive,
                "parts": parts,
                "added": (prev or {}).get("added", today),
                "sha1": digest,
                "v": BUILDER_VERSION,
            }
            entry.update(st)
            songs.append(entry)
            print(f"  read      {rel}: {st['notes']:,} notes, {st['seconds']}s, peak {st['peakNps']:,}/s")
        except Exception as e:
            problems.append(f"{rel}: {e}")
            print(f"  PROBLEM   {rel}: {e}")

    songs.sort(key=lambda s: s["name"].lower())
    lib = {
        "library": "Ro-MIDI song library",
        "repo": REPO,
        "count": len(songs),
        "totalNotes": sum(s.get("notes", 0) for s in songs),
        "songs": songs,
    }
    if problems:
        lib["problems"] = problems
    # compact: the game downloads this in one web request, which Roblox caps at about 1 MB
    new_text = json.dumps(lib, ensure_ascii=False, separators=(",", ":")) + "\n"
    old_text = open(OUT, encoding="utf-8").read() if os.path.exists(OUT) else ""
    if new_text != old_text:
        with open(OUT, "w", encoding="utf-8") as f:
            f.write(new_text)
        print(f"library.json updated: {len(songs)} songs")
    else:
        print("library.json unchanged")
    if problems:
        print("\nSome files could not be read:\n  " + "\n  ".join(problems))
    return 0


if __name__ == "__main__":
    sys.exit(main())
