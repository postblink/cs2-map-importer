import io
import math

import numpy as np
import pytest
from PIL import Image

import pipeline as p


# ---------------------------------------------------------------- locating

@pytest.mark.parametrize("text, expected", [
    ("47.3769, 8.5417", (47.3769, 8.5417)),
    ("-33.86;151.21", (-33.86, 151.21)),
    ("40 -74", (40.0, -74.0)),
])
def test_parse_coordinates(text, expected):
    assert p.parse_coordinates(text) == expected


@pytest.mark.parametrize("text", ["Zurich", "10 Downing Street, London", "1600 Pennsylvania"])
def test_addresses_are_not_coordinates(text):
    assert p.parse_coordinates(text) is None


def test_out_of_range_coordinates_are_an_error_not_an_address():
    with pytest.raises(p.GeocodeError):
        p.parse_coordinates("140, 20")


# ---------------------------------------------------------------- projection

def test_tile_xy_matches_slippy_formula():
    lat, lon, z = 47.3769, 8.5417, 13
    n = 2 ** z
    x = math.floor((lon + 180) / 360 * n)
    lr = math.radians(lat)
    y = math.floor((1 - math.log(math.tan(lr) + 1 / math.cos(lr)) / math.pi) * 2 ** (z - 1))
    assert p.tile_xy(lat, lon, z) == (x, y)


@pytest.mark.parametrize("lat", [0.0, 30.0, 47.0, 60.0, -35.0])
def test_box_is_14336_m_at_every_latitude(lat):
    x0, y0, x1, y1 = p.playable_box_px(lat, 10.0, 13)
    width_m = (x1 - x0) * p.meters_per_pixel(lat, 13)
    assert width_m == pytest.approx(p.PLAYABLE_SIZE_M)
    assert (x1 - x0) == pytest.approx(y1 - y0)


def test_fixed_3x3_grid_would_be_wrong_away_from_equator():
    """Documents why the tile set is derived from the box (Gemini's spec used 3x3)."""
    three_tiles_m = 3 * p.TILE_PX * p.meters_per_pixel(47.0, 13)
    assert three_tiles_m < 0.75 * p.PLAYABLE_SIZE_M


def test_box_is_centred_on_point():
    lat, lon = 47.3769, 8.5417
    x0, y0, x1, y1 = p.playable_box_px(lat, lon, 13)
    assert ((x0 + x1) / 2, (y0 + y1) / 2) == pytest.approx(p.lonlat_to_global_px(lat, lon, 13))


# ---------------------------------------------------------------- fetching

def test_failed_tile_stops_the_remaining_downloads(monkeypatch):
    """A dead connection must surface after one tile's retries, not after all of them."""
    import threading

    import requests

    calls = []

    class DeadSession:
        def get(self, url, timeout=None):
            calls.append(url)
            threading.Event().wait(0.002)  # let the main thread see the first failure
            raise requests.ConnectionError("network is down")

    sleeps = []
    monkeypatch.setattr(p.time, "sleep", sleeps.append)
    box = p.playable_box_px(47.0, 8.0, p.OVERLAY_ZOOM)
    cols, rows = p.tile_range(box)
    total = len(cols) * len(rows)
    assert total > 50

    with pytest.raises(p.NetworkError):
        p.fetch_mosaic(DeadSession(), p.OSM_TILE_URL, p.OVERLAY_ZOOM, box, p.OVERLAY_WORKERS,
                       None, lambda f, m: None, 0.0, 1.0, "Street overlay")

    # Only tiles already in flight may finish their retries; the queue is dropped.
    assert len(calls) < total * p.RETRIES / 3
    # No back-off after the final attempt: nothing is retried after it.
    assert max(sleeps) < 1.5 * 2 ** (p.RETRIES - 1)


# ---------------------------------------------------------------- elevation math

def encode_terrarium(metres: np.ndarray) -> np.ndarray:
    v = metres + 32768.0
    r = np.floor(v / 256)
    g = np.floor(v - r * 256)
    b = np.floor((v - r * 256 - g) * 256)
    return np.stack([r, g, b], axis=-1).astype(np.uint8)


def test_decode_terrarium_roundtrip():
    metres = np.array([[-10.5, 0.0, 1234.25, 8848.0]], dtype=np.float32)
    assert np.allclose(p.decode_terrarium(encode_terrarium(metres)), metres, atol=1 / 256)


def test_true_scale_preserves_real_heights():
    elev = np.array([[100.4, 150.0], [200.0, 300.0]], dtype=np.float32)
    m = p.compute_height_mapping(elev, p.TRUE_SCALE)
    assert (m.base_m, m.height_scale_m) == (100.0, 4096.0)
    px = p.elevation_to_uint16(elev, m)
    back = px / 65535.0 * m.height_scale_m + m.base_m
    assert np.allclose(back, elev, atol=0.05)


def test_true_scale_grows_for_tall_relief():
    elev = np.array([[500.0, 5200.0]], dtype=np.float32)
    m = p.compute_height_mapping(elev, p.TRUE_SCALE)
    assert m.height_scale_m >= 4700 and m.height_scale_m % 256 == 0
    assert p.elevation_to_uint16(elev, m).max() < 65535  # nothing clipped


def test_stretch_uses_full_range():
    elev = np.array([[10.0, 30.0]], dtype=np.float32)
    m = p.compute_height_mapping(elev, p.STRETCH)
    assert p.elevation_to_uint16(elev, m).tolist() == [[0, 65535]]
    assert m.height_scale_m == pytest.approx(20.0)


def test_flat_terrain_does_not_divide_by_zero():
    elev = np.full((4, 4), 42.0, dtype=np.float32)
    for mode in (p.TRUE_SCALE, p.STRETCH):
        out = p.elevation_to_uint16(elev, p.compute_height_mapping(elev, mode))
        assert out.dtype == np.uint16


def test_sea_level_reported_only_when_on_map():
    coast = p.compute_height_mapping(np.array([[-20.0, 80.0]], dtype=np.float32))
    assert coast.sea_level_in_game_m == pytest.approx(20.0)
    inland = p.compute_height_mapping(np.array([[300.0, 400.0]], dtype=np.float32))
    assert inland.sea_level_in_game_m is None


def test_sea_level_at_base_zero_is_not_negative_zero():
    """A coast whose lowest point is exactly 0 m used to report "-0.0 m"."""
    mapping = p.compute_height_mapping(np.array([[0.0, 50.0]], dtype=np.float32))
    meta = p.format_meta(p.Location(1.0, 2.0, "coast"), mapping,
                         p.output_paths(p.Path("base"), "coast"))
    assert "real sea level sits at 0.0 m editor height" in meta


def test_slugify():
    assert p.slugify("São Paulo, Brazil") == "sao_paulo_brazil"
    assert p.slugify("   ") == "map"


# ---------------------------------------------------------------- end to end (offline)

def _png(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_generate_offline(tmp_path, monkeypatch):
    """Full pipeline with fake tile servers: file formats, sizes and metadata."""
    def fake_fetch(session, url_template, z, x, y, cache_dir):
        if "terrarium" in url_template:
            # A ramp: 1 m per global pixel eastward, so the output must slope.
            xs = (x * 256 + np.arange(256, dtype=np.float32)) % 5000
            metres = np.tile(xs, (256, 1))
            return _png(Image.fromarray(encode_terrarium(metres)))
        return _png(Image.new("RGB", (256, 256), (x % 256, y % 256, 99)))

    monkeypatch.setattr(p, "fetch_tile", fake_fetch)
    progress = []
    result = p.generate("47.3769, 8.5417", tmp_path / "CS2", cache_dir=None,
                        progress=lambda f, m: progress.append(f))

    hm = Image.open(result.paths.heightmap)
    assert hm.mode == "I;16" and hm.size == (4096, 4096)
    ov = Image.open(result.paths.overlay)
    assert ov.mode == "RGB" and ov.size == (4096, 4096)
    assert "Height Scale" in result.paths.meta.read_text()
    assert progress == sorted(progress) and progress[-1] == 1.0
    assert not list((tmp_path / "CS2").rglob(".*"))  # no temp files left behind


def test_unwritable_folder_raises_output_error(tmp_path, monkeypatch):
    blocker = tmp_path / "file"
    blocker.write_text("not a directory")
    with pytest.raises(p.OutputError):
        p.generate("47, 8", blocker / "CS2", cache_dir=None)
