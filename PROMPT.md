# Build prompt — reviewed and revised

The original prompt was written by Gemini. This file gives the review first, then the
revised prompt the app was built from.

## What changed and why

| # | Original | Problem | Revision |
|---|----------|---------|----------|
| 1 | Fixed 3×3 grid of z13 tiles "closely approximates" 14,336 m | Only near the equator. A Mercator tile's ground width shrinks with cos(lat): 3 tiles ≈ 14.7 km at 0°, **10.4 km at 45°**, 7.3 km at 60°. The grid is also anchored to the tile that contains the point, so the map is off-centre by up to half a tile. | Compute the exact 14,336 m box around the point in Mercator pixels, fetch every tile that touches it, and crop to sub-pixel precision. |
| 2 | Min-max normalize elevation to 0–65535 | This throws away real heights. With the editor's default 4096 m height scale, a town with 20 m of relief becomes 4 km mountains. | Default **true scale**: base = floor(min), scale = 4096 m, which grows in 256 m steps only if the relief is taller. Min-max is kept as an opt-in "Stretch" mode. |
| 3 | `%LOCALAPPDATA%..\LocalLow` | The path separator is missing, so the path is malformed. | `%USERPROFILE%\AppData\LocalLow\…`, with `%LOCALAPPDATA%\..\LocalLow` as a fallback. |
| 4 | "satellite/map overlay tiles" | The only source named is OSM street tiles. There's no free satellite source with terms that allow this. | Say "street-map overlay"; the overlay is a tracing guide. |
| 5 | Resize the 16-bit image with BICUBIC | Quantizing first and resampling second loses precision, and older Pillow can't bicubic-resize `I;16`. Bicubic can also overshoot at cliffs. | Resample float32 metres, clip to the source range, and quantize last. |
| 6 | "Separate daemon thread" | It doesn't say that Tk widgets must never be touched from that thread, which is the usual cause of random crashes. | The worker posts to a `queue.Queue`, and the UI drains it with `after()`. |
| 7 | 768 px of source stretched to 4096 | That's a 5× upscale of the overlay, too blurry to trace streets. | Overlay at z14. Elevation stays at z13, which already beats the ~30 m SRTM source. |
| 8 | — | No mention of the OSM tile or Nominatim usage policies. | Identifying User-Agent, at most 2 concurrent OSM connections, a disk cache, one geocode per run, and attribution in the UI and metadata. |
| 9 | — | Undefined behaviour for existing files, partial writes, bad coordinates and polar latitudes. | Confirm before overwriting, write via temp file then rename, range-check `lat, lon` input, reject latitudes Mercator can't show. |
| 10 | — | Linux roots are missing Snap and Debian; the VDF parser only handles the modern format. | Added the Snap/Debian roots, the legacy flat VDF, `config/libraryfolders.vdf`, and dedupe across the `~/.steam` symlinks. |
| 11 | `--onefile` | customtkinter's theme JSON isn't bundled by default, so the exe crashes on launch. | `--collect-data customtkinter`. |
| 12 | — | No tests. | Offline pytest suite with fake tile servers. |

Not changed: the stack, the three-module split, the Terrarium decode formula, the
4096² output specs, and the metadata file.

---

## Revised prompt

Build a cross-platform desktop app, **CS2 Real-World Map Importer**. The user enters an
address, a place name or `lat, lon`. The app fetches real elevation and a street-map
overlay for the 14,336 m × 14,336 m area centred on that point, converts them to
Cities: Skylines II map-editor formats, and writes them into the game's data folder on
Windows or Linux (Steam/Proton).

### Stack
Python 3.10+, `customtkinter` (dark mode), `numpy`, `pillow`, `requests`. It must bundle
with `pyinstaller --noconsole --onefile --collect-data customtkinter`.

### 1. Game folder resolver (`resolver.py`, no GUI imports)
- Windows: `%USERPROFILE%\AppData\LocalLow\Colossal Order\Cities Skylines II`, falling
  back to `%LOCALAPPDATA%\..\LocalLow\…`.
- Linux: Steam roots `~/.local/share/Steam`, `~/.steam/steam`, `~/.steam/root`,
  `~/.steam/debian-installation`, Flatpak
  `~/.var/app/com.valvesoftware.Steam/.local/share/Steam`, Snap
  `~/snap/steam/common/.local/share/Steam`. Each root is a library. Add every `"path"` from
  `steamapps/libraryfolders.vdf` and `config/libraryfolders.vdf`, supporting both the
  nested and legacy flat formats and unescaping `\\`. Dedupe by resolved path. For each
  library, check
  `steamapps/compatdata/949230/pfx/drive_c/users/steamuser/AppData/LocalLow/Colossal Order/Cities Skylines II`.
- Return the first candidate that exists, otherwise None. The folder only exists after
  the game has been launched once, so the GUI falls back to Browse. Create
  `Heightmaps/` and `Overlays/` only when writing.

### 2. Location and framing (`pipeline.py`)
- If the input parses as `lat, lon`, use it directly and range-check it. Otherwise make
  one Nominatim `/search` request (`format=jsonv2&limit=1`) with a User-Agent that
  identifies the app.
- Frame: project the point to continuous Web Mercator pixels at zoom z. Half the box is
  `7168 m / (40075016.686 · cos(lat) / (256 · 2^z))` pixels. Fetch every tile touching
  the box (wrap x at the antimeridian; reject boxes past ±85.05°), stitch them, then crop
  and resample in one step with `Image.resize(size, box=...)`.

### 3. Data
- Elevation: z13 Terrarium tiles from
  `https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png`, decoded as
  `(R·256 + G + B/256) − 32768` metres. Up to 8 parallel requests.
- Overlay (optional): z14 `https://tile.openstreetmap.org/{z}/{x}/{y}.png`, with at most
  2 concurrent requests.
- For every request: 3 retries with backoff on timeouts, 429 and 5xx; a (10 s, 30 s)
  timeout; and a 7-day disk cache in the user cache directory.

### 4. Output
- Heightmap: resample float32 metres with bicubic to 4096², clip to the source min/max,
  then map to uint16 as `(elev − base) / height_scale · 65535`.
  - True scale (default): `base = floor(min)`, `height_scale = 4096 m` (the editor
    default), raised to the next 256 m step if the relief is taller.
  - Stretch (opt-in): `base = min`, `height_scale = max − min`.
  - Save as a 16-bit greyscale PNG.
- Overlay: bilinear RGB 4096² PNG.
- `Heightmaps/<slug>_meta.txt`: location, centre, min/max/delta, the editor Height Scale
  to set, the elevation that pixel 0 stands for, where real sea level lands (if it's on
  the map), file paths, and data attribution.
- Write every file to a temp file in the same folder, then `os.replace` it into place.

### 5. GUI (`app.py`)
- Folder field, auto-detected on launch, with Browse and a live "found / doesn't look
  right" hint.
- Location field (Enter starts a run), a True scale / Stretch toggle, and an overlay
  checkbox.
- A Generate & Install button that is disabled while running, a progress bar, and a
  status line. Show attribution in the footer.
- Run the work on a daemon thread that only posts messages to a `queue.Queue`; the Tk
  thread polls that queue with `after(100)`. Confirm before overwriting existing files.
- Error dialogs with distinct titles for location not found, network problems
  (including timeouts) and write failures. Anything unexpected also gets a dialog,
  never a silent failure.

### 6. Tests
pytest, fully offline: VDF parsing (both formats), Linux discovery on a fake home
(secondary library, Flatpak, symlinked roots), Windows paths, the slippy formula, box
size at several latitudes, the Terrarium round-trip, height mapping (true scale, tall
relief, stretch, flat terrain), and an end-to-end `generate()` with fake tile servers
that checks the output modes and sizes and that no temp files are left behind.
