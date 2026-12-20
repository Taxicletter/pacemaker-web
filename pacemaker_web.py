#!/usr/bin/env python3
"""
pacemaker_web.py - put music on a Tonium Pacemaker through a local web page.

Guiding principle: write exactly what the official Pacemaker Editor
2.0.2.14170 writes to Music.DB (derived from databases created by the Editor
itself). Nothing is guessed where the Editor has a clear convention.

Start:
    ./start.sh            -> http://localhost:5000

Diagnosis without the web server (read-only):
    ./start.sh --check

Made with AI: written by Claude (Anthropic), directed and tested on a real
Pacemaker by Taxicletter. MIT licence, no warranty, no support.
"""

import getpass
import json
import os
import secrets
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Optional

import numpy as np

import beatgrid

EDITOR_VERSION = "2.0.2.14170"
SQLITE_DEVICE_VERSION = 3007014          # SQLite 3.7.14 on the device
BACKUP_DIR = Path.home() / ".local/share/pacemaker-web/backups"
STAGING = Path(tempfile.gettempdir()) / "pacemaker_web_staging"

# Only formats for which the Editor's exact `format` value is known.
FORMATS = {".mp3": "MP3", ".flac": "FLAC", ".m4a": "MPEG-4"}

# One write operation to the device at a time.
DEVICE_LOCK = threading.Lock()


# ──────────────────────────────────────────────
#  Device
# ──────────────────────────────────────────────
def find_pacemaker() -> Optional[Path]:
    user = getpass.getuser()
    # Fedora, Arch, openSUSE: /run/media/<user>; Debian, Ubuntu, Mint: /media/<user>.
    for root in (Path("/run/media") / user, Path("/media") / user, Path("/media")):
        try:
            for p in root.iterdir():
                if (p / ".Pacemaker").is_dir():
                    return p
        except OSError:         # missing, or another user's folder
            continue
    return None


def device_db(mp: Path) -> Path:
    """Music.DB on the device; the name is looked up, not guessed (upper/lower case)."""
    for p in (mp / ".Pacemaker").iterdir():
        if p.name.lower() == "music.db":
            return p
    raise FileNotFoundError(f"No music.db found in {mp / '.Pacemaker'}")


def firmware_version(mp: Path) -> str:
    try:
        xml = (mp / ".Pacemaker" / "system.xml").read_text(errors="replace")
        i = xml.index('SWVERSION="') + len('SWVERSION="')
        return xml[i:xml.index('"', i)]
    except (OSError, ValueError):
        return "?"


def location_to_path(mp: Path, location: str) -> Optional[Path]:
    """/pmdb_tracks/x/y/f.mp3 → <mount>/.Pacemaker/Music/x/y/f.mp3"""
    prefix = "/pmdb_tracks/"
    if not location.startswith(prefix):
        return None
    return mp / ".Pacemaker" / "Music" / location[len(prefix):]


# ──────────────────────────────────────────────
#  Reading/writing the database
# ──────────────────────────────────────────────
def read_device_db(mp: Path) -> Path:
    """Copy the device DB to /tmp (never work directly on FAT32)."""
    dev = device_db(mp)
    for suffix in ("-journal", "-wal", "-shm"):
        if (dev.parent / (dev.name + suffix)).exists():
            raise RuntimeError(f"{dev.name}{suffix} is present on the device – investigate first")
    local = Path(tempfile.gettempdir()) / f"pm_work_{uuid.uuid4().hex}.db"
    local.write_bytes(dev.read_bytes())
    return local


def backup_device_db(mp: Path) -> Path:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    dst = BACKUP_DIR / f"Music_{time.strftime('%Y%m%d_%H%M%S')}.DB"
    dst.write_bytes(device_db(mp).read_bytes())
    return dst


def connect(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(str(path), isolation_level=None)
    con.row_factory = sqlite3.Row
    # Rollback journal, no WAL: the device does not know WAL.
    con.execute("PRAGMA journal_mode=DELETE")
    return con


def patch_header(path: Path):
    """
    Set the SQLite version number in the header to 3.7.14, like a DB written by
    the Editor or the device. Also checks that the file is in rollback-journal
    mode (bytes 18/19 = 1).
    """
    with open(path, "r+b") as f:
        h = bytearray(f.read(100))
        if h[18] != 1 or h[19] != 1:
            raise RuntimeError(f"DB is in WAL mode (bytes 18/19 = {h[18]}/{h[19]})")
        counter = struct.unpack_from(">I", h, 24)[0]
        struct.pack_into(">I", h, 92, counter)
        struct.pack_into(">I", h, 96, SQLITE_DEVICE_VERSION)
        f.seek(0)
        f.write(h)
        f.flush()
        os.fsync(f.fileno())


def write_device_db(local: Path, mp: Path):
    """Write the edited copy back and verify the result byte for byte."""
    con = sqlite3.connect(str(local))
    ok = con.execute("PRAGMA integrity_check").fetchone()[0]
    con.close()
    if ok != "ok":
        raise RuntimeError(f"integrity_check failed: {ok}")
    patch_header(local)
    data = local.read_bytes()
    dev = device_db(mp)
    with open(dev, "r+b") as f:
        f.seek(0)
        f.write(data)
        f.truncate()
        f.flush()
        os.fsync(f.fileno())
    os.sync()
    if dev.read_bytes() != data:
        raise RuntimeError("DB read back from the device differs from what was written")


# ──────────────────────────────────────────────
#  Metadata
# ──────────────────────────────────────────────
def read_metadata(path: Path) -> dict:
    """Read tags + audio info. Raises ValueError if something essential is missing."""
    from mutagen import File as MutagenFile

    ext = path.suffix.lower()
    if ext not in FORMATS:
        raise ValueError(f"Format {ext} not supported (only mp3, flac, m4a)")
    audio = MutagenFile(path, easy=True)
    if audio is None or audio.info is None:
        raise ValueError("Not a readable audio file")

    def tag(k):
        v = audio.get(k)
        return str(v[0]).strip() if v else ""

    def tag_int(k):
        try:
            return int(tag(k).split("/")[0][:4] if k == "date" else tag(k).split("/")[0])
        except ValueError:
            return 0

    def tag_total(k):
        s = tag(k)
        try:
            return int(s.split("/")[1]) if "/" in s else 0
        except ValueError:
            return 0

    # The BPM tag is only for comparison; the BPM itself is measured (see upload).
    try:
        bpm_tag = float(tag("bpm").replace(",", ".")) or None
    except ValueError:
        bpm_tag = None

    info = audio.info
    length = getattr(info, "length", 0) or 0
    sample_rate = getattr(info, "sample_rate", 0) or 0
    if length <= 0 or sample_rate <= 0:
        raise ValueError("Duration or sample rate not readable")
    size = path.stat().st_size
    bitrate = getattr(info, "bitrate", 0) or 0
    bit_rate = round(bitrate / 1000) if bitrate else round(size * 8 / length / 1000)

    return {
        "artist": tag("artist"),
        "album_artist": tag("albumartist"),
        "title": tag("title") or path.stem,
        "composer": tag("composer"),
        "album": tag("album"),
        "track_number": tag_int("tracknumber"),
        "number_of_tracks": tag_total("tracknumber"),
        "disc_number": tag_int("discnumber"),
        "number_of_discs": tag_total("discnumber"),
        "year": tag_int("date"),
        "genre": tag("genre"),
        "format": FORMATS[ext],
        "bit_rate": bit_rate,
        "sample_rate": sample_rate,
        "file_size": size,
        "play_time_secs": int(length),
        "bpm_tag": bpm_tag,
        "bpm": bpm_tag,          # replaced by the measured value on upload
    }


def ind(s: str) -> str:
    """Search index like the Editor: lower case, leading 'The ' removed, not truncated."""
    s = s.lower()
    return s[4:] if s.startswith("the ") else s


# ──────────────────────────────────────────────
#  Importing
# ──────────────────────────────────────────────
def new_location(mp: Path, ext: str) -> tuple[str, Path]:
    """Editor style: /pmdb_tracks/<hex>/<hex>/<8 hex>.<ext>"""
    while True:
        name = secrets.token_hex(4)
        d1, d2 = secrets.token_hex(1)
        rel = f"{d1}/{d2}/{name}{ext}"
        target = mp / ".Pacemaker" / "Music" / rel
        if not target.exists():
            return f"/pmdb_tracks/{rel}", target


def insert_track(con: sqlite3.Connection, m: dict, location: str) -> int:
    now = int(time.time() * 1000)
    row = {
        "artist": m["artist"], "album_artist": m["album_artist"], "title": m["title"],
        "composer": m["composer"], "album": m["album"], "track_number": m["track_number"],
        "year": m["year"], "genre": m["genre"], "is_part_of_c": 0,
        "location": location, "format": m["format"], "bit_rate": m["bit_rate"],
        "sample_rate": m["sample_rate"], "file_size": m["file_size"],
        "play_time_secs": m["play_time_secs"], "rating": 0, "comments": "",
        "date_added": now, "last_played": -1, "times_played": 0, "cue_point": -1,
        "rc_mixes": 0, "bpm": m["bpm"], "label": "", "track_flags": 2,
        "global_id": uuid.uuid4().hex, "loop_in": -1, "loop_out": -1,
        "structured_ct": "",
        "ind_title": ind(m["title"]), "ind_artist": ind(m["artist"]),
        "ind_album": ind(m["album"]), "ind_genre": ind(m["genre"]),
        "ind_bpm": int(m["bpm"] // 10 * 10),
        "discid": "", "producer": "", "remixer": "", "key": "",
        "number_of_tracks": m["number_of_tracks"], "disc_number": m["disc_number"],
        "number_of_discs": m["number_of_discs"], "date_modified": now,
        "modified_by_ed": EDITOR_VERSION, "analyzed_by_ed": EDITOR_VERSION,
        "analysis_ver": 1,
    }
    cols = ", ".join(row)
    marks = ", ".join("?" * len(row))
    cur = con.execute(f"INSERT INTO tracks ({cols}) VALUES ({marks})", list(row.values()))
    return cur.lastrowid


def refresh_case(con: sqlite3.Connection, case_id: int):
    total = con.execute(
        "SELECT COALESCE(SUM(t.play_time_secs), 0) FROM casetracks c "
        "JOIN tracks t ON t.track_id = c.track_id WHERE c.case_id = ?", (case_id,)
    ).fetchone()[0]
    con.execute("UPDATE cases SET play_time_secs = ?, date_modified = ? WHERE case_id = ?",
                (total, int(time.time() * 1000), case_id))


def find_duplicates(con: sqlite3.Connection, m: dict) -> list[int]:
    """track_ids on the device with the same artist + title."""
    return [r[0] for r in con.execute(
        "SELECT track_id FROM tracks WHERE lower(title) = lower(?) AND lower(artist) = lower(?)"
        " ORDER BY track_id", (m["title"], m["artist"]))]


def link_duplicate(con: sqlite3.Connection, track_ids: list[int], case_ids: list[int]) -> int:
    """
    Put a track that is already on the device into the cases. A case that already
    holds one of the copies is left alone. Returns the number of new links.
    """
    marks = ", ".join("?" * len(track_ids))
    added = 0
    for cid in case_ids:
        if con.execute(f"SELECT 1 FROM casetracks WHERE case_id = ? AND track_id IN ({marks})",
                       [cid, *track_ids]).fetchone() is None:
            con.execute("INSERT INTO casetracks (case_id, track_id) VALUES (?, ?)",
                        (cid, track_ids[0]))
            added += 1
    return added


def staged_files(src: Path) -> list[Path]:
    """An upload in STAGING + the files the analysis put next to it."""
    return [src] + [src.with_suffix(s) for s in (".str", ".npz", ".json")]


def staged_bpm(src: Path) -> Optional[float]:
    try:
        return json.loads(src.with_suffix(".json").read_text())["bpm"]
    except (OSError, ValueError, KeyError):
        return None


def analyse_upload(src: Path, factor: Optional[float] = None, tag: Optional[float] = None) -> dict:
    """
    Beatgrid + measured BPM for an upload. The model runs once (about 10 s); the
    result is kept in <upload>.npz, so that x2 / ÷2 is instant afterwards.
    """
    npz = src.with_suffix(".npz")
    if npz.is_file():
        det = dict(np.load(npz))
    else:
        det = beatgrid.detect(src)
        np.savez(npz, **det)
    measured = beatgrid.tempo(beatgrid.regularize(np.asarray(det["beats"], float)))
    if factor is None:
        factor = beatgrid.factor_for_tag(measured, tag)
    data, bpm = beatgrid.build(det, factor)
    src.with_suffix(".str").write_bytes(data)
    src.with_suffix(".json").write_text(json.dumps({"bpm": bpm, "factor": factor}))
    return {"bpm": bpm, "factor": factor, "beatgrid": True}


def import_files(mp: Path, items: list[dict], case_ids: list[int], job: dict):
    """
    items: [{"path": staging path, "name": original name}]
    All audio is copied first, followed by a single DB transaction. If the DB
    step fails, the files that were just copied are removed again.
    """
    copied: list[Path] = []
    with DEVICE_LOCK:
        try:
            job["backup"] = str(backup_device_db(mp))
            local = read_device_db(mp)
            con = connect(local)
            con.execute("BEGIN")
            for it in items:
                src, name = Path(it["path"]), it["name"]
                target = None
                try:
                    m = read_metadata(src)
                    m["bpm"] = staged_bpm(src) or m["bpm_tag"]
                    if not m["bpm"]:
                        raise ValueError("No BPM: measurement failed and no BPM tag")
                    dups = find_duplicates(con, m)
                    if dups and not case_ids:
                        raise ValueError("Already on the device (no case selected)")
                    if dups:
                        # Do not copy again, but do add it to the selected cases.
                        added = link_duplicate(con, dups, case_ids)
                        job["linked"].append({
                            "file": name, "track_id": dups[0], "added": added,
                            "note": "Was already on the device → added to case" if added
                                    else "Was already on the device and in the case"})
                        continue
                    location, target = new_location(mp, src.suffix.lower())
                    target.parent.mkdir(parents=True, exist_ok=True)
                    copied.append(target)       # before writing: a partial copy must go too
                    with open(src, "rb") as fi, open(target, "wb") as fo:
                        while chunk := fi.read(1 << 20):
                            fo.write(chunk)
                        fo.flush()
                        os.fsync(fo.fileno())
                    if target.stat().st_size != m["file_size"]:
                        raise RuntimeError("Size after copying does not match")
                    # Beatgrid next to the audio, with the same name (like the Editor).
                    grid_src = src.with_suffix(".str")      # created on upload
                    if grid_src.is_file():
                        str_target = target.with_suffix(".str")
                        data = grid_src.read_bytes()
                        copied.append(str_target)
                        with open(str_target, "wb") as fo:
                            fo.write(data)
                            fo.flush()
                            os.fsync(fo.fileno())
                    tid = insert_track(con, m, location)
                    for cid in case_ids:
                        con.execute("INSERT INTO casetracks (case_id, track_id) VALUES (?, ?)",
                                    (cid, tid))
                    job["results"].append({"file": name, "track_id": tid, "location": location,
                                           "beatgrid": grid_src.is_file()})
                except (ValueError, OSError, RuntimeError) as e:
                    if target in copied:
                        for p in (target, target.with_suffix(".str")):
                            if p in copied:
                                p.unlink(missing_ok=True)
                                copied.remove(p)
                    job["errors"].append({"file": name, "error": str(e)})
                finally:
                    for p in staged_files(src):
                        p.unlink(missing_ok=True)
                    job["done"] += 1
            for cid in case_ids:
                refresh_case(con, cid)
            con.execute("COMMIT")
            con.close()
            if job["results"] or any(l["added"] for l in job["linked"]):
                write_device_db(local, mp)
            local.unlink(missing_ok=True)
        except Exception as e:
            for t in copied:
                t.unlink(missing_ok=True)
            job["results"].clear()
            job["linked"].clear()
            job["fatal"] = f"{type(e).__name__}: {e} – import aborted; see Restoring a backup in the README if the device misbehaves"
        finally:
            job["finished"] = True


def create_case(mp: Path, name: str) -> int:
    now = int(time.time() * 1000)
    with DEVICE_LOCK:
        backup_device_db(mp)
        local = read_device_db(mp)
        con = connect(local)
        # Fields and defaults as the Editor sets them.
        cur = con.execute(
            "INSERT INTO cases (name, date_created, times_played, structured_ct, image_id,"
            " genre, year, rating, producer, remixer, play_time_secs, last_played,"
            " date_modified, comments, creator_id)"
            " VALUES (?, ?, 0, NULL, 0, '', ?, 0, '', '', 0, -1, ?, '', ?)",
            (name, now, int(time.strftime("%Y")), now, f"Tonium;Editor;{EDITOR_VERSION};0"))
        cid = cur.lastrowid
        con.close()
        write_device_db(local, mp)
        local.unlink(missing_ok=True)
    return cid


def edit_db(mp: Path, change) -> object:
    """Back up, copy to /tmp, run `change(con)` in one transaction, write back."""
    with DEVICE_LOCK:
        backup_device_db(mp)
        local = read_device_db(mp)
        try:
            con = connect(local)
            con.execute("BEGIN")
            result = change(con)
            con.execute("COMMIT")
            con.close()
            write_device_db(local, mp)
            return result
        finally:
            local.unlink(missing_ok=True)


def delete_case(mp: Path, case_id: int):
    """Deletes only the case; the tracks stay on the device."""
    def change(con):
        con.execute("DELETE FROM casetracks WHERE case_id = ?", (case_id,))
        con.execute("DELETE FROM cases WHERE case_id = ?", (case_id,))
    edit_db(mp, change)


def set_case_membership(mp: Path, track_ids: list[int], case_ids: list[int], add: bool):
    def change(con):
        for cid in case_ids:
            for tid in track_ids:
                con.execute("DELETE FROM casetracks WHERE case_id = ? AND track_id = ?",
                            (cid, tid))
                if add:
                    con.execute("INSERT INTO casetracks (case_id, track_id) VALUES (?, ?)",
                                (cid, tid))
            refresh_case(con, cid)
    edit_db(mp, change)


def delete_tracks(mp: Path, track_ids: list[int]) -> list[str]:
    """
    DB first (so that it never points to a missing file), then the audio.
    Tracks that are part of a mix are refused.
    """
    def change(con):
        files, touched = [], set()
        for tid in track_ids:
            if con.execute("SELECT 1 FROM mixtracks WHERE track_id = ?", (tid,)).fetchone():
                raise ValueError(f"Track {tid} is part of a mix – nothing deleted")
            row = con.execute("SELECT location FROM tracks WHERE track_id = ?", (tid,)).fetchone()
            if row is None:
                continue
            touched |= {r[0] for r in con.execute(
                "SELECT case_id FROM casetracks WHERE track_id = ?", (tid,))}
            con.execute("DELETE FROM casetracks WHERE track_id = ?", (tid,))
            con.execute("DELETE FROM tracks WHERE track_id = ?", (tid,))
            files.append(row["location"])
        for cid in touched:
            refresh_case(con, cid)
        return files

    removed = []
    for location in edit_db(mp, change):
        p = location_to_path(mp, location)
        if p is not None and p.is_file():
            p.unlink()
            p.with_suffix(".str").unlink(missing_ok=True)
            removed.append(location)
    os.sync()
    return removed


# ──────────────────────────────────────────────
#  Check (read-only)
# ──────────────────────────────────────────────
def check(mp: Path) -> dict:
    local = read_device_db(mp)
    try:
        con = connect(local)
        h = local.read_bytes()[:100]
        tracks = [dict(r) for r in con.execute(
            "SELECT track_id, artist, title, location, file_size, bpm, play_time_secs,"
            " sample_rate, length(structured_ct) AS sct FROM tracks ORDER BY artist, title")]
        for t in tracks:
            t["cases"] = [r[0] for r in con.execute(
                "SELECT case_id FROM casetracks WHERE track_id = ?", (t["track_id"],))]
        problems = []
        for t in tracks:
            p = location_to_path(mp, t["location"])
            t["beatgrid"] = p is not None and p.with_suffix(".str").is_file()
            if p is None:
                problems.append(f"#{t['track_id']}: location not in Editor format: {t['location']}")
            elif not p.is_file():
                problems.append(f"#{t['track_id']}: file missing: {p}")
            elif p.stat().st_size != t["file_size"]:
                problems.append(f"#{t['track_id']}: size {p.stat().st_size} ≠ DB {t['file_size']}")
            if t["sct"]:
                problems.append(f"#{t['track_id']}: structured_ct not empty (the Editor leaves it empty)")
        cases = [dict(r) for r in con.execute(
            "SELECT case_id, name, (SELECT COUNT(*) FROM casetracks c"
            " WHERE c.case_id = cases.case_id) AS n FROM cases ORDER BY name")]
        result = {
            "mountpoint": str(mp), "db": device_db(mp).name, "firmware": firmware_version(mp),
            "integrity": con.execute("PRAGMA integrity_check").fetchone()[0],
            "header": {"rw_versions": [h[18], h[19]],
                       "sqlite_version": struct.unpack_from(">I", h, 96)[0],
                       "user_version": struct.unpack_from(">I", h, 60)[0]},
            "tracks": tracks, "cases": cases, "problems": problems,
        }
        con.close()
        return result
    finally:
        local.unlink(missing_ok=True)


# ──────────────────────────────────────────────
#  Web server
# ──────────────────────────────────────────────
def make_app():
    from flask import Flask, jsonify, request

    app = Flask(__name__)
    jobs: dict[str, dict] = {}

    def need_device():
        mp = find_pacemaker()
        if not mp:
            raise LookupError("Pacemaker not found – connect USB and press the power button on "
                              "the back once (mass storage mode)")
        return mp

    @app.errorhandler(Exception)
    def on_error(e):
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"})

    @app.get("/")
    def index():
        return HTML

    @app.get("/api/status")
    def status():
        return jsonify({"ok": True, **check(need_device())})

    @app.post("/api/upload")
    def upload():
        f = request.files["file"]
        STAGING.mkdir(exist_ok=True)
        tmp = STAGING / f"{uuid.uuid4().hex}{Path(f.filename).suffix.lower()}"
        f.save(tmp)
        return analyse_staged(tmp)

    @app.post("/api/upload_path")
    def upload_path():
        """
        Dragging from some players (e.g. the Audacious Flatpak) only yields a
        file:// path, not a file. The original is only read: it is copied to
        STAGING and then handled like an upload.
        """
        src = Path((request.json or {}).get("path", ""))
        if not src.is_absolute() or not src.is_file():
            return jsonify({"ok": False, "error": f"File not found: {src}"})
        if src.suffix.lower() not in FORMATS:
            return jsonify({"ok": False, "error": f"Format {src.suffix.lower()} not supported (only mp3, flac, m4a)"})
        STAGING.mkdir(exist_ok=True)
        tmp = STAGING / f"{uuid.uuid4().hex}{src.suffix.lower()}"
        shutil.copyfile(src, tmp)
        return analyse_staged(tmp)

    def analyse_staged(tmp: Path):
        try:
            meta = read_metadata(tmp)
        except Exception as e:
            tmp.unlink(missing_ok=True)
            return jsonify({"ok": False, "error": str(e)})
        # Measure BPM + make the beatgrid (about 10 s per track), so you can see
        # what will end up on the device before importing. If that fails, the track
        # can still go along without a beatgrid, using the BPM tag (if any).
        try:
            meta.update(analyse_upload(tmp, tag=meta["bpm_tag"]))
        except Exception as e:
            meta["beatgrid"] = False
            meta["beatgrid_error"] = f"{type(e).__name__}: {e}"
            if not meta["bpm_tag"]:
                for p in staged_files(tmp):
                    p.unlink(missing_ok=True)
                return jsonify({"ok": False, "error": "BPM measurement failed and no BPM tag"})
        return jsonify({"ok": True, "path": str(tmp), "meta": meta})

    @app.post("/api/octave")
    def octave():
        d = request.json
        src = Path(d["path"])
        if src.parent != STAGING or not src.with_suffix(".npz").is_file():
            return jsonify({"ok": False, "error": "Upload not found (any more)"})
        return jsonify({"ok": True, **analyse_upload(src, factor=float(d["factor"]))})

    @app.post("/api/cases")
    def new_case():
        name = (request.json or {}).get("name", "").strip()
        if not name:
            return jsonify({"ok": False, "error": "Name is missing"})
        return jsonify({"ok": True, "case_id": create_case(need_device(), name)})

    @app.post("/api/cases/delete")
    def del_case():
        delete_case(need_device(), int(request.json["case_id"]))
        return jsonify({"ok": True})

    @app.post("/api/cases/membership")
    def membership():
        d = request.json
        set_case_membership(need_device(), [int(t) for t in d["tracks"]],
                            [int(c) for c in d["cases"]], bool(d["add"]))
        return jsonify({"ok": True})

    @app.post("/api/tracks/delete")
    def del_tracks():
        removed = delete_tracks(need_device(), [int(t) for t in request.json["tracks"]])
        return jsonify({"ok": True, "removed": removed})

    @app.post("/api/import")
    def do_import():
        mp = need_device()
        data = request.json or {}
        items = [{"path": i["path"], "name": i["name"]} for i in data.get("items", [])
                 if Path(i["path"]).parent == STAGING]
        job_id = uuid.uuid4().hex
        jobs[job_id] = {"total": len(items), "done": 0, "results": [], "linked": [],
                        "errors": [], "finished": False}
        threading.Thread(target=import_files, daemon=True,
                         args=(mp, items, [int(c) for c in data.get("cases", [])],
                               jobs[job_id])).start()
        return jsonify({"ok": True, "job": job_id})

    @app.get("/api/job/<job_id>")
    def job(job_id):
        return jsonify({"ok": True, **jobs[job_id]})

    @app.post("/api/eject")
    def eject():
        mp = need_device()
        with DEVICE_LOCK:
            os.sync()
            src = subprocess.run(["findmnt", "-no", "SOURCE", str(mp)],
                                 capture_output=True, text=True).stdout.strip()
            r = subprocess.run(["udisksctl", "unmount", "-b", src], capture_output=True, text=True)
            if r.returncode != 0:
                return jsonify({"ok": False, "error": r.stderr.strip()})
        return jsonify({"ok": True})

    return app


HTML = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>Pacemaker</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{--bg:#16181d;--panel:#1f232b;--line:#2e3440;--fg:#e6e6e6;--mute:#8a93a3;--acc:#e94560;--ok:#4caf50;--warn:#f0ad4e}
*{box-sizing:border-box}body{margin:0;font:14px system-ui,sans-serif;background:var(--bg);color:var(--fg)}
header{display:flex;gap:12px;align-items:center;padding:12px 20px;border-bottom:1px solid var(--line)}
h1{font-size:17px;margin:0;color:var(--acc)}#st{color:var(--mute);margin-left:auto;font-size:12px}
main{display:grid;grid-template-columns:3fr 2fr;gap:16px;padding:16px}
section{background:var(--panel);border-radius:8px;padding:14px}h2{font-size:12px;text-transform:uppercase;color:var(--mute);margin:0 0 10px}
#drop{border:2px dashed var(--line);border-radius:8px;padding:28px;text-align:center;color:var(--mute);position:relative}
#drop.over{border-color:var(--acc)}#drop input{position:absolute;inset:0;opacity:0;cursor:pointer}
.row{display:flex;gap:8px;align-items:center;padding:6px 8px;border-left:3px solid var(--line);margin-top:4px;background:#191c22;border-radius:4px}
.row .n{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.row .m{color:var(--mute);font-size:12px}
.wait{border-color:#4a6fa5}.ok{border-color:var(--ok)}.err{border-color:var(--acc)}.err .m{color:var(--acc)}
button{background:var(--acc);color:#fff;border:0;border-radius:6px;padding:7px 14px;cursor:pointer}
button:disabled{background:#333;color:#777;cursor:default}button.sec{background:#2e3440}
.bar{display:flex;gap:8px;margin-top:12px;align-items:center}input[type=text]{flex:1;background:#191c22;border:1px solid var(--line);color:var(--fg);padding:7px;border-radius:6px}
.case{cursor:pointer}.case .n::before{content:"○ ";color:var(--mute)}.case.sel{border-color:var(--acc);background:#3a1f2a}.case.sel .n::before{content:"● ";color:var(--acc)}#problems{color:var(--warn);font-size:12px;white-space:pre-wrap}
table{width:100%;border-collapse:collapse;font-size:12px}td{padding:3px 4px;border-bottom:1px solid var(--line);vertical-align:top}
@media(max-width:800px){main{grid-template-columns:1fr}}
</style></head><body>
<header><h1>Pacemaker</h1><span id="st">connecting…</span><button class="sec" id="eject">Safely disconnect</button></header>
<main>
<section><h2>Add music</h2>
<div id="drop">Drop mp3 / flac / m4a here – BPM and beatgrid are measured<input type="file" id="fi" multiple accept=".mp3,.flac,.m4a"></div>
<div id="files"></div>
<div class="bar"><button id="go" disabled>Put on the Pacemaker</button><button class="sec" id="clr">Clear list</button><span id="msg" class="m"></span></div>
<div id="dest" class="m" style="margin-top:6px;font-size:12px;color:var(--mute)"></div>
</section>
<section><h2>Cases – click to select</h2>
<div class="bar" style="margin:0 0 8px"><input type="text" id="cn" placeholder="New case…"><button id="cadd">+</button></div>
<div id="cases"></div>
<p class="m" style="color:var(--mute);font-size:12px">Selected cases apply to new imports and to the buttons below.</p>
<h2 style="margin-top:16px">On the device</h2><div id="problems"></div>
<div class="bar" style="margin:0 0 8px"><input type="text" id="q" placeholder="Search artist, title or case…"><select id="cf" style="background:#191c22;border:1px solid var(--line);color:var(--fg);padding:7px;border-radius:6px"></select></div>
<div class="bar" style="margin:0 0 8px"><label style="font-size:12px;cursor:pointer"><input type="checkbox" id="all"> tick everything below</label><span id="vis" class="m" style="color:var(--mute);font-size:12px"></span></div>
<div class="bar" style="margin:0 0 8px;flex-wrap:wrap"><button class="sec" id="tadd" disabled>Add to selected cases</button><button class="sec" id="trm" disabled>Remove from selected cases</button><button id="tdel" disabled>Delete from device</button><span id="hint" class="m" style="color:var(--mute);font-size:12px"></span></div>
<table id="tracks"></table>
</section></main>
<footer style="padding:0 16px 16px;color:var(--mute);font-size:12px">Made with AI (Claude, by Anthropic). MIT licence, no warranty, no support. Not affiliated with Tonium.</footer>
<script>
const S={files:[],cases:new Set(),tracks:new Set(),caseNames:{}};const $=id=>document.getElementById(id);
const esc=s=>String(s??"").replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const fmt=s=>s?Math.floor(s/60)+":"+String(s%60).padStart(2,"0"):"";
async function api(u,o){return (await fetch(u,o)).json()}
async function status(){const r=await api("/api/status");if(!r.ok){$("st").textContent="⚠ "+r.error;return}
 $("st").textContent=`${r.mountpoint} · ${r.db} · firmware ${r.firmware} · ${r.tracks.length} tracks · DB ${r.integrity}`;
 $("problems").textContent=r.problems.join("\\n");
 const ids=new Set(r.cases.map(c=>c.case_id));S.cases.forEach(c=>{if(!ids.has(c))S.cases.delete(c)});
 const tids=new Set(r.tracks.map(t=>t.track_id));S.tracks.forEach(t=>{if(!tids.has(t))S.tracks.delete(t)});
 S.caseNames=Object.fromEntries(r.cases.map(c=>[c.case_id,c.name]));
 const cf=$("cf").value;$("cf").innerHTML=`<option value="">All tracks</option><option value="none">Not in a case</option>`+r.cases.map(c=>`<option value="${c.case_id}">Case: ${esc(c.name)}</option>`).join("");
 $("cf").value=cf==="none"||ids.has(+cf)?cf:"";
 $("tracks").innerHTML=r.tracks.map(t=>`<tr data-c="${t.cases.join(",")}" data-s="${esc([t.artist,t.title,...t.cases.map(c=>S.caseNames[c])].join(" ").toLowerCase())}"><td><input type="checkbox" data-t="${t.track_id}" ${S.tracks.has(t.track_id)?"checked":""}></td><td>${esc(t.artist)} – ${esc(t.title)}<br><span class="m" style="color:var(--mute)">${t.cases.map(c=>esc(S.caseNames[c])).join(" · ")}</span></td><td>${t.bpm.toFixed(1)}${t.beatgrid?"":' <span title="no beatgrid" style="color:var(--warn)">⚠</span>'}</td><td>${fmt(t.play_time_secs)}</td></tr>`).join("");
 filter();document.querySelectorAll("[data-t]").forEach(cb=>cb.onchange=()=>{const t=+cb.dataset.t;cb.checked?S.tracks.add(t):S.tracks.delete(t);btns();allState()});
 $("cases").innerHTML="";r.cases.forEach(c=>{const d=document.createElement("div");d.className="row case"+(S.cases.has(c.case_id)?" sel":"");
  d.innerHTML=`<span class="n">${esc(c.name)}</span><span class="m">${c.n} tracks</span><span class="m x" title="Delete case (tracks stay)" style="cursor:pointer;padding:0 4px">✕</span>`;
  d.querySelector(".x").onclick=async e=>{e.stopPropagation();if(!confirm(`Delete case "${c.name}"? The tracks stay on the device.`))return;
   const r=await post("/api/cases/delete",{case_id:c.case_id});if(!r.ok)alert(r.error);status()};
  d.onclick=()=>{S.cases.has(c.case_id)?S.cases.delete(c.case_id):S.cases.add(c.case_id);d.classList.toggle("sel");btns()};$("cases").appendChild(d)});btns()}
function post(u,b){return api(u,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(b)})}
function filter(){const q=$("q").value.trim().toLowerCase(),cf=$("cf").value;
 document.querySelectorAll("#tracks tr").forEach(tr=>{const cs=tr.dataset.c?tr.dataset.c.split(","):[];
  const inCase=!cf||(cf==="none"?!cs.length:cs.includes(cf));tr.style.display=inCase&&(!q||tr.dataset.s.includes(q))?"":"none"});allState()}
const visible=()=>[...document.querySelectorAll("#tracks tr")].filter(tr=>tr.style.display!=="none").map(tr=>tr.querySelector("[data-t]"));
function allState(){const v=visible(),n=v.filter(cb=>cb.checked).length;$("all").checked=v.length>0&&n===v.length;$("all").indeterminate=n>0&&n<v.length;
 $("vis").textContent=`${v.length} shown · ${S.tracks.size} ticked`}
$("all").onchange=()=>{const on=$("all").checked;visible().forEach(cb=>{cb.checked=on;on?S.tracks.add(+cb.dataset.t):S.tracks.delete(+cb.dataset.t)});btns();allState()};
$("q").oninput=filter;$("cf").onchange=filter;
function btns(){const names=[...S.cases].map(c=>S.caseNames[c]);
 $("dest").innerHTML=names.length?`→ new tracks also go into: <b style="color:var(--fg)">${names.map(esc).join(", ")}</b>`:"→ new tracks do not go into any case (click a case to add them to it right away)";
 const t=S.tracks.size>0,c=S.cases.size>0;$("tadd").disabled=!(t&&c);$("trm").disabled=!(t&&c);$("tdel").disabled=!t;
 $("hint").textContent=t&&c?`${S.tracks.size} track(s), ${S.cases.size} case(s) selected`:!t&&!c?"Tick tracks and click a case":!t?"Now tick some tracks":"Now click a case (at the top)"}
async function member(add){const r=await post("/api/cases/membership",{tracks:[...S.tracks],cases:[...S.cases],add});if(!r.ok)alert(r.error);status()}
$("tadd").onclick=()=>member(true);$("trm").onclick=()=>member(false);
$("tdel").onclick=async()=>{if(!confirm(`Permanently delete ${S.tracks.size} track(s) from the Pacemaker (database AND audio files)? The automatic backup does not contain the audio.`))return;
 const r=await post("/api/tracks/delete",{tracks:[...S.tracks]});if(!r.ok)alert(r.error);else S.tracks.clear();status()};
function bpmInfo(f,i){const m=f.meta;if(!m.bpm)return "no BPM";
 const tag=m.bpm_tag&&Math.abs(m.bpm_tag/m.bpm-1)>0.005?` <span style="color:var(--warn)" title="Your BPM tag differs from the measurement">(tag ${m.bpm_tag})</span>`:"";
 const oct=m.beatgrid&&f.state==="wait"?` <span class="oct" data-i="${i}" data-f="${m.factor/2}" title="Half tempo" style="cursor:pointer;${m.factor<=0.5?"visibility:hidden":""}">÷2</span> <span class="oct" data-i="${i}" data-f="${m.factor*2}" title="Double tempo" style="cursor:pointer;${m.factor>=2?"visibility:hidden":""}">×2</span>`:"";
 return `<b style="color:var(--fg)">${m.bpm.toFixed(2)} BPM</b>${tag}${oct}`}
async function octave(i,factor){const f=S.files[i];const r=await post("/api/octave",{path:f.path,factor});
 if(r.ok){Object.assign(f.meta,{bpm:r.bpm,factor:r.factor})}else alert(r.error);render()}
function render(){$("files").innerHTML=S.files.map((f,i)=>{const m=f.meta||{};
 const info=f.error?esc(f.error):f.note?esc(f.note):f.state==="loading"?"reading + analysing beats…":`${bpmInfo(f,i)} · ${fmt(m.play_time_secs)} · ${m.sample_rate} Hz · ${m.bit_rate} kbps · ${m.beatgrid?"beatgrid ✓":`<span style="color:var(--warn)" title="${esc(m.beatgrid_error)}">no beatgrid – beatmatch will not work</span>`}`;
 const rm=f.state==="loading"?"":`<span class="m x" data-i="${i}" title="Remove from list" style="cursor:pointer;padding:0 4px">✕</span>`;
 return `<div class="row ${f.state}"><span class="n">${esc([m.artist,m.title].filter(Boolean).join(" – ")||f.name)}</span><span class="m">${info}</span>${rm}</div>`}).join("");
 document.querySelectorAll("#files .oct").forEach(o=>o.onclick=()=>octave(+o.dataset.i,+o.dataset.f));
 document.querySelectorAll("#files .x").forEach(x=>x.onclick=()=>{S.files.splice(+x.dataset.i,1);render()});
 $("go").disabled=!S.files.some(f=>f.state==="wait")}
function upload(file){const fd=new FormData();fd.append("file",file);return api("/api/upload",{method:"POST",body:fd})}
async function add(list){for(const file of list){if(S.files.some(f=>f.name===file.name))continue;
 const f={name:file.name,state:"loading"};S.files.push(f);render();let r;
 try{if(file instanceof File)r=await upload(file);else{r=await post("/api/upload_path",{path:file.path});if(!r.ok&&file.file)r=await upload(file.file)}}
 catch(e){r={ok:false,error:"Browser cannot read this file (Flatpak/Snap without access to this folder?)"}}
 if(r.ok){f.path=r.path;f.meta=r.meta;f.state="wait"}else{f.state="err";f.error=r.error}render()}}
const drop=$("drop");drop.ondragover=e=>{e.preventDefault();drop.classList.add("over")};drop.ondragleave=()=>drop.classList.remove("over");
drop.ondrop=async e=>{e.preventDefault();drop.classList.remove("over");const dt=e.dataTransfer,fs=[...dt.files];
 const ps=await droppedPaths(dt);ps.forEach(p=>p.file=fs.find(f=>f.name===p.name));add(ps.length&&ps.length>=fs.length?ps:fs)};
// Path instead of file: the server then reads it itself, even if the browser (Flatpak) cannot.
// Audacious only drags file:// links. In Firefox, getData returns just the first item of a
// drag; dt.items has them all. Must start synchronously inside the drop handler.
function droppedPaths(dt){const texts=[dt.getData("text/uri-list"),dt.getData("text/x-moz-url")];
 const more=[...dt.items].filter(i=>i.kind==="string"&&/^text\\/(uri-list|x-moz-url)$/.test(i.type)).map(i=>new Promise(r=>i.getAsString(r)));
 return Promise.all(more).then(rest=>{const urls=[...new Set([...texts,...rest].join("\\n").split(/\\r?\\n/).map(s=>s.trim()).filter(s=>s.startsWith("file://")))];
  return urls.map(u=>{const path=decodeURIComponent(new URL(u).pathname);return {name:path.split("/").pop(),path}})})}
$("fi").onchange=()=>add([...$("fi").files]);
$("clr").onclick=()=>{S.files=S.files.filter(f=>f.state==="loading");render()};
$("go").onclick=async()=>{const todo=S.files.filter(f=>f.state==="wait");$("go").disabled=true;$("msg").textContent="working…";
 const r=await api("/api/import",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({items:todo.map(f=>({path:f.path,name:f.name})),cases:[...S.cases]})});
 if(!r.ok){$("msg").textContent="⚠ "+r.error;return}
 const t=setInterval(async()=>{const j=await api("/api/job/"+r.job);$("msg").textContent=`${j.done}/${j.total}`;if(!j.finished)return;clearInterval(t);
  todo.forEach(f=>{const e=j.errors.find(x=>x.file===f.name);if(e){f.state="err";f.error=e.error}else if(j.fatal){f.state="err";f.error=j.fatal}else{f.state="ok";const l=j.linked.find(x=>x.file===f.name);if(l)f.note=l.note}});
  $("msg").textContent=j.fatal?"⚠ "+j.fatal:`done: ${j.results.length} added, ${j.linked.length} already there, ${j.errors.length} refused`;render();status()},700)};
$("cadd").onclick=async()=>{const n=$("cn").value.trim();if(!n)return;const r=await api("/api/cases",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({name:n})});
 if(r.ok){$("cn").value="";status()}else alert(r.error)};
$("eject").onclick=async()=>{const r=await api("/api/eject",{method:"POST"});$("st").textContent=r.ok?"✓ disconnected – you can unplug the USB cable":"⚠ "+r.error};
status();
</script></body></html>"""


if __name__ == "__main__":
    if "--check" in sys.argv:
        import json
        mp = find_pacemaker()
        if not mp:
            sys.exit("Pacemaker not found")
        print(json.dumps(check(mp), indent=2, ensure_ascii=False))
    else:
        # Uploads from an earlier session that were never imported.
        if STAGING.is_dir():
            for p in STAGING.iterdir():
                p.unlink()
        make_app().run(host="127.0.0.1", port=5000)
