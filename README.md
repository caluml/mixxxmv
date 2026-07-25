## mixxxmv

Mixxx ([Mixxx](https://mixxx.org/)) doesn't recognise files that have been moved. It sees the original file has disappeared, and a completely new one has appeared. This means that you lose all your cue points, BPM info, etc. If you rename a directory containing hundreds or thousands of files, this can take a long time to recreate.


## Caution:

This has been tested a little but not extensively.
Back up your `~/.mixxx/mixxxdb.sqlite` file and audio files before using.

## Install
Copy to your `~/bin/` directory

## Usage
This script should be used as the Linux [mv]([url](https://man7.org/linux/man-pages/man1/mv.1.html)) command is used.

### Move/rename a file:
`mixxxmv ~/Music/my\ track.mp3 /home/music/Music/some-other-dir/my\ updated\ track.mp3`

### Move/rename a directory:
`mixxxmv Music/olddir Music/newdir`
