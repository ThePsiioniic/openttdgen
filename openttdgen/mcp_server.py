from __future__ import annotations

import argparse
import sys
from functools import wraps
from pathlib import Path

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .openttd.chunks import ChunkError
from .openttd.container import ContainerError
from .openttd.tiles import MapError
from .scenario.bridges import BridgeError
from .scenario.plant import PlantError
from .scenario.river_bridges import RiverBridgeError
from .scnservice import DEFAULT_MAX_OPEN, ScnError, ScnService
from .util.pgm import PGMError

# Errors whose message the caller can act on. The SDK hides any other message
# behind "error executing tool".
EXPECTED = (ScnError, MapError, PlantError, BridgeError, RiverBridgeError,
            ChunkError, ContainerError, PGMError, IndexError, ValueError, OSError)


class Guarded:
    def __init__(self, inner: ScnService) -> None:
        self._inner = inner

    def __getattr__(self, name: str):
        method = getattr(self._inner, name)

        @wraps(method)
        def call(*args, **kwargs):
            try:
                return method(*args, **kwargs)
            except EXPECTED as exc:
                raise ToolError(str(exc)) from exc

        return call


mcp = MCPServer("openttdgen")
service = Guarded(ScnService())


@mcp.tool(description=(
    "List the OpenTTD scenario files (.scn/.sav) in a directory, with their "
    "sizes. Does not open anything."))
def list_scenarios(directory: str = ".") -> dict:
    return service.list_scenarios(directory)


@mcp.tool(description=(
    "Open a scenario and return a handle to use with every other tool. "
    "Scenarios are large, so only a couple stay open at once; the least "
    "recently used clean one is closed automatically to make room."))
def open_scn(path: str) -> dict:
    return service.open_scn(path)


@mcp.tool(description="List the currently open scenarios and their handles.")
def list_open() -> dict:
    return service.list_open()


@mcp.tool(description=(
    "Close a handle. Refuses to drop unsaved changes unless discard is true."))
def close_scn(handle: str, discard: bool = False) -> dict:
    return service.close_scn(handle, discard=discard)


@mcp.tool(description=(
    "The edits made on this handle so far, and any town deletions still "
    "waiting to be applied at save time."))
def changes(handle: str) -> dict:
    return service.changes(handle)


@mcp.tool(description=(
    "Header, map size, chunk table and tile-type histogram for an open "
    "scenario."))
def inspect_scn(handle: str) -> dict:
    return service.inspect_scn(handle)


@mcp.tool(description=(
    "Decode one chunk by its 4-character id (MAPS, CITY, PATS ...). Table "
    "chunks come back as decoded records, RIFF chunks as hex. Paged with "
    "offset and limit."))
def read_chunk(handle: str, chunk_id: str, offset: int = 0,
               limit: int = 20) -> dict:
    return service.read_chunk(handle, chunk_id, offset=offset, limit=limit)


@mcp.tool(description=(
    "Read a rectangle of tiles. fields picks from type, height and m1..m8 "
    "(default type and height). At most 4096 tiles per call."))
def read_tiles(handle: str, x: int, y: int, width: int, height: int,
               fields: list[str] | None = None) -> dict:
    return service.read_tiles(handle, x, y, width, height, fields=fields)


@mcp.tool(description=(
    "Min, max, mean and a histogram of tile heights, over a region or the "
    "whole map when width and height are left out."))
def height_stats(handle: str, x: int = 0, y: int = 0, width: int = 0,
                 height: int = 0) -> dict:
    return service.height_stats(handle, x=x, y=y, width=width, height=height)


@mcp.tool(description=(
    "A whole map, or any region of it, downsampled to an ASCII picture one "
    "character per block -- the cheap way to see a large area, where "
    "read_tiles would need thousands of calls. field is 'type' for the "
    "terrain, 'height' for relief as digits between the region's own min and "
    "max, or a tile type name such as water or house for how much of each "
    "block it covers. stat picks how a block is reduced: for 'type', "
    "'dominant' (the default) shows its commonest tile and 'notable' its most "
    "notable one, so a few houses or a river stand out; for 'height', 'max' "
    "(the default), 'min' or 'mean'. cols sets the width in characters, so "
    "it sets the token cost: 64 is about 1k tokens, 192 the maximum."))
def overview(handle: str, field: str = "type", x: int = 0, y: int = 0,
             width: int = 0, height: int = 0, cols: int = 64,
             stat: str = "max") -> dict:
    return service.overview(handle, field=field, x=x, y=y, width=width,
                            height=height, cols=cols, stat=stat)


@mcp.tool(description=(
    "Write the map's heights to a binary PGM file, one gray level per height "
    "level. Returns the path, not the pixels."))
def export_heights(handle: str, out_path: str) -> dict:
    return service.export_heights(handle, out_path)


@mcp.tool(description=(
    "Set every tile in a rectangle to one height. Void tiles on the map's "
    "outer ring are skipped, and the result reports any non-clear tiles "
    "reshaped, which OpenTTD may misdraw."))
def set_height_region(handle: str, x: int, y: int, width: int, height: int,
                      value: int) -> dict:
    return service.set_height_region(handle, x, y, width, height, value)


@mcp.tool(description=(
    "Apply a binary PGM heightmap of the same size onto the map, clamped to "
    "max_height. Void tiles are preserved."))
def import_heights(handle: str, pgm_path: str, max_height: int = 30) -> dict:
    return service.import_heights(handle, pgm_path, max_height=max_height)


@mcp.tool(description=(
    "Reset a rectangle of tiles to bare grass, erasing whatever was built "
    "there. Void tiles are skipped."))
def make_clear_region(handle: str, x: int, y: int, width: int,
                      height: int) -> dict:
    return service.make_clear_region(handle, x, y, width, height)


@mcp.tool(description=(
    "Drown a rectangle: every tile becomes flat water at the given level, "
    "the same water the generator uses for sea. Pass the height of the "
    "surrounding sea as level. Houses and roads are erased; refuses if the "
    "rectangle holds rail, stations, industries, bridges or objects. Void "
    "tiles keep their type but are leveled too, so the edge stays flat."))
def make_sea_region(handle: str, x: int, y: int, width: int, height: int,
                    level: int) -> dict:
    return service.make_sea_region(handle, x, y, width, height, level)


@mcp.tool(description=(
    "Write raw fields on one tile, for example {\"m5\": 12}. Keys are type, "
    "height and m1..m8. No encoding rules are applied, so this is for "
    "reverse-engineering tile layouts rather than general editing."))
def set_tile(handle: str, x: int, y: int, fields: dict) -> dict:
    return service.set_tile(handle, x, y, fields)


@mcp.tool(description=(
    "Test whether a road bridge could span from one tile to another without "
    "building it. Returns buildable plus the span, deck level and how many "
    "tiles it would cross, or the list of reasons it cannot be built."))
def check_bridge(handle: str, x0: int, y0: int, x1: int, y1: int) -> dict:
    return service.check_bridge(handle, x0, y0, x1, y1)


@mcp.tool(description=(
    "Build a road bridge between two tiles. They must share a row or column, "
    "sit at the same deck level, and each be flat or on an incline running "
    "along the bridge that falls away toward the span; the ground between "
    "must stay below the deck and carry nothing solid. bridge_type 0-8 picks "
    "the appearance and is written to m6 (default 5, the type seen spanning "
    "25 tiles). Adjoining road tiles are linked to the ramps unless "
    "link_roads is false."))
def build_bridge(handle: str, x0: int, y0: int, x1: int, y1: int,
                 bridge_type: int = 5, link_roads: bool = True) -> dict:
    return service.build_bridge(handle, x0, y0, x1, y1,
                                bridge_type=bridge_type, link_roads=link_roads)


@mcp.tool(description=(
    "Remove the bridge that has a ramp at (x, y). The tiles under it lose the "
    "bridge marker and keep their ground. A ramp the road behind still points "
    "at becomes that road's dead end again, any other ramp becomes grass."))
def remove_bridge(handle: str, x: int, y: int) -> dict:
    return service.remove_bridge(handle, x, y)


@mcp.tool(description=(
    "Test whether a road tunnel could be bored between two tiles without "
    "building it. Returns buildable plus the span and bore level, or the "
    "reasons it cannot be built."))
def check_tunnel(handle: str, x0: int, y0: int, x1: int, y1: int) -> dict:
    return service.check_tunnel(handle, x0, y0, x1, y1)


@mcp.tool(description=(
    "Bore a road tunnel between two tiles. They must share a row or column "
    "and sit at the same bore level, and each mouth must be on an incline "
    "rising into the hill along the tunnel -- flat ground will not do, which "
    "is the opposite of a bridge ramp. The ground between must stay above the "
    "bore. A record is appended to the TUNN chunk and both mouths carry its "
    "index; the span itself is left untouched, since a tunnel passes under "
    "the surface rather than over it."))
def build_tunnel(handle: str, x0: int, y0: int, x1: int, y1: int,
                 link_roads: bool = True) -> dict:
    return service.build_tunnel(handle, x0, y0, x1, y1, link_roads=link_roads)


@mcp.tool(description=(
    "Find the bridges a river is missing: roads the water cut, seen as pairs "
    "of dead ends on opposite banks that point at each other, each within 2 "
    "tiles of water. For every pair that can be joined, returns the two ends, "
    "the bridge that would join them, and how many road tiles it would lay and "
    "clear. Read-only. Leave width and height out for the whole map, which "
    "takes several minutes at 8192. The bridges found do not overlap, so all "
    "of them can be built. After load_real_bridges, a pair is only returned "
    "when a real road bridge lies on the gap between its two ends, unless "
    "real_only is false; matched_to_real_bridges says whether that filter "
    "applied. min_cover is the share of the gap tiles the real bridge must "
    "lie on, 1 for all of them; lower it for more bridges. tolerance widens "
    "the match by that many tiles; 0 is right for a scenario generated from "
    "the same map data. "
    "min_spacing is the distance in tiles kept between a proposed bridge and "
    "every other bridge, built or proposed, nearest pairs winning; 0 turns "
    "it off."))
def find_missing_bridges(handle: str, x: int = 0, y: int = 0, width: int = 0,
                         height: int = 0, limit: int = 50, real_only: bool = True,
                         tolerance: int = 0, min_spacing: int = 4,
                         min_cover: float = 1.0) -> dict:
    return service.find_missing_bridges(handle, x=x, y=y, width=width,
                                        height=height, limit=limit,
                                        real_only=real_only, tolerance=tolerance,
                                        min_spacing=min_spacing, min_cover=min_cover)


@mcp.tool(description=(
    "Read the road bridges of the real map from a PMTiles archive and keep "
    "them on the handle, so find_missing_bridges and build_missing_bridges "
    "only place a bridge where a real one exists. The scenario file does not "
    "store where it lies on Earth, so give either the scenario yaml it was "
    "generated from, or its bbox as min_lon,min_lat,max_lon,max_lat, whether "
    "it was diagonal and its roads preset (all, major, main or highway), so "
    "only bridges of roads the scenario has are read. pmtiles defaults to "
    "'source:' in the config when that is a local file. zoom defaults to one "
    "matched to the map scale, 12 to 15. Returns how many tiles carry a real "
    "bridge."))
def load_real_bridges(handle: str, scenario: str = "", bbox: str = "",
                      diagonal: bool = False, pmtiles: str = "",
                      zoom: int = 0, roads: str = "") -> dict:
    return service.load_real_bridges(handle, scenario=scenario, bbox=bbox,
                                     diagonal=diagonal, pmtiles=pmtiles, zoom=zoom,
                                     roads=roads)


@mcp.tool(description=(
    "Plan a bridge between two road tiles on opposite banks, usually the two "
    "dead ends of a road the water cut, without building it. The bridge need "
    "not line up with either end: every row and column near them is tried, "
    "with ramps at the water's edge, and new road joins each ramp to its bank. "
    "The cheapest plan wins, a new road tile counting as two tiles of span. "
    "Returns the bridge, the road tiles to lay, the dead-end stubs to clear "
    "and the road tiles whose pieces change, or the reasons it cannot be built."))
def check_river_bridge(handle: str, x0: int, y0: int, x1: int, y1: int) -> dict:
    return service.check_river_bridge(handle, x0, y0, x1, y1)


@mcp.tool(description=(
    "Build the bridge check_river_bridge plans, the road joining each ramp to "
    "its bank, and, unless clear_stubs is false, clear the dead-end road left "
    "pointing into the water. bridge_type 0-8 as in build_bridge."))
def build_river_bridge(handle: str, x0: int, y0: int, x1: int, y1: int,
                       bridge_type: int = 5, clear_stubs: bool = True) -> dict:
    return service.build_river_bridge(handle, x0, y0, x1, y1,
                                      bridge_type=bridge_type,
                                      clear_stubs=clear_stubs)


@mcp.tool(description=(
    "Find the missing bridges in a region, as find_missing_bridges does, and "
    "build them all, nearest pairs first. Returns what was built and anything "
    "that failed. real_only, tolerance, min_spacing and min_cover work as in "
    "find_missing_bridges."))
def build_missing_bridges(handle: str, x: int = 0, y: int = 0, width: int = 0,
                          height: int = 0, limit: int = 50,
                          bridge_type: int = 5, real_only: bool = True,
                          tolerance: int = 0, min_spacing: int = 4,
                          min_cover: float = 1.0) -> dict:
    return service.build_missing_bridges(handle, x=x, y=y, width=width,
                                         height=height, limit=limit,
                                         bridge_type=bridge_type,
                                         real_only=real_only, tolerance=tolerance,
                                         min_spacing=min_spacing, min_cover=min_cover)


@mcp.tool(description=(
    "List the towns in the CITY chunk with their index, name and center "
    "tile. A town marked for deletion shows deleted=true, and a town whose "
    "index will shift at save time shows index_after_save."))
def read_towns(handle: str, offset: int = 0, limit: int = 50) -> dict:
    return service.read_towns(handle, offset=offset, limit=limit)


@mcp.tool(description=(
    "Rename a town and clear its generated-name fields so the new name is "
    "the one the game shows."))
def rename_town(handle: str, index: int, name: str) -> dict:
    return service.rename_town(handle, index, name)


@mcp.tool(description=(
    "Move a town center to another tile. The center must stay 12 tiles from "
    "the map edge, which is what the game's own town growth code assumes."))
def move_town(handle: str, index: int, x: int, y: int) -> dict:
    return service.move_town(handle, index, x, y)


@mcp.tool(description=(
    "Mark a town for deletion. Nothing is rewritten yet: the CITY chunk is "
    "rebuilt and the town index on every house and road tile renumbered in a "
    "single pass at save time, so deleting many towns costs one pass over "
    "the map rather than one each. Tiles belonging to a deleted town are "
    "reset to bare grass."))
def delete_town(handle: str, index: int, force: bool = False) -> dict:
    return service.delete_town(handle, index, force=force)


@mcp.tool(description="Take a town off the pending deletion list.")
def undelete_town(handle: str, index: int) -> dict:
    return service.undelete_town(handle, index)


@mcp.tool(description=(
    "Replace the whole town list from a towns.json written by the `towns` "
    "command. House and road tiles of the old towns are reset to bare "
    "grass."))
def replace_towns(handle: str, towns_json: str) -> dict:
    return service.replace_towns(handle, towns_json)


@mcp.tool(description=(
    "Write the scenario out, applying any pending town deletions first. "
    "Refuses to overwrite an existing file unless overwrite is true. level is "
    "0-9, or \"max\" for lzma 9-extreme: an eighth smaller than the default "
    "6 but three times slower, about a quarter of an hour at 16384."))
def save_scn(handle: str, out_path: str, compression: str | None = None,
             level: int | str | None = None, overwrite: bool = False) -> dict:
    return service.save_scn(handle, out_path, compression=compression,
                            level=level, overwrite=overwrite)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="openttdgen-mcp",
        description="MCP server for reading, editing and writing OpenTTD "
                    "scenario files over stdio.")
    parser.add_argument("--root", action="append", metavar="DIR",
                        help="a directory the server may read and write in "
                             "(repeatable; default: the working directory). "
                             "Paths outside every root are refused")
    parser.add_argument("--max-open", type=int, default=DEFAULT_MAX_OPEN,
                        metavar="N",
                        help="how many scenarios may be held in memory at "
                             "once (default %d). A 8192 map is several "
                             "hundred MB" % DEFAULT_MAX_OPEN)
    parser.add_argument("--http", action="store_true",
                        help="serve over HTTP instead of stdio, so the server "
                             "runs on its own rather than being spawned by a "
                             "client. The endpoint is http://host:port/mcp")
    parser.add_argument("--host", default="127.0.0.1",
                        help="address to bind with --http (default 127.0.0.1; "
                             "there is no authentication, so only widen this "
                             "on a network you trust)")
    parser.add_argument("--port", type=int, default=8000,
                        help="port to bind with --http (default 8000)")
    args = parser.parse_args(argv)

    global service
    roots = [Path(r) for r in args.root] if args.root else None
    inner = ScnService(roots=roots, max_open=args.max_open)
    service = Guarded(inner)
    if args.http:
        # One process serves every client, so open handles are shared.
        print("openttdgen MCP on http://%s:%d/mcp  (roots: %s)"
              % (args.host, args.port,
                 ", ".join(str(r) for r in inner.roots)),
              file=sys.stderr, flush=True)
        mcp.run(transport="streamable-http", host=args.host, port=args.port)
    else:
        mcp.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())