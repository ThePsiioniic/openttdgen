"""MVT decoder tests, built against independently written encoders."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import pbf

from openttdgen.map import mvt

# Geometry


def test_linestring_accumulates_deltas() -> None:
    commands = [pbf.command(pbf.MOVE_TO, 1), pbf.zigzag(2), pbf.zigzag(2),
                pbf.command(pbf.LINE_TO, 2),
                pbf.zigzag(3), pbf.zigzag(0),
                pbf.zigzag(0), pbf.zigzag(4)]
    assert mvt.decode_geometry(commands, mvt.LINESTRING) == [[(2, 2), (5, 2), (5, 6)]]


@pytest.mark.parametrize("commands,match", [
    ([pbf.command(pbf.LINE_TO, 1), 0, 0], "LineTo before MoveTo"),
    ([pbf.command(pbf.CLOSE_PATH, 1)], "ClosePath before MoveTo"),
    ([pbf.command(3, 1), 0, 0], "unknown geometry command"),
    ([pbf.command(pbf.MOVE_TO, 2), 0, 0], "truncated MoveTo"),
])
def test_malformed_geometry_raises(commands, match) -> None:
    with pytest.raises(mvt.MVTError, match=match):
        mvt.decode_geometry(commands, mvt.POLYGON)


# Attributes and layers

def test_attribute_types_round_trip() -> None:
    attrs = {"name": "Ulm", "population": 126000, "height": 12.5, "open": True}
    layer = pbf.encode_layer("places", [(mvt.POINT, pbf.encode_point(1, 2), attrs)])
    decoded = mvt.decode_tile(pbf.encode_tile([layer]))["places"]
    got = decoded.features[0].attributes
    assert got["name"] == "Ulm"
    assert got["population"] == 126000
    assert got["height"] == pytest.approx(12.5)
    assert got["open"] is True
