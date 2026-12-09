#!/usr/bin/env python3
"""
Brings approved Community songs from the game into this library.

How it fits together:
  1. In the game, approving a player's MIDI in Review puts it on a queue
     (Roblox DataStore "RoMIDI_LibraryQueue_v1", key "queue").
  2. This script (run by the "Import Community songs" Action) reads that queue
     through Roblox Open Cloud, downloads each MIDI from its link, adds it to
     midis/ with a credit line, and rebuilds library.json.
  3. It writes what happened to each song (added / failed + why) to the key
     "results", which the game reads to show the status in Review.

Needs two repository secrets (Settings > Secrets and variables > Actions):
  ROBLOX_API_KEY       an Open Cloud API key with DataStore read + write
                       access to the Ro-MIDI experience
  ROBLOX_UNIVERSE_ID   the experience's universe id (the number in the
                       Creator Dashboard address)
Without them it does nothing and exits cleanly.

  python3 tools/import_community.py --check   only says whether there is work
  python3 tools/import_community.py           does the import
"""

import base64
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MIDIS = os.path.join(ROOT, "midis")
CREDITS = os.path.join(ROOT, "credits.txt")
LIBRARY = os.path.join(ROOT, "library.json")

DATASTORE = "RoMIDI_LibraryQueue_v1"
QUEUE_KEY = "queue"
RESULTS_KEY = "results"
MAX_PER_RUN = 10                 # songs imported per run (the rest wait for the next run)
MAX_DOWNLOAD = 95 * 1024 * 1024  # GitHub refuses files over 100 MB
ZIP_OVER = 20 * 1024 * 1024      # MIDIs bigger than this are stored zipped
MAX_RESULTS = 400                # oldest results are dropped past this
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")


class ImportError_(Exception):
    """A song that can't be imported, with a reason the game shows to the owner."""


# ───────────────────────── Roblox Open Cloud ─────────────────────────

def _cloud_url(key):
    uni = os.environ["ROBLOX_UNIVERSE_ID"].strip()
    q = urllib.parse.urlencode({"datastoreName": DATASTORE, "entryKey": key})
    return f"https://apis.roblox.com/datastores/v1/universes/{uni}/standard-datastores/datastore/entries/entry?{q}"


def cloud_get(key):
    req = urllib.request.Request(_cloud_url(key), headers={"x-api-key": os.environ["ROBLOX_API_KEY"].strip()})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode("utf-8") or "null")
    except urllib.error.HTTPError as e:
        if e.code == 404:          # nothing saved under that key yet
            return None
        raise


def cloud_set(key, value):
    body = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    req = urllib.request.Request(_cloud_url(key), data=body, method="POST", headers={
        "x-api-key": os.environ["ROBLOX_API_KEY"].strip(),
        "content-type": "application/json",
        "content-md5": base64.b64encode(hashlib.md5(body).digest()).decode(),
    })
    with urllib.request.urlopen(req, timeout=30) as r:
        r.read()


def configured():
    return bool(os.environ.get("ROBLOX_API_KEY", "").strip()) and \
        os.environ.get("ROBLOX_UNIVERSE_ID", "").strip().isdigit()


def waiting(queue, results):
    out = []
    for e in queue if isinstance(queue, list) else []:
        if isinstance(e, dict) and isinstance(e.get("id"), str) and e["id"] not in results:
            out.append(e)
    return out


# ───────────────────────── downloading ─────────────────────────

def _fetch(url, limit=MAX_DOWNLOAD):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=120) as r:
        ctype = (r.headers.get("content-type") or "").lower()
        size = int(r.headers.get("content-length") or 0)
        if size > limit:
            raise ImportError_(f"file is {size // (1024 * 1024)} MB - over the {limit // (1024 * 1024)} MB limit")
        chunks, total = [], 0
        while True:
            block = r.read(1024 * 1024)
            if not block:
                break
            total += len(block)
            if total > limit:
                raise ImportError_(f"file is over the {limit // (1024 * 1024)} MB limit")
            chunks.append(block)
        return b"".join(chunks), ctype


def direct_link(ref):
    """Turns a share link from a common host into a link that downloads the file itself."""
    u = urllib.parse.urlparse(ref)
    host = (u.hostname or "").lower()
    if host == "github.com" and "/blob/" in u.path:
        owner_repo, rest = u.path.split("/blob/", 1)
        return f"https://raw.githubusercontent.com{owner_repo}/{rest}"
    if host.endswith("dropbox.com"):
        q = dict(urllib.parse.parse_qsl(u.query))
        q.pop("dl", None)
        q["dl"] = "1"
        return urllib.parse.urlunparse(u._replace(query=urllib.parse.urlencode(q)))
    if host in ("drive.google.com", "docs.google.com"):
        m = re.search(r"/d/([A-Za-z0-9_-]{10,})", u.path)
        fid = m.group(1) if m else dict(urllib.parse.parse_qsl(u.query)).get("id")
        if fid:
            return f"https://drive.usercontent.google.com/download?id={fid}&export=download&confirm=t"
    if host.endswith("mediafire.com") and "/file/" in u.path:
        page, _ = _fetch(ref, 5 * 1024 * 1024)
        m = re.search(rb'href="(https://download[0-9]*\.mediafire\.com/[^"]+)"', page)
        if not m:
            raise ImportError_("couldn't find the download on that MediaFire page")
        return m.group(1).decode()
    return ref


def kind_of(data):
    if data[:4] == b"MThd" or b"MThd" in data[:4096] and data[:4] == b"RIFF":
        return ".mid"
    if data[:4] == b"PK\x03\x04":
        return ".zip"
    if data[:4] == b"Rar!":
        return ".rar"
    if data[:6] == b"7z\xbc\xaf\x27\x1c":
        return ".7z"
    return None


def download(ref):
    ref = (ref or "").strip()
    if re.fullmatch(r"[A-Z2-9]{6}", ref.upper()) and "://" not in ref:
        raise ImportError_("it was shared as a code, not a link - ask the player for a link")
    if not ref.lower().startswith(("http://", "https://")):
        raise ImportError_("the song's link isn't a web link")
    data, ctype = _fetch(direct_link(ref))
    kind = kind_of(data)
    if not kind:
        if "html" in ctype or data[:200].lstrip().lower().startswith((b"<!doctype", b"<html")):
            raise ImportError_("the link opens a web page, not the MIDI file (it may have expired)")
        raise ImportError_("the link didn't give a MIDI file")
    return data, kind


# ───────────────────────── adding to the library ─────────────────────────

def safe_name(title):
    t = re.sub(r'[\\/:*?"<>|\x00-\x1f%]', " ", str(title or ""))
    t = t.replace("#", "").strip().strip(".")
    t = re.sub(r"\s+", " ", t)[:80].strip() or "Community song"
    return t


def unique_path(stem, ext):
    path = os.path.join(MIDIS, stem + ext)
    n = 2
    while os.path.exists(path):
        path = os.path.join(MIDIS, f"{stem} ({n}){ext}")
        n += 1
    return path


def credit_for(e):
    author = str(e.get("author") or "").strip()
    by = str(e.get("by") or "").strip() or "a player"
    if author and author.lower() != by.lower():
        return f"{author}, shared by {by}"
    return f"{by} (Community)"


def known_hashes():
    try:
        with open(LIBRARY, encoding="utf-8") as f:
            return {s.get("sha1"): s.get("file") for s in json.load(f).get("songs", [])}
    except (OSError, ValueError):
        return {}


def import_one(e, hashes, stats_fn):
    data, kind = download(e.get("ref"))
    digest = hashlib.sha1(data).hexdigest()
    if digest in hashes:
        return {"s": "added", "file": hashes[digest], "note": "already in the library"}
    stem = safe_name(e.get("title"))
    if kind == ".mid" and len(data) > ZIP_OVER:
        path = unique_path(stem, ".zip")
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
            z.writestr(stem + ".mid", data)
    else:
        path = unique_path(stem, kind)
        with open(path, "wb") as f:
            f.write(data)
    try:
        if kind == ".mid":
            st = stats_fn(path)
            if st.get("notes", 0) <= 0:
                raise ImportError_("the MIDI has no notes")
    except ImportError_:
        os.unlink(path)
        raise
    except Exception as ex:   # not a readable MIDI
        os.unlink(path)
        raise ImportError_(f"the MIDI couldn't be read ({ex})")
    name = os.path.basename(path)
    with open(CREDITS, "a", encoding="utf-8") as f:
        f.write(f"{name} = {credit_for(e)}\n")
    hashes[digest] = "midis/" + name
    return {"s": "added", "file": "midis/" + name}


def main():
    check_only = "--check" in sys.argv
    if not configured():
        print("Community import isn't set up yet (needs the ROBLOX_API_KEY and ROBLOX_UNIVERSE_ID secrets).")
        return 0
    queue = cloud_get(QUEUE_KEY) or []
    results = cloud_get(RESULTS_KEY) or {}
    if not isinstance(results, dict):
        results = {}
    todo = waiting(queue, results)
    if check_only:
        print(f"{len(todo)} song(s) waiting")
        out = os.environ.get("GITHUB_OUTPUT")
        if out:
            with open(out, "a") as f:
                f.write(f"work={'yes' if todo else 'no'}\n")
        return 0
    if not todo:
        print("Nothing waiting.")
        return 0

    sys.path.insert(0, os.path.join(ROOT, "tools"))
    import build_library   # noqa: E402  (needs numpy; only loaded when there is work)

    hashes = known_hashes()
    done = {}
    for e in todo[:MAX_PER_RUN]:
        title = e.get("title")
        try:
            r = import_one(e, hashes, build_library.stats_for_path)
            print(f"  added   {title} -> {r['file']}")
        except ImportError_ as ex:
            r = {"s": "failed", "why": str(ex)[:200]}
            print(f"  failed  {title}: {ex}")
        except Exception as ex:   # network trouble etc. - say so, try again next run
            print(f"  retry   {title}: {ex}")
            continue
        r["at"] = int(time.time())
        done[e["id"]] = r

    if not done:
        return 0
    if any(r["s"] == "added" and "note" not in r for r in done.values()):
        build_library.main()
    # the Action commits + pushes, then calls --results to tell the game
    with open(os.path.join(ROOT, ".import_results.json"), "w", encoding="utf-8") as f:
        json.dump(done, f)
    return 0


def save_results():
    """Run after the push: merges this run's results into the game's "results" key."""
    path = os.path.join(ROOT, ".import_results.json")
    if not configured() or not os.path.exists(path):
        return 0
    with open(path, encoding="utf-8") as f:
        done = json.load(f)
    results = cloud_get(RESULTS_KEY) or {}
    if not isinstance(results, dict):
        results = {}
    results.update(done)
    if len(results) > MAX_RESULTS:
        keep = sorted(results.items(), key=lambda kv: kv[1].get("at", 0))[-MAX_RESULTS:]
        results = dict(keep)
    cloud_set(RESULTS_KEY, results)
    print(f"Told the game about {len(done)} song(s).")
    return 0


if __name__ == "__main__":
    if "--results" in sys.argv:
        sys.exit(save_results())
    sys.exit(main())
