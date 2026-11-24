from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import compress
import generate
from test_openttdgen import SL_VERSION, _synthetic_payload

from openttdgen.cli import build_parser
from openttdgen.openttd.container import Container, read_container, write_container

SCENARIOS = sorted((generate.ROOT / "scenarios").glob("*.yaml"))


def parse(path: Path, extra: list[str] | None = None):
    out, bbox, options = generate.scenario_args(path)
    return build_parser().parse_args(
        generate.generate_argv(out, bbox, options + (extra or [])))


@pytest.mark.parametrize("path", SCENARIOS, ids=lambda p: p.stem)
def test_every_scenario_parses_as_generate_options(path: Path) -> None:
    args = parse(path)
    assert args.out.endswith(".scn") and args.bbox.count(",") == 3


def test_scenario_values_and_extra_arguments(tmp_path: Path) -> None:
    path = tmp_path / "s.yaml"
    path.write_text('out: o.scn\nbbox: -7.5,40,12.4,53.5\ndiagonal: true\n'
                    'no-canals: false\nname: "name:en"\n', encoding="utf-8")
    args = parse(path, ["--erosion", "2", "--", "--density", "0.8"])
    assert (args.out, args.bbox) == ("o.scn", "-7.5,40,12.4,53.5")
    assert args.diagonal and not args.no_canals
    assert args.name == "name:en" and args.erosion == 2
    assert args.plant_args == ["--density", "0.8"]


def test_compress_writes_lzma_beside_the_input(tmp_path: Path) -> None:
    source = tmp_path / "t.scn"
    write_container(source, Container("none", SL_VERSION, 0, _synthetic_payload()))
    assert compress.main([str(source), "--level", "1"]) == 0
    out = read_container(tmp_path / "t_lzma1.scn")
    assert out.method == "lzma" and out.payload == read_container(source).payload