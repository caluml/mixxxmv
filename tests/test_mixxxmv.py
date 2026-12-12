"""
Tests for mixxxmv.  Standard library only:

    python3 -m unittest discover -s tests -v

Every test builds a throwaway music tree plus a database with Mixxx's schema
(tracks, cue points, playlists, crates, library folders), runs mixxxmv, and
then compares the *entire* database and the *entire* file tree with what is
expected - so a test fails if anything at all was lost or changed that
shouldn't have been.
"""

import contextlib
import errno
import importlib.machinery
import importlib.util
import io
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parent.parent / "mixxxmv"

_loader = importlib.machinery.SourceFileLoader("mixxxmv", str(SCRIPT))
_spec = importlib.util.spec_from_loader("mixxxmv", _loader)
mixxxmv = importlib.util.module_from_spec(_spec)
_loader.exec_module(mixxxmv)

# The parts of Mixxx's schema (res/schema.xml) that matter here.
SCHEMA = """
CREATE TABLE track_locations (
    id INTEGER PRIMARY KEY AUTOINCREMENT, location varchar(512) UNIQUE,
    filename varchar(512), directory varchar(512), filesize INTEGER,
    fs_deleted INTEGER, needs_verification INTEGER);
CREATE TABLE library (
    id INTEGER PRIMARY KEY AUTOINCREMENT, artist varchar(64), title varchar(64),
    location integer REFERENCES track_locations(location), bpm float,
    cuepoint integer, coverart_location varchar(512), mixxx_deleted integer);
CREATE TABLE directories (directory TEXT UNIQUE);
CREATE TABLE LibraryHashes (
    directory_path VARCHAR(256) primary key, hash INTEGER,
    directory_deleted INTEGER, needs_verification INTEGER);
CREATE TABLE cues (
    id integer PRIMARY KEY AUTOINCREMENT, track_id integer NOT NULL REFERENCES library(id),
    type integer, position integer, length integer, hotcue integer, label text, color integer);
CREATE TABLE Playlists (id INTEGER PRIMARY KEY, name varchar(48), position INTEGER);
CREATE TABLE PlaylistTracks (
    id INTEGER PRIMARY KEY, playlist_id INTEGER REFERENCES Playlists(id),
    track_id INTEGER REFERENCES library(id), position INTEGER);
CREATE TABLE crates (id integer PRIMARY KEY AUTOINCREMENT, name varchar(48) UNIQUE NOT NULL);
CREATE TABLE crate_tracks (
    crate_id integer NOT NULL REFERENCES crates(id),
    track_id integer NOT NULL REFERENCES library(id), UNIQUE (crate_id, track_id));
INSERT INTO Playlists VALUES (1, 'Friday set', 1);
INSERT INTO crates VALUES (1, 'Bangers');
"""

PATH_COLS = {("track_locations", "location"), ("directories", "directory"),
             ("library", "coverart_location")}


def remap(path, moves):
    """Where `path` ends up after `moves` ({old: new}, applied as prefixes)."""
    if not isinstance(path, str):
        return path
    for old, new in moves.items():
        if path == old or path.startswith(old + os.sep):
            return new + path[len(old):]
    return path


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mixxxmv-test-")).resolve()
        self.addCleanup(self._cleanup)
        self.music = self.tmp / "music"
        self.music.mkdir()
        self.db = self.tmp / "db" / "mixxxdb.sqlite"
        self.db.parent.mkdir()
        conn = sqlite3.connect(self.db)
        conn.executescript(SCHEMA)
        conn.commit()
        conn.close()
        self.directory(self.music)

        for target, value in ((mixxxmv, "mixxx_is_running"), (mixxxmv, "DB_TIMEOUT")):
            replacement = (lambda: False) if value == "mixxx_is_running" else 0.2
            patcher = mock.patch.object(target, value, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

        cwd = os.getcwd()
        os.chdir(self.music)
        self.addCleanup(os.chdir, cwd)

    def _cleanup(self):
        for root, dirs, _ in os.walk(self.tmp):
            for d in dirs:
                p = os.path.join(root, d)
                if not os.path.islink(p):
                    os.chmod(p, 0o755)
        shutil.rmtree(self.tmp)

    # ---- fixture builders --------------------------------------------------

    def sql(self, query, params=()):
        conn = sqlite3.connect(self.db)
        try:
            with conn:
                return conn.execute(query, params).fetchall()
        finally:
            conn.close()

    def track(self, rel, in_db=True, on_disk=True, db_path=None, cover=None):
        """A track file (with cue points, playlist and crate membership)."""
        path = self.music / rel if not os.path.isabs(str(rel)) else Path(rel)
        if on_disk:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(f"audio data of {rel}".encode())
        if in_db:
            loc = str(db_path or path)
            conn = sqlite3.connect(self.db)
            with conn:
                cur = conn.execute(
                    "INSERT INTO track_locations (location, filename, directory, filesize, fs_deleted,"
                    " needs_verification) VALUES (?, ?, ?, 123, 0, 0)",
                    (loc, os.path.basename(loc), os.path.dirname(loc)))
                lib = conn.execute(
                    "INSERT INTO library (artist, title, location, bpm, cuepoint, coverart_location,"
                    " mixxx_deleted) VALUES ('DJ', ?, ?, 128.0, 4410, ?, 0)",
                    (os.path.basename(loc), cur.lastrowid, cover)).lastrowid
                for hotcue in (0, 1, 2):
                    conn.execute("INSERT INTO cues (track_id, type, position, hotcue, label)"
                                 " VALUES (?, 1, ?, ?, 'drop')", (lib, 1000 * hotcue, hotcue))
                conn.execute("INSERT INTO PlaylistTracks (playlist_id, track_id, position)"
                             " VALUES (1, ?, ?)", (lib, lib))
                conn.execute("INSERT INTO crate_tracks VALUES (1, ?)", (lib,))
            conn.close()
        return path

    def directory(self, path):
        """Register a library root folder."""
        self.sql("INSERT INTO directories VALUES (?)", (str(path),))

    # ---- running -----------------------------------------------------------

    def run_mv(self, *args, answers=""):
        """Run mixxxmv in-process. `answers` is what the user types at the
        overwrite prompts ("" = no terminal / end of input)."""
        out, errout = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(errout), \
                mock.patch("sys.stdin", io.StringIO(answers)):
            try:
                code = mixxxmv.main(["--db-path", str(self.db), *map(str, args)])
            except SystemExit as e:  # argparse errors
                code = e.code
        self.out, self.err = out.getvalue(), errout.getvalue()
        return code

    # ---- whole-world snapshots ---------------------------------------------

    def db_snapshot(self):
        conn = sqlite3.connect(self.db)
        try:
            tables = [r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
            snap = {}
            for t in tables:
                cur = conn.execute(f'SELECT rowid, * FROM "{t}"')
                cols = [d[0] for d in cur.description][1:]
                snap[t] = {row[0]: dict(zip(cols, row[1:])) for row in cur}
            return snap
        finally:
            conn.close()

    def disk_snapshot(self):
        snap = {}
        for root, dirs, files in os.walk(self.tmp):
            for name in dirs + files:
                p = os.path.join(root, name)
                if p.startswith(str(self.db.parent)):
                    continue
                if os.path.islink(p):
                    snap[p] = ("link", os.readlink(p))
                elif os.path.isdir(p):
                    snap[p] = ("dir",)
                else:
                    snap[p] = ("file", Path(p).read_bytes())
        return snap

    def snapshot(self):
        return self.db_snapshot(), self.disk_snapshot()

    def expected_after(self, before, moves, db_moves=None, replaced=()):
        """The world `before` with `moves` ({old: new} paths) applied to disk and DB.
        `replaced` are destinations that get overwritten; `db_moves` overrides
        the mapping for DB paths (symlink tests)."""
        db_before, disk_before = before
        db_moves = {str(k): str(v) for k, v in (db_moves or moves).items()}
        moves = {str(k): str(v) for k, v in moves.items()}
        gone = {str(r): "" for r in replaced}

        disk = {remap(p, moves): v for p, v in disk_before.items() if remap(p, gone) == p}
        db = {}
        for table, rows in db_before.items():
            db[table] = {}
            for rowid, row in rows.items():
                row = dict(row)
                for col in list(row):
                    if (table, col) in PATH_COLS and row[col] is not None:
                        new = remap(row[col], db_moves)
                        if new != row[col]:
                            row[col] = new
                            if table == "track_locations":
                                row["filename"] = os.path.basename(new)
                                row["directory"] = os.path.dirname(new)
                db[table][rowid] = row
        return db, disk

    def assertWorld(self, expected):
        db, disk = self.snapshot()
        self.assertEqual(expected[1], disk, "files on disk are not as expected")
        self.assertEqual(expected[0], db, "database is not as expected")

    def assertMoved(self, code, before, moves, db_moves=None, replaced=()):
        self.assertEqual(0, code, f"stdout: {self.out}\nstderr: {self.err}")
        self.assertEqual("", self.out, "like mv, nothing is printed on success")
        self.assertWorld(self.expected_after(before, moves, db_moves, replaced))

    def assertUnchanged(self, code, before, expected_code=1):
        self.assertEqual(expected_code, code, f"stdout: {self.out}\nstderr: {self.err}")
        self.assertWorld(before)


# ============================================================================
# Moving single files
# ============================================================================

class FileMoves(Base):
    def test_rename_in_same_directory(self):
        a = self.track("a.mp3")
        before = self.snapshot()
        code = self.run_mv(a, self.music / "b.mp3")
        self.assertMoved(code, before, {a: self.music / "b.mp3"})
        self.assertEqual("", self.err)

    def test_into_existing_directory(self):
        a = self.track("a.mp3")
        (self.music / "dest").mkdir()
        before = self.snapshot()
        code = self.run_mv(a, self.music / "dest")
        self.assertMoved(code, before, {a: self.music / "dest/a.mp3"})

    def test_into_existing_directory_trailing_slash(self):
        a = self.track("a.mp3")
        (self.music / "dest").mkdir()
        before = self.snapshot()
        code = self.run_mv(a, str(self.music / "dest") + "/")
        self.assertMoved(code, before, {a: self.music / "dest/a.mp3"})

    def test_into_symlink_to_directory(self):
        a = self.track("a.mp3")
        (self.music / "dest").mkdir()
        (self.music / "shortcut").symlink_to("dest")
        before = self.snapshot()
        code = self.run_mv(a, "shortcut")
        self.assertMoved(code, before, {a: self.music / "dest/a.mp3"},
                         db_moves={a: self.music / "shortcut/a.mp3"})

    def test_move_and_rename_into_other_directory(self):
        a = self.track("x/a.mp3")
        (self.music / "y").mkdir()
        before = self.snapshot()
        code = self.run_mv(a, self.music / "y/renamed.mp3")
        self.assertMoved(code, before, {a: self.music / "y/renamed.mp3"})

    def test_relative_paths(self):
        a = self.track("x/a.mp3")
        (self.music / "y").mkdir()
        before = self.snapshot()
        code = self.run_mv("x/a.mp3", "y")
        self.assertMoved(code, before, {a: self.music / "y/a.mp3"})

    def test_relative_paths_with_dot_and_dotdot(self):
        a = self.track("x/a.mp3")
        (self.music / "y").mkdir()
        os.chdir(self.music / "x")
        before = self.snapshot()
        code = self.run_mv("./a.mp3", "../y/./b.mp3")
        self.assertMoved(code, before, {a: self.music / "y/b.mp3"})

    def test_move_to_dot(self):
        a = self.track("x/a.mp3")
        before = self.snapshot()
        code = self.run_mv("x/a.mp3", ".")
        self.assertMoved(code, before, {a: self.music / "a.mp3"})

    def test_awkward_filenames(self):
        names = ["with space.mp3", "it's \"quoted\".mp3", "100% _under_score.mp3",
                 "ünïcødé – 日本.flac", "[brackets] (and) {braces}.mp3", "*star?.mp3",
                 "back\\slash.mp3", "new\nline.mp3", "-starts-with-dash.mp3"]
        (self.music / "dest dir").mkdir()
        tracks = [self.track(n) for n in names]
        before = self.snapshot()
        moves = {}
        for t in tracks:
            code = self.run_mv("--", t.name, "dest dir")
            self.assertEqual(0, code, self.err)
            moves[t] = self.music / "dest dir" / t.name
        self.assertMoved(0, before, moves)

    def test_lookalike_entries_are_not_touched(self):
        """Only the exact file moves, not prefix/wildcard/case lookalikes."""
        a = self.track("a.mp3")
        for other in ("a.mp3.bak", "A.MP3", "a.mp3x", "ab.mp3"):
            self.track(other)
        before = self.snapshot()
        code = self.run_mv(a, self.music / "moved.mp3")
        self.assertMoved(code, before, {a: self.music / "moved.mp3"})

    def test_like_wildcards_in_name_do_not_match_other_tracks(self):
        a = self.track("%.mp3")
        self.track("x.mp3")
        self.track("_.mp3")
        before = self.snapshot()
        code = self.run_mv(a, self.music / "pct.mp3")
        self.assertMoved(code, before, {a: self.music / "pct.mp3"})

    def test_symlink_source_is_moved_as_a_link(self):
        real = self.track("real.mp3", in_db=False)
        link = self.music / "link.mp3"
        link.symlink_to(real)
        self.track("link.mp3", on_disk=False)  # DB knows the link path
        (self.music / "dest").mkdir()
        before = self.snapshot()
        code = self.run_mv(link, self.music / "dest")
        self.assertMoved(code, before, {link: self.music / "dest/link.mp3"})
        self.assertTrue((self.music / "dest/link.mp3").is_symlink())

    def test_track_marked_missing_in_db_still_updated(self):
        a = self.track("a.mp3")
        self.sql("UPDATE track_locations SET fs_deleted = 1")
        before = self.snapshot()
        code = self.run_mv(a, self.music / "b.mp3")
        self.assertMoved(code, before, {a: self.music / "b.mp3"})

    def test_file_not_in_library_just_moves(self):
        f = self.track("cover.jpg", in_db=False)
        before = self.snapshot()
        code = self.run_mv(f, self.music / "c.jpg")
        self.assertMoved(code, before, {f: self.music / "c.jpg"})
        self.assertEqual("", self.err)


class FileErrors(Base):
    """Each of these is an error in mv too, with the same wording."""

    def test_trailing_slash_on_missing_directory(self):
        a = self.track("a.mp3")
        before = self.snapshot()
        self.assertUnchanged(self.run_mv("a.mp3", "nodir/"), before)
        self.assertIn("cannot move 'a.mp3' to 'nodir/': Not a directory", self.err)

    def test_parent_of_destination_missing(self):
        a = self.track("a.mp3")
        before = self.snapshot()
        self.assertUnchanged(self.run_mv("a.mp3", "no/such/b.mp3"), before)
        self.assertIn("cannot move 'a.mp3' to 'no/such/b.mp3': No such file or directory", self.err)

    def test_source_missing(self):
        before = self.snapshot()
        self.assertUnchanged(self.run_mv("ghost.mp3", "b.mp3"), before)
        self.assertIn("cannot stat 'ghost.mp3': No such file or directory", self.err)

    def test_source_with_trailing_slash_is_a_file(self):
        a = self.track("a.mp3")
        (self.music / "dest").mkdir()
        before = self.snapshot()
        self.assertUnchanged(self.run_mv("a.mp3/", "dest"), before)

    def test_same_file(self):
        a = self.track("a.mp3")
        before = self.snapshot()
        self.assertUnchanged(self.run_mv(a, a), before)
        self.assertUnchanged(self.run_mv("a.mp3", "."), before)
        self.assertIn("'a.mp3' and './a.mp3' are the same file", self.err)

    def test_hard_link_to_same_file(self):
        a = self.track("a.mp3")
        os.link(a, self.music / "b.mp3")
        before = self.snapshot()
        self.assertUnchanged(self.run_mv("a.mp3", "b.mp3"), before)
        self.assertIn("'a.mp3' and 'b.mp3' are the same file", self.err)

    def test_file_onto_directory_inside_target(self):
        a = self.track("a.mp3")
        (self.music / "dest/a.mp3").mkdir(parents=True)
        before = self.snapshot()
        self.assertUnchanged(self.run_mv("a.mp3", "dest", answers="y\n"), before)
        self.assertIn("cannot overwrite directory 'dest/a.mp3' with non-directory 'a.mp3'", self.err)

    def test_missing_destination_operand(self):
        a = self.track("a.mp3")
        before = self.snapshot()
        self.assertUnchanged(self.run_mv(a), before, expected_code=2)


# ============================================================================
# Overwriting (mv -i asks first)
# ============================================================================

class Overwrite(Base):
    def setUp(self):
        super().setUp()
        self.a = self.track("a.mp3")
        self.b = self.track("b.mp3", in_db=False)  # existing, not in the library

    def test_yes(self):
        before = self.snapshot()
        code = self.run_mv("a.mp3", "b.mp3", answers="y\n")
        self.assertMoved(code, before, {self.a: self.b}, replaced=[self.b])
        self.assertEqual("mixxxmv: overwrite 'b.mp3'? ", self.err)

    def test_answers_meaning_yes(self):
        for i, answer in enumerate(("Y\n", "yes\n", "yep")):
            with self.subTest(answer=answer):
                x, y = self.track(f"x{i}.mp3"), self.track(f"y{i}.mp3", in_db=False)
                before = self.snapshot()
                code = self.run_mv(x, y, answers=answer)
                self.assertMoved(code, before, {x: y}, replaced=[y])

    def test_answers_meaning_no(self):
        before = self.snapshot()
        for answer in ("n\n", "\n", "no\n", "nope\n", " y\n", "maybe\n", ""):
            with self.subTest(answer=answer):
                self.assertUnchanged(self.run_mv("a.mp3", "b.mp3", answers=answer), before)
                self.assertIn("overwrite 'b.mp3'?", self.err)

    def test_into_directory(self):
        c = self.track("dest/a.mp3", in_db=False)
        before = self.snapshot()
        code = self.run_mv("a.mp3", "dest/", answers="y\n")
        self.assertMoved(code, before, {self.a: c}, replaced=[c])
        self.assertEqual("mixxxmv: overwrite 'dest/a.mp3'? ", self.err)

    def test_read_only_destination(self):
        self.b.chmod(0o444)
        before = self.snapshot()
        code = self.run_mv("a.mp3", "b.mp3", answers="y\n")
        self.assertMoved(code, before, {self.a: self.b}, replaced=[self.b])
        self.assertEqual("mixxxmv: replace 'b.mp3', overriding mode 0444 (r--r--r--)? ", self.err)

    def test_dangling_symlink(self):
        link = self.music / "link.mp3"
        link.symlink_to("nowhere")
        before = self.snapshot()
        code = self.run_mv("a.mp3", "link.mp3", answers="y\n")
        self.assertMoved(code, before, {self.a: link}, replaced=[link])

    def test_untracked_over_untracked(self):
        c = self.track("c.jpg", in_db=False)
        before = self.snapshot()
        code = self.run_mv("c.jpg", "b.mp3", answers="y\n")
        self.assertMoved(code, before, {c: self.b}, replaced=[self.b])

    def test_library_track_is_never_overwritten(self):
        t = self.track("track.mp3")
        before = self.snapshot()
        self.assertUnchanged(self.run_mv("a.mp3", "track.mp3", answers="y\n"), before)
        self.assertIn("not overwriting 'track.mp3': it is a track in the Mixxx library", self.err)
        self.assertNotIn("overwrite 'track.mp3'?", self.err, "should not ask a pointless question")
        # even when the file being moved isn't in the library
        self.assertUnchanged(self.run_mv("b.mp3", "track.mp3", answers="y\n"), before)

    def test_library_track_via_symlinked_path_is_never_overwritten(self):
        real = self.tmp / "real"
        (self.tmp / "link").symlink_to(real)
        self.track(real / "t.mp3", db_path=self.tmp / "link/t.mp3")
        self.directory(self.tmp / "link")
        before = self.snapshot()
        self.assertUnchanged(self.run_mv("a.mp3", real / "t.mp3", answers="y\n"), before)

    def test_empty_directory(self):
        album = self.track("album/x.mp3").parent
        (self.music / "dest/album").mkdir(parents=True)
        before = self.snapshot()
        code = self.run_mv("album", "dest", answers="y\n")
        self.assertMoved(code, before, {album: self.music / "dest/album"},
                         replaced=[self.music / "dest/album"])
        self.assertEqual("mixxxmv: overwrite 'dest/album'? ", self.err)

    def test_empty_directory_no(self):
        self.track("album/x.mp3")
        (self.music / "dest/album").mkdir(parents=True)
        before = self.snapshot()
        self.assertUnchanged(self.run_mv("album", "dest", answers="n\n"), before)

    def test_non_empty_directory(self):
        self.track("album/x.mp3")
        self.track("dest/album/other.mp3")
        before = self.snapshot()
        self.assertUnchanged(self.run_mv("album", "dest", answers="y\n"), before)
        self.assertIn("cannot overwrite 'dest/album': Directory not empty", self.err)

    def test_directory_onto_file(self):
        self.track("album/x.mp3")
        before = self.snapshot()
        self.assertUnchanged(self.run_mv("album", "b.mp3", answers="y\n"), before)
        self.assertIn("cannot overwrite non-directory 'b.mp3' with directory 'album'", self.err)

    def test_stale_db_entry_at_destination(self):
        """No file there, but Mixxx has an entry (e.g. after a plain mv and a
        rescan): that track's data must not be clobbered or duplicated."""
        self.track("ghost.mp3", on_disk=False)
        before = self.snapshot()
        self.assertUnchanged(self.run_mv("a.mp3", "ghost.mp3"), before)
        self.assertIn("already has an entry", self.err)

    def test_several_sources_answered_separately(self):
        c = self.track("c.mp3")
        d = self.track("d.mp3")
        da = self.track("dest/a.mp3", in_db=False)
        self.track("dest/c.mp3", in_db=False)
        before = self.snapshot()
        code = self.run_mv("a.mp3", "c.mp3", "d.mp3", "dest", answers="y\nn\n")
        self.assertEqual(1, code)  # c was declined, like mv -i
        self.assertWorld(self.expected_after(before, {self.a: da, d: self.music / "dest/d.mp3"},
                                             replaced=[da]))
        self.assertEqual("mixxxmv: overwrite 'dest/a.mp3'? mixxxmv: overwrite 'dest/c.mp3'? ", self.err)

    def test_no_leftover_files(self):
        self.run_mv("a.mp3", "b.mp3", answers="y\n")
        self.assertEqual(["b.mp3"], sorted(os.listdir(self.music)))


# ============================================================================
# Several sources at once (e.g. shell globs)
# ============================================================================

class MultipleSources(Base):
    def test_glob_into_directory_with_trailing_slash(self):
        """The original bug: mixxxmv /source/*.mp3 /dest/mp3/"""
        tracks = [self.track(f"source/{i:02} track.mp3") for i in range(5)]
        (self.tmp / "dest/mp3").mkdir(parents=True)
        before = self.snapshot()
        code = self.run_mv(*tracks, str(self.tmp / "dest/mp3") + "/")
        self.assertMoved(code, before, {t: self.tmp / "dest/mp3" / t.name for t in tracks})

    def test_into_directory_without_trailing_slash(self):
        tracks = [self.track(f"source/{i}.mp3") for i in range(3)]
        (self.music / "dest").mkdir()
        before = self.snapshot()
        code = self.run_mv(*tracks, self.music / "dest")
        self.assertMoved(code, before, {t: self.music / "dest" / t.name for t in tracks})

    def test_target_directory_option(self):
        tracks = [self.track(f"source/{i}.mp3") for i in range(3)]
        (self.music / "dest").mkdir()
        before = self.snapshot()
        code = self.run_mv("-t", self.music / "dest", *tracks)
        self.assertMoved(code, before, {t: self.music / "dest" / t.name for t in tracks})

    def test_target_directory_option_single_source(self):
        a = self.track("a.mp3")
        (self.music / "dest").mkdir()
        before = self.snapshot()
        code = self.run_mv("-t", "dest", "a.mp3")
        self.assertMoved(code, before, {a: self.music / "dest/a.mp3"})

    def test_files_and_directories_mixed(self):
        a = self.track("a.mp3")
        b = self.track("album/b.mp3")
        self.track("album/sub/c.mp3")
        (self.music / "dest").mkdir()
        before = self.snapshot()
        code = self.run_mv(a, self.music / "album", self.music / "dest")
        self.assertMoved(code, before, {a: self.music / "dest/a.mp3",
                                        b.parent: self.music / "dest/album"})

    def test_library_and_non_library_files_mixed(self):
        a = self.track("album/a.mp3")
        jpg = self.track("album/cover.jpg", in_db=False)
        (self.music / "dest").mkdir()
        before = self.snapshot()
        code = self.run_mv(a, jpg, self.music / "dest")
        self.assertMoved(code, before, {a: self.music / "dest/a.mp3",
                                        jpg: self.music / "dest/cover.jpg"})

    def test_destination_missing(self):
        tracks = [self.track(f"{i}.mp3") for i in range(2)]
        before = self.snapshot()
        self.assertUnchanged(self.run_mv(*tracks, "nodir"), before)
        self.assertIn("target 'nodir': No such file or directory", self.err)

    def test_destination_missing_with_trailing_slash(self):
        tracks = [self.track(f"{i}.mp3") for i in range(2)]
        before = self.snapshot()
        self.assertUnchanged(self.run_mv(*tracks, "nodir/"), before)

    def test_destination_is_a_file(self):
        tracks = [self.track(f"{i}.mp3") for i in range(2)]
        self.track("file.mp3")
        before = self.snapshot()
        self.assertUnchanged(self.run_mv(*tracks, "file.mp3"), before)
        self.assertIn("target 'file.mp3' is not a directory", self.err)

    def test_one_failure_does_not_stop_the_others(self):
        a, b, c = (self.track(f"{n}.mp3") for n in "abc")
        self.track("dest/b.mp3")  # b clashes with a library track
        before = self.snapshot()
        code = self.run_mv(a, b, c, self.music / "dest", answers="y\n")
        self.assertEqual(1, code)
        self.assertWorld(self.expected_after(before, {a: self.music / "dest/a.mp3",
                                                      c: self.music / "dest/c.mp3"}))
        self.assertIn("it is a track in the Mixxx library", self.err)

    def test_same_source_twice(self):
        a = self.track("a.mp3")
        (self.music / "dest").mkdir()
        before = self.snapshot()
        code = self.run_mv("a.mp3", "a.mp3", "dest")
        self.assertEqual(1, code)
        self.assertWorld(self.expected_after(before, {a: self.music / "dest/a.mp3"}))
        self.assertIn("cannot stat 'a.mp3'", self.err)

    def test_glob_that_includes_the_destination(self):
        """mixxxmv * dest/  - where dest/ is matched by * too."""
        a = self.track("a.mp3")
        b = self.track("b.mp3")
        (self.music / "dest").mkdir()
        before = self.snapshot()
        code = self.run_mv("a.mp3", "b.mp3", "dest", "dest/")
        self.assertEqual(1, code)
        self.assertIn("cannot move 'dest' to a subdirectory of itself, 'dest/dest'", self.err)
        self.assertWorld(self.expected_after(before, {a: self.music / "dest/a.mp3",
                                                      b: self.music / "dest/b.mp3"}))

    def test_directory_and_a_file_inside_it(self):
        a = self.track("album/a.mp3")
        (self.music / "dest").mkdir()
        before = self.snapshot()
        code = self.run_mv("album", "album/a.mp3", "dest")
        self.assertEqual(1, code)  # second one no longer exists
        self.assertWorld(self.expected_after(before, {a.parent: self.music / "dest/album"}))


# ============================================================================
# Moving directories
# ============================================================================

class DirectoryMoves(Base):
    def make_album(self, rel="album"):
        return [self.track(f"{rel}/01.mp3"), self.track(f"{rel}/02 two.mp3"),
                self.track(f"{rel}/cd2/03.flac"), self.track(f"{rel}/cd2/deep/04.mp3"),
                self.track(f"{rel}/folder.jpg", in_db=False)]

    def test_rename(self):
        self.make_album()
        before = self.snapshot()
        code = self.run_mv(self.music / "album", self.music / "renamed")
        self.assertMoved(code, before, {self.music / "album": self.music / "renamed"})

    def test_rename_with_trailing_slashes(self):
        self.make_album()
        before = self.snapshot()
        code = self.run_mv("album/", "renamed/")
        self.assertMoved(code, before, {self.music / "album": self.music / "renamed"})

    def test_into_existing_directory(self):
        self.make_album()
        (self.music / "dest").mkdir()
        before = self.snapshot()
        code = self.run_mv(self.music / "album", self.music / "dest")
        self.assertMoved(code, before, {self.music / "album": self.music / "dest/album"})

    def test_into_existing_directory_with_trailing_slashes(self):
        self.make_album()
        (self.music / "dest").mkdir()
        before = self.snapshot()
        code = self.run_mv("album/", "dest/")
        self.assertMoved(code, before, {self.music / "album": self.music / "dest/album"})

    def test_subdirectory_up_a_level(self):
        self.make_album()
        before = self.snapshot()
        code = self.run_mv(self.music / "album/cd2", self.music)
        self.assertMoved(code, before, {self.music / "album/cd2": self.music / "cd2"})

    def test_to_a_different_tree(self):
        self.make_album()
        (self.tmp / "elsewhere").mkdir()
        before = self.snapshot()
        code = self.run_mv(self.music / "album", self.tmp / "elsewhere/new name")
        self.assertMoved(code, before, {self.music / "album": self.tmp / "elsewhere/new name"})

    def test_prefix_sibling_untouched(self):
        """Moving 'album' must not touch 'album 2' or 'albums'."""
        self.make_album("album")
        self.make_album("album 2")
        self.make_album("albums")
        before = self.snapshot()
        code = self.run_mv(self.music / "album", self.music / "moved")
        self.assertMoved(code, before, {self.music / "album": self.music / "moved"})

    def test_empty_directory(self):
        (self.music / "empty").mkdir()
        before = self.snapshot()
        code = self.run_mv("empty", "renamed")
        self.assertMoved(code, before, {self.music / "empty": self.music / "renamed"})

    def test_directory_with_no_library_tracks(self):
        self.track("art/a.jpg", in_db=False)
        before = self.snapshot()
        code = self.run_mv("art", "artwork")
        self.assertMoved(code, before, {self.music / "art": self.music / "artwork"})

    def test_db_tracks_missing_from_disk_are_moved_too(self):
        self.make_album()
        self.track("album/gone.mp3", on_disk=False)
        before = self.snapshot()
        code = self.run_mv("album", "renamed")
        self.assertMoved(code, before, {self.music / "album": self.music / "renamed"})

    def test_library_root_folder_is_updated(self):
        lib = self.tmp / "library"
        self.directory(lib)
        self.track(lib / "a.mp3")
        self.track(lib / "sub/b.mp3")
        before = self.snapshot()
        code = self.run_mv(lib, self.tmp / "library2")
        self.assertMoved(code, before, {lib: self.tmp / "library2"})
        self.assertIn([str(self.tmp / "library2")], [list(r) for r in self.sql("SELECT * FROM directories")])

    def test_directory_containing_library_root(self):
        lib = self.tmp / "outer/library"
        self.directory(lib)
        self.track(lib / "a.mp3")
        before = self.snapshot()
        code = self.run_mv(self.tmp / "outer", self.tmp / "outer2")
        self.assertMoved(code, before, {self.tmp / "outer": self.tmp / "outer2"})

    def test_absolute_cover_art_paths_follow(self):
        album = self.music / "album"
        self.track("album/a.mp3", cover=str(album / "folder.jpg"))
        self.track("album/b.mp3", cover="folder.jpg")  # relative: left alone
        self.track("album/folder.jpg", in_db=False)
        before = self.snapshot()
        code = self.run_mv(album, self.music / "renamed")
        self.assertMoved(code, before, {album: self.music / "renamed"})
        self.assertEqual({(str(self.music / "renamed/folder.jpg"),), ("folder.jpg",)},
                         set(self.sql("SELECT coverart_location FROM library")))

    def test_wildcard_characters_in_directory_names(self):
        """Directory names containing glob/LIKE characters only match themselves."""
        star = self.make_album("[live] *mix* 100%_")[0].parent
        self.make_album("[live] xmix! 100%_")
        self.make_album("l")
        before = self.snapshot()
        code = self.run_mv(star, self.music / "moved")
        self.assertMoved(code, before, {star: self.music / "moved"})

    def test_cover_art_file_moved_on_its_own(self):
        cover = self.track("album/folder.jpg", in_db=False)
        self.track("album/a.mp3", cover=str(cover))
        self.track("album/b.mp3", cover=str(cover))
        (self.music / "art").mkdir()
        before = self.snapshot()
        code = self.run_mv(cover, self.music / "art")
        self.assertMoved(code, before, {cover: self.music / "art/folder.jpg"})

    def test_cover_art_followed_across_sources_in_one_call(self):
        """mixxxmv album d1/album/folder.jpg d1: the cover moves twice in one run,
        so the per-run list of cover paths must be kept up to date."""
        cover = self.track("album/folder.jpg", in_db=False)
        self.track("album/a.mp3", cover=str(cover))
        (self.music / "d1").mkdir()
        before = self.snapshot()
        with mock.patch.object(mixxxmv, "load_covers", wraps=mixxxmv.load_covers) as loads:
            code = self.run_mv("album", "d1/album/folder.jpg", "d1")
        self.assertEqual(1, loads.call_count)
        self.assertMoved(code, before, {cover: self.music / "d1/folder.jpg",
                                        self.music / "album": self.music / "d1/album"})

    def test_symlinks_inside_directory_are_kept(self):
        self.make_album()
        (self.music / "album/link.mp3").symlink_to("01.mp3")
        before = self.snapshot()
        code = self.run_mv("album", "renamed")
        self.assertMoved(code, before, {self.music / "album": self.music / "renamed"})

    def test_many_tracks(self):
        for i in range(300):
            self.track(f"big/{i // 30}/{i}.mp3")
        before = self.snapshot()
        code = self.run_mv("big", "bigger")
        self.assertMoved(code, before, {self.music / "big": self.music / "bigger"})


class DirectoryErrors(Base):
    def test_into_itself(self):
        self.track("album/a.mp3")
        before = self.snapshot()
        self.assertUnchanged(self.run_mv("album", "album"), before)
        self.assertIn("cannot move 'album' to a subdirectory of itself, 'album/album'", self.err)
        self.assertUnchanged(self.run_mv("album", "album/"), before)
        (self.music / "album/sub").mkdir()
        before = self.snapshot()
        self.assertUnchanged(self.run_mv("album", "album/sub"), before)
        self.assertUnchanged(self.run_mv("album", "album/sub/new"), before)

    def test_into_itself_via_symlink(self):
        self.track("album/a.mp3")
        (self.music / "shortcut").symlink_to(self.music / "album")
        before = self.snapshot()
        self.assertUnchanged(self.run_mv("album", "shortcut/inner"), before)

    def test_trailing_slash_rename_to_missing_parent(self):
        self.track("album/a.mp3")
        before = self.snapshot()
        self.assertUnchanged(self.run_mv("album", "no/such/"), before)

    def test_db_entry_conflict_for_one_track(self):
        self.track("album/a.mp3")
        self.track("album/b.mp3")
        self.track("renamed/b.mp3", on_disk=False)  # stale entry
        before = self.snapshot()
        self.assertUnchanged(self.run_mv("album", "renamed"), before)
        self.assertIn("already has an entry", self.err)

    def test_library_folder_conflict(self):
        self.track("album/a.mp3")
        self.directory(self.music / "album")
        self.directory(self.music / "renamed")  # stale library folder
        before = self.snapshot()
        self.assertUnchanged(self.run_mv("album", "renamed"), before)

    def test_directory_containing_the_database(self):
        self.track(self.tmp / "db/a.mp3")
        before = self.snapshot()
        self.assertUnchanged(self.run_mv(self.tmp / "db", self.tmp / "db2"), before)
        self.assertIn("contains the Mixxx database", self.err)

    def test_root(self):
        before = self.snapshot()
        self.assertUnchanged(self.run_mv("/", self.music), before)


# ============================================================================
# Symlinked library locations
# ============================================================================

class Symlinks(Base):
    def setUp(self):
        super().setUp()
        self.real = self.tmp / "real"
        self.real.mkdir()
        self.link = self.tmp / "link"
        self.link.symlink_to(self.real)

    def test_db_has_real_path_user_gives_symlinked_path(self):
        a = self.track(self.real / "a.mp3")
        before = self.snapshot()
        code = self.run_mv(self.link / "a.mp3", self.link / "b.mp3")
        self.assertMoved(code, before, {a: self.real / "b.mp3"})

    def test_db_has_symlinked_path_user_gives_real_path(self):
        a = self.track(self.real / "a.mp3", db_path=self.link / "a.mp3")
        self.directory(self.link)
        before = self.snapshot()
        code = self.run_mv(a, self.real / "b.mp3")
        self.assertMoved(code, before, {a: self.real / "b.mp3"},
                         db_moves={self.link / "a.mp3": self.link / "b.mp3"})

    def test_db_has_symlinked_path_directory_move(self):
        self.track(self.real / "album/a.mp3", db_path=self.link / "album/a.mp3")
        self.track(self.real / "album/sub/b.mp3", db_path=self.link / "album/sub/b.mp3")
        self.directory(self.link)
        before = self.snapshot()
        code = self.run_mv(self.real / "album", self.real / "renamed")
        self.assertMoved(code, before, {self.real / "album": self.real / "renamed"},
                         db_moves={self.link / "album": self.link / "renamed"})

    def test_db_has_symlinked_path_moved_out_of_symlinked_tree(self):
        a = self.track(self.real / "a.mp3", db_path=self.link / "a.mp3")
        self.directory(self.link)
        before = self.snapshot()
        code = self.run_mv(a, self.music)
        self.assertMoved(code, before, {a: self.music / "a.mp3"},
                         db_moves={self.link / "a.mp3": self.music / "a.mp3"})


# ============================================================================
# Failures part-way through: nothing may be lost
# ============================================================================

class FaultInjection(Base):
    def test_commit_fails(self):
        a = self.track("a.mp3")
        before = self.snapshot()
        with mock.patch.object(mixxxmv, "_commit", side_effect=sqlite3.OperationalError("disk I/O error")):
            self.assertUnchanged(self.run_mv(a, self.music / "b.mp3"), before)
        self.assertIn("disk I/O error", self.err)

    def test_commit_silently_does_not_persist(self):
        """The DB 'didn't update': the file must be moved back."""
        self.track("album/a.mp3")
        before = self.snapshot()
        with mock.patch.object(mixxxmv, "_commit", lambda conn: conn.execute("ROLLBACK")):
            self.assertUnchanged(self.run_mv("album", "renamed"), before)
        self.assertIn("verification failed", self.err)

    def test_update_silently_does_nothing(self):
        a = self.track("a.mp3")
        before = self.snapshot()
        with mock.patch.object(mixxxmv, "apply_updates"):
            self.assertUnchanged(self.run_mv(a, self.music / "b.mp3"), before)

    def test_verification_after_commit_fails(self):
        """Even after a successful commit, a failed check reverts the DB and the file."""
        self.track("album/a.mp3")
        self.track("album/b.mp3")
        before = self.snapshot()
        real_check = mixxxmv.check_db_fresh

        def failing_check(db_path, updates, which):
            if which == "new":
                return ["simulated mismatch"]
            return real_check(db_path, updates, which)

        with mock.patch.object(mixxxmv, "check_db_fresh", failing_check):
            self.assertUnchanged(self.run_mv("album", "renamed"), before)
        self.assertIn("simulated mismatch", self.err)

    def test_other_rows_disappearing_is_detected(self):
        """If committing somehow lost rows anywhere in the DB, undo the move."""
        a = self.track("a.mp3")
        self.track("other.mp3")
        real_commit = mixxxmv._commit

        def lossy_commit(conn):
            conn.execute("DELETE FROM cues WHERE id = 1")
            real_commit(conn)

        with mock.patch.object(mixxxmv, "_commit", lossy_commit):
            code = self.run_mv(a, self.music / "b.mp3")
        self.assertEqual(1, code)
        self.assertIn("2 database rows were changed, expected exactly 1", self.err)
        self.assertTrue(a.exists())
        self.assertFalse((self.music / "b.mp3").exists())
        self.assertEqual([(str(a),)], self.sql("SELECT location FROM track_locations WHERE id = 1"))

    def test_rename_fails(self):
        a = self.track("a.mp3")
        before = self.snapshot()
        with mock.patch.object(mixxxmv, "_rename", side_effect=PermissionError(13, "Permission denied")):
            self.assertUnchanged(self.run_mv(a, self.music / "b.mp3"), before)
        self.assertIn("Permission denied", self.err)

    @unittest.skipIf(os.geteuid() == 0, "root ignores permissions")
    def test_read_only_destination_directory(self):
        a = self.track("a.mp3")
        ro = self.music / "readonly"
        ro.mkdir()
        before = self.snapshot()
        ro.chmod(0o555)
        self.assertUnchanged(self.run_mv(a, ro), before)

    def test_disk_check_fails_after_rename(self):
        a = self.track("a.mp3")
        before = self.snapshot()
        with mock.patch.object(mixxxmv, "check_disk", return_value=["simulated disk problem"]):
            self.assertUnchanged(self.run_mv(a, self.music / "b.mp3"), before)

    def test_ctrl_c_after_rename(self):
        self.track("album/a.mp3")
        before = self.snapshot()
        with mock.patch.object(mixxxmv, "check_disk", side_effect=KeyboardInterrupt):
            self.assertUnchanged(self.run_mv("album", "renamed"), before, expected_code=130)

    def test_ctrl_c_stops_remaining_sources(self):
        a, b = self.track("a.mp3"), self.track("b.mp3")
        (self.music / "dest").mkdir()
        before = self.snapshot()
        with mock.patch.object(mixxxmv, "check_disk", side_effect=KeyboardInterrupt):
            self.assertUnchanged(self.run_mv(a, b, self.music / "dest"), before, expected_code=130)

    def test_ctrl_c_at_overwrite_prompt(self):
        self.track("a.mp3")
        self.track("b.mp3", in_db=False)
        before = self.snapshot()
        with mock.patch.object(mixxxmv, "confirm_overwrite", side_effect=KeyboardInterrupt):
            self.assertUnchanged(self.run_mv("a.mp3", "b.mp3"), before, expected_code=130)

    def test_undo_fails_reports_and_stops(self):
        a, b = self.track("a.mp3"), self.track("b.mp3")
        (self.music / "dest").mkdir()
        calls = []

        def rename_once(x, y):
            calls.append((x, y))
            if len(calls) > 1:
                raise OSError(5, "Input/output error")
            os.rename(x, y)

        with mock.patch.object(mixxxmv, "_rename", rename_once), \
                mock.patch.object(mixxxmv, "_commit", side_effect=sqlite3.OperationalError("disk full")):
            code = self.run_mv(a, b, self.music / "dest")
        self.assertEqual(2, code)
        self.assertIn("CRITICAL", self.err)
        # b was never attempted
        self.assertTrue(b.exists())
        self.assertEqual(1, len(calls) - 1)

    def test_database_locked(self):
        a = self.track("a.mp3")
        before = self.snapshot()
        other = sqlite3.connect(self.db)
        other.execute("BEGIN EXCLUSIVE")
        try:
            code = self.run_mv(a, self.music / "b.mp3")
        finally:
            other.rollback()
            other.close()
        self.assertUnchanged(code, before)
        self.assertIn("locked", self.err)


class Ordering(Base):
    """Exit status 0 only after the move is done, the DB is committed, and
    the commit has been re-read and verified."""

    def test_order_of_operations(self):
        a = self.track("a.mp3")
        log = []
        real = {n: getattr(mixxxmv, n) for n in ("move_on_disk", "_commit", "check_db_fresh")}

        def spy(name):
            def wrapper(*args, **kwargs):
                log.append(name)
                return real[name](*args, **kwargs)
            return wrapper

        with contextlib.ExitStack() as stack:
            for name in real:
                stack.enter_context(mock.patch.object(mixxxmv, name, spy(name)))
            code = self.run_mv(a, self.music / "b.mp3")
        self.assertEqual(0, code)
        self.assertEqual(["move_on_disk", "_commit", "check_db_fresh"], log)

    def test_signals_are_held_back_while_a_move_is_half_done(self):
        got_through = False
        with self.assertRaises(KeyboardInterrupt):
            with mixxxmv.signals_deferred():
                os.kill(os.getpid(), signal.SIGINT)
                time.sleep(0.05)
                got_through = True
        self.assertTrue(got_through)


class OverwriteFaults(Base):
    """When overwriting fails part-way, the overwritten file must come back too."""

    def setUp(self):
        super().setUp()
        self.track("a.mp3")
        self.track("b.mp3", in_db=False)
        self.before = self.snapshot()

    def test_commit_fails(self):
        with mock.patch.object(mixxxmv, "_commit", side_effect=sqlite3.OperationalError("disk I/O error")):
            self.assertUnchanged(self.run_mv("a.mp3", "b.mp3", answers="y\n"), self.before)

    def test_commit_silently_does_not_persist(self):
        with mock.patch.object(mixxxmv, "_commit", lambda conn: conn.execute("ROLLBACK")):
            self.assertUnchanged(self.run_mv("a.mp3", "b.mp3", answers="y\n"), self.before)

    def test_rename_fails(self):
        real = os.rename

        def fail_second(x, y):  # first rename parks b.mp3; second (a -> b) fails
            if x.endswith("a.mp3"):
                raise PermissionError(13, "Permission denied")
            real(x, y)

        with mock.patch.object(mixxxmv, "_rename", fail_second):
            self.assertUnchanged(self.run_mv("a.mp3", "b.mp3", answers="y\n"), self.before)

    def test_ctrl_c(self):
        with mock.patch.object(mixxxmv, "check_disk", side_effect=KeyboardInterrupt):
            self.assertUnchanged(self.run_mv("a.mp3", "b.mp3", answers="y\n"), self.before,
                                 expected_code=130)

    def test_cross_filesystem(self):
        real = os.rename

        def exdev_for_source(x, y):
            if x.endswith("a.mp3"):
                raise OSError(errno.EXDEV, "Invalid cross-device link")
            real(x, y)

        with mock.patch.object(mixxxmv, "_rename", exdev_for_source):
            code = self.run_mv("a.mp3", "b.mp3", answers="y\n")
        self.assertMoved(code, self.before, {self.music / "a.mp3": self.music / "b.mp3"},
                         replaced=[self.music / "b.mp3"])

    def test_cross_filesystem_copy_fails(self):
        real = os.rename

        def exdev_for_source(x, y):
            if x.endswith("a.mp3"):
                raise OSError(errno.EXDEV, "Invalid cross-device link")
            real(x, y)

        with mock.patch.object(mixxxmv, "_rename", exdev_for_source), \
                mock.patch.object(mixxxmv, "copy_entry", side_effect=OSError(errno.ENOSPC, "No space")):
            self.assertUnchanged(self.run_mv("a.mp3", "b.mp3", answers="y\n"), self.before)

    def test_undo_fails_says_where_the_overwritten_file_is(self):
        calls = []

        def rename(x, y):
            calls.append(x)
            if len(calls) > 2:  # park b, move a; then moving back fails
                raise OSError(5, "Input/output error")
            os.rename(x, y)

        with mock.patch.object(mixxxmv, "_rename", rename), \
                mock.patch.object(mixxxmv, "_commit", side_effect=sqlite3.OperationalError("disk full")):
            code = self.run_mv("a.mp3", "b.mp3", answers="y\n")
        self.assertEqual(2, code)
        parked = [n for n in os.listdir(self.music) if n.startswith(".mixxxmv-replaced-")]
        self.assertEqual(1, len(parked))
        self.assertIn(parked[0], self.err)
        self.assertEqual(b"audio data of b.mp3", (self.music / parked[0]).read_bytes())

    def test_overwritten_file_cannot_be_removed(self):
        real_remove = mixxxmv.remove_entry

        def no_remove(path):
            if ".mixxxmv-replaced-" in path:
                raise PermissionError(13, "Permission denied")
            real_remove(path)

        with mock.patch.object(mixxxmv, "remove_entry", no_remove):
            code = self.run_mv("a.mp3", "b.mp3", answers="y\n")
        self.assertEqual(0, code)
        self.assertIn("could not remove the overwritten file", self.err)
        self.assertEqual(b"audio data of a.mp3", (self.music / "b.mp3").read_bytes())
        self.assertEqual([(str(self.music / "b.mp3"),)], self.sql("SELECT location FROM track_locations"))


class CrossFilesystem(Base):
    """os.rename fails with EXDEV across filesystems: copy, verify, then delete."""

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(mixxxmv, "_rename",
                                    side_effect=OSError(errno.EXDEV, "Invalid cross-device link"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_file(self):
        a = self.track("a.mp3")
        (self.tmp / "usb").mkdir()
        before = self.snapshot()
        code = self.run_mv(a, self.tmp / "usb")
        self.assertMoved(code, before, {a: self.tmp / "usb/a.mp3"})

    def test_directory(self):
        self.track("album/a.mp3")
        self.track("album/sub/b.mp3")
        (self.music / "album/link").symlink_to("a.mp3")
        (self.tmp / "usb").mkdir()
        before = self.snapshot()
        code = self.run_mv("album", self.tmp / "usb")
        self.assertMoved(code, before, {self.music / "album": self.tmp / "usb/album"})

    def test_copy_fails_part_way(self):
        self.track("album/a.mp3")
        self.track("album/b.mp3")
        before = self.snapshot()
        real_copy = mixxxmv.copy_entry

        def copy_then_fail(src, dst):
            real_copy(src, dst)
            raise OSError(errno.ENOSPC, "No space left on device")

        with mock.patch.object(mixxxmv, "copy_entry", copy_then_fail):
            self.assertUnchanged(self.run_mv("album", self.tmp / "album"), before)
        self.assertIn("No space left", self.err)

    def test_copy_is_truncated(self):
        self.track("album/a.mp3")
        before = self.snapshot()
        real_copy = mixxxmv.copy_entry

        def truncated_copy(src, dst):
            real_copy(src, dst)
            with open(os.path.join(dst, "a.mp3"), "r+b") as f:
                f.truncate(3)

        with mock.patch.object(mixxxmv, "copy_entry", truncated_copy):
            self.assertUnchanged(self.run_mv("album", self.tmp / "album"), before)
        self.assertIn("bytes", self.err)

    def test_commit_fails_after_copy(self):
        a = self.track("a.mp3")
        before = self.snapshot()
        with mock.patch.object(mixxxmv, "_commit", side_effect=sqlite3.OperationalError("disk I/O error")):
            self.assertUnchanged(self.run_mv(a, self.tmp / "a.mp3"), before)

    def test_original_cannot_be_removed(self):
        a = self.track("a.mp3")
        real_remove = mixxxmv.remove_entry

        def no_remove(path):
            if path == str(a):
                raise PermissionError(13, "Permission denied")
            real_remove(path)

        with mock.patch.object(mixxxmv, "remove_entry", no_remove):
            code = self.run_mv(a, self.tmp / "a.mp3")
        self.assertEqual(0, code)
        self.assertIn("could not remove the original", self.err)
        self.assertTrue(a.exists())
        self.assertEqual([(str(self.tmp / "a.mp3"),)], self.sql("SELECT location FROM track_locations"))


# ============================================================================
# Database handling and safety checks
# ============================================================================

class Database(Base):
    def test_no_backup_or_other_files_are_written(self):
        a = self.track("a.mp3")
        self.assertEqual(0, self.run_mv(a, self.music / "b.mp3"))
        self.assertEqual(["mixxxdb.sqlite"], os.listdir(self.db.parent))

    def test_extra_rows_changed_inside_the_transaction_are_detected(self):
        a = self.track("a.mp3")
        self.track("other.mp3")
        before = self.snapshot()
        real_apply = mixxxmv.apply_updates

        def apply_and_more(conn, updates, which):
            real_apply(conn, updates, which)
            if which == "new":
                conn.execute("UPDATE library SET bpm = 1 WHERE id = 2")

        with mock.patch.object(mixxxmv, "apply_updates", apply_and_more):
            self.assertUnchanged(self.run_mv(a, self.music / "b.mp3"), before)
        self.assertIn("rows were changed, expected exactly 1", self.err)

    def test_wal_mode_database(self):
        conn = sqlite3.connect(self.db)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.close()
        a = self.track("a.mp3")
        before = self.snapshot()
        code = self.run_mv(a, self.music / "b.mp3")
        self.assertMoved(code, before, {a: self.music / "b.mp3"})

    def test_mixxx_running(self):
        a = self.track("a.mp3")
        before = self.snapshot()
        with mock.patch.object(mixxxmv, "mixxx_is_running", return_value=True):
            self.assertUnchanged(self.run_mv(a, self.music / "b.mp3"), before)
        self.assertIn("Mixxx is running", self.err)

    def test_database_missing(self):
        a = self.track("a.mp3")
        before = self.snapshot()
        self.db.unlink()
        self.assertEqual(1, self.run_mv(a, self.music / "b.mp3"))
        self.assertFalse(self.db.exists(), "an empty database must not be created")
        self.assertEqual(before[1], self.disk_snapshot())

    def test_not_a_mixxx_database(self):
        a = self.track("a.mp3")
        self.db.unlink()
        sqlite3.connect(self.db).close()
        disk = self.disk_snapshot()
        self.assertEqual(1, self.run_mv(a, self.music / "b.mp3"))
        self.assertIn("does not look like a Mixxx", self.err)
        self.assertEqual(disk, self.disk_snapshot())

    def test_not_a_database_at_all(self):
        a = self.track("a.mp3")
        self.db.write_bytes(b"this is not sqlite" * 100)
        disk = self.disk_snapshot()
        self.assertEqual(1, self.run_mv(a, self.music / "b.mp3"))
        self.assertEqual(disk, self.disk_snapshot())


# ============================================================================
# The real command, run through a shell
# ============================================================================

class CommandLine(Base):
    def setUp(self):
        super().setUp()
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        (self.bin / "mixxxmv").symlink_to(SCRIPT)
        self.pgrep(running=False)

    def pgrep(self, running):
        p = self.bin / "pgrep"
        p.write_text(f"#!/bin/sh\nexit {0 if running else 1}\n")
        p.chmod(0o755)

    def shell(self, command):
        env = dict(os.environ, PATH=f"{self.bin}:{os.environ['PATH']}")
        result = subprocess.run(["bash", "-c", command], cwd=self.music, env=env,
                                capture_output=True, text=True, stdin=subprocess.DEVNULL)
        self.out, self.err = result.stdout, result.stderr
        return result.returncode

    def test_glob_into_directory(self):
        tracks = [self.track(f"source/{i} track.mp3") for i in range(4)]
        (self.tmp / "dest/mp3").mkdir(parents=True)
        before = self.snapshot()
        code = self.shell(f"mixxxmv --db-path '{self.db}' '{self.music}/source/'*.mp3 '{self.tmp}/dest/mp3/'")
        self.assertMoved(code, before, {t: self.tmp / "dest/mp3" / t.name for t in tracks})

    def test_find_xargs_with_target_directory(self):
        tracks = [self.track(f"source/{d}/{d}{i}.mp3") for d in "ab" for i in range(2)]
        (self.music / "flat").mkdir()
        before = self.snapshot()
        code = self.shell(f"find source -name '*.mp3' -print0 | "
                          f"xargs -0 mixxxmv --db-path '{self.db}' -t flat")
        self.assertMoved(code, before, {t: self.music / "flat" / t.name for t in tracks})

    def test_overwrite_answer_from_stdin(self):
        a = self.track("a.mp3")
        b = self.track("b.mp3", in_db=False)
        before = self.snapshot()
        code = self.shell(f"echo y | mixxxmv --db-path '{self.db}' a.mp3 b.mp3")
        self.assertMoved(code, before, {a: b}, replaced=[b])
        self.assertEqual("mixxxmv: overwrite 'b.mp3'? ", self.err)

    def test_overwrite_without_terminal_is_declined(self):
        self.track("a.mp3")
        self.track("b.mp3", in_db=False)
        before = self.snapshot()
        self.assertUnchanged(self.shell(f"mixxxmv --db-path '{self.db}' a.mp3 b.mp3"), before)

    def test_wildcard_files_across_directories(self):
        tracks = [self.track(f"{d}/{d}{i}.mp3") for d in ("Album A", "Album B") for i in range(2)]
        jpg = self.track("Album A/cover.jpg", in_db=False)
        (self.tmp / "flat").mkdir()
        before = self.snapshot()
        code = self.shell(f"mixxxmv --db-path '{self.db}' */*.mp3 ../flat")
        self.assertMoved(code, before, {t: self.tmp / "flat" / t.name for t in tracks})
        self.assertTrue(jpg.exists())

    def test_wildcard_directories(self):
        self.track("Album A/a.mp3")
        self.track("Album B/sub/b.mp3")
        self.track("Album C/c.jpg", in_db=False)
        (self.tmp / "dest").mkdir()
        before = self.snapshot()
        code = self.shell(f"mixxxmv --db-path '{self.db}' Album*/ ../dest/")
        self.assertMoved(code, before, {self.music / n: self.tmp / "dest" / n
                                        for n in ("Album A", "Album B", "Album C")})

    def test_wildcard_directories_including_the_destination(self):
        self.track("A/a.mp3")
        self.track("B/b.mp3")
        (self.music / "dest").mkdir()
        before = self.snapshot()
        code = self.shell(f"mixxxmv --db-path '{self.db}' */ dest/")
        self.assertEqual(1, code)
        self.assertIn("cannot move 'dest/' to a subdirectory of itself", self.err)
        self.assertWorld(self.expected_after(before, {self.music / "A": self.music / "dest/A",
                                                      self.music / "B": self.music / "dest/B"}))

    def test_wildcard_matching_nothing(self):
        self.track("a.flac")
        (self.music / "dest").mkdir()
        before = self.snapshot()
        self.assertUnchanged(self.shell(f"mixxxmv --db-path '{self.db}' *.mp3 dest"), before)
        self.assertIn("cannot stat '*.mp3'", self.err)

    def test_quoted_for_loop(self):
        tracks = [self.track(n) for n in ("a.mp3", "with space.mp3", "it's.mp3")]
        (self.tmp / "dest").mkdir()
        before = self.snapshot()
        code = self.shell(f'for f in *.mp3; do mixxxmv --db-path "{self.db}" "$f" ../dest || exit; done')
        self.assertMoved(code, before, {t: self.tmp / "dest" / t.name for t in tracks})

    def test_ls_for_loop_simple_names(self):
        """for FILE in `ls *.mp3`; do mixxxmv ${FILE} /some/path; done"""
        tracks = [self.track(n) for n in ("a.mp3", "b.mp3", "c.mp3")]
        (self.tmp / "dest").mkdir()
        before = self.snapshot()
        code = self.shell(f"for FILE in `ls *.mp3`; do mixxxmv --db-path '{self.db}' ${{FILE}} ../dest; done")
        self.assertMoved(code, before, {t: self.tmp / "dest" / t.name for t in tracks})

    def test_ls_for_loop_with_spaces_fails_safely(self):
        """Unquoted ${FILE} splits 'my track.mp3' into 'my' and 'track.mp3'
        (a shell problem, same as with mv): nothing must be damaged."""
        a = self.track("a.mp3")
        self.track("my track.mp3")
        (self.tmp / "dest").mkdir()
        before = self.snapshot()
        code = self.shell(f"for FILE in `ls *.mp3`; do mixxxmv --db-path '{self.db}' ${{FILE}} ../dest; done")
        self.assertNotEqual(0, code)
        self.assertIn("cannot stat 'my'", self.err)
        self.assertWorld(self.expected_after(before, {a: self.tmp / "dest/a.mp3"}))

    def test_while_read_loop(self):
        tracks = [self.track(n) for n in ("a.mp3", "with space.mp3")]
        (self.tmp / "dest").mkdir()
        before = self.snapshot()
        code = self.shell(f'ls *.mp3 | while IFS= read -r f; do mixxxmv --db-path "{self.db}" "$f" ../dest; done')
        self.assertMoved(code, before, {t: self.tmp / "dest" / t.name for t in tracks})

    def test_loop_exit_status_per_file(self):
        self.track("a.mp3")
        self.track("dest/a.mp3")  # clash with a library track
        self.track("b.mp3")
        code = self.shell(f'for f in a.mp3 b.mp3; do mixxxmv --db-path "{self.db}" "$f" dest; echo "$f=$?"; done')
        self.assertEqual(0, code)
        self.assertEqual("a.mp3=1\nb.mp3=0\n", self.out)

    def _start_at_prompt(self, command):
        """Start `command` in its own session; return once mixxxmv is waiting at a prompt."""
        env = dict(os.environ, PATH=f"{self.bin}:{os.environ['PATH']}")
        proc = subprocess.Popen(["bash", "-c", command], cwd=self.music, env=env, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)

        def cleanup():
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                pipe.close()

        self.addCleanup(cleanup)
        seen = b""
        while b"overwrite" not in seen:
            chunk = os.read(proc.stderr.fileno(), 100)
            self.assertTrue(chunk, f"no prompt: {seen!r}")
            seen += chunk
        time.sleep(0.1)
        return proc

    def test_ctrl_c_at_prompt(self):
        self.track("a.mp3")
        self.track("b.mp3", in_db=False)
        before = self.snapshot()
        proc = self._start_at_prompt(f"exec mixxxmv --db-path '{self.db}' a.mp3 b.mp3")
        os.killpg(proc.pid, signal.SIGINT)
        self.assertEqual(-signal.SIGINT, proc.wait(10))
        self.assertWorld(before)

    def test_kill_at_prompt(self):
        self.track("a.mp3")
        self.track("b.mp3", in_db=False)
        before = self.snapshot()
        proc = self._start_at_prompt(f"exec mixxxmv --db-path '{self.db}' a.mp3 b.mp3")
        os.killpg(proc.pid, signal.SIGTERM)
        self.assertEqual(-signal.SIGTERM, proc.wait(10))
        self.assertWorld(before)

    def test_ctrl_c_stops_a_shell_loop(self):
        self.track("a.mp3")
        self.track("dest/a.mp3", in_db=False)
        b = self.track("b.mp3")
        proc = self._start_at_prompt(
            f'for f in a.mp3 b.mp3; do mixxxmv --db-path "{self.db}" "$f" dest; done')
        os.killpg(proc.pid, signal.SIGINT)
        proc.wait(10)
        self.assertTrue(b.exists(), "the loop should have stopped before b.mp3")

    def test_mixxx_running(self):
        self.track("a.mp3")
        self.pgrep(running=True)
        before = self.snapshot()
        self.assertUnchanged(self.shell(f"mixxxmv --db-path '{self.db}' a.mp3 b.mp3"), before)
        self.assertIn("Mixxx is running", self.err)

    def test_refuses_to_run_on_other_systems(self):
        a = self.track("a.mp3")
        before = self.snapshot()
        for platform in ("darwin", "win32", "cygwin", "freebsd14"):
            with self.subTest(platform=platform):
                code = self.shell(
                    f"python3 -c 'import runpy, sys; sys.platform = \"{platform}\"; "
                    f"sys.argv = [\"mixxxmv\", \"--db-path\", \"{self.db}\", \"a.mp3\", \"b.mp3\"]; "
                    f"runpy.run_path(\"{SCRIPT}\", run_name=\"__main__\")'")
                self.assertUnchanged(code, before)
                self.assertIn(f"only works on Linux (this is {platform})", self.err)

    def test_help(self):
        self.assertEqual(0, self.shell("mixxxmv --help"))
        self.assertIn("SOURCE... DIRECTORY", self.out)


if __name__ == "__main__":
    unittest.main()
