from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from openttdgen import config

# The flat YAML subset


@pytest.mark.parametrize("text,match", [
    ("a:\n  b: 1\n", "indented"),
    ("just a line\n", "expected 'key: value'"),
])
def test_unsupported_syntax_is_refused_not_ignored(text, match) -> None:
    with pytest.raises(config.ConfigError, match=match):
        config.parse(text)


# Assembling the settings


def test_a_byte_order_mark_does_not_break_the_first_key(tmp_path) -> None:
    """Windows editors write one."""
    path = tmp_path / "openttdgen.yaml"
    path.write_bytes(b"\xef\xbb\xbftemplate: bom.scn\n")
    assert config.load(str(path))["template"] == "bom.scn"


def test_an_unknown_setting_is_reported(tmp_path) -> None:
    """Otherwise a typo silently falls back to the default."""
    path = tmp_path / "openttdgen.yaml"
    path.write_text("pmtile: oops\n", encoding="utf-8")
    with pytest.raises(config.ConfigError, match="unknown setting"):
        config.load(str(path))


def test_the_first_run_copies_the_template_and_keeps_the_copy(tmp_path, monkeypatch) -> None:
    shutil.copyfile(config.HOME / config.TEMPLATE_NAME, tmp_path / config.TEMPLATE_NAME)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.setattr(config, "HOME", tmp_path)
    monkeypatch.chdir(elsewhere)
    for key in ("pmtiles", "source"):
        monkeypatch.delenv("OPENTTDGEN_" + key.upper(), raising=False)

    settings = config.load()
    created = tmp_path / config.CONFIG_NAME
    assert settings["_path"] == str(created)
    assert settings["pmtiles"] == "pmtiles", "empty pmtiles must search PATH"
    assert settings["source"] == config.DEFAULTS["source"], "empty source must go online"

    created.write_text("pmtiles: C:\\tools\\pmtiles.exe\n", encoding="utf-8")
    assert config.load()["pmtiles"] == "C:\\tools\\pmtiles.exe"


# Bounding boxes


@pytest.mark.parametrize("text,match", [
    ("1,2,3", "min_lon,min_lat,max_lon,max_lat"),
    ("a,2,3,4", "must be numbers"),
    ("9,46,8,47", "longitudes"),
    ("8,-90,9,47", "latitudes"),
])
def test_a_malformed_bbox_is_refused(text, match) -> None:
    with pytest.raises(config.ConfigError, match=match):
        config.parse_bbox(text)

# The generate command

STUB_SIZE = 2048


@pytest.fixture(autouse=True)
def template_size_is_not_read_from_disk(monkeypatch):
    """The tests pass placeholder files, so stub the one read that parses a savegame."""
    from openttdgen import cli
    monkeypatch.setattr(cli, "map_size", lambda path: (STUB_SIZE, STUB_SIZE))


def _generate_args(**over):
    import argparse
    base = dict(out="out.scn", bbox="8.19,46.948,9.5086,47.8401", config=None,
                template=None, reference=None, pmtiles_file=None,
                keep_pmtiles=None, pmtiles_cache=None, refresh=False,
                keep_work=None, all_waterways=False, no_canals=False,
                named_waterways=False, no_town_waterways=False, diagonal=False,
                min_population=0, subplaces="none", roads="all", latinize=False,
                clean_roads=2, name="name", meters_per_level=33.0, min_level=1,
                erosion=3, erosion_neighbors=5, keep_empty_towns=False,
                density=1.0, population_shift=2.6,
                no_dem=False, verbose=False, workers=None, plant_args=[])
    base.update(over)
    return argparse.Namespace(**base)


def test_generate_puts_scratch_in_a_temp_dir_and_shares_the_dem_cache(
        tmp_path, monkeypatch) -> None:
    """Masks and towns are temporary per bbox, elevation tiles are reusable."""
    from openttdgen import cli

    template = tmp_path / "t.scn"
    template.write_bytes(b"x")
    reference = tmp_path / "r.scn"
    reference.write_bytes(b"x")

    calls = []
    seen_workdirs = []

    def fake_extract(pmtiles, source, bbox, out, echo=True):
        Path(out).write_bytes(b"pmtiles")
        calls.append(("extract", source, tuple(bbox)))

    def fake_main(argv):
        calls.append(tuple(argv[:1]))
        for flag in ("--masks", "--out-dir"):
            if flag in argv:
                seen_workdirs.append(Path(argv[argv.index(flag) + 1]))
        return 0

    monkeypatch.setattr(cli, "extract_region", fake_extract)
    monkeypatch.setattr(cli, "_resolve_pmtiles", lambda command: "pmtiles")
    monkeypatch.setattr(cli, "main", fake_main)
    monkeypatch.setattr(config, "find", lambda explicit=None: None)

    args = _generate_args(template=str(template), reference=str(reference),
                          pmtiles_cache=str(tmp_path / "cache"))
    assert cli.cmd_generate(args) == 0

    assert [c[0] for c in calls] == ["extract", "masks", "towns", "plant-towns"]
    assert seen_workdirs, "the sub-commands must be pointed at a work directory"
    for path in seen_workdirs:
        assert not path.exists(), "scratch must be cleaned up: %s" % path


def test_generate_sizes_every_step_from_the_template(tmp_path, monkeypatch) -> None:
    """One authority for the map size, so the steps cannot disagree."""
    from openttdgen import cli
    for name in ("t.scn", "r.scn"):
        (tmp_path / name).write_bytes(b"x")
    seen = {}
    monkeypatch.setattr(cli, "map_size", lambda path: (4096, 4096))
    monkeypatch.setattr(cli, "extract_region",
                        lambda *a, **k: Path(a[3]).write_bytes(b"x"))
    monkeypatch.setattr(cli, "_resolve_pmtiles", lambda command: "pmtiles")
    monkeypatch.setattr(cli, "main", lambda argv: seen.setdefault(argv[0], argv) and 0)
    monkeypatch.setattr(config, "find", lambda explicit=None: None)

    cli.cmd_generate(_generate_args(
        template=str(tmp_path / "t.scn"), reference=str(tmp_path / "r.scn"),
        pmtiles_cache=str(tmp_path / "cache")))

    for step in ("masks", "towns"):
        argv = seen[step]
        assert argv[argv.index("--size") + 1] == "4096", \
            "%s must be built for the template's map" % step


def test_generate_passes_a_reference_only_when_one_is_set(tmp_path, monkeypatch) -> None:
    from openttdgen import cli
    for name in ("t.scn", "r.scn"):
        (tmp_path / name).write_bytes(b"x")
    seen = {}
    monkeypatch.setattr(cli, "extract_region",
                        lambda *a, **k: Path(a[3]).write_bytes(b"x"))
    monkeypatch.setattr(cli, "_resolve_pmtiles", lambda command: "pmtiles")
    monkeypatch.setattr(cli, "main", lambda argv: seen.setdefault(argv[0], argv) and 0)
    monkeypatch.setattr(config, "find", lambda explicit=None: None)

    common = dict(template=str(tmp_path / "t.scn"), pmtiles_cache=str(tmp_path / "cache"))
    assert cli.cmd_generate(_generate_args(**common)) == 0
    assert "--reference" not in seen["plant-towns"]

    seen.clear()
    cli.cmd_generate(_generate_args(reference=str(tmp_path / "r.scn"), **common))
    argv = seen["plant-towns"]
    assert argv[argv.index("--reference") + 1] == str(tmp_path / "r.scn")


def test_generate_forwards_the_house_options(tmp_path, monkeypatch) -> None:
    from openttdgen import cli
    (tmp_path / "t.scn").write_bytes(b"x")
    seen = {}
    monkeypatch.setattr(cli, "extract_region",
                        lambda *a, **k: Path(a[3]).write_bytes(b"x"))
    monkeypatch.setattr(cli, "_resolve_pmtiles", lambda command: "pmtiles")
    monkeypatch.setattr(cli, "main", lambda argv: seen.setdefault(argv[0], argv) and 0)
    monkeypatch.setattr(config, "find", lambda explicit=None: None)

    cli.cmd_generate(_generate_args(
        template=str(tmp_path / "t.scn"), pmtiles_cache=str(tmp_path / "cache"),
        density=1 / 12, population_shift=1.5))
    plant = cli.build_parser().parse_args(seen["plant-towns"])
    assert plant.density == pytest.approx(1 / 12, rel=1e-5)
    assert plant.population_shift == 1.5


def test_generate_forwards_diagonal_to_both_grid_steps(tmp_path, monkeypatch) -> None:
    """plant-towns reads the flag back out of the town list instead."""
    from openttdgen import cli
    for name in ("t.scn", "r.scn"):
        (tmp_path / name).write_bytes(b"x")
    seen = {}
    monkeypatch.setattr(cli, "extract_region",
                        lambda *a, **k: Path(a[3]).write_bytes(b"x"))
    monkeypatch.setattr(cli, "_resolve_pmtiles", lambda command: "pmtiles")
    monkeypatch.setattr(cli, "main", lambda argv: seen.setdefault(argv[0], argv) and 0)
    monkeypatch.setattr(config, "find", lambda explicit=None: None)

    common = dict(template=str(tmp_path / "t.scn"),
                  reference=str(tmp_path / "r.scn"),
                  pmtiles_cache=str(tmp_path / "cache"))
    cli.cmd_generate(_generate_args(diagonal=True, **common))
    assert "--diagonal" in seen["masks"]
    assert "--diagonal" in seen["towns"]
    assert "--diagonal" not in seen["plant-towns"]

    seen.clear()
    cli.cmd_generate(_generate_args(**common))
    assert "--diagonal" not in seen["masks"]
    assert "--diagonal" not in seen["towns"]


def test_generate_reads_a_local_source_directly(tmp_path, monkeypatch) -> None:
    from openttdgen import cli
    for name in ("t.scn", "r.scn"):
        (tmp_path / name).write_bytes(b"x")
    planet = tmp_path / "world.pmtiles"
    planet.write_bytes(b"planet")
    cache = tmp_path / "cache"
    seen = {}

    def no_extract(*a, **k):
        raise AssertionError("a local source must not be extracted")

    monkeypatch.setenv("OPENTTDGEN_SOURCE", str(planet))
    monkeypatch.setattr(cli, "extract_region", no_extract)
    monkeypatch.setattr(cli, "main", lambda argv: seen.setdefault(argv[0], argv) and 0)
    monkeypatch.setattr(config, "find", lambda explicit=None: None)

    assert cli.cmd_generate(_generate_args(
        bbox="123.229,22.2085,156.9128,47.7482",
        template=str(tmp_path / "t.scn"), reference=str(tmp_path / "r.scn"),
        pmtiles_cache=str(cache), keep_pmtiles=str(tmp_path / "copy.pmtiles"))) == 0

    for step in ("masks", "towns"):
        argv = seen[step]
        assert argv[1] == str(planet)
        assert "--bbox=123.229,22.2085,156.9128,47.7482" in argv
    assert not cache.exists(), "nothing to cache for a local source"
    assert not (tmp_path / "copy.pmtiles").exists(), "the planet must not be copied"


def test_generate_passes_the_bbox_for_an_online_source_too(tmp_path, monkeypatch) -> None:
    from openttdgen import cli
    for name in ("t.scn", "r.scn"):
        (tmp_path / name).write_bytes(b"x")
    seen = {}
    monkeypatch.setattr(cli, "extract_region",
                        lambda *a, **k: Path(a[3]).write_bytes(b"x"))
    monkeypatch.setattr(cli, "_resolve_pmtiles", lambda command: "pmtiles")
    monkeypatch.setattr(cli, "main", lambda argv: seen.setdefault(argv[0], argv) and 0)
    monkeypatch.setattr(config, "find", lambda explicit=None: None)

    cli.cmd_generate(_generate_args(
        template=str(tmp_path / "t.scn"), reference=str(tmp_path / "r.scn"),
        pmtiles_cache=str(tmp_path / "cache")))

    assert seen["masks"][1].startswith(str(tmp_path / "cache"))
    for step in ("masks", "towns"):
        assert any(arg.startswith("--bbox=") for arg in seen[step])


def test_from_and_template_are_the_same_flag() -> None:
    """"from" is a keyword, so the flag needs an explicit dest."""
    from openttdgen import cli

    parser = cli.build_parser()
    for command, extra in (("generate", ["out.scn", "8,48,9,49"]),
                           ("masks", ["a.pmtiles"]),
                           ("towns", ["a.pmtiles"])):
        for flag in ("--from", "--template"):
            args = parser.parse_args([command] + extra + [flag, "empty.scn"])
            assert args.template == "empty.scn", \
                "%s %s did not reach args.template" % (command, flag)
