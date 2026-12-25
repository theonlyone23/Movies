"""Run with:  python3 -m unittest discover tests"""
import http.client
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "burrow"))

import mediainfo  # noqa: E402
import server  # noqa: E402


class LibraryCase(unittest.TestCase):
    """A throwaway library: no ffprobe, no network."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        patcher = mock.patch.object(mediainfo, "FFPROBE", None)
        patcher.start()
        self.addCleanup(patcher.stop)
        for kind in ("movies", "tv", "music"):
            (self.dir / kind).mkdir()
        self.app = server.App({
            "password": "", "online_info": False, "database": str(self.dir / "test.db"),
            "library": {k: [str(self.dir / k)] for k in ("movies", "tv", "music")}})
        self.db = self.app.db
        self.addCleanup(self.db.conn.close)

    def add(self, path, size=10):
        p = self.dir / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x" * size)
        return p

    def scan(self):
        self.app.scanner.scan()

    def shown(self, kind):
        return self.db.q("SELECT * FROM items WHERE kind=? AND dup_of IS NULL ORDER BY path", (kind,))

    def titles(self, kind):
        return [r["title"] for r in self.shown(kind)]


class ScanTest(LibraryCase):
    def test_missing_or_empty_drive_keeps_history(self):
        for gone in ("missing", "empty"):
            with self.subTest(gone):
                self.add("movies/Heat (1995).mkv")
                self.scan()
                iid = self.shown("movie")[0]["id"]
                self.db.x("INSERT OR REPLACE INTO progress VALUES (?,?,?,?)", (iid, 600, 6000, 1))
                shutil.rmtree(self.dir / "movies")
                if gone == "empty":
                    (self.dir / "movies").mkdir()
                self.scan()
                self.assertEqual(len(self.db.q("SELECT * FROM progress WHERE item_id=?", (iid,))), 1)
                (self.dir / "movies").mkdir(exist_ok=True)

    def test_deleted_file_is_forgotten(self):
        f = self.add("movies/Heat (1995).mkv")
        self.add("movies/Ronin (1998).mkv")
        self.scan()
        f.unlink()
        self.scan()
        self.assertEqual(self.titles("movie"), ["Ronin"])

    def test_folder_removed_from_config_is_forgotten(self):
        self.add("movies/Heat (1995).mkv")
        self.scan()
        self.app.cfg["library"]["movies"] = []
        self.scan()
        self.assertEqual(self.titles("movie"), [])

    def test_copy_on_missing_drive_does_not_hide_available_one(self):
        self.app.cfg["library"]["movies"].append(str(self.dir / "usb"))
        self.add("movies/Heat (1995) 720p.mkv")
        self.add("usb/Heat (1995) 2160p.mkv")
        self.scan()
        self.assertIn("usb", self.shown("movie")[0]["path"])
        shutil.rmtree(self.dir / "usb")
        self.scan()
        self.assertEqual([Path(r["path"]).parent.name for r in self.shown("movie")], ["movies"])

    def test_one_bad_file_does_not_stop_the_scan(self):
        os.symlink(self.dir / "nowhere.mkv", self.dir / "movies" / "Broken (2000).mkv")
        (self.dir / "movies" / "Folder (2001).mkv").mkdir()
        try:
            self.add("movies/" + os.fsdecode(b"Caf\xe9 (2002).mkv"))
        except OSError:
            pass   # this file system only allows valid names
        self.add("movies/Heat (1995).mkv")
        nfo = self.add("movies/Ronin (1998).mkv").with_suffix(".nfo")
        nfo.write_bytes(b"<?xml version='1.0' encoding='nonsense'?><movie/>")
        self.add("music/Artist/Album/01 - Song.mp3")
        self.scan()
        self.assertEqual(self.titles("movie"), ["Heat", "Ronin"])
        self.assertEqual(self.titles("track"), ["Song"])

    def test_year_in_title(self):
        for name, want in {
            "Blade Runner 2049 (2017)": ("Blade Runner 2049", 2017),
            "Blade.Runner.2049.2017.1080p.BluRay": ("Blade Runner 2049", 2017),
            "Blade Runner 2049": ("Blade Runner 2049", None),
            "Wonder Woman 1984 (2020)": ("Wonder Woman 1984", 2020),
            "2001 A Space Odyssey (1968)": ("2001 A Space Odyssey", 1968),
            "1917 (2019)": ("1917", 2019),
            "Heat (1995) Restored 2015": ("Heat", 1995),
            "The.Matrix.1999.1080p": ("The Matrix", 1999),
            "Heat": ("Heat", None),
            "Breaking Bad 2008-2013": ("Breaking Bad", 2008),
            "(2019) Parasite": ("Parasite", 2019),
        }.items():
            with self.subTest(name):
                self.assertEqual(server.clean_title(name), want)

    def test_unreadable_files_keep_their_history(self):
        self.add("movies/Heat (1995).mkv")
        self.add("tv/Show/S01E01.mkv")
        self.scan()
        with mock.patch.object(self.app.scanner, "media_for", side_effect=OSError("I/O error")):
            self.scan()
        self.assertEqual(len(self.shown("movie") + self.shown("show") + self.shown("episode")), 3)

    def test_link_to_a_missing_drive_keeps_its_history(self):
        target = self.add("usb/Heat.mkv")
        os.symlink(target, self.dir / "movies" / "Heat (1995).mkv")
        self.add("movies/Ronin (1998).mkv")
        self.scan()
        target.unlink()
        self.scan()
        self.assertEqual(self.titles("movie"), ["Heat", "Ronin"])

    def test_show_on_a_missing_drive_keeps_its_history(self):
        for link in ("Linked", "Files/S01E01.mkv"):   # the whole show, or just its episodes
            target = self.add(f"usb/{link}/S01E01.mkv" if link == "Linked" else "usb/one.mkv")
            (self.dir / "tv" / link).parent.mkdir(exist_ok=True)
            os.symlink(target.parent if link == "Linked" else target, self.dir / "tv" / link)
        self.add("tv/Other/S01E01.mkv")
        self.scan()
        before = [r["id"] for r in self.shown("show") + self.shown("episode")]
        self.assertEqual(len(before), 6)
        (self.dir / "usb").rename(self.dir / "unplugged")
        self.scan()
        self.assertEqual([r["id"] for r in self.shown("show") + self.shown("episode")], before)

    def test_unreadable_folder_keeps_its_history(self):
        self.add("movies/Ronin (1998)/Ronin.mkv")
        self.add("movies/Heat (1995).mkv")
        self.add("tv/Comedy/Show/S01E01.mkv")
        self.scan()
        real = os.scandir

        def scandir(path="."):
            if Path(path).name in ("Ronin (1998)", "Comedy"):
                raise PermissionError(13, "Permission denied", str(path))
            return real(path)
        with mock.patch.object(os, "scandir", scandir), \
                mock.patch.object(os, "listdir", lambda p: [e.name for e in scandir(p)]):
            self.scan()
        self.assertEqual(self.titles("movie"), ["Heat", "Ronin"])
        self.assertEqual(self.titles("show"), ["Show"])

    def test_corrected_title_is_looked_up_again(self):
        self.add("movies/Blade Runner 2049 (2017).mkv")
        self.scan()
        old = "UPDATE items SET title='Blade Runner', year=2049, meta='{}', ext_id='x:1', meta_status=?"
        for status, want in (("ok", None), ("off", "off")):
            self.db.x(old, (status,))
            self.scan()
            self.assertEqual(self.shown("movie")[0]["meta_status"], want)
        self.db.x("UPDATE items SET meta_status='ok'")
        self.scan()
        self.assertEqual(self.shown("movie")[0]["meta_status"], "ok")

    def test_late_answer_for_an_old_title_is_dropped(self):
        self.add("movies/Heat (1995).mkv")
        self.scan()
        iid = self.shown("movie")[0]["id"]
        self.app.meta.save([iid], {"ext_id": "x:1", "genres": ["Comedy"]}, "ok", ("Old name", 1995))
        self.assertIsNone(self.shown("movie")[0]["ext_id"])
        self.assertEqual(self.db.q("SELECT * FROM genres"), [])
        self.app.meta.save([iid], {"ext_id": "x:2", "genres": ["Crime"]}, "ok", ("Heat", 1995))
        self.assertEqual(self.shown("movie")[0]["ext_id"], "x:2")

    def test_new_ffprobe_updates_old_info(self):
        self.add("movies/Heat (1995).mkv")
        self.scan()
        found = {"probed": True, "resolution": "4K"}
        with mock.patch.object(mediainfo, "FFPROBE", "ffprobe"), \
                mock.patch.object(mediainfo, "probe", return_value=dict(found)) as probe:
            self.scan()
            self.scan()
        self.assertEqual(json.loads(self.shown("movie")[0]["media"])["resolution"], "4K")
        self.assertEqual(probe.call_count, 1)

    def test_name_clues_are_read_again(self):
        self.add("movies/Heat.1995.DDP5.1.mkv")
        self.scan()
        self.db.x("UPDATE items SET media='{}'")
        self.scan()
        self.assertIn("5.1", self.shown("movie")[0]["media"])

    def test_surround_after_codec_name(self):
        self.assertEqual(mediainfo.from_name("Heat.DDP5.1.mkv").get("audio_layout"), "5.1")
        self.assertEqual(mediainfo.from_name("Heat.DD5.1.mkv").get("audio_codec"), "Dolby Digital")
        self.assertEqual(mediainfo.from_name("Heat.DDP5.1.mkv").get("audio_codec"), "Dolby Digital+")
        self.assertNotIn("audio_layout", mediainfo.from_name("Show 15.1.mkv"))


class TVTest(LibraryCase):
    def test_extras_do_not_hide_real_episodes(self):
        self.add("tv/Show/Season 1/Behind the scenes.mkv", size=99)
        self.add("tv/Show/Season 1/Show S01E01.mkv")
        self.add("tv/Show/Season 1/Show S01E02.mkv")
        self.scan()
        self.assertEqual(sorted((r["season"], r["episode"]) for r in self.shown("episode")),
                         [(1, 1), (1, 2), (1, 3)])
        self.assertEqual([r["episode"] for r in self.shown("episode")
                          if r["title"] == "Behind the scenes"], [3])

    def test_extras_in_a_second_folder_do_not_hide_episodes(self):
        self.add("tv/Show/Season 1/Behind the scenes.mkv", size=99)
        self.add("tv/Show (2019)/Season 1/Show S01E01.mkv")
        self.scan()
        self.assertEqual(sorted((r["title"], r["episode"]) for r in self.shown("episode")),
                         [("Behind the scenes", 2), ("Episode 1", 1)])

    def test_unnumbered_episodes_count_per_season(self):
        for s in (1, 2):
            for name in ("a", "b"):
                self.add(f"tv/Show/Season {s}/{name}.mkv")
        self.scan()
        self.assertEqual([(r["season"], r["episode"]) for r in self.shown("episode")],
                         [(1, 1), (1, 2), (2, 1), (2, 2)])

    def test_picture_size_is_not_an_episode_number(self):
        self.add("tv/Show/Season 2/Pilot 1920x1080.mkv")
        self.scan()
        self.assertEqual([(r["season"], r["episode"]) for r in self.shown("episode")], [(2, 1)])

    def test_remake_is_a_separate_show(self):
        self.add("tv/Doctor Who (1963)/S01E01.mkv")
        self.add("tv/Doctor Who (2005)/S01E01.mkv")
        self.scan()
        self.assertEqual([r["year"] for r in self.shown("show")], [1963, 2005])
        self.assertEqual(len(self.shown("episode")), 2)

    def test_same_show_with_and_without_year_is_merged(self):
        self.add("tv/Show/S01E01.mkv")
        self.add("tv/Show (2019)/S01E02.mkv")
        self.scan()
        self.assertEqual(len(self.shown("show")), 1)
        self.assertEqual(len(self.shown("episode")), 2)


class DuplicateTest(LibraryCase):
    def test_non_latin_titles_are_not_duplicates(self):
        for t in ("千と千尋の神隠し", "もののけ姫", "Сталкер"):
            self.add(f"movies/{t} (2001).mkv")
            self.add(f"tv/{t}/S01E01.mkv")
        self.scan()
        self.assertEqual(len(self.shown("movie")), 3)
        self.assertEqual(len(self.shown("show")), 3)

    def test_accents_and_case_still_match(self):
        self.add("movies/Amélie (2001).mkv")
        self.add("movies/amelie (2001) 1080p.mkv")
        self.scan()
        self.assertEqual(len(self.shown("movie")), 1)

    def test_two_disc_film_shows_both_discs(self):
        self.add("movies/Heat (1995) CD1.avi")
        self.add("movies/Heat (1995) CD2.avi")
        self.scan()
        self.assertEqual(len(self.shown("movie")), 2)
        self.db.x("UPDATE items SET ext_id='wikidata:Q1'")
        server.dedupe(self.db)
        self.assertEqual(len(self.shown("movie")), 2)

    def test_files_that_share_a_film_folder(self):
        for path in ("Heat (1995)/Heat.mkv", "Heat (1995)/Trailer 1080p.mkv",
                     "Heat (1995)/Extras/Making of.mkv", "Ronin (1998)/Extras/Making of.mkv",
                     "Ronin (1998)/movie.mkv", "Alien/CD1.avi", "Alien/CD2.avi", "Brazil/CD1.avi",
                     "The Godfather Trilogy (1972-1990)/The Godfather.mkv",
                     "The Godfather Trilogy (1972-1990)/The Godfather Part II.mkv",
                     "Comedy/Bonus.mkv"):
            self.add("movies/" + path)
        self.scan()
        self.assertEqual(sorted(self.titles("movie")), [
            "Alien", "Alien", "Bonus", "Brazil", "Heat", "Heat - Making of", "Heat - Trailer", "Ronin",
            "Ronin - Making of", "The Godfather", "The Godfather Part II"])

    def test_extras_and_discs_in_folders(self):
        for path in ("Heat (1995)/Heat.mkv", "Heat (1995)/Extras/Interview with Mann 1080p.mkv",
                     "Ronin (1998)/Ronin.mkv", "Ronin (1998)/Trailer 1080p.mkv",
                     "Alien (1979)/Disc 1/movie.mkv", "Alien (1979)/Disc 2/movie.mkv",
                     "Brazil (1985)/Brazil CD1.avi", "Brazil (1985)/Brazil CD2.avi",
                     "Tron/movie.mkv", "Jaws/movie.mkv"):
            self.add("movies/" + path)
        (self.dir / "movies/Ronin (1998)/movie.nfo").write_text(
            "<movie><title>Ronin</title><year>1998</year></movie>")
        self.scan()
        self.assertEqual(sorted((r["title"], r["year"]) for r in self.shown("movie") if r["year"]), [
            ("Alien", 1979), ("Alien", 1979), ("Brazil", 1985), ("Brazil", 1985), ("Heat", 1995),
            ("Heat - Interview with Mann", 1995), ("Ronin", 1998), ("Ronin - Trailer", 1998)])
        self.assertEqual([r["title"] for r in self.shown("movie") if not r["year"]], ["Jaws", "Tron"])

    def test_same_song_name_on_two_discs(self):
        self.add("music/Artist/Album/CD1/01 - Intro.mp3")
        self.add("music/Artist/Album/CD2/01 - Intro.mp3")
        self.scan()
        self.assertEqual(len(self.shown("track")), 2)

    def test_best_copy_stays_while_a_scan_is_running(self):
        self.add("movies/Heat (1995) 720p.mkv")
        self.add("movies/Heat (1995) 2160p.mkv")
        self.scan()
        self.db.x("UPDATE items SET seen_scan=seen_scan+1 WHERE path LIKE '%720p%'")
        server.dedupe(self.db)
        self.assertIn("2160p", self.shown("movie")[0]["path"])

    def test_same_named_songs_with_different_numbers(self):
        self.add("music/Artist/Album/01 - Interlude.mp3")
        self.add("music/Artist/Album/05 - Interlude.mp3")
        self.add("music/Artist/Album/05 - Interlude.flac", size=99)
        self.scan()
        self.assertEqual([r["track_no"] for r in self.shown("track")], [1, 5])


class HTTPTest(LibraryCase):
    def setUp(self):
        super().setUp()
        handler = type("H", (server.Handler,), {"app": self.app})
        srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        srv.handle_error = lambda *a: None
        self.port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": .01}, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

    def req(self, method, path, body=None, **headers):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            c.request(method, path, body, {k.replace("_", "-"): v for k, v in headers.items()})
            r = c.getresponse()
            return r.status, r.read(), r.headers
        finally:
            c.close()

    def movie(self, name="Heat (1995).mkv"):
        self.add(f"movies/Horror/{name}")
        self.scan()
        return self.shown("movie")[0]["id"]

    def genres(self, iid):
        return json.loads(self.req("GET", f"/api/items/{iid}")[1])["genres"]

    def test_everything_private_needs_the_password(self):
        iid = self.movie()
        self.app.cfg["password"] = "secret"
        for path in ("/api/home", "/api/library", "/api/genres", "/api/duplicates",
                     f"/api/items/{iid}", f"/media/{iid}", f"/poster/{iid}"):
            self.assertEqual(self.req("GET", path)[0], 401, path)
        for path in ("/api/scan", f"/api/items/{iid}/progress", f"/api/items/{iid}/genres"):
            self.assertEqual(self.req("POST", path, "{}")[0], 401, path)
        with mock.patch.object(server.time, "sleep"):
            self.assertEqual(self.req("POST", "/api/login", '{"password":"no"}')[0], 403)
        cookie = self.req("POST", "/api/login", '{"password":"secret"}')[2]["Set-Cookie"]
        self.assertEqual(self.req("GET", f"/media/{iid}", Cookie=cookie.split(";")[0])[0], 200)

    def test_files_outside_the_page_folder_are_not_served(self):
        for path in ("/../server.py", "/..%2fserver.py", "//etc/passwd", "/../burrow.json"):
            self.assertIn(b"<html", self.req("GET", path)[1][:200].lower(), path)

    def test_ranges(self):
        url = f"/media/{self.movie()}"
        for rng, status, length in [("bytes=2-4", 206, 3), ("bytes=-3", 206, 3), ("bytes=8-", 206, 2),
                                    ("bytes=8-99", 206, 2), ("bytes=5-2", 200, 10), ("bytes=-", 200, 10)]:
            with self.subTest(rng):
                got = self.req("GET", url, Range=rng)
                self.assertEqual((got[0], len(got[1])), (status, length))
        for rng in ("bytes=99-", "bytes=-0"):
            self.assertEqual(self.req("GET", url, Range=rng)[0], 416)

    def test_odd_request_bodies_get_a_reply(self):
        iid = self.movie()
        for body in ('{"position": null, "duration": null}', '{"position": "x"}', "[]", b"\xff", "{"):
            with self.subTest(body):
                self.assertEqual(self.req("POST", f"/api/items/{iid}/progress", body)[0], 400)
        self.assertEqual(self.db.q("SELECT * FROM progress"), [])
        for body in ('{"genres": null}', "[]", '{"genres": "Horror"}'):
            with self.subTest(body):
                self.assertEqual(self.req("POST", f"/api/items/{iid}/genres", body)[0], 400)
        self.assertEqual(self.genres(iid), ["Horror"])
        self.assertEqual(self.req("POST", "/api/scan", "{}", Content_Length="-1")[0], 200)

    def test_other_websites_cannot_change_the_library(self):
        path, body = f"/api/items/{self.movie()}/genres", '{"genres": ["Spam"]}'
        self.assertEqual(self.req("POST", path, body, Sec_Fetch_Site="cross-site")[0], 403)
        self.assertEqual(self.req("POST", path, body, Sec_Fetch_Site="same-origin")[0], 200)

        for origin, want in (("http://evil.example", 403), ("null", 403), ("http://[", 403),
                             (f"http://127.0.0.1:{self.port}", 200)):   # older or plain-http browsers
            self.assertEqual(self.req("POST", path, body, Origin=origin)[0], want, origin)

    def test_hostile_requests_get_a_reply(self):
        iid = self.movie()
        huge = "9" * 5000
        self.assertEqual(self.req("POST", f"/api/items/{iid}/genres", '{"genres": ["\\ud800"]}')[0], 200)
        self.assertEqual(self.req("POST", f"/api/items/{iid}/progress",
                                  '{"position": %s, "duration": 1}' % ("9" * 400))[0], 400)
        with mock.patch.object(server.time, "sleep"):
            self.assertEqual(self.req("POST", "/api/login", '{"password": "\\ud800"}')[0], 403)
        self.assertEqual(self.req("POST", "/api/scan", "[" * 200000)[0], 200)
        self.assertEqual(self.req("GET", "/api/items/" + "9" * 20)[0], 404)
        self.assertEqual(self.req("GET", "/media/" + "9" * 20)[0], 404)
        self.assertEqual(self.req("GET", "x://[/x")[0], 400)
        self.assertEqual(self.req("POST", "x://[/x")[0], 400)
        self.assertEqual(self.req("GET", "/" + "a" * 300)[0], 200)
        self.assertEqual(self.req("GET", f"/media/{iid}", Range=f"bytes={huge}-")[0], 416)

    def test_genre_edits_survive_a_rescan(self):
        iid = self.movie()
        for wanted in (["Drama"], []):
            self.req("POST", f"/api/items/{iid}/genres", json.dumps({"genres": wanted}))
            self.scan()
            self.app.meta.save([iid], {"ext_id": "x:1", "genres": ["Comedy"]}, "ok")
            self.assertEqual(self.genres(iid), wanted)


if __name__ == "__main__":
    unittest.main()
