from pathlib import Path

import resolver

MODERN_VDF = r'''
"libraryfolders"
{
	"0"
	{
		"path"		"/home/u/.local/share/Steam"
		"apps" { "228980" "1" }
	}
	"1"
	{
		"path"		"/mnt/games/SteamLibrary"
		"apps" { "949230" "1" }
	}
	"2"
	{
		"path"		"D:\\SteamLibrary"
	}
}
'''

LEGACY_VDF = r'''
"LibraryFolders"
{
	"TimeNextStatsReport"		"1600000000"
	"1"		"/mnt/old/Steam"
}
'''


def test_parse_modern_vdf():
    assert resolver.parse_libraryfolders(MODERN_VDF) == [
        "/home/u/.local/share/Steam", "/mnt/games/SteamLibrary", "D:\\SteamLibrary"]


def test_parse_legacy_vdf():
    assert resolver.parse_libraryfolders(LEGACY_VDF) == ["/mnt/old/Steam"]


def test_windows_candidates_fix_locallow_path():
    env = {"LOCALAPPDATA": r"C:\Users\ann\AppData\Local", "USERPROFILE": r"C:\Users\ann"}
    paths = resolver.windows_candidates(env)
    assert paths[0] == Path(r"C:\Users\ann") / "AppData" / "LocalLow" / resolver.GAME_SUBPATH
    assert all("LocalLow" in str(p) for p in paths)


def test_linux_finds_game_on_secondary_library(tmp_path):
    home = tmp_path / "home"
    root = home / ".local/share/Steam"
    (root / "steamapps").mkdir(parents=True)
    library = tmp_path / "mnt" / "games"
    (root / "steamapps" / "libraryfolders.vdf").write_text(
        f'"libraryfolders" {{ "0" {{ "path" "{root}" }} "1" {{ "path" "{library}" }} }}')
    game = library / resolver.PROTON_LOCALLOW / resolver.GAME_SUBPATH
    game.mkdir(parents=True)

    assert resolver.find_game_data_dir(platform="linux", home=home) == game


def test_linux_dedupes_symlinked_roots(tmp_path):
    home = tmp_path
    real = home / ".local/share/Steam"
    real.mkdir(parents=True)
    (home / ".steam").mkdir()
    (home / ".steam/steam").symlink_to(real)
    (home / ".steam/root").symlink_to(real)
    assert len(resolver.linux_steam_roots(home)) == 1


def test_flatpak_root_is_checked(tmp_path):
    flatpak = tmp_path / ".var/app/com.valvesoftware.Steam/.local/share/Steam"
    game = flatpak / resolver.PROTON_LOCALLOW / resolver.GAME_SUBPATH
    game.mkdir(parents=True)
    assert resolver.find_game_data_dir(platform="linux", home=tmp_path) == game


def test_nothing_found_returns_none(tmp_path):
    assert resolver.find_game_data_dir(platform="linux", home=tmp_path) is None
    assert resolver.candidate_paths(platform="darwin", home=tmp_path) == []


def test_ensure_subdirs(tmp_path):
    h, o = resolver.ensure_subdirs(tmp_path / "Cities Skylines II")
    assert h.is_dir() and o.is_dir()
    assert resolver.looks_like_game_dir(tmp_path / "Cities Skylines II")
