# CS2 Real-World Map Importer

Type an address, a place name or `lat, lon`. The app produces a 4096 × 4096 16-bit
heightmap and a street-map overlay covering the Cities: Skylines II playable area
(14,336 m square) centred on that spot, and saves them straight into the game's
`Heightmaps/` and `Overlays/` folders.

The build prompt, with a review of the Gemini original, is in [PROMPT.md](PROMPT.md).

## Run

```bash
pip install -r requirements.txt
python app.py
```

On Linux you also need Tk: `sudo apt install python3-tk` (Debian/Ubuntu) or
`sudo dnf install python3-tkinter` (Fedora).

To print where the app looks for the game folder: `python resolver.py`.

## Using the result in CS2

1. In the map editor, open **Terrain → Import Heightmap** and pick the file named after
   your search.
2. Set **Height Scale** to the value in the success dialog, which is also in
   `Heightmaps/<name>_meta.txt`. For most places that's the default 4096 m, which
   gives real proportions.
3. Import the overlay from `Overlays/` as a tracing guide for roads.

**Height modes**

- **True scale** (default): terrain keeps its real proportions.
- **Stretch to full range**: spreads the lowest-to-highest points across the whole
  16-bit range. It has the most vertical detail, but it's only true to life if you set
  Height Scale to the delta shown.

## Build a single executable

```bash
pip install pyinstaller
pyinstaller --noconsole --onefile --name cs2-map-importer \
    --collect-data customtkinter app.py
```

`--collect-data customtkinter` is required: without it the bundled app can't find
customtkinter's theme files and exits on launch. Build on each OS you ship for;
PyInstaller doesn't cross-compile.

## Test

```bash
pip install pytest
pytest
```

The tests are fully offline. The tile servers are faked.

## Data and attribution

- Elevation: [Terrain Tiles on AWS](https://registry.opendata.aws/terrain-tiles/)
  (Terrarium encoding; sources include SRTM, GMTED, ETOPO1 and USGS 3DEP). Resolution is
  about 30 m in most of the world, so the 4096 px output is smooth rather than sharp.
- Overlay: © OpenStreetMap contributors, ODbL. The app follows the
  [tile usage policy](https://operations.osmfoundation.org/policies/tiles/): it sends an
  identifying User-Agent, uses at most 2 connections, and caches tiles for 7 days in
  `~/.cache/cs2-map-importer` or `%LOCALAPPDATA%\cs2-map-importer\cache`.
- Geocoding: [Nominatim](https://operations.osmfoundation.org/policies/nominatim/), one
  request per run.
