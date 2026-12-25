#!/usr/bin/env python3
"""
Burrow - a tiny, private, self-hosted media server.

* Pure Python standard library: nothing to install, nothing phones home.
* Your library index lives in a single SQLite file next to this program.
* No accounts, no telemetry. Covers and descriptions come from open databases
  (see metadata.py for exactly what is sent); turn that off with "online_info": false.

Run:  python3 server.py            (uses burrow.json, creates one if missing)
Then open http://127.0.0.1:8484 in your browser.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import mimetypes
import os
import re
import secrets
import sqlite3
import stat
import sys
import threading
import time
import xml.etree.ElementTree as ET
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import metadata
from mediainfo import describe, quality_score

APP_DIR = Path(__file__).resolve().parent
STATIC_DIR = APP_DIR / "static"
CONFIG_PATH = Path(os.environ.get("BURROW_CONFIG", APP_DIR / "burrow.json"))

DEFAULT_CONFIG = {
    # 127.0.0.1 = only this computer can connect. Use "0.0.0.0" to allow
    # other devices on your home network (then set a password below).
    "host": "127.0.0.1",
    "port": 8484,
    "password": "",
    "library": {
        "movies": ["~/Videos/Movies"],
        "tv": ["~/Videos/TV"],
        "music": ["~/Music"],
    },
    "database": "burrow.db",
    # Fetch covers, descriptions, genres and ratings from open databases
    # (TVmaze, Wikidata/Wikipedia, MusicBrainz). Only titles are sent.
    "online_info": True,
    # Optional: an email or web page, added to requests so the databases can
    # reach you if something goes wrong. Leave empty to send nothing.
    "online_info_contact": "",
}

VIDEO_EXT = {".mp4", ".m4v", ".mkv", ".webm", ".mov", ".avi", ".ogv"}
AUDIO_EXT = {".mp3", ".m4a", ".aac", ".flac", ".ogg", ".opus", ".wav"}
IMAGE_EXT = (".jpg", ".jpeg", ".png", ".webp")

# Folder names that count as a genre when a file sits inside them,
# e.g. Movies/Horror/The Thing (1982).mkv
KNOWN_GENRES = {
    "action", "adventure", "animation", "anime", "biography", "comedy",
    "crime", "documentary", "drama", "family", "fantasy", "history",
    "horror", "kids", "musical", "mystery", "romance", "sci-fi",
    "science fiction", "sports", "thriller", "war", "western",
    # music
    "rock", "pop", "hip-hop", "hip hop", "rap", "jazz", "blues",
    "classical", "country", "electronic", "metal", "r&b", "soul",
    "reggae", "folk", "punk", "indie", "latin", "gospel", "soundtrack",
}


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------
def load_config() -> dict:
    if not CONFIG_PATH.exists():
        CONFIG_PATH.write_text(json.dumps(DEFAULT_CONFIG, indent=2))
        print(f"Created {CONFIG_PATH} - edit it to point at your media folders.")
    cfg = {**DEFAULT_CONFIG, **json.loads(CONFIG_PATH.read_text())}
    cfg["library"] = {**DEFAULT_CONFIG["library"], **cfg.get("library", {})}
    return cfg


# --------------------------------------------------------------------------
# Database
# --------------------------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    id        INTEGER PRIMARY KEY,
    kind      TEXT NOT NULL,          -- movie | show | episode | track
    title     TEXT NOT NULL,
    sort      TEXT NOT NULL,
    year      INTEGER,
    path      TEXT UNIQUE,            -- file path (or folder for shows)
    parent_id INTEGER,                -- episode -> show
    season    INTEGER,
    episode   INTEGER,
    artist    TEXT,
    album     TEXT,
    track_no  INTEGER,
    poster    TEXT,
    overview  TEXT,
    size      INTEGER,
    added     REAL,
    seen_scan INTEGER
);
CREATE INDEX IF NOT EXISTS idx_items_kind ON items(kind);
CREATE INDEX IF NOT EXISTS idx_items_parent ON items(parent_id);
CREATE TABLE IF NOT EXISTS genres (
    item_id INTEGER NOT NULL,
    genre   TEXT NOT NULL,
    manual  INTEGER DEFAULT 0,
    PRIMARY KEY (item_id, genre)
);
CREATE TABLE IF NOT EXISTS progress (
    item_id  INTEGER PRIMARY KEY,
    position REAL,
    duration REAL,
    updated  REAL
);
"""


class DB:
    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.Lock()
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        # Upgrade older databases in place
        have = {r[1] for r in self.conn.execute("PRAGMA table_info(items)")}
        for col, typ in [("mtime", "REAL"), ("media", "TEXT"), ("quality", "INTEGER"),
                         ("dup_of", "INTEGER"), ("meta", "TEXT"), ("art", "TEXT"),
                         ("ext_id", "TEXT"), ("meta_status", "TEXT"),
                         ("genres_set", "INTEGER"), ("away", "INTEGER")]:
            if col not in have:
                self.conn.execute(f"ALTER TABLE items ADD COLUMN {col} {typ}")
        self.conn.commit()

    def q(self, sql, args=()):
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    def x(self, sql, args=()):
        with self.lock:
            cur = self.conn.execute(sql, args)
            self.conn.commit()
            return cur.lastrowid


# --------------------------------------------------------------------------
# Scanner - works purely from your file names, folders and local .nfo files
# --------------------------------------------------------------------------
YEAR_RE = re.compile(r"(?<=[\(\[\.\s_-])(?:19|20)\d{2}(?=[\)\]\.\s_-]|$)")
# "1x02", but not a picture size (1920x1080) or a codec (5.1x264)
EP_RE = re.compile(r"[Ss](\d{1,2})[ ._-]*[Ee](\d{1,3})|(?<!\d)(\d{1,2})x(?!26[45])(\d{2,3})(?!\d)")
JUNK_RE = re.compile(
    r"\b(1080p|720p|2160p|4k|bluray|brrip|webrip|web-dl|hdtv|x264|x265|hevc|"
    r"aac|dts|hdr|remux|proper|repack)\b.*$", re.I)
TRACK_RE = re.compile(r"^(\d{1,3})[\s._-]+(.*)$")
DISC_RE = re.compile(r"(?:^|[\s._(\[-])(cd|dis[ck]|part|pt)[\s._-]?(\d{1,2})(?=[\s._)\]-]|$)", re.I)
# Names that only mean something together with their folder: Heat (1995)/Trailer.mkv
EXTRA_RE = re.compile(r"(?:(?:trailer|teaser|sample|extra|featurette|deleted scene|bonus|interview)s?"
                      r"|behind the scenes)[\s\d]*|making of\b.*", re.I)


def find_year(stem: str) -> re.Match | None:
    """The release year, which isn't always the first one: "Blade Runner 2049 (2017)"."""
    years = [m for m in YEAR_RE.finditer(stem) if int(m.group()) <= time.localtime().tm_year + 1]
    for m in years:
        if stem[m.start() - 1] in "([":
            return m
    pick = None
    for m in years:   # "Wonder.Woman.1984.2020": the last of several in a row
        if pick and (m.start() - pick.end() > 1 or stem[pick.end()] == "-"):   # "2008-2013"
            break
        pick = m
    return pick


def clean_title(stem: str) -> tuple[str, int | None]:
    year = None
    m = find_year(stem)
    if m:
        year = int(m.group())
        before = stem[: m.start()]
        stem = before if before.strip(" ._-[]()") else stem[m.end():]   # "(2019) Parasite"
    stem = JUNK_RE.sub("", stem)
    stem = re.sub(r"[._]+", " ", stem).strip(" -[]()")
    return (stem or "Untitled"), year


def sort_key(title: str) -> str:
    t = title.lower()
    for art in ("the ", "a ", "an "):
        if t.startswith(art):
            return t[len(art):]
    return t


def find_image(folder: Path, stem: str | None = None) -> str | None:
    names = []
    if stem:
        names += [f"{stem}-poster", f"{stem}"]
    names += ["poster", "folder", "cover", "front"]
    for n in names:
        for ext in IMAGE_EXT:
            p = folder / f"{n}{ext}"
            if p.is_file():
                return str(p)
    return None


def read_nfo(path: Path) -> dict:
    """Read a Kodi-style .nfo (XML) for genres / plot / title, if present."""
    try:
        root = ET.parse(path).getroot()
    except (ET.ParseError, OSError, ValueError, LookupError):   # broken or unknown encoding
        return {}
    out = {"genres": [g.text.strip() for g in root.iter("genre") if g.text]}
    for tag in ("title", "plot", "year"):
        el = root.find(tag)
        if el is not None and el.text:
            out[tag] = el.text.strip()
    return out


def folder_genres(path: Path, root: Path) -> list[str]:
    try:
        rel = path.relative_to(root).parts[:-1]
    except ValueError:
        return []
    return [p.title() if p.lower() != "sci-fi" else "Sci-Fi"
            for p in rel if p.lower() in KNOWN_GENRES]


def norm_genre(g: str) -> str:
    g = g.strip()
    return g[:1].upper() + g[1:] if g else g


def norm_key(s) -> str:
    return metadata.norm(str(s or ""))


def is_offline(root: Path) -> bool:
    """Missing or completely empty: most likely a drive that isn't connected."""
    try:
        with os.scandir(root) as entries:
            return next(entries, None) is None
    except OSError:
        return True


def add_genre(db: DB, item_id: int, genre: str, manual: int):
    """Add a scanned (0) or looked-up (2) genre, unless the user has edited the list."""
    db.x("""INSERT OR IGNORE INTO genres (item_id, genre, manual)
            SELECT ?1, ?2, ?3 WHERE NOT EXISTS (SELECT 1 FROM items WHERE id=?1 AND genres_set=1)
            AND NOT EXISTS (SELECT 1 FROM genres WHERE item_id=?1 AND manual=1)""",
         (item_id, genre, manual))


class Scanner:
    def __init__(self, db: DB, cfg: dict, on_done=None):
        self.db, self.cfg = db, cfg
        self.running = False
        self.start_lock = threading.Lock()
        self.failed: set[str] = set()   # files and folders that couldn't be read
        self.last = None
        self.stamp = 0
        self.on_done = on_done
        self.show_keys: dict[str, list] = {}   # title -> shows with that title

    def media_files(self, folder: Path, exts: set):
        for base, _, names in os.walk(folder, onerror=self.unreadable):
            for f in (Path(base, n) for n in names):
                if f.suffix.lower() in exts and not f.name.startswith("."):
                    try:
                        if stat.S_ISREG(f.stat().st_mode):
                            yield f
                    except OSError as e:   # no permission, or a link to a missing drive
                        self.unreadable(e, f)

    def folders(self, parent: Path) -> list[Path]:
        found = []
        try:
            for p in sorted(parent.iterdir()):
                try:
                    if stat.S_ISDIR(p.stat().st_mode):
                        found.append(p)
                except OSError as e:
                    self.unreadable(e, p)
        except OSError as e:
            self.unreadable(e, parent)
        return found

    def unreadable(self, e: Exception, path=None):
        path = str(path or e.filename)
        self.failed.add(path)
        print(f"  skipped {ascii(path)}: {ascii(str(e))}")

    def media_for(self, f: Path) -> dict:
        """Technical info for a file; what's inside is only re-read when the file changed."""
        st = f.stat()
        row = self.db.q("SELECT media, size, mtime FROM items WHERE path=?", (str(f),))
        if row and row[0]["media"] and row[0]["size"] == st.st_size \
                and row[0]["mtime"] == st.st_mtime:
            info = json.loads(row[0]["media"])
            if info.get("probed"):
                return info
        return describe(str(f), f.name)

    def file_fields(self, f: Path, info: dict) -> dict:
        st = f.stat()
        return {"size": st.st_size, "mtime": st.st_mtime,
                "media": json.dumps(info), "quality": quality_score(info)}

    def roots(self, kind):
        for r in self.cfg["library"].get(kind, []):
            p = Path(os.path.expanduser(r))
            if p.is_dir():
                yield p

    def each(self, files, add, *args):
        """Add files one by one; a file that can't be read must not stop the scan."""
        for f in files:
            try:
                add(f, *args)
            except (OSError, ValueError, LookupError, OverflowError) as e:
                self.unreadable(e, f)

    def upsert(self, **f) -> int:
        f.setdefault("sort", sort_key(f["title"]))
        f["seen_scan"], f["away"] = self.stamp, 0
        row = self.db.q("SELECT id, title, year, meta_status FROM items WHERE path=?", (f["path"],))
        if row:
            old = row[0]
            if f["kind"] in ("movie", "show") and old["meta_status"] in ("ok", "notfound") \
                    and (norm_key(old["title"]), old["year"]) != (norm_key(f["title"]), f["year"]):
                # Known by another name now: look it up again
                f.update(meta=None, art=None, ext_id=None, meta_status=None)
                self.db.x("DELETE FROM genres WHERE item_id=? AND manual=2", (old["id"],))
            sets = ",".join(f"{k}=?" for k in f)
            self.db.x(f"UPDATE items SET {sets} WHERE id=?", (*f.values(), row[0]["id"]))
            return row[0]["id"]
        f["added"] = time.time()
        cols = ",".join(f)
        return self.db.x(f"INSERT INTO items ({cols}) VALUES ({','.join('?'*len(f))})",
                         tuple(f.values()))

    def set_auto_genres(self, item_id, genres):
        self.db.x("DELETE FROM genres WHERE item_id=? AND manual=0", (item_id,))
        for g in {norm_genre(g) for g in genres if g.strip()}:
            add_genre(self.db, item_id, g, 0)

    def scan(self):
        with self.start_lock:
            if self.running:
                return
            self.running = True
        self.stamp = max(int(time.time()), self.stamp + 1)   # never the same twice
        try:
            self.show_keys = {}
            self.failed = set()
            roots = [Path(os.path.expanduser(r)) for kind in ("movies", "tv", "music")
                     for r in self.cfg["library"].get(kind, [])]
            offline = {r for r in roots if is_offline(r)}
            self.scan_movies()
            self.scan_tv()
            self.scan_music()
            # Forget files that disappeared from disk, but not those on a drive that
            # isn't connected: their watch progress and genres can't be recovered.
            offline |= {r for r in roots if is_offline(r)}
            away = tuple(os.path.join(r, "") for r in (*offline, *self.failed))
            gone = self.db.q("SELECT id, path, parent_id FROM items WHERE seen_scan<>?", (self.stamp,))
            keep = [r for r in gone if r["path"] in self.failed or r["path"].startswith(away)]
            kept = {r["id"] for r in keep} | {r["parent_id"] for r in keep}   # and their shows
            for r in gone:
                if r["id"] in kept:
                    self.db.x("UPDATE items SET away=1 WHERE id=?", (r["id"],))
                    continue
                self.db.x("DELETE FROM items WHERE id=?", (r["id"],))
                self.db.x("DELETE FROM genres WHERE item_id=?", (r["id"],))
                self.db.x("DELETE FROM progress WHERE item_id=?", (r["id"],))
            if keep:
                print(f"  kept {len(keep)} items that can't be read right now. If a folder is gone "
                      "for good, remove it from burrow.json.")
            dedupe(self.db)
            self.last = time.time()
        finally:
            self.running = False
        if self.on_done:
            self.on_done()

    def scan_movies(self):
        for root in self.roots("movies"):
            self.each(self.media_files(root, VIDEO_EXT), self.add_movie, root)

    def add_movie(self, f: Path, root: Path):
        title, year = clean_title(f.stem)
        if not year:
            title, year = self.title_from_folder(f, root, title)
        nfo = {}
        extra = any(EXTRA_RE.fullmatch(n) for n in (clean_title(f.stem)[0],
                                                    *f.relative_to(root).parts[:-1]))
        for cand in (f.with_suffix(".nfo"), f.parent / "movie.nfo"):
            if cand.name == "movie.nfo" and extra:   # that one is about the film itself
                continue
            if cand.is_file():
                nfo = read_nfo(cand)
                break
        iid = self.upsert(
            kind="movie", title=nfo.get("title", title),
            year=int(nfo["year"]) if str(nfo.get("year", "")).isdigit() else year,
            path=str(f), poster=find_image(f.parent, f.stem),
            overview=nfo.get("plot"), **self.file_fields(f, self.media_for(f)))
        self.set_auto_genres(iid, nfo.get("genres", []) + folder_genres(f, root))

    def title_from_folder(self, f: Path, root: Path, title: str) -> tuple[str, int | None]:
        """Use the folder's name for "Movie (2001)/movie.mkv", trailers and "Movie/CD1.avi"."""
        part = lambda name: bool(EXTRA_RE.fullmatch(name) or DISC_RE.fullmatch(name))
        folder, extra = f.parent, bool(EXTRA_RE.fullmatch(title))
        while folder != root and part(folder.name):
            extra = extra or bool(EXTRA_RE.fullmatch(folder.name))
            folder = folder.parent
        if folder == root or folder.name.lower() in KNOWN_GENRES:
            return title, None
        ft, fy = clean_title(folder.name)
        if extra:
            return f"{ft} - {title}", fy
        name = norm_key(DISC_RE.sub("", title))   # "Heat CD1" -> "heat", "CD1" -> ""
        if name in ("", "movie", "film", "video") or (fy and name == norm_key(ft)):
            return ft, fy
        if not fy:
            return title, None
        # Several films in one folder, e.g. a trilogy: they keep their own names
        films = [n for n in os.listdir(f.parent) if Path(n).suffix.lower() in VIDEO_EXT
                 and not n.startswith(".") and not part(clean_title(Path(n).stem)[0])]
        return (title, None) if len(films) > 1 else (ft, fy)

    def scan_tv(self):
        for root in self.roots("tv"):
            for show_dir in self.folders(root):
                genre_from_parent = []
                shows = [show_dir]
                # Allow TV/Comedy/Show Name/... layout
                if show_dir.name.lower() in KNOWN_GENRES:
                    genre_from_parent = [show_dir.name.title()]
                    shows = self.folders(show_dir)
                self.each(shows, self.scan_show, genre_from_parent)
        # Files without a number go after the numbered ones in their season, so an
        # extra can never take the place of a real episode.
        for show in (x for same in self.show_keys.values() for x in same):
            for f in show["unnumbered"]:
                sm = re.search(r"season\s*(\d+)", str(f.parent), re.I)
                s = int(sm.group(1)) if sm else 1
                show["last"][s] = show["last"].get(s, 0) + 1
                self.each([f], self.add_episode, show["id"], s, show["last"][s],
                          clean_title(f.stem)[0])

    def scan_show(self, sd: Path, extra_genres):
        eps = list(self.media_files(sd, VIDEO_EXT))
        if not eps:
            return
        title, year = clean_title(sd.name)
        nfo = read_nfo(sd / "tvshow.nfo") if (sd / "tvshow.nfo").is_file() else {}
        title = nfo.get("title", title)
        # Same show in a second folder (e.g. "Show" and "Show (2019)"): merge its episodes
        # into the first one instead of listing it twice. Two different years are a remake.
        same = self.show_keys.setdefault(norm_key(title), [])
        match = next((x for x in same if not year or not x["year"] or x["year"] == year), None)
        if match:
            match["year"] = match["year"] or year
        else:
            show_id = self.upsert(kind="show", title=title, year=year,
                                  path=str(sd), poster=find_image(sd),
                                  overview=nfo.get("plot"))
            match = {"id": show_id, "year": year, "last": {}, "unnumbered": []}
            same.append(match)
            self.set_auto_genres(show_id, nfo.get("genres", []) + extra_genres)
        for f in sorted(eps):
            m = EP_RE.search(f.stem)
            if not m:
                match["unnumbered"].append(f)
                continue
            s, e = (int(m.group(1)), int(m.group(2))) if m.group(1) \
                else (int(m.group(3)), int(m.group(4)))
            title = clean_title(f.stem[m.end():])[0]
            match["last"][s] = max(e, match["last"].get(s, 0))
            self.each([f], self.add_episode, match["id"], s, e,
                      title if title != "Untitled" else f"Episode {e}")

    def add_episode(self, f: Path, show_id: int, s: int, e: int, title: str):
        self.upsert(kind="episode", title=title, path=str(f), parent_id=show_id,
                    season=s, episode=e, sort=f"{s:04d}{e:04d}",
                    **self.file_fields(f, self.media_for(f)))

    def scan_music(self):
        for root in self.roots("music"):
            self.each(self.media_files(root, AUDIO_EXT), self.add_track, root)

    def add_track(self, f: Path, root: Path):
        rel = f.relative_to(root).parts
        genre = [p for p in rel[:-1] if p.lower() in KNOWN_GENRES]
        parts = [p for p in rel[:-1] if p.lower() not in KNOWN_GENRES]
        artist = parts[0] if len(parts) >= 1 else "Unknown Artist"
        album = parts[1] if len(parts) >= 2 else "Singles"
        m = TRACK_RE.match(f.stem)
        no, name = (int(m.group(1)), m.group(2)) if m else (None, f.stem)
        name = re.sub(r"[._]+", " ", name).strip()
        info = self.media_for(f)
        # Tags inside the file beat folder names
        tags = info.get("tags", {})
        artist = tags.get("album_artist") or tags.get("artist") or artist
        album = tags.get("album") or album
        name = tags.get("title") or name
        tn = re.match(r"\d+", tags.get("track", ""))
        no = int(tn.group()) if tn else no
        if tags.get("genre"):
            genre += [g.strip() for g in re.split(r"[;/,]", tags["genre"]) if g.strip()]
        iid = self.upsert(kind="track", title=name, path=str(f), artist=artist,
                          album=album, track_no=no, poster=find_image(f.parent),
                          sort=f"{artist.lower()}|{album.lower()}|{no or 0:04d}",
                          **self.file_fields(f, info))
        self.set_auto_genres(iid, [g.title() if g.islower() else g for g in genre])


# --------------------------------------------------------------------------
# Duplicates: the same movie / episode / song more than once. The best copy
# (highest resolution, then HDR, then most audio channels, then biggest file)
# stays in the library; the others are hidden. Files are never deleted.
# --------------------------------------------------------------------------
def disc_no(r: dict) -> int | None:
    """2 for "Heat (1995) CD2.avi": the other half of a film, not another copy."""
    m = DISC_RE.search(Path(r["path"]).stem)
    if m and norm_key("".join(m.groups())) not in norm_key(r["title"]):   # not "Dune Part 2"
        return int(m.group(2))
    return disc_folder(r)


def disc_folder(r: dict) -> int | None:
    """2 for Album/CD2/01 - Intro.mp3"""
    m = DISC_RE.fullmatch(Path(r["path"]).parent.name)
    return int(m.group(2)) if m else None


def dedupe(db: DB):
    rows = db.q("""SELECT id, path, away, track_no, kind, title, year, parent_id, season, episode, artist,
                          album, ext_id, quality, size FROM items
                   WHERE kind IN ('movie','episode','track')""")
    groups: dict[tuple, list] = {}
    years_for_title: dict[str, set] = {}
    for r in rows:
        if r["kind"] == "movie" and not r["ext_id"] and r["year"]:
            years_for_title.setdefault(norm_key(r["title"]), set()).add(r["year"])
    for r in rows:
        if r["kind"] == "movie":
            if r["ext_id"]:
                key = ("id", r["ext_id"], disc_no(r))
            else:
                t = norm_key(r["title"])
                y = r["year"]
                if not y and len(years_for_title.get(t, ())) == 1:
                    y = next(iter(years_for_title[t]))   # "Inception" == "Inception (2010)"
                key = ("m", t, y, disc_no(r))
        elif r["kind"] == "episode":
            key = ("e", r["parent_id"], r["season"], r["episode"])
        else:
            key = ("t", norm_key(r["artist"]), norm_key(r["album"]), norm_key(r["title"]),
                   disc_folder(r))
        groups.setdefault(key, []).append(r)
    # ext_id groups and title groups can describe the same film: fold them together
    by_title = {}
    for key, members in list(groups.items()):
        if key[0] == "id":
            for m in members:
                by_title[(norm_key(m["title"]), m["year"], key[2])] = key
    for key in list(groups):
        if key[0] == "m" and key[1:] in by_title:
            groups[by_title[key[1:]]] += groups.pop(key)
        elif key[0] == "t":   # one album can have two songs with the same name
            numbers = sorted({t["track_no"] for t in groups[key] if t["track_no"]})
            if len(numbers) > 1:
                for t in groups.pop(key):
                    groups.setdefault(key + (t["track_no"] or numbers[0],), []).append(t)

    hide = {}
    for members in groups.values():
        if len(members) < 2:
            continue
        # A copy on a disconnected drive must not hide one you can play
        best = max(members, key=lambda m: (not m["away"], m["quality"] or 0, m["size"] or 0, -m["id"]))
        for m in members:
            if m is not best:
                hide[m["id"]] = best["id"]
    with db.lock:
        db.conn.execute("UPDATE items SET dup_of=NULL")
        db.conn.executemany("UPDATE items SET dup_of=? WHERE id=?",
                            [(keep, iid) for iid, keep in hide.items()])
        db.conn.commit()


# --------------------------------------------------------------------------
# Online info (covers, descriptions, genres, ratings) - runs in the background
# --------------------------------------------------------------------------
class MetaWorker:
    def __init__(self, db: DB, cfg: dict, cache: Path):
        self.db, self.cfg, self.cache = db, cfg, cache
        self.lookup = metadata.Lookup(cfg.get("online_info_contact", ""))
        self.busy = threading.Lock()
        self.pending = 0
        self.again = False

    def enabled(self):
        return bool(self.cfg.get("online_info", True))

    def kick(self):
        if not self.enabled():
            return
        if self.busy.locked():
            self.again = True
            return
        threading.Thread(target=self.run, daemon=True).start()

    def todo(self):
        return self.db.q("""SELECT id, kind, title, year FROM items
                            WHERE kind IN ('movie','show') AND dup_of IS NULL
                              AND meta_status IS NULL ORDER BY added DESC""")

    def albums_todo(self):
        return self.db.q("""SELECT artist, album, MIN(id) id FROM items
                            WHERE kind='track' AND meta_status IS NULL
                            GROUP BY artist, album""")

    def count_pending(self):
        if not self.enabled():
            return 0
        return len(self.todo()) + len(self.albums_todo())

    def save(self, ids, meta, status, looked_up=None):
        """looked_up: the (title, year) that was searched for; skipped if a scan changed it since."""
        art = None
        if meta and meta.get("image"):
            dest = self.cache / f"{meta['ext_id'].replace(':', '-')}.jpg"
            if dest.exists() or self.lookup.download(meta["image"], dest):
                art = str(dest)
        for iid in ids:
            if looked_up and not self.db.q("SELECT 1 FROM items WHERE id=? AND title IS ? AND year IS ?",
                                           (iid, *looked_up)):
                continue
            self.db.x("UPDATE items SET meta=?, art=?, ext_id=?, meta_status=? WHERE id=?",
                      (json.dumps(meta) if meta else None, art,
                       meta.get("ext_id") if meta else None, status, iid))
            self.db.x("DELETE FROM genres WHERE item_id=? AND manual=2", (iid,))
            for g in (meta or {}).get("genres", []):
                add_genre(self.db, iid, g, 2)

    def run(self):
        with self.busy:
            while True:
                self.again = False
                for r in self.todo():
                    try:
                        meta = (self.lookup.movie if r["kind"] == "movie"
                                else self.lookup.show)(r["title"], r["year"])
                        self.save([r["id"]], meta, "ok" if meta else "notfound",
                                  (r["title"], r["year"]))
                    except Exception as e:   # network down etc.: try again next scan
                        print(f"  info lookup failed for {r['title']!r}: {e}")
                        continue   # leave it for next time
                for a in self.albums_todo():
                    ids = [x["id"] for x in self.db.q(
                        "SELECT id FROM items WHERE kind='track' AND artist IS ? AND album IS ?",
                        (a["artist"], a["album"]))]
                    try:
                        meta = self.lookup.album(a["artist"], a["album"])
                        self.save(ids, meta, "ok" if meta else "notfound")
                    except Exception as e:
                        print(f"  info lookup failed for {a['album']!r}: {e}")
                        continue
                dedupe(self.db)   # matching can reveal more duplicates
                if not self.again:
                    break


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------
class App:
    def __init__(self, cfg):
        self.cfg = cfg
        db_path = Path(cfg["database"])
        if not db_path.is_absolute():
            db_path = APP_DIR / db_path
        self.db = DB(db_path)
        self.meta = MetaWorker(self.db, cfg, db_path.parent / "covers")
        self.scanner = Scanner(self.db, cfg, on_done=self.meta.kick)
        self.secret = secrets.token_bytes(32)  # session cookies die on restart

    def token(self):
        return hmac.new(self.secret, b"ok", hashlib.sha256).hexdigest()


def item_out(app: App, r: dict) -> dict:
    r = dict(r)
    r["file"] = os.path.basename(r.pop("path", "") or "")
    for k in ("seen_scan", "mtime", "quality", "ext_id", "genres_set", "away"):
        r.pop(k, None)
    r["media"] = json.loads(r["media"]) if r.get("media") else {}
    r["media"].pop("tags", None)
    meta = json.loads(r.pop("meta") or "null") or {}
    meta.pop("episodes", None)
    r["info"] = meta
    if meta:
        r["overview"] = r.get("overview") or meta.get("overview")
        r["year"] = r.get("year") or meta.get("year")
        if r["kind"] in ("movie", "show") and meta.get("title"):
            r["title"] = meta["title"]
    r["has_poster"] = bool(r.pop("poster", None) or r.pop("art", None))
    r.pop("art", None)
    r["genres"] = [g["genre"] for g in app.db.q(
        "SELECT genre FROM genres WHERE item_id=? ORDER BY genre", (r["id"],))]
    p = app.db.q("SELECT position, duration FROM progress WHERE item_id=?", (r["id"],))
    r["progress"] = p[0] if p else None
    return r


class Handler(BaseHTTPRequestHandler):
    app: App = None  # set at startup
    server_version = "Burrow"
    sys_version = ""

    def log_message(self, fmt, *args):  # keep the console quiet
        pass

    # ---------- helpers ----------
    def send_json(self, data, status=200, cors=False):
        body = json.dumps(data).encode()
        self.send_response(status)
        if cors:  # lets the TV apps check the server address before connecting
            self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def body_json(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if not 0 < n <= 1_000_000:
                return {}
            data = json.loads(self.rfile.read(n))
        except (ValueError, RecursionError):   # bad length, bad UTF-8 or bad JSON
            return {}
        return data if isinstance(data, dict) else {}

    def authed(self) -> bool:
        if not self.app.cfg.get("password"):
            return True
        cookie = self.headers.get("Cookie", "")
        m = re.search(r"burrow=([0-9a-f]+)", cookie)
        return bool(m) and hmac.compare_digest(m.group(1), self.app.token())

    def from_other_site(self) -> bool:
        """Browsers say where a request comes from: other websites can't press our buttons."""
        site = self.headers.get("Sec-Fetch-Site")
        if site:
            return site in ("cross-site", "same-site")
        # Not sent over plain http to another device; compare the addresses instead
        origin = self.headers.get("Origin")
        return bool(origin) and origin.partition("://")[2] != self.headers.get("Host")

    def security_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        # The UI is fully self-contained: block all outside resources.
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; img-src 'self' data:; media-src 'self'; "
                         "style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'")

    def end_headers(self):
        self.security_headers()
        super().end_headers()

    # ---------- routing ----------
    def do_GET(self):
        try:
            url = urlparse(self.path)
        except ValueError:
            return self.send_error(400)
        path, qs = url.path, parse_qs(url.query)
        if path.startswith("/api/"):
            if path == "/api/status":
                return self.send_json({"app": "burrow", "auth": self.authed(),
                                       "needs_password": bool(self.app.cfg.get("password"))},
                                      cors=True)
            if not self.authed():
                return self.send_json({"error": "login required"}, 401)
            return self.api_get(path, qs)
        if path.startswith("/media/") or path.startswith("/poster/"):
            if not self.authed():
                return self.send_error(401)
            return self.serve_item_file(path)
        return self.serve_static(path)

    def do_POST(self):
        try:
            path = urlparse(self.path).path
        except ValueError:
            return self.send_error(400)
        if self.from_other_site():
            return self.send_json({"error": "not allowed from another site"}, 403)
        if path == "/api/login":
            pw = str(self.body_json().get("password", ""))
            if hmac.compare_digest(pw.encode("utf-8", "replace"), str(self.app.cfg.get("password")).encode()):
                body = b'{"ok":true}'
                self.send_response(200)
                self.send_header("Set-Cookie",
                                 f"burrow={self.app.token()}; HttpOnly; SameSite=Strict; Path=/")
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            time.sleep(1)  # slow down guessing
            return self.send_json({"error": "wrong password"}, 403)
        if not self.authed():
            return self.send_json({"error": "login required"}, 401)
        data = self.body_json()
        db = self.app.db

        if path == "/api/scan":
            threading.Thread(target=self.app.scanner.scan, daemon=True).start()
            return self.send_json({"ok": True})

        m = re.fullmatch(r"/api/items/(\d{1,18})/progress", path)
        if m:
            try:
                position, duration = float(data["position"]), float(data["duration"])
            except (KeyError, TypeError, ValueError, OverflowError):
                position = duration = math.nan
            if not (math.isfinite(position) and math.isfinite(duration)):
                return self.send_json({"error": "position and duration must be numbers"}, 400)
            db.x("INSERT OR REPLACE INTO progress VALUES (?,?,?,?)",
                 (int(m.group(1)), position, duration, time.time()))
            return self.send_json({"ok": True})

        m = re.fullmatch(r"/api/items/(\d{1,18})/(refresh|clearinfo)", path)
        if m:
            iid, action = int(m.group(1)), m.group(2)
            rows = db.q("SELECT kind, artist, album FROM items WHERE id=?", (iid,))
            if not rows:
                return self.send_json({"error": "not found"}, 404)
            ids = [iid]
            if rows[0]["kind"] == "track":   # info is per album
                ids = [x["id"] for x in db.q(
                    "SELECT id FROM items WHERE kind='track' AND artist IS ? AND album IS ?",
                    (rows[0]["artist"], rows[0]["album"]))]
            status = None if action == "refresh" else "off"
            for i in ids:
                db.x("""UPDATE items SET meta=NULL, art=NULL, ext_id=NULL, meta_status=?
                        WHERE id=?""", (status, i))
                db.x("DELETE FROM genres WHERE item_id=? AND manual=2", (i,))
            dedupe(db)
            self.app.meta.kick()
            return self.send_json({"ok": True})

        m = re.fullmatch(r"/api/items/(\d{1,18})/genres", path)
        if m:
            iid = int(m.group(1))
            if not isinstance(data.get("genres"), list):
                return self.send_json({"error": "genres must be a list"}, 400)
            names = [str(g).encode("utf-8", "ignore").decode() for g in data["genres"]]
            genres = {norm_genre(g)[:40] for g in names if g.strip()}
            db.x("UPDATE items SET genres_set=1 WHERE id=?", (iid,))
            db.x("DELETE FROM genres WHERE item_id=?", (iid,))
            for g in genres:   # the user's list replaces scanned + looked-up genres
                db.x("INSERT INTO genres (item_id, genre, manual) VALUES (?,?,1)", (iid, g))
            return self.send_json({"ok": True, "genres": sorted(genres)})

        return self.send_json({"error": "not found"}, 404)

    # ---------- API ----------
    def api_get(self, path, qs):
        db = self.app.db
        one = lambda k, d=None: (qs.get(k) or [d])[0]

        if path == "/api/library":
            kind = one("kind", "movie")
            genre = one("genre")
            search = one("q")
            sql = "SELECT i.* FROM items i"
            args = []
            where = ["i.kind=?", "i.dup_of IS NULL"]
            args.append(kind)
            if genre:
                sql += " JOIN genres g ON g.item_id=i.id"
                where.append("g.genre=?")
                args.append(genre)
            if search:
                where.append("(i.title LIKE ? OR i.artist LIKE ? OR i.album LIKE ?)")
                args += [f"%{search}%"] * 3
            sql += " WHERE " + " AND ".join(where) + " ORDER BY i.sort"
            return self.send_json([item_out(self.app, r) for r in db.q(sql, args)])

        if path == "/api/genres":
            rows = db.q("""SELECT g.genre, i.kind, COUNT(*) n FROM genres g
                           JOIN items i ON i.id=g.item_id
                           WHERE i.kind IN ('movie','show','track') AND i.dup_of IS NULL
                           GROUP BY g.genre, i.kind ORDER BY g.genre""")
            out = {}
            for r in rows:
                out.setdefault(r["genre"], {"genre": r["genre"], "movie": 0, "show": 0, "track": 0})
                out[r["genre"]][r["kind"]] = r["n"]
            return self.send_json(list(out.values()))

        if path == "/api/home":
            cont = db.q("""SELECT i.* FROM progress p JOIN items i ON i.id=p.item_id
                           WHERE p.position > 30 AND p.position < p.duration - 60
                             AND i.dup_of IS NULL
                           ORDER BY p.updated DESC LIMIT 12""")
            recent = db.q("""SELECT * FROM items WHERE kind IN ('movie','show')
                             AND dup_of IS NULL ORDER BY added DESC LIMIT 18""")
            counts = {r["kind"]: r["n"] for r in db.q(
                "SELECT kind, COUNT(*) n FROM items WHERE dup_of IS NULL GROUP BY kind")}
            dups = db.q("SELECT COUNT(*) n FROM items WHERE dup_of IS NOT NULL")[0]["n"]
            out = lambda rows: [item_out(self.app, r) for r in rows]
            for c in (cont_out := out(cont)):
                if c["kind"] == "episode":
                    show = db.q("SELECT title FROM items WHERE id=?", (c["parent_id"],))
                    c["show_title"] = show[0]["title"] if show else ""
            return self.send_json({"continue": cont_out, "recent": out(recent),
                                   "counts": counts, "duplicates": dups,
                                   "info_pending": self.app.meta.count_pending(),
                                   "scanning": self.app.scanner.running,
                                   "last_scan": self.app.scanner.last})

        m = re.fullmatch(r"/api/items/(\d{1,18})", path)
        if m:
            rows = db.q("SELECT * FROM items WHERE id=?", (int(m.group(1)),))
            if not rows:
                return self.send_json({"error": "not found"}, 404)
            item = item_out(self.app, rows[0])
            if item["kind"] == "show":
                eps_meta = (json.loads(rows[0]["meta"] or "null") or {}).get("episodes", {})
                item["episodes"] = []
                for e in db.q("""SELECT * FROM items WHERE parent_id=? AND dup_of IS NULL
                                 ORDER BY season, episode""", (item["id"],)):
                    e = item_out(self.app, e)
                    em = eps_meta.get(f"{e['season']}x{e['episode']}")
                    if em:   # real episode names and summaries from TVmaze
                        if em.get("title") and re.fullmatch(r"Episode \d+", e["title"]):
                            e["title"] = em["title"]
                        e["overview"] = e.get("overview") or em.get("overview")
                        e["aired"] = em.get("aired")
                    item["episodes"].append(e)
            return self.send_json(item)

        if path == "/api/duplicates":
            out = []
            for d in db.q("SELECT * FROM items WHERE dup_of IS NOT NULL ORDER BY dup_of"):
                keep = db.q("SELECT * FROM items WHERE id=?", (d["dup_of"],))
                if keep:
                    kept = item_out(self.app, keep[0])
                    if kept["kind"] == "episode":
                        show = db.q("SELECT title, meta FROM items WHERE id=?", (kept["parent_id"],))
                        if show:
                            kept["show_title"] = (json.loads(show[0]["meta"] or "null") or {}).get("title") \
                                or show[0]["title"]
                    out.append({"hidden": item_out(self.app, d), "kept": kept,
                                "hidden_path": d["path"], "kept_path": keep[0]["path"]})
            return self.send_json(out)

        return self.send_json({"error": "not found"}, 404)

    # ---------- files ----------
    def serve_item_file(self, path):
        m = re.fullmatch(r"/(media|poster)/(\d{1,18})", path)
        if not m:
            return self.send_error(404)
        rows = self.app.db.q("SELECT path, poster, art, kind FROM items WHERE id=?", (int(m.group(2)),))
        if not rows:
            return self.send_error(404)
        # Only paths recorded by the scanner can ever be served.
        fpath = rows[0]["path"] if m.group(1) == "media" \
            else (rows[0]["poster"] or rows[0]["art"])   # your own poster wins
        if not fpath or not os.path.isfile(fpath):
            return self.send_error(404)
        self.send_file(fpath, cache=m.group(1) == "poster")

    def serve_static(self, path):
        if path in ("", "/"):
            path = "/index.html"
        target = STATIC_DIR / "index.html"
        try:
            wanted = (STATIC_DIR / path.lstrip("/")).resolve()
            if STATIC_DIR in wanted.parents and wanted.is_file():
                target = wanted
        except (OSError, ValueError):   # not a possible file name
            pass
        self.send_file(str(target))

    def send_file(self, fpath, cache=False):
        size = os.path.getsize(fpath)
        ctype = mimetypes.guess_type(fpath)[0] or "application/octet-stream"
        if fpath.lower().endswith(".mkv"):
            ctype = "video/webm"  # lets Chromium-based browsers try to play it
        start, end = 0, size - 1
        # no file is longer than 18 digits, and Python refuses to convert huge numbers
        rng = re.sub(r"\d{19,}", "9" * 18, self.headers.get("Range") or "")
        status = HTTPStatus.OK
        if rng:
            m = re.match(r"bytes=(\d*)-(\d*)", rng)
            # "5-2" and "-" are not valid ranges: send the whole file, as the standard says
            if m and (m.group(1) or m.group(2)) \
                    and not (m.group(1) and m.group(2) and int(m.group(2)) < int(m.group(1))):
                if m.group(1):
                    start = int(m.group(1))
                    if m.group(2):
                        end = min(int(m.group(2)), size - 1)
                elif m.group(2):
                    start = max(0, size - int(m.group(2)))
                if start >= size:
                    self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.end_headers()
                    return
                status = HTTPStatus.PARTIAL_CONTENT
        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if status == HTTPStatus.PARTIAL_CONTENT:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Cache-Control", "max-age=86400" if cache else "no-cache")
        self.end_headers()
        try:
            with open(fpath, "rb") as fh:
                fh.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = fh.read(min(256 * 1024, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass  # viewer seeked or closed the tab


def main():
    cfg = load_config()
    app = App(cfg)
    Handler.app = app
    def first_scan():
        app.scanner.scan()
        counts = app.db.q("SELECT kind, COUNT(*) n FROM items WHERE dup_of IS NULL GROUP BY kind")
        dups = app.db.q("SELECT COUNT(*) n FROM items WHERE dup_of IS NOT NULL")[0]["n"]
        print("Library: " + (", ".join(f"{c['n']} {c['kind']}s" for c in counts) or "nothing found yet")
              + (f" ({dups} duplicate files hidden)" if dups else ""))
    print("Scanning your library in the background...")
    threading.Thread(target=first_scan, daemon=True).start()
    host, port = cfg["host"], int(cfg["port"])
    if host not in ("127.0.0.1", "localhost") and not cfg.get("password"):
        print("WARNING: other devices can reach Burrow and no password is set.")
    srv = ThreadingHTTPServer((host, port), Handler)
    print(f"Burrow is running at http://{'127.0.0.1' if host == '0.0.0.0' else host}:{port}")
    print("Press Ctrl+C to stop.")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nBye!")


if __name__ == "__main__":
    sys.exit(main())
