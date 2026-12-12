## mixxxmv

Mixxx ([Mixxx](https://mixxx.org/)) doesn't recognise files that have been moved. It sees the original file has disappeared, and a completely new one has appeared. This means that you lose all your cue points, BPM info, etc. If you rename a directory containing hundreds or thousands of files, this can take a long time to recreate.

`mixxxmv` works exactly like `mv -i`, and updates the paths in the Mixxx database at the same time, so your tracks keep their cue points, BPM, play counts, playlists and crates.

**Linux only.** Don't use it on macOS or Windows. On those systems, filenames that differ in case (or, on macOS, in how accents are encoded) count as the same file. Mixxx may also store paths in a different form than you type them (on Windows, with `/` instead of `\`). In either case `mixxxmv` won't find the track in the database, and it will move the file without updating Mixxx, so the cue points are lost.

## Install
Copy `mixxxmv` to your `~/bin/` directory and make sure it is executable (`chmod +x ~/bin/mixxxmv`). Needs Python 3.7 or newer (standard library only).

Close Mixxx before using it; `mixxxmv` refuses to run while Mixxx is running.

## Usage
**Back up your Mixxx database before using `mixxxmv`.** Close Mixxx and copy the database file:

```sh
cp ~/.mixxx/mixxxdb.sqlite ~/.mixxx/mixxxdb.sqlite.backup
```

To restore it, close Mixxx and copy it back.

Then use it exactly as you would use `mv -i`:

```
mixxxmv SOURCE DEST
mixxxmv SOURCE... DIRECTORY
mixxxmv -t DIRECTORY SOURCE...
```

Like `mv`, it prints nothing when everything works.

### Moving to an unused location
```sh
mixxxmv "my track.mp3" "my renamed track.mp3"     # rename a file
mixxxmv "my track.mp3" ~/Music/House/              # move a file into a directory
mixxxmv "my track.mp3" ~/Music/House/new-name.mp3  # move and rename
mixxxmv Music/olddir Music/newdir                  # rename a directory (and everything in it)
mixxxmv Music/Album ~/Music/House/                 # move a directory into another one
mixxxmv /source/*.mp3 /dest/mp3/                   # move many files (and/or directories)
find incoming -name '*.flac' -print0 | xargs -0 mixxxmv -t ~/Music/flac
```

### Wildcards and loops
Wildcards are expanded by the shell, so `*.mp3`, `*/*.mp3` and `Album*/` all work. Prefer one call over a loop: `mixxxmv *.mp3 /some/path`. If you do loop, quote the variable, and don't loop over `ls`:
```sh
for f in *.mp3; do mixxxmv "$f" /some/path; done
```
`` for FILE in `ls *.mp3`; do mixxxmv ${FILE} /some/path; done `` splits `my track.mp3` into `my` and `track.mp3`. That's the shell, and `mv` has the same problem: those names fail with `cannot stat 'my'`.

A few things to know about loops:
* Ctrl-C stops the whole loop, not just the current file.
* In a `... | while read f` loop, an overwrite prompt reads its answer from the pipe, just as `mv -i` does.

### When the destination is already used
As with `mv -i`, you're asked first: `mixxxmv: overwrite 'b.mp3'?` Answer `y` to replace it. Any other answer, or no terminal to answer from, skips that source. You can only replace an empty directory, never a full one.

The one difference from `mv`: **a file that is itself a track in the Mixxx library is never overwritten**, because its cue points, playlists etc. would be lost. `mixxxmv` refuses with an error instead of asking. The same applies when Mixxx still has an entry for the destination path even though the file is gone. Move or delete such a track in Mixxx first.

### What gets updated in the database
* the track locations (`track_locations`)
* library folders (`directories`), if you move a folder Mixxx watches, or a folder that contains one
* cover art paths (`library.coverart_location`) that point at a moved image file

Files that aren't in the library (cover images, playlists, anything else) are simply moved, just like `mv`.

If the database stores a track under a symlinked path (for example `~/Music` → `/mnt/data/Music`), `mixxxmv` still finds it whichever of those paths you give it.

`--db-path PATH` uses a database other than `~/.mixxx/mixxxdb.sqlite` (it also finds the Flatpak location by itself).

## Safety
Each source is moved as one all-or-nothing step:

1. **Check first.** Before touching anything, it checks for problems such as an existing Mixxx entry at the destination, or moving a directory into itself.
2. **Update the database** inside an exclusive transaction, and check the update worked.
3. **Move the file.** A destination being overwritten is first renamed aside, not deleted. Across filesystems it copies, checks the copy, and only deletes the original once everything else has worked.
4. **Commit and verify.** It checks that exactly the planned rows were changed, and nothing else was. Then it re-reads the database through a fresh connection and checks every changed row.
5. **Undo on failure.** If anything goes wrong in steps 2–4, it rolls the database back, moves the file back where it was, and restores any file it was overwriting.

If even the undo fails, `mixxxmv` stops at once, says what state things are in (including where an overwritten file was parked), and exits with status 2.

`mixxxmv` doesn't back up your database itself; it relies on these transactions. That's why you should back it up yourself first (see [Usage](#usage)).

Exit status (as `mv`): `0` everything moved, `1` some sources were not moved (each was left untouched, including ones you said no to). Plus: `2` needs manual attention, `130` interrupted (the move in progress was undone).

## Tests
```sh
python3 -m unittest discover -s tests -v
```
The tests build a throwaway music tree and a database with Mixxx's schema (tracks, cue points, playlists, crates). They cover every way of calling the command and every overwrite answer. They also inject failures part-way through: commit errors, a commit that silently doesn't save, failed or partial copies, Ctrl-C, locked databases, and an undo that itself fails. After each run they compare the *whole* database and file tree with what's expected.
