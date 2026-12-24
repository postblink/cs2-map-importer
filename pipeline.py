"""Fetch real-world terrain and a street-map overlay and export them for the CS2 editor.

Pipeline, in order:

1. **Locate**: parse ``"lat, lon"`` directly, otherwise geocode through Nominatim.
2. **Frame**: compute the exact 14,336 m square around that point in Web Mercator
   pixel space. Because a Mercator pixel shrinks with ``cos(latitude)``, a fixed tile
   count would cover a different ground area at every latitude, so the tile set is
   derived from the box instead of the other way round.
3. **Fetch**: download every tile touching the box (with retries and a disk cache),
   stitch them into one canvas.
4. **Crop + resample**: one ``Image.resize(box=...)`` call crops the canvas to the
   sub-pixel box and resamples to 4096 × 4096. Elevation is resampled as 32-bit float
   *before* quantizing, so no precision is lost to an intermediate 16-bit image.
5. **Map heights**: convert metres to 16-bit values using a height scale that
   matches the editor's setting (default 4096 m = true scale), and record the
   numbers the user needs to type into the editor.
6. **Write**: heightmap PNG, overlay PNG and a metadata text file, each written to a
   temporary file first and then renamed, so a failure never leaves half a PNG in
   the game folder.

The module has no GUI imports. :func:`generate` is the single entry point the GUI
calls; it reports progress through a plain callback.
"""

from __future__ import annotations

import hashlib
import io
import math
import os
import re
import sys
import tempfile
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import numpy as np
import requests
from PIL import Image

import resolver

# --------------------------------------------------------------------------- constants

APP_NAME = "CS2-Map-Importer"
APP_VERSION = "1.0"
# Nominatim and the OSM tile servers require a User-Agent that identifies the app.
USER_AGENT = f"{APP_NAME}/{APP_VERSION} (+https://github.com/postblink/cs2-map-importer)"

NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
TERRARIUM_URL = "https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png"
OSM_TILE_URL = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"

PLAYABLE_SIZE_M = 14_336.0   # CS2 playable area edge length.
OUTPUT_PX = 4096             # CS2 heightmap / overlay edge length.
TILE_PX = 256
EARTH_CIRCUMFERENCE_M = 40_075_016.686
MAX_MERCATOR_LAT = 85.051_128_78

# Zoom 13 is ~19 m/px at the equator (~13.5 m at 45°), already finer than the
# ~30 m SRTM data behind most of the Terrarium set; going higher mostly multiplies
# tile count. The overlay goes one level higher so minor streets are drawn.
ELEVATION_ZOOM = 13
OVERLAY_ZOOM = 14

# The editor's default terrain height scale. A pixel value v maps to
# v / 65535 * height_scale metres above the map's base.
DEFAULT_HEIGHT_SCALE_M = 4096.0

ELEVATION_WORKERS = 8   # S3 open data: parallelism is fine.
OVERLAY_WORKERS = 2     # OSM tile policy: at most 2 concurrent connections.
REQUEST_TIMEOUT = (10, 30)  # (connect, read) seconds
RETRIES = 3
CACHE_TTL_S = 7 * 24 * 3600

ATTRIBUTION = (
    "Elevation: Terrain Tiles on AWS Open Data (Mapzen/Tilezen; sources incl. SRTM, "
    "GMTED, ETOPO1, USGS 3DEP). Overlay: (c) OpenStreetMap contributors, ODbL."
)

ProgressFn = Callable[[float, str], None]


# --------------------------------------------------------------------------- errors

class PipelineError(Exception):
    """Base class for every error the GUI should show the user as-is."""


class GeocodeError(PipelineError):
    """The location could not be resolved."""


class NetworkError(PipelineError):
    """A download failed after retries, or timed out."""


class OutputError(PipelineError):
    """The output folder could not be created or written."""


# --------------------------------------------------------------------------- locating

@dataclass(frozen=True)
class Location:
    lat: float
    lon: float
    label: str


_COORD_RE = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*[,;\s]\s*(-?\d+(?:\.\d+)?)\s*$")


def parse_coordinates(text: str) -> tuple[float, float] | None:
    """Parse ``"lat, lon"`` (comma, semicolon or space separated). None if not coordinates.

    Raises GeocodeError when it *is* a coordinate pair but out of range, so a typo
    like ``"140, 20"`` is reported instead of silently geocoded as an address.
    """
    m = _COORD_RE.match(text)
    if not m:
        return None
    lat, lon = float(m.group(1)), float(m.group(2))
    if not -90 <= lat <= 90 or not -180 <= lon <= 180:
        raise GeocodeError(f"Coordinates out of range: lat {lat}, lon {lon}. "
                           "Use 'latitude, longitude' order.")
    if abs(lat) > MAX_MERCATOR_LAT - 1:
        raise GeocodeError("Web Mercator tiles stop near ±85° latitude; "
                           "pick a location closer to the equator.")
    return lat, lon


def geocode(query: str, session: requests.Session) -> Location:
    """Resolve a free-text address or place name via Nominatim (one request)."""
    try:
        resp = session.get(
            NOMINATIM_URL,
            params={"q": query, "format": "jsonv2", "limit": 1},
            timeout=REQUEST_TIMEOUT,
        )
        resp.raise_for_status()
        results = resp.json()
    except requests.Timeout as exc:
        raise NetworkError("The geocoding service timed out. Check your connection "
                           "and try again.") from exc
    except (requests.RequestException, ValueError) as exc:
        raise NetworkError(f"Geocoding failed: {exc}") from exc
    if not results:
        raise GeocodeError(f"No place found for “{query}”. Try a fuller address, "
                           "or enter coordinates as 'lat, lon'.")
    hit = results[0]
    return Location(float(hit["lat"]), float(hit["lon"]), hit.get("display_name", query))


def resolve_location(text: str, session: requests.Session) -> Location:
    text = text.strip()
    if not text:
        raise GeocodeError("Enter an address, a place name, or 'lat, lon' coordinates.")
    coords = parse_coordinates(text)
    if coords:
        return Location(coords[0], coords[1], f"{coords[0]:.5f}, {coords[1]:.5f}")
    return geocode(text, session)


# --------------------------------------------------------------------------- projection

def tile_xy(lat: float, lon: float, zoom: int) -> tuple[int, int]:
    """Standard slippy-map tile indices containing (lat, lon)."""
    px, py = lonlat_to_global_px(lat, lon, zoom)
    return int(px // TILE_PX), int(py // TILE_PX)


def lonlat_to_global_px(lat: float, lon: float, zoom: int) -> tuple[float, float]:
    """Continuous Web Mercator pixel coordinates at ``zoom`` (256 px tiles)."""
    lat = max(-MAX_MERCATOR_LAT, min(MAX_MERCATOR_LAT, lat))
    n = TILE_PX * 2 ** zoom
    lat_rad = math.radians(lat)
    x = (lon + 180.0) / 360.0 * n
    y = (1.0 - math.log(math.tan(lat_rad) + 1.0 / math.cos(lat_rad)) / math.pi) / 2.0 * n
    return x, y


def meters_per_pixel(lat: float, zoom: int) -> float:
    """Ground distance covered by one Mercator pixel at this latitude and zoom."""
    return EARTH_CIRCUMFERENCE_M * math.cos(math.radians(lat)) / (TILE_PX * 2 ** zoom)


def playable_box_px(lat: float, lon: float, zoom: int,
                    size_m: float = PLAYABLE_SIZE_M) -> tuple[float, float, float, float]:
    """(x0, y0, x1, y1) in global pixels of the ``size_m`` square centred on the point.

    Mercator is conformal, so a square in pixels is a square on the ground. Scale
    drifts slightly across the box (about 0.2% top-to-bottom at 45°), which is well
    below what the editor can show.
    """
    cx, cy = lonlat_to_global_px(lat, lon, zoom)
    half = size_m / 2.0 / meters_per_pixel(lat, zoom)
    return cx - half, cy - half, cx + half, cy + half


def tile_range(box: tuple[float, float, float, float]) -> tuple[range, range]:
    """Tile columns and rows that intersect ``box`` (columns may run past the antimeridian)."""
    x0, y0, x1, y1 = box
    return (range(math.floor(x0 / TILE_PX), math.floor(x1 / TILE_PX) + 1),
            range(math.floor(y0 / TILE_PX), math.floor(y1 / TILE_PX) + 1))


# --------------------------------------------------------------------------- fetching

def default_cache_dir() -> Path:
    if sys.platform.startswith("win") and os.environ.get("LOCALAPPDATA"):
        return Path(os.environ["LOCALAPPDATA"]) / "cs2-map-importer" / "cache"
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "cs2-map-importer"


def make_session() -> requests.Session:
    session = requests.Session()
    session.headers["User-Agent"] = USER_AGENT
    adapter = requests.adapters.HTTPAdapter(pool_maxsize=ELEVATION_WORKERS)
    session.mount("https://", adapter)
    return session


def fetch_tile(session: requests.Session, url_template: str, z: int, x: int, y: int,
               cache_dir: Path | None) -> bytes:
    """Download one tile, retrying transient failures, via a small disk cache."""
    x %= 2 ** z  # wrap across the antimeridian
    url = url_template.format(z=z, x=x, y=y)
    cache_file = None
    if cache_dir is not None:
        cache_file = cache_dir / (hashlib.sha1(url.encode()).hexdigest() + ".png")
        try:
            if time.time() - cache_file.stat().st_mtime < CACHE_TTL_S:
                return cache_file.read_bytes()
        except OSError:
            pass

    last_exc: Exception | None = None
    for attempt in range(RETRIES):
        try:
            resp = session.get(url, timeout=REQUEST_TIMEOUT)
            if resp.status_code == 200:
                data = resp.content
                if cache_file is not None:
                    try:
                        cache_file.parent.mkdir(parents=True, exist_ok=True)
                        cache_file.write_bytes(data)
                    except OSError:
                        pass  # the cache is an optimisation, never a failure
                return data
            if resp.status_code not in (429, 500, 502, 503, 504):
                raise NetworkError(f"Tile server returned HTTP {resp.status_code} for {url}")
            last_exc = NetworkError(f"HTTP {resp.status_code} for {url}")
        except requests.Timeout as exc:
            last_exc = exc
        except requests.RequestException as exc:
            last_exc = exc
        if attempt < RETRIES - 1:
            time.sleep(1.5 * 2 ** attempt)

    if isinstance(last_exc, requests.Timeout):
        raise NetworkError(f"Timed out downloading map tiles ({url}). "
                           "Check your connection and try again.") from last_exc
    raise NetworkError(f"Could not download {url}: {last_exc}") from last_exc


def fetch_mosaic(session: requests.Session, url_template: str, zoom: int,
                 box: tuple[float, float, float, float], workers: int,
                 cache_dir: Path | None, progress: ProgressFn,
                 p_start: float, p_end: float, label: str,
                 ) -> tuple[dict[tuple[int, int], bytes], int, int]:
    """Fetch every tile intersecting ``box``. Returns (tiles, first_col, first_row)."""
    cols, rows = tile_range(box)
    if rows.start < 0 or rows.stop > 2 ** zoom:
        raise GeocodeError("The map area runs past the edge of the Mercator world; "
                           "pick a location closer to the equator.")
    coords = [(tx, ty) for ty in rows for tx in cols]
    tiles: dict[tuple[int, int], bytes] = {}
    progress(p_start, f"{label}: 0/{len(coords)} tiles")
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(fetch_tile, session, url_template, zoom, tx, ty, cache_dir):
                   (tx, ty) for tx, ty in coords}
        try:
            for done, fut in enumerate(as_completed(futures), start=1):
                tiles[futures[fut]] = fut.result()  # re-raises NetworkError
                progress(p_start + (p_end - p_start) * done / len(coords),
                         f"{label}: {done}/{len(coords)} tiles")
        except BaseException:
            # One tile failing fails the run, so drop the tiles still queued instead
            # of retrying each of them before the error can be reported.
            pool.shutdown(wait=False, cancel_futures=True)
            raise
    return tiles, cols.start, rows.start


# --------------------------------------------------------------------------- elevation

def decode_terrarium(rgb: np.ndarray) -> np.ndarray:
    """Terrarium RGB → metres: ``(R*256 + G + B/256) - 32768``."""
    rgb = rgb.astype(np.float32)
    return rgb[..., 0] * 256.0 + rgb[..., 1] + rgb[..., 2] / 256.0 - 32768.0


def build_elevation(tiles: dict[tuple[int, int], bytes], col0: int, row0: int,
                    box: tuple[float, float, float, float]) -> np.ndarray:
    """Stitch decoded tiles and resample the box to OUTPUT_PX² float32 metres."""
    ncols = max(tx for tx, _ in tiles) - col0 + 1
    nrows = max(ty for _, ty in tiles) - row0 + 1
    canvas = np.zeros((nrows * TILE_PX, ncols * TILE_PX), dtype=np.float32)
    for (tx, ty), data in tiles.items():
        rgb = np.asarray(Image.open(io.BytesIO(data)).convert("RGB"))
        oy, ox = (ty - row0) * TILE_PX, (tx - col0) * TILE_PX
        canvas[oy:oy + TILE_PX, ox:ox + TILE_PX] = decode_terrarium(rgb)

    local_box = _local_box(box, col0, row0)
    resized = Image.fromarray(canvas).resize(
        (OUTPUT_PX, OUTPUT_PX), Image.Resampling.BICUBIC, box=local_box)
    out = np.asarray(resized, dtype=np.float32)
    # Bicubic overshoots at sharp edges (cliffs, coastlines); never invent terrain
    # beyond what the source data contains.
    return np.clip(out, canvas.min(), canvas.max())


def build_overlay(tiles: dict[tuple[int, int], bytes], col0: int, row0: int,
                  box: tuple[float, float, float, float]) -> Image.Image:
    ncols = max(tx for tx, _ in tiles) - col0 + 1
    nrows = max(ty for _, ty in tiles) - row0 + 1
    canvas = Image.new("RGB", (ncols * TILE_PX, nrows * TILE_PX))
    for (tx, ty), data in tiles.items():
        canvas.paste(Image.open(io.BytesIO(data)).convert("RGB"),
                     ((tx - col0) * TILE_PX, (ty - row0) * TILE_PX))
    return canvas.resize((OUTPUT_PX, OUTPUT_PX), Image.Resampling.BILINEAR,
                         box=_local_box(box, col0, row0))


def _local_box(box, col0, row0):
    x0, y0, x1, y1 = box
    ox, oy = col0 * TILE_PX, row0 * TILE_PX
    return (x0 - ox, y0 - oy, x1 - ox, y1 - oy)


# --------------------------------------------------------------------------- height mapping

TRUE_SCALE = "true"    # keep real proportions at the editor's height scale
STRETCH = "stretch"    # spread min..max across the full 16-bit range


@dataclass(frozen=True)
class HeightMapping:
    mode: str
    min_m: float
    max_m: float
    base_m: float          # real elevation that pixel value 0 represents
    height_scale_m: float  # metres spanned by pixel values 0..65535

    @property
    def delta_m(self) -> float:
        return self.max_m - self.min_m

    @property
    def sea_level_in_game_m(self) -> float | None:
        """Where real-world sea level (0 m) lands in editor height, if on the map."""
        # "0.0 -" rather than unary minus: a base of exactly 0 must not print as -0.0.
        return 0.0 - self.base_m if self.min_m <= 0.0 else None


def compute_height_mapping(elev: np.ndarray, mode: str = TRUE_SCALE,
                           height_scale_m: float = DEFAULT_HEIGHT_SCALE_M) -> HeightMapping:
    lo, hi = float(elev.min()), float(elev.max())
    if mode == STRETCH:
        # Gemini's original behaviour, kept as an option. Only true-to-life if the
        # editor's height scale is then set to the delta.
        return HeightMapping(mode, lo, hi, lo, max(hi - lo, 1.0))
    if mode != TRUE_SCALE:
        raise ValueError(f"unknown height mode {mode!r}")
    base = math.floor(lo)
    scale = height_scale_m
    if hi - base > scale:
        # Relief taller than the scale (e.g. the Alps at 4096 m): grow the scale to
        # the next 256 m step and tell the user to match it in the editor.
        scale = math.ceil((hi - base) / 256.0) * 256.0
    return HeightMapping(mode, lo, hi, float(base), float(scale))


def elevation_to_uint16(elev: np.ndarray, mapping: HeightMapping) -> np.ndarray:
    norm = (elev - mapping.base_m) / mapping.height_scale_m
    return np.clip(np.rint(norm * 65535.0), 0, 65535).astype(np.uint16)


# --------------------------------------------------------------------------- output

def slugify(text: str, max_len: int = 48) -> str:
    """``"São Paulo, Brazil"`` → ``"sao_paulo_brazil"``; ``"-33.86, 151.2"`` → ``"-33_86_151_2"``."""
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^A-Za-z0-9-]+", "_", ascii_text).strip("_").lower()
    return slug[:max_len].rstrip("_") or "map"


@dataclass
class OutputPaths:
    heightmap: Path
    overlay: Path | None
    meta: Path

    def existing(self) -> list[Path]:
        return [p for p in (self.heightmap, self.overlay, self.meta) if p and p.exists()]


def output_paths(base_dir: Path, slug: str, with_overlay: bool = True) -> OutputPaths:
    """Where files for ``slug`` will be written (does not create anything)."""
    return OutputPaths(
        heightmap=base_dir / resolver.HEIGHTMAPS_DIR / f"{slug}.png",
        overlay=base_dir / resolver.OVERLAYS_DIR / f"{slug}.png" if with_overlay else None,
        meta=base_dir / resolver.HEIGHTMAPS_DIR / f"{slug}_meta.txt",
    )


def save_atomic(path: Path, write: Callable[[Path], None]) -> None:
    """Write via a temp file in the same folder, then rename over the target."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.stem}-", suffix=path.suffix)
    os.close(fd)
    tmp_path = Path(tmp)
    try:
        write(tmp_path)
        os.replace(tmp_path, path)
    finally:
        tmp_path.unlink(missing_ok=True)


def format_meta(location: Location, mapping: HeightMapping, paths: OutputPaths) -> str:
    sea = mapping.sea_level_in_game_m
    lines = [
        "CS2 Real-World Map Importer",
        f"Location:        {location.label}",
        f"Centre:          {location.lat:.6f}, {location.lon:.6f}",
        f"Playable area:   {PLAYABLE_SIZE_M:,.0f} m x {PLAYABLE_SIZE_M:,.0f} m",
        "",
        f"Minimum elevation: {mapping.min_m:,.1f} m",
        f"Maximum elevation: {mapping.max_m:,.1f} m",
        f"Height delta:      {mapping.delta_m:,.1f} m",
        "",
        "Recommended editor settings",
        f"  Height Scale:  {mapping.height_scale_m:,.0f} m",
        f"  Base level:    pixel value 0 = {mapping.base_m:,.1f} m real elevation",
    ]
    if mapping.mode == TRUE_SCALE:
        lines.append("  Terrain is exported at real proportions for the Height Scale above.")
        if mapping.height_scale_m != DEFAULT_HEIGHT_SCALE_M:
            lines.append(f"  NOTE: relief exceeds {DEFAULT_HEIGHT_SCALE_M:,.0f} m - "
                         "change the editor's Height Scale to match, or peaks will be clipped.")
    else:
        lines.append("  STRETCH mode: set Height Scale to the value above for real "
                     "proportions; anything else exaggerates or flattens the terrain.")
    if sea is not None:
        lines.append(f"  Sea level:     real sea level sits at {sea:,.1f} m editor height")
    else:
        lines.append("  Sea level:     the whole map is above real sea level; "
                     "place water sources by hand")
    lines += ["", "Files", f"  Heightmap: {paths.heightmap}"]
    if paths.overlay:
        lines.append(f"  Overlay:   {paths.overlay}")
    lines += ["", ATTRIBUTION, ""]
    return "\n".join(lines)


# --------------------------------------------------------------------------- entry point

@dataclass
class GenerateResult:
    location: Location
    mapping: HeightMapping
    paths: OutputPaths
    meta_text: str = field(repr=False)


def generate(query: str, base_dir: Path, *, with_overlay: bool = True,
             height_mode: str = TRUE_SCALE, slug: str | None = None,
             progress: ProgressFn = lambda f, m: None,
             session: requests.Session | None = None,
             cache_dir: Path | None = None) -> GenerateResult:
    """Run the whole pipeline. Raises PipelineError subclasses for user-facing errors."""
    session = session or make_session()
    cache_dir = default_cache_dir() if cache_dir is None else cache_dir
    slug = slug or slugify(query)

    progress(0.02, "Resolving location…")
    location = resolve_location(query, session)

    # Check the destination before spending a minute downloading.
    try:
        resolver.ensure_subdirs(base_dir)
    except OSError as exc:
        raise OutputError(f"Cannot create output folders in {base_dir}: {exc.strerror or exc}") from exc
    paths = output_paths(base_dir, slug, with_overlay)

    elev_end = 0.60 if with_overlay else 0.85
    box = playable_box_px(location.lat, location.lon, ELEVATION_ZOOM)
    tiles, c0, r0 = fetch_mosaic(session, TERRARIUM_URL, ELEVATION_ZOOM, box,
                                 ELEVATION_WORKERS, cache_dir, progress, 0.05, elev_end,
                                 "Elevation")
    progress(elev_end, "Building heightmap…")
    elevation = build_elevation(tiles, c0, r0, box)
    mapping = compute_height_mapping(elevation, height_mode)
    heightmap = elevation_to_uint16(elevation, mapping)
    del tiles, elevation

    overlay = None
    if with_overlay:
        obox = playable_box_px(location.lat, location.lon, OVERLAY_ZOOM)
        otiles, oc0, or0 = fetch_mosaic(session, OSM_TILE_URL, OVERLAY_ZOOM, obox,
                                        OVERLAY_WORKERS, cache_dir, progress, 0.62, 0.88,
                                        "Street overlay")
        progress(0.89, "Building overlay…")
        overlay = build_overlay(otiles, oc0, or0, obox)

    progress(0.93, "Writing files…")
    meta_text = format_meta(location, mapping, paths)
    try:
        # Pillow stores a uint16 array as mode "I;16", which PNG saves as 16-bit grey.
        save_atomic(paths.heightmap,
                    lambda p: Image.fromarray(heightmap).save(p, format="PNG"))
        if overlay is not None and paths.overlay is not None:
            save_atomic(paths.overlay, lambda p: overlay.save(p, format="PNG"))
        save_atomic(paths.meta, lambda p: p.write_text(meta_text, encoding="utf-8"))
    except OSError as exc:
        raise OutputError(f"Could not write to {base_dir}: {exc.strerror or exc}") from exc

    progress(1.0, "Done")
    return GenerateResult(location, mapping, paths, meta_text)
