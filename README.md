# Photo Archive Cleanup

A desktop tool for finding duplicate and near-duplicate photos and videos in a
large family collection, then reviewing them side by side.

It finds copies that are **byte-identical**, **re-compressed**, **resized**,
**converted to another format** (JPEG ↔ PNG ↔ HEIC ↔ WebP…), **rotated or
mirrored**, **converted to black & white**, **slightly brightened** or
**lightly cropped** (about 3%). These are the usual leftovers from uploading
photos somewhere and downloading them again.

It also finds **videos** that share footage: full copies, re-encoded or resized
copies, and clips that were trimmed, cut or had something added.

```
┌──────────────────┬──────────────────────┬──────────────────┐
│                  │ MATCHES (list, ↑/↓)  │                  │
│  CURRENT IMAGE   │──────────────────────│  SELECTED MATCH  │
│                  │ COMPARISON           │                  │
│                  │ size, dims, dates…   │                  │
└──────────────────┴──────────────────────┴──────────────────┘
```

## Setup (Windows)

1. Install **Python 3.9 or newer** from <https://www.python.org/downloads/>.
   In the installer, tick **"Add python.exe to PATH"**.
2. Get this repository:
   ```bat
   git clone https://github.com/GTWillis1/photo-archive-cleanup.git
   ```
   (or use *Code → Download ZIP* on GitHub and unzip it).
3. Double-click **`setup.bat`** once. It creates a private Python environment
   in `.venv` and installs the dependencies.
4. Double-click **`run.bat`** and choose your photo folder. You can also drag
   the folder onto `run.bat`.

The first run reads every photo, which takes roughly 1–3 minutes per 10,000
photos on an SSD. A network drive or USB HDD is slower. Results are cached, so
later runs only re-read new or changed files and start in seconds. Use
**Rescan** to pick up files you added or changed outside the tool.

On macOS or Linux:
```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python dedupe.py "/path/to/photos"
```

**Updating from the photo-only version?** Get the new files, then run
`setup.bat` again to install video support. Your existing cache and "done"
marks are kept.

## Photos, videos or both

Choose what to go through with **Compare** at the top left. Videos are only
scanned once you pick *Videos* or *Both*. Each choice remembers its own place.

## Keyboard shortcuts

| Key | Action |
|---|---|
| **Space** / → | Next image to search |
| **Backspace** / ← | Previous image |
| **↑ / ↓** (PgUp/PgDn) | Select a match in the list |
| **Delete** or **D** | Remove the selected match |
| **A** | Remove **all** listed matches (keep the current image) |
| **Shift+Delete** or **X** | Remove the current image (keep the matches) |
| **Enter** or **M** | Mark the current image and its matches as **done**, then go to the next one |
| **Ctrl+Z** | Undo the last remove or mark-done (multi-level) |
| **E** / **Shift+E** | Show the selected match or the current image in Explorer |
| **P** | Videos: play / pause both |
| **,** / **.** | Videos: jump back / forward 5 seconds (with **Shift**: ½ second) |
| **S** | Videos: switch the sound between current, match and off |
| **[** / **]** | Lower / raise the minimum confidence by 5% |
| **F1** / **H** | Help |

Every action also has a button. Double-click an image to open it in your
normal viewer. If a video can't play in the app, that is the fallback.

By default, navigation **skips images that have no duplicates** and **images
already marked done**. You can untick either option in the toolbar to step
through every file. Your position is saved, so you can quit and resume later.

## Removing files is reversible

"Remove" never deletes anything. The file is **moved** into
`<your photo folder>\_removed_duplicates\`, keeping its original subfolder
structure. Every move is logged in `_removed_duplicates\removal_log.csv`, and
**Ctrl+Z** puts files back. The scanner ignores this folder. Once you're
happy with the cleanup, delete the folder yourself (or move it somewhere
else first as a final backup).

Use `--holding-dir "E:\dupes"` to put removed files somewhere else.

## How matching works

When a photo is first read, the tool computes:

* a **content hash** of the file's bytes, which catches exact copies.
* a **perceptual hash (pHash)**, a 64-bit fingerprint of the image's
  structure. Re-compression, resizing and format changes leave it almost
  unchanged.
* a **gradient hash (dHash)**, a second, independent fingerprint.
* both fingerprints in **all 8 orientations**, so rotated and mirrored copies
  match. EXIF orientation tags are applied first.
* a small **colour signature**, which separates look-alikes that differ only in
  colour. It is ignored when one image is black & white, so B&W copies still
  match.

Every photo is then compared with **every other photo**. This is an
exhaustive search, not an approximate index, so nothing is missed because of
indexing shortcuts. It is fast: 10,000 photos × 8 orientations take about
0.2 s, and 20,000 take about 0.8 s.

### Confidence

Each match gets a **confidence from 0 to 100%** that it is a copy of the same
photo. It combines the pHash, dHash and colour differences. **Minimum
confidence** in the toolbar filters the list **instantly**, with no
re-matching, and the match list header shows how many matches fall below
your setting.

Results on the bundled test set (136 photos × 11 kinds of altered copy, plus
deliberately confusing look-alikes):

| Minimum confidence | Real copies found | Look-alikes shown |
|---|---|---|
| 90% (near-identical only) | ~85% (misses most crops, quarter-size) | very few |
| 75% (strict) | ~96% | few |
| **50% (balanced, default)** | **~99.6%** | moderate |
| 35% (thorough) | ~100% | many |

Labels in the list: *Exact copy* (same bytes) → *Visually identical* →
*Near-identical* → *Very likely* → *Likely* → *Possible* → *Weak*. Look-alikes
whose colours differ are labelled *Similar, colours differ* and sorted last.
Below about 60%, the suggestion box warns you that the match may be a
*similar* shot (a burst or re-take) rather than a copy.

**Matching settings…** (toolbar) sets the **search depth**: which pairs get a
confidence score at all (maximum pHash distance, default 16, up to 24).
Raising it finds more heavily edited or cropped copies. Changing it re-runs
the comparison but doesn't re-read files.

Both settings can also be set before the first run:
```bat
run.bat "D:\Family Photos" --min-confidence 60 --max-distance 20
```

### Keep-which suggestion

The comparison pane highlights the better value in green. It also suggests
which copy to keep, in this order: higher resolution → has the original camera
EXIF → larger file (less compression) → older modified date. It is only a
hint; you decide.

## Videos

The tool compares what the picture looks like 8 times per second, so a trimmed
clip is recognised wherever it sits in the longer video. Each match says how
the two relate:

* *Visually identical / Near-identical / …*: the same video from start to end.
* *Trimmed clip*: the match is only part of the current video.
* *Longer version*: the match contains the current video, plus more.
* *Shares footage*: each has something the other doesn't, for example an added
  title or a different cut.

The comparison pane shows which part is shared, plus duration, codec, bitrate
and sound. **Play** runs both videos together, lined up on the shared footage;
the timeline follows the current video, and a clip waits for its place in it.
**Remove all matches** asks first if a match has footage the current video lacks.

On the synthetic test set (10 scenes × 22 kinds of copy), all 221 copies were
found at 50% confidence with no wrong matches. Real footage will vary: two
recordings of the same still scene, for example, can look alike.

The first video scan has to decode every video, so it takes much longer than
photos, especially for 4K. You can cancel it; finished videos are kept, and the
next scan picks up from there. Sound is not compared, and sped-up, slowed-down
or heavily cropped videos may be missed.

## Supported formats

**Video:** MP4, M4V, MOV, AVI, WMV, ASF, MPG/MPEG, VOB, MTS/M2TS, TS, MOD/TOD,
MKV, WebM, FLV, 3GP, OGV, DV, RM/RMVB and others, using a bundled decoder.
Copy-protected files can't be read.

**Photos:** JPEG, PNG, HEIC/HEIF (iPhone), AVIF, WebP, TIFF, BMP, GIF, PSD (flattened),
JPEG 2000, and camera RAW (CR2/CR3, NEF, ARW, DNG, ORF, RW2, RAF, PEF…) through
`rawpy`. If `rawpy` won't install, delete its line from `requirements.txt` and
RAW files are skipped. Files that can't be decoded still take part in
exact-copy matching.

## Command-line options

```
python dedupe.py [folder] [--min-confidence PCT] [--max-distance N]
                 [--holding-dir DIR] [--workers N] [--rescan] [--db FILE]
                 [--media photos|videos|both] [--report out.csv]
```

* `--report out.csv` indexes the folder and writes every duplicate pair to a
  CSV, with no GUI.
* `--media photos|videos|both` chooses what to compare.
* `--rescan` re-reads every file and ignores the cache.
* The cache lives in `%LOCALAPPDATA%\photo-dedupe\` (or `~/.photo-dedupe/`).

If something goes wrong when using `run.bat`, which hides the console, run
`.venv\Scripts\python dedupe.py` from a Command Prompt to see the error.

## Limitations

* Heavy crops (more than ~10%), collages, or strong filters and edits may score
  low or be missed. Try a lower minimum confidence or a higher search depth.
* Bursts and re-takes of the same scene can look like duplicates at low
  confidence settings. Check the side-by-side view before removing.
* Photos are never compared with videos.

## Development

```bash
python tests/make_testset.py "<folder of source photos>" testdata/library
python tests/evaluate.py testdata/library        # recall / false-positive table
python tests/gui_smoke.py testdata/library shots # drives the GUI with key presses

python tests/test_index.py                       # scanning and cache checks
python tests/make_videoset.py "<source photos>" testdata/videos  # needs ffmpeg
python tests/evaluate_videos.py testdata/videos
python tests/gui_video_smoke.py testdata/library testdata/videos shots
```

Code layout: `photodedupe/imaging.py` (decoding, hashing, metadata),
`index.py` (scanning + SQLite cache), `matcher.py` (all-pairs comparison,
confidence), `video.py` (video decoding and fingerprints), `videomatch.py`
(shared footage), `player.py` (playback), `actions.py` (safe removal + undo), `gui.py` (Qt window),
`report.py` (CSV mode).
