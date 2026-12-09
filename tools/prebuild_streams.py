#!/usr/bin/env python3
"""
Pre-converts the library's BIG songs into the game's streaming format, so the
game streams them straight from GitHub instead of waking the decode server.

"Big" = the songs the game would stream anyway: archives, files over 800 KB,
or more than 200,000 notes (up to PRE_MAX_NOTES; bigger ones keep using the
decode server, so the repo doesn't balloon).

The files come from the Ro-MIDI decode server itself (the same header, index,
note chunks and pedal/volume chunks the game already plays), fetched once per
song and kept on the repo's `stream` branch, one folder per song id:
    <id>/header.json   <id>/index.bin   <id>/c0.bin …   <id>/k0.bin …

  python3 tools/prebuild_streams.py fetch        fills _stream/ (a worktree of the stream branch)
  python3 tools/prebuild_streams.py mark <sha>   marks those songs in library.json ("pre": <sha>)

If the decode server can't be reached, the song is simply left for next time
and keeps loading the old way.
"""

import json
import os
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIBRARY = os.path.join(ROOT, "library.json")
STREAM = os.path.join(ROOT, os.environ.get("STREAM_DIR", "_stream"))

DECODERS = [
    "https://th0894393--romidifree.modal.run",   # the free decode server (library songs are well under its cap)
    "https://th0894393--romidi.modal.run",       # the main one, if the free one can't
]
DIRECT_MAX_BYTES = 800 * 1024     # same rules as the game's LIBRARY tab
DIRECT_MAX_NOTES = 200_000
PRE_MAX_NOTES = 8_000_000         # ~72 MB of chunks; bigger songs keep using the decode server
DECODE_WAIT = 40 * 60             # seconds to wait for one decode
UA = "RoMidi-Library-Action/1.0"
KEEP_HEADER = ("format", "recordBytes", "noteCount", "durationMs", "notesPerChunk", "chunkCount",
               "trackCount", "trackNames", "trackNotes", "trackChannels", "volRef",
               "ctrlFormat", "ctrlBytes", "ctrlCount", "ctrlChunkCount", "ctrlPerChunk", "ctrlTruncated")


def streams(s):
    return bool(s.get("archive")) or (s.get("midiBytes") or s.get("bytes") or 0) > DIRECT_MAX_BYTES \
        or (s.get("notes") or 0) > DIRECT_MAX_NOTES


def wanted(songs):
    return {s["id"]: s for s in songs if s.get("id") and streams(s) and (s.get("notes") or 0) <= PRE_MAX_NOTES}


def get(url, timeout=180):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def get_json(url):
    return json.loads(get(url, 120).decode("utf-8"))


def decode(base, url):
    """Asks the decode server for the song and waits until it's ready. Returns its header."""
    q = f"{base}/decode?url={urllib.parse.quote(url, safe='')}"
    t0 = time.time()
    pick = None
    while True:
        hdr = get_json(q if pick is None else f"{q}&pick={pick}")
        st = hdr.get("status")
        if st == "ready" or (st is None and hdr.get("code")):
            return hdr
        if st == "error":
            raise RuntimeError(f"decode failed: {hdr.get('err')}")
        if st == "choices":   # an archive with several MIDIs: take the biggest, like the song list does
            ch = hdr.get("choices") or []
            if not ch:
                raise RuntimeError("archive has no MIDIs")
            sizes = [(c.get("size") or c.get("bytes") or 0) if isinstance(c, dict) else 0 for c in ch]
            pick = sizes.index(max(sizes))
            continue
        if time.time() - t0 > DECODE_WAIT:
            raise RuntimeError(f"decode still '{st}' after {DECODE_WAIT // 60} minutes")
        time.sleep(3 if time.time() - t0 < 60 else 8)


def fetch_song(s):
    last = None
    for base in DECODERS:
        try:
            return fetch_from(base, s)
        except Exception as e:   # try the other decode server
            last = e
            print(f"    {base}: {e}")
    raise RuntimeError(str(last))


def fetch_from(base, s):
    hdr = decode(base, s["url"])
    code = hdr["code"]
    npc = int(hdr.get("notesPerChunk") or 60000)
    n = int(hdr.get("noteCount") or 0)
    cc = int(hdr.get("chunkCount") or 0)
    rec = int(hdr.get("recordBytes") or 9)
    if cc <= 0 or n <= 0:
        raise RuntimeError("the decode server sent an empty song")
    tmp = os.path.join(STREAM, s["id"] + ".part")
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp)
    index = get(f"{base}/index/{code}")
    if len(index) != cc * 4:
        raise RuntimeError(f"index is {len(index)} bytes, expected {cc * 4}")
    with open(os.path.join(tmp, "index.bin"), "wb") as f:
        f.write(index)
    for i in range(cc):
        want = min(npc, n - i * npc) * rec
        blob = b""
        for attempt in range(4):
            blob = get(f"{base}/chunk/{code}/{i}")
            if len(blob) == want:
                break
            time.sleep(2 + attempt * 3)
        if len(blob) != want:
            raise RuntimeError(f"chunk {i} is {len(blob)} bytes, expected {want}")
        with open(os.path.join(tmp, f"c{i}.bin"), "wb") as f:
            f.write(blob)
    kc = int(hdr.get("ctrlChunkCount") or 0)
    if int(hdr.get("ctrlCount") or 0) > 0 and 0 < kc <= 60:
        for i in range(kc):
            blob = get(f"{base}/ctrl/{code}/{i}")
            if not blob:
                raise RuntimeError(f"pedal/volume chunk {i} came back empty")
            with open(os.path.join(tmp, f"k{i}.bin"), "wb") as f:
                f.write(blob)
    header = {k: hdr[k] for k in KEEP_HEADER if k in hdr}
    header["file"] = s.get("file")
    with open(os.path.join(tmp, "header.json"), "w", encoding="utf-8") as f:
        json.dump(header, f, ensure_ascii=False, separators=(",", ":"))
    final = os.path.join(STREAM, s["id"])
    shutil.rmtree(final, ignore_errors=True)
    os.rename(tmp, final)
    return header


def load_library():
    with open(LIBRARY, encoding="utf-8") as f:
        return json.load(f)


def save_library(lib):
    with open(LIBRARY, "w", encoding="utf-8") as f:
        f.write(json.dumps(lib, ensure_ascii=False, separators=(",", ":")) + "\n")


def ready(song_id):
    return os.path.exists(os.path.join(STREAM, song_id, "header.json"))


def cmd_fetch():
    os.makedirs(STREAM, exist_ok=True)
    lib = load_library()
    want = wanted(lib.get("songs", []))
    # folders for songs that left the library (or no longer need it) go
    for name in os.listdir(STREAM):
        path = os.path.join(STREAM, name)
        if os.path.isdir(path) and not name.startswith(".") and name not in want:
            shutil.rmtree(path)
            print(f"  removed   {name}")
    got = failed = 0
    for sid, s in want.items():
        if ready(sid):
            continue
        print(f"  convert   {s['name']} ({s.get('notes', 0):,} notes)")
        try:
            h = fetch_song(s)
            got += 1
            print(f"            ok - {h.get('chunkCount')} chunks")
        except Exception as e:
            failed += 1
            shutil.rmtree(os.path.join(STREAM, sid + ".part"), ignore_errors=True)
            print(f"  SKIPPED   {s['name']}: {e} (it keeps loading through the decode server)")
    print(f"Pre-converted {got} new song(s); {failed} left for next time; {sum(1 for i in want if ready(i))} ready in all.")
    return 0


def cmd_mark(sha):
    lib = load_library()
    sha = (sha or "").strip()
    changed = False
    for s in lib.get("songs", []):
        want = sha if (sha and s.get("id") and ready(s["id"])) else None
        if s.get("pre") != want:
            changed = True
            if want:
                s["pre"] = want
            else:
                s.pop("pre", None)
    if changed:
        save_library(lib)
    print(f"{sum(1 for s in lib.get('songs', []) if s.get('pre'))} song(s) marked as pre-converted.")
    return 0


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "fetch":
        sys.exit(cmd_fetch())
    if len(sys.argv) >= 2 and sys.argv[1] == "mark":
        sys.exit(cmd_mark(sys.argv[2] if len(sys.argv) > 2 else ""))
    print(__doc__)
    sys.exit(2)
