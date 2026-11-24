"""Command line front end for the template and patch workflow."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import config as configmod
from .map.dem import (
    DEFAULT_MAX_LEVEL,
    DEFAULT_METERS_PER_LEVEL,
    DEFAULT_MIN_LEVEL,
    N_SETTLE_PASSES,
    TerrainTiles,
    sample_elevation,
    to_levels,
)
from .map.extract import (
    DEFAULT_NAME_FIELD,
    NOISE_KINDS,
    SETTLEMENT_KINDS,
    SUBPLACE_KINDS,
    extract_places,
    name_fields,
)
from .map.geo import bounds_size_m, contains, square_crop
from .map.masks import (
    ROAD_PRESETS,
    WATER_LINE_KINDS,
    WATER_LINE_KINDS_ALL,
    MaskSet,
    build_masks,
)
from .map.pmtiles import Archive
from .map.project import Projection
from .map.raster import Grid
from .openttd.chunks import decode_record
from .openttd.container import MAX_LEVEL
from .openttd.savegame import Savegame
from .openttd.tiles import MAX_TILE_HEIGHT, TILE_TYPE_NAMES
from .scenario.houses import (
    DEFAULT_EMPTY_PROBABILITY,
    DEFAULT_EROSION,
    DEFAULT_EROSION_NEIGHBORS,
    DEFAULT_JITTER,
    DEFAULT_LOW_DENSITY_BIAS,
    DEFAULT_PARK_PROBABILITY,
    HOUSE_IDS_BY_ZONE,
    POPULATION_SHIFT,
    SINGLE_TILE_HOUSE_IDS,
    clear_town_tiles,
    eroded_buildings,
    house_ids_in,
    place_houses,
)
from .scenario.plant import (
    TOWN_CHUNK,
    PlantError,
    check_map_size,
    map_size,
    plant_towns,
    reference_record,
)
from .scenario.roads import blocked_corners, level_awkward_roads, make_roads_safe, place_roads
from .scenario.terrain import apply_levels, count_slope_breaks, enforce_slope_limit, slope_report
from .scenario.towns import (
    DEFAULT_SNAP_RADIUS_M,
    SUBPLACE_PRESETS,
    TOWN_EDGE_MARGIN,
    Town,
    build_towns,
    drop_empty_towns,
    keep_off_the_edge,
    partition_labels,
    summarize,
)
from .scenario.trees import place_trees
from .scenario.water import WaterBodies, place_water
from .util.pgm import read_pgm, write_pgm

# OpenTTD's scenario folder per sys.platform. Anything else uses XDG.
SCENARIO_DIRS = {"win32": r"%USERPROFILE%\Documents\OpenTTD\scenario",
                 "darwin": "~/Documents/OpenTTD/scenario"}

DIAGONAL_HELP = ("turn the map 45 degrees so north points straight up on "
                 "screen instead of up and to the right. The map becomes the "
                 "diamond inscribed in the bounding box: half the area, and "
                 "so 1.41x finer per tile, which also means a box 1.41x wider "
                 "covers the same ground as an upright map")

DIAGONAL_GRID_HELP = (DIAGONAL_HELP + ". Give it to both `masks` and `towns` "
                      "or the two disagree; the town list carries it on to "
                      "`plant-towns`")

ALL_WATERWAYS_HELP = "also draw streams, ditches and drains, not just rivers"

ROADS_HELP = ("how far down the road hierarchy to draw, named for the smallest "
              "class kept (default all). Minor roads are the residential "
              "streets and outnumber everything else about five to one, so "
              "this is the lever for how dense the network looks")

CLEAN_ROADS_HELP = (
    "remove road tiles in a connected run of fewer than N tiles (default 2, "
    "just the lone tiles). Water, house tiles and town boundaries all cut the "
    "network, and what is left past a cut can be a stub of road in a field "
    "that connects to nothing; 8 or so clears those without touching a real "
    "street")

EROSION_HELP = ("erode the buildings mask N times before placing, pulling in "
                "each town's sparse fringe and leaving its dense core "
                "(default %d; 0 keeps the full footprint)" % DEFAULT_EROSION)

EROSION_NEIGHBORS_HELP = ("neighbors a tile needs to survive erosion, 1-8 "
                           "(default %d; 8 is classic binary erosion)"
                           % DEFAULT_EROSION_NEIGHBORS)

DENSITY_HELP = ("fraction of building-mask tiles to build on; accepts a "
                "decimal or a fraction like 1/12 (default 1.0)")

POPULATION_SHIFT_HELP = ("above 1 favors cottages over apartment blocks, so "
                         "the same house tiles hold fewer people; below 1 "
                         "favors apartments (default %g)" % POPULATION_SHIFT)

METERS_PER_LEVEL_HELP = ("real meters per OpenTTD height level (default %g; "
                         "smaller makes the region look more mountainous "
                         "than it is)" % DEFAULT_METERS_PER_LEVEL)

MIN_LEVEL_HELP = ("lowest height the terrain may use (default %d). Height 0 "
                  "is sea level and OpenTTD floods land there, so 0 drowns "
                  "the low ground" % DEFAULT_MIN_LEVEL)

# Only for pmtiles-info, which has no template to read a size from.
DEFAULT_SIZE = 4096

SIZE_HELP = ("OpenTTD map side. Defaults to the template scenario's own size, "
             "so the grid cannot disagree with the map it will be planted "
             "into; give this only to build a grid for no particular template")

NAME_HELP = ("which places attribute supplies the town name (default %r). "
             "Use `name:en` for English exonyms, so Milano becomes Milan and "
             "Zurich loses its umlaut, or any other `name:<lang>` the "
             "archive carries. A place without that attribute keeps its local "
             "name, which is most of them" % DEFAULT_NAME_FIELD)

LATINIZE_HELP = (
    "romanize names still written in Han characters, so a town OpenTTD's "
    "font cannot draw becomes one it can. Toneless Hanyu Pinyin, joined and "
    "capitalized the way toponyms are written -- Xi'an, Shijiazhuang. Most "
    "places of any size carry `name:en` already, so this catches the tail "
    "`--name=name:en` leaves behind. The readings are Mandarin, which makes "
    "it right for China and wrong for Japanese kanji")

NO_CANALS_HELP = (
    "leave out waterways drawn as canal lines. In Europe those are the "
    "navigable ones; in the Yangtze delta the tag covers every irrigation and "
    "drainage channel, two thirds of all waterway length around Suzhou. Canals "
    "mapped as areas -- the wide ones -- are still drawn")

NAMED_WATERWAYS_HELP = (
    "draw a river or canal line only if it has a name. Unnamed lines are the "
    "minor channels, far under a tile wide at any scale that fits a region; "
    "the rivers people know by name stay. Water mapped as areas is unaffected")

NO_TOWN_WATERWAYS_HELP = (
    "leave river and canal lines out of settled land -- buildings and built-up "
    "landuse. A line is one tile wide whatever the real channel is, so a city "
    "laced with creeks comes out chopped into islands. Rivers mapped as areas, "
    "the wide ones, still run through town")

LEVEL_HELP = ("compression preset: 0-9 for lzma or zlib (default 6; OpenTTD "
              "itself writes lzma at 2, which is a sixth larger), or max for "
              "lzma 9-extreme, another eighth smaller at three times the time")


def compression_level(value: str) -> int | str:
    if value == MAX_LEVEL:
        return value
    try:
        level = int(value)
    except ValueError:
        level = -1
    if not 0 <= level <= 9:
        raise argparse.ArgumentTypeError("expected 0-9 or %s, got %r" % (MAX_LEVEL, value))
    return level

BBOX_HELP = ("min_lon,min_lat,max_lon,max_lat to build for instead of the "
             "archive's own bounds; needed when the archive is a whole planet "
             "rather than a region cut from one")

TEMPLATE_HELP = ("the empty scenario to take the map size from (default: "
                 "the template setting in %s). Ignored when --size is given"
                 % configmod.CONFIG_NAME)


def template_size(template: Path) -> int:
    size_x, size_y = map_size(template)
    if size_x != size_y:
        raise configmod.ConfigError(
            "template %s is %dx%d; the pipeline builds square grids, so it "
            "needs a square map" % (template, size_x, size_y))
    return size_x


def resolve_size(args: argparse.Namespace) -> int:
    if args.size:
        return args.size

    template = Path(args.template or configmod.load(args.config)["template"])
    if not template.exists():
        raise configmod.ConfigError(
            "cannot read the map size: no template scenario at %s. Set "
            "'template:' in %s, pass --template, or give --size explicitly"
            % (template, configmod.CONFIG_NAME))
    size = template_size(template)
    print("map size: %d x %d, from %s" % (size, size, template))
    return size


def region_projection(archive, args: argparse.Namespace, size: int) -> Projection:
    bounds = configmod.parse_bbox(args.bbox) if args.bbox else archive.header.bounds
    return Projection.for_bounds(bounds, size, diagonal=args.diagonal)


def check_name_field(archive, field: str) -> None:
    if field == DEFAULT_NAME_FIELD:
        return
    available = name_fields(archive)
    if field not in available:
        raise configmod.ConfigError(
            "no %r attribute in this archive's places layer. Available: %s"
            % (field, ", ".join(available)))


def _ratio(text: str) -> float:
    if "/" in text:
        top, _, bottom = text.partition("/")
        try:
            return float(top) / float(bottom)
        except ZeroDivisionError:
            raise argparse.ArgumentTypeError("%r divides by zero" % text) from None
    return float(text)


def _positive(text: str) -> float:
    value = float(text)
    if value <= 0.0:
        raise argparse.ArgumentTypeError("must be positive, got %s" % text)
    return value


def cmd_inspect(args: argparse.Namespace) -> int:
    sg = Savegame.load(args.file)
    print("format      : %s" % sg.method)
    print("sl version  : %d (minor %d)" % (sg.version, sg.minor))
    print("chunks      : %d" % len(sg.chunks))
    if sg.tail:
        print("trailing    : %d bytes after the terminator" % len(sg.tail))
    try:
        m = sg.map
        print("map size    : %d x %d (%d tiles)" % (m.size_x, m.size_y, m.num_tiles))
        hist = m.type_histogram()
        top = ", ".join("%s=%d" % (k, v) for k, v in list(hist.items())[:6])
        print("tile types  : %s" % top)
    except Exception as exc:  # inspection must never fail hard
        print("map size    : <unavailable: %s>" % exc)

    print()
    print("%-6s %-13s %10s %s" % ("id", "type", "bytes", "elements"))
    for chunk in sg.chunks:
        if chunk.is_riff:
            extra = "-"
        else:
            try:
                blocks = chunk.blocks()
                extra = str(sum(0 if b.is_header else 1 for b in blocks))
            except Exception:
                extra = "?"
        print("%-6s %-13s %10d %s"
              % (chunk.label, chunk.type_name, len(chunk.body), extra))
    return 0


def cmd_chunk(args: argparse.Namespace) -> int:
    sg = Savegame.load(args.file)
    chunk = sg.get(args.id)
    if chunk is None:
        print("no chunk %r in %s" % (args.id, args.file), file=sys.stderr)
        return 1
    print("%s  %s  %d bytes" % (chunk.label, chunk.type_name, len(chunk.body)))
    if chunk.is_riff:
        print(chunk.body[:args.limit].hex(" ", 4))
        return 0

    fields = chunk.table_header()
    if fields:
        print("\nfields:")
        for f in fields:
            print("  %s" % f.describe())
    print("\nelements:")
    shown = 0
    for block in chunk.blocks():
        if block.is_header:
            continue
        if shown >= args.limit:
            print("  ...")
            break
        label = "[%s]" % (block.index if block.index is not None else shown)
        if fields:
            print("  %s %r" % (label, decode_record(fields, block.data)))
        else:
            print("  %s %s" % (label, block.data[:48].hex(" ")))
        shown += 1
    return 0


def cmd_export_heights(args: argparse.Namespace) -> int:
    sg = Savegame.load(args.file)
    m = sg.map
    write_pgm(args.out, m.size_x, m.size_y, m.heights())
    print("wrote %s (%dx%d, 1 gray level = 1 height level)"
          % (args.out, m.size_x, m.size_y))
    return 0


def cmd_import_heights(args: argparse.Namespace) -> int:
    sg = Savegame.load(args.file)
    m = sg.map
    width, height, data = read_pgm(args.heights)
    if (width, height) != (m.size_x, m.size_y):
        print("heightmap is %dx%d but the map is %dx%d; sizes must match"
              % (width, height, m.size_x, m.size_y), file=sys.stderr)
        return 1
    changed, skipped_void, risky = m.import_heights(data, args.max_height)
    sg.save(args.out, method=args.compression, level=args.compression_level)
    print("%d tiles changed, %d void tiles preserved -> %s"
          % (changed, skipped_void, args.out))
    if risky:
        detail = ", ".join("%s=%d" % (TILE_TYPE_NAMES.get(t, str(t)), n)
                           for t, n in sorted(risky.items(), key=lambda kv: -kv[1]))
        print("warning: reshaped %d tiles that are not clear/trees (%s). "
              "OpenTTD may reject or misdraw these."
              % (sum(risky.values()), detail), file=sys.stderr)
    return 0


def cmd_roundtrip(args: argparse.Namespace) -> int:
    sg = Savegame.load(args.file, keep_original=True)
    ok = sg.is_byte_identical()
    print("decompressed round trip: %s" % ("byte-identical" if ok else "MISMATCH"))
    if args.out:
        sg.save(args.out, method=args.compression, level=args.compression_level)
        print("wrote %s" % args.out)
    return 0 if ok else 1


def cmd_pmtiles_info(args: argparse.Namespace) -> int:
    with Archive(args.file) as archive:
        h = archive.header
        print("archive     : %s" % archive.path.name)
        print("tile type   : %s (%s)" % (h.tile_type_name, h.tile_compression_name))
        print("zoom range  : %d - %d" % (h.min_zoom, h.max_zoom))
        print("tiles       : %d addressed, %d entries, %d distinct bodies"
              % (h.n_addressed_tiles, h.n_tile_entries, h.n_tile_contents))
        print("clustered   : %s" % h.clustered)

        width, height = bounds_size_m(h.bounds)
        print("\nbounds      : lon %.6f..%.6f  lat %.6f..%.6f" % (
            h.min_lon, h.max_lon, h.min_lat, h.max_lat))
        print("ground size : %.3f km x %.3f km" % (width / 1000, height / 1000))

        crop = square_crop(h.bounds)
        side = min(width, height)
        print("square crop : lon %.6f..%.6f  lat %.6f..%.6f" % (
            crop[0], crop[2], crop[1], crop[3]))
        print("            : %.3f km on a side, drops %.1f km of %s"
              % (side / 1000, abs(width - height) / 1000,
                 "longitude" if width > height else "latitude"))
        print("scale       : %.3f m per tile on a %dx%d map"
              % (side / args.map_size, args.map_size, args.map_size))
        print("            : %.3f m per tile with --diagonal, over the "
              "%.3f km diamond inside the crop"
              % (side / math.sqrt(2) / args.map_size, side / math.sqrt(2) / 1000))

        print("\ntiles per zoom: %s" % archive.zoom_histogram())
        print("\nlayers:")
        for layer in archive.vector_layers:
            print("  %-12s z%s-%s  %d fields"
                  % (layer["id"], layer.get("minzoom"), layer.get("maxzoom"),
                     len(layer.get("fields", {}))))
    return 0


def cmd_places(args: argparse.Namespace) -> int:
    with Archive(args.file) as archive:
        check_name_field(archive, args.name)
        crop = square_crop(archive.header.bounds)
        places = extract_places(archive, zoom=args.zoom,
                                bounds=crop if args.crop else None,
                                name_field=args.name, latin=args.latinize)

    groups = {"settlement": SETTLEMENT_KINDS, "subplace": SUBPLACE_KINDS,
              "noise": NOISE_KINDS}
    if args.kinds != "all":
        wanted = groups[args.kinds]
        places = [p for p in places if p.kind_detail in wanted]

    counts: dict[str, int] = {}
    for p in places:
        counts[p.kind_detail or "?"] = counts.get(p.kind_detail or "?", 0) + 1
    print("%d places (%s)" % (len(places), "square crop" if args.crop else "full bounds"))
    print("by kind_detail: %s"
          % dict(sorted(counts.items(), key=lambda kv: -kv[1])))
    print("total population: %d" % sum(p.population for p in places))
    if not args.crop:
        inside = sum(1 for p in places if contains(crop, p.lon, p.lat))
        print("inside square crop: %d of %d" % (inside, len(places)))

    print("\ntop %d by population:" % min(args.top, len(places)))
    for p in places[:args.top]:
        print("  %-30s %-9s pop=%-8d %.5f,%.5f"
              % (p.name, p.kind_detail, p.population, p.lon, p.lat))

    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump([p.as_dict() for p in places], fh,
                      ensure_ascii=False, indent=1)
        print("\nwrote %d places to %s" % (len(places), args.out))
    return 0


def cmd_masks(args: argparse.Namespace) -> int:
    started = time.time()
    size = resolve_size(args)
    with Archive(args.file) as archive:
        projection = region_projection(archive, args, size)
        print(projection.describe())

        workers = args.workers or os.cpu_count() or 1
        print("rasterizing in %d processes" % workers)

        def progress(done: int, total: int) -> None:
            print("\r  rasterized %d/%d source tiles" % (done, total),
                  end="", flush=True)

        water_lines = WATER_LINE_KINDS_ALL if args.all_waterways else WATER_LINE_KINDS
        if args.no_canals:
            water_lines = water_lines - {"canal"}
        masks = build_masks(
            archive, projection, zoom=args.zoom,
            water_lines=water_lines,
            named_waterways=args.named_waterways,
            town_waterways=not args.no_town_waterways,
            road_kinds=ROAD_PRESETS[args.roads][0],
            road_drop_details=ROAD_PRESETS[args.roads][1],
            progress=progress, workers=workers)
    print("\r%s" % (" " * 44))
    print(masks.summary())
    print("\nurban (buildings | built_up): %d tiles"
          % masks.urban().count_nonzero())

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    for name, grid in masks.grids().items():
        grid.save(out_dir / (name + ".grid"))
        if args.preview:
            grid.downsample(args.preview).to_pgm(out_dir / (name + ".pgm"))
    print("\nwrote %d masks to %s%s"
          % (len(masks.names), out_dir,
             " (+ 1/%d PGM previews)" % args.preview if args.preview else ""))
    print("took %.1fs" % (time.time() - started))
    return 0


def cmd_towns(args: argparse.Namespace) -> int:
    started = time.time()
    mask_dir = Path(args.masks)
    if not (mask_dir / "buildings.grid").exists():
        raise configmod.ConfigError(
            "no masks in %s; run the `masks` command first" % mask_dir)
    size = resolve_size(args)

    with Archive(args.file) as archive:
        projection = region_projection(archive, args, size)
        print(projection.describe())
        check_name_field(archive, args.name)
        places = extract_places(archive, zoom=args.zoom,
                                bounds=projection.bounds,
                                name_field=args.name, latin=args.latinize)

    masks = MaskSet(
        projection=projection,
        **{name: Grid.load(mask_dir / (name + ".grid"))
           for name in ("buildings", "built_up", "green", "water")})

    towns, stats = build_towns(
        places, projection, masks,
        subplaces=args.subplaces,
        merge_distance_m=args.merge_distance,
        snap_radius_m=args.snap_radius,
        factor=args.factor,
        weighted=not args.unweighted,
        min_population=args.min_population)

    print()
    print(summarize(towns, stats))

    if not towns:
        raise configmod.ConfigError(
            "--min-population %d left no towns at all; the largest place "
            "in this region has population %d"
            % (args.min_population, stats["largest_dropped"]))

    print("\ntop %d by population:" % min(args.top, len(towns)))
    print("  %-28s %-8s %-7s %8s %9s %9s"
          % ("name", "kind", "size", "pop", "buildings", "urban"))
    for town in towns[:args.top]:
        print("  %-28s %-8s %-7s %8d %9d %9d"
              % (town.name[:28], town.kind, town.size, town.population,
                 town.building_tiles, town.urban_tiles))

    orphans = [t for t in towns if t.building_tiles == 0]
    if orphans:
        print("\n%d towns have no building tiles assigned (e.g. %s)"
              % (len(orphans), ", ".join(t.name for t in orphans[:4])))

    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump({"stats": stats, "towns": [t.as_dict() for t in towns]},
                      fh, ensure_ascii=False, indent=1)
        print("\nwrote %d towns to %s" % (len(towns), args.out))
    print("took %.1fs" % (time.time() - started))
    return 0


def _settle_progress(started: float):
    # A huge visited count with a small fixed count means the slope pass lost
    # its seeds.
    def report(info: dict) -> None:
        print("    %-5s round %-3d fixed=%-6d seeds=%-7d visited=%-9d %.1fs"
              % (info["what"], info["round"], info["fixed"], info["seeds"],
                 info["visited"], time.time() - started))
    return report


def cmd_plant_towns(args: argparse.Namespace) -> int:
    needs_houses = [name for name in ("dem", "keep_empty_towns", "no_roads", "no_water",
                                      "no_trees", "no_thin", "unzoned", "house_ids")
                    if getattr(args, name)]
    if needs_houses and not args.houses:
        raise configmod.ConfigError(
            "%s only work with --houses"
            % ", ".join("--" + name.replace("_", "-") for name in needs_houses))

    with open(args.towns, encoding="utf-8") as fh:
        payload = json.load(fh)
    stats, records = payload["stats"], payload["towns"]

    sg = Savegame.load(args.template)
    check_map_size(sg, stats["size_x"], stats["size_y"])

    towns = [Town.from_dict(r) for r in records]
    projection = Projection(
        bounds=tuple(stats["bounds"]),
        size_x=stats["size_x"], size_y=stats["size_y"],
        diagonal=stats.get("diagonal", False))
    held = keep_off_the_edge(towns, projection)
    if held:
        print("moved    : %d town centers to %d tiles from the map edge, "
              "where the game itself would refuse to place them"
              % (held, TOWN_EDGE_MARGIN))
    if args.reference:
        reference = reference_record(Savegame.load(args.reference))
        if reference is None:
            raise PlantError("--reference %s contains no towns to clone"
                             % args.reference)
    else:
        reference = reference_record(sg)

    wiped = clear_town_tiles(sg)
    if wiped:
        print("cleared  : %d house and road tiles from the template" % wiped)
    print("template : %s  sl v%d  %dx%d" % (args.template, sg.version,
                                            sg.map.size_x, sg.map.size_y))
    print("reference: %s" % ("cloned from an existing town"
                             if reference else "built-in town record"))

    factor = stats.get("factor", 8)
    weighted = stats.get("weighted", True)
    masks = buildings = None
    mask_dir = Path(args.masks)

    if args.houses:
        names = ["buildings", "built_up", "green", "water"]
        for extra in ("roads", "trees", "still"):
            if (mask_dir / (extra + ".grid")).exists():
                names.append(extra)
        masks = MaskSet(projection=projection,
                        **{n: Grid.load(mask_dir / (n + ".grid")) for n in names})
        buildings = eroded_buildings(masks, args.erosion, args.erosion_neighbors)

        if not args.keep_empty_towns:
            kept, empty = drop_empty_towns(towns, buildings, projection,
                                           factor=factor, weighted=weighted)
            if empty and not kept:
                print("pruned   : none -- every town would go, keeping all %d; "
                      "lower --erosion" % len(towns))
            elif empty:
                names_dropped = ", ".join(t.name for t in empty[:6])
                print("pruned   : %d of %d towns with no building tiles left "
                      "after erosion (%s%s)"
                      % (len(empty), len(towns), names_dropped,
                         ", ..." if len(empty) > 6 else ""))
                towns = kept

    result = plant_towns(sg, towns, template=reference)
    print("planted %d town records" % result.towns)

    # Kept for the slope report at the end.
    terrain_levels = None

    if args.houses:
        if projection.diagonal:
            print("map      : diagonal -- north is up, not up and to the right")
        if args.dem:
            print()
            workers = args.workers or os.cpu_count() or 1
            print("elevation: decoding tiles in %d processes ..." % workers)
            field = sample_elevation(projection, zoom=args.dem_zoom,
                                     tiles=TerrainTiles(cache_dir=args.dem_cache),
                                     workers=workers)
            print("  %s" % field.summary())
            levels, base, step = to_levels(
                field, max_height=args.max_height,
                meters_per_level=args.meters_per_level,
                min_level=args.min_level)
            fixed = enforce_slope_limit(levels, projection.size_x)
            print("  %.0f m per level from a %.0f m base -> levels %d..%d"
                  % (step, base, min(levels), max(levels)))
            drowned = sum(1 for m in field.meters if m < base)
            if drowned:
                print("  %d tiles below the %.0f m base, held at it "
                      "(sea floor and DEM nodata)" % (drowned, base))
            at_limit = sum(1 for v in levels if v >= args.max_height)
            if at_limit > len(levels) // 4:
                print("  warning: %.0f%% of the map is at the %d height limit; "
                      "raise --meters-per-level to fit the relief"
                      % (100.0 * at_limit / len(levels), args.max_height))
            print("  slope corrections: %d (breaks left: %d)"
                  % (fixed, count_slope_breaks(levels, projection.size_x,
                                               projection.size_y)))
            print("  %s" % apply_levels(sg, levels))
            terrain_levels = levels

        # Rebuild the partition after the prune, so a dropped town's area goes
        # to its neighbors.
        labels = partition_labels(towns, projection, factor=factor,
                                  weighted=weighted)

        laid_roads = masks.roads is not None and not args.no_roads
        if laid_roads:
            roads = place_roads(sg, towns, masks, projection,
                                factor=factor, labels=labels,
                                min_cluster=args.clean_roads,
                                thin=not args.no_thin)
            print(roads.summary())
        if terrain_levels is not None:
            # OpenTTD crashes on a road curve or junction on a slope, so level
            # only those tiles. Leveling the whole network would flatten the
            # map. Roads and water share corners, so they settle together.
            settle_started = time.time()
            progress = _settle_progress(settle_started) if args.verbose else None
            bodies = WaterBodies(masks.water, masks.still,
                                 projection.size_x, projection.size_y)
            if masks.still is None:
                print("no still.grid in %s: lakes and the sea are leveled "
                      "like rivers; rerun `masks` to have them flat" % mask_dir)
            if args.verbose:
                print("  water: %d tiles in %d reaches across %d cuts (%.1fs)"
                      % (len(bodies.tiles), len(bodies.members), bodies.cuts,
                         time.time() - settle_started))
            visited = 0
            water_moved = 0
            roads_moved = roads_flattened = roads_left = 0
            blocked = (blocked_corners(bodies.tiles, projection.size_x,
                                       projection.size_y) if laid_roads else None)
            for settle_pass in range(N_SETTLE_PASSES):
                if args.verbose:
                    print("  settle pass %d" % (settle_pass + 1))
                if laid_roads:
                    roadinfo = level_awkward_roads(sg, terrain_levels,
                                                   projection.size_x,
                                                   projection.size_y,
                                                   progress=progress,
                                                   blocked=blocked)
                    roads_moved += roadinfo["moved"]
                    roads_flattened += roadinfo["flattened"]
                    roads_left = roadinfo["left"]
                    visited += roadinfo["visited"]
                waterinfo = bodies.settle(terrain_levels, progress=progress)
                visited += waterinfo["visited"]
                water_moved += waterinfo["leveled"]
                # Once water moves nothing, the road check before it still holds.
                if roads_left == 0 and waterinfo["leveled"] == 0:
                    break
            apply_levels(sg, terrain_levels)
            if laid_roads:
                # Reshape what leveling could not fix, so no broken road ships.
                safe = make_roads_safe(sg, terrain_levels,
                                       projection.size_x, projection.size_y)
                if safe["reshaped"]:
                    print("reshaped %d road tiles the terrain would not accept "
                          "(%d left as stubs, %d neighbor links dropped)"
                          % (safe["reshaped"], safe["left_as_stubs"],
                             safe["unlinked"]))
                print("leveled for roads: %d tiles by moving a corner, %d by "
                      "flattening, %d left"
                      % (roads_moved, roads_flattened, roads_left))
            print("leveled for water: %d corners under %d tiles, %d left"
                  % (water_moved, waterinfo["water_total"],
                     len(bodies.awkward(terrain_levels))))
            # Tiles visited should be a small multiple of tiles fixed.
            print("settling took %.1fs, slope pass visited %d tiles (%.4f x "
                  "the map)"
                  % (time.time() - settle_started, visited,
                     visited / max(projection.size_x * projection.size_y, 1)))

        if not args.no_water:
            # Water placement depends on slope, so the terrain must be final.
            water = place_water(sg, masks, projection)
            print(water.summary())

        ids = tuple(args.house_ids) if args.house_ids else None
        print("house ids  : %s%s"
              % (ids or (HOUSE_IDS_BY_ZONE if not args.unzoned else SINGLE_TILE_HOUSE_IDS),
                 "" if args.unzoned else "  (ordered center -> edge)"))
        houses = place_houses(sg, towns, masks, projection,
                              factor=factor, labels=labels, house_ids=ids,
                              density=args.density, zoned=not args.unzoned,
                              bias=args.house_bias, jitter_amount=args.jitter,
                              buildings=buildings,
                              empty_probability=args.empty_probability,
                              park_probability=args.park_probability,
                              population_shift=args.population_shift)
        print(houses.summary())

        if masks.trees is not None and not args.no_trees:
            # Last, so trees only take the bare ground left over.
            print(place_trees(sg, masks, projection).summary())

    sg.save(args.out, method=args.compression, level=args.compression_level)
    print("wrote %s (was %d towns)" % (args.out, result.previous_towns))

    if terrain_levels is not None:
        report = slope_report(sg, terrain_levels, projection.size_x, projection.size_y)
        if report["house_total"]:
            print()
            print("houses on sloping ground: %d of %d (%.1f%%)"
                  % (report["house_sloped"], report["house_total"],
                     100 * report["house_sloped"] / report["house_total"]))
        if report["road_total"]:
            print("roads on sloping ground : %d of %d (%.1f%%)"
                  % (report["road_sloped"], report["road_total"],
                     100 * report["road_sloped"] / report["road_total"]))
        print("steep tiles (span > 2) : %d" % report["steep"])

    chunk = Savegame.load(args.out).get(TOWN_CHUNK)
    planted = [b for b in chunk.blocks() if not b.is_header]
    print("reloaded : %d town records" % len(planted))
    if planted:
        first = decode_record(chunk.table_header(), planted[0].data)
        print("first    : name=%r xy=%d larger_town=%d"
              % (first["name"], first["xy"], first["larger_town"]))
    return 0


def cmd_house_ids(args: argparse.Namespace) -> int:
    sg = Savegame.load(args.file)
    counts = house_ids_in(sg)
    print("%d distinct house ids over %d tiles" % (len(counts), sum(counts.values())))
    for house_id, n in counts.items():
        print("   id %-5d %6d tiles%s"
              % (house_id, n, "  (single-tile)" if house_id in SINGLE_TILE_HOUSE_IDS else ""))
    return 0


def _resolve_pmtiles(command: str) -> str:
    """The pmtiles binary as an absolute path, if we can find one."""
    found = shutil.which(command)
    if found:
        return found
    path = Path(command)
    if path.exists():
        return str(path)
    # The compiled build ships the tool in its own folder.
    found = shutil.which(command, path=str(configmod.HOME))
    if found:
        return found
    raise configmod.ConfigError(
        "cannot find the pmtiles tool at %r.\n"
        "Download it from https://github.com/protomaps/go-pmtiles/releases, "
        "then either put it on PATH or set 'pmtiles:' in %s"
        % (command, configmod.CONFIG_NAME))


def extract_region(pmtiles: str, source: str, bbox, out: Path,
                   echo: bool = True) -> None:
    """Cut a bounding box out of a planet build, fetching only the tiles it covers."""
    argv = [pmtiles, "extract", "--maxzoom=15", source, str(out),
            "--bbox=%s" % ",".join("%g" % v for v in bbox)]
    if echo:
        print("  %s" % " ".join(argv))
    try:
        result = subprocess.run(argv, check=False)
    except OSError as exc:
        raise configmod.ConfigError("could not run %s: %s" % (pmtiles, exc)) from exc
    if result.returncode != 0:
        raise configmod.ConfigError(
            "pmtiles extract failed (exit %d). The bbox may lie outside the "
            "build, or the build URL may be stale -- Protomaps keeps only "
            "recent daily builds, so check 'source:' in %s"
            % (result.returncode, configmod.CONFIG_NAME))
    if not out.exists():
        raise configmod.ConfigError("pmtiles extract reported success but wrote "
                                    "no file at %s" % out)


def cache_name(source: str, bbox) -> str:
    # The source digest makes a newer planet build re-cut instead of reusing
    # old data.
    box = "_".join("%g" % value for value in bbox)
    digest = hashlib.sha1(source.encode("utf-8")).hexdigest()[:8]
    return "%s-%s.pmtiles" % (box, digest)


def cached_extract(pmtiles: str, source: str, bbox, cache_dir: Path,
                   refresh: bool = False) -> tuple[Path, bool]:
    """Return the region archive and whether it came from the cache."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    final = cache_dir / cache_name(source, bbox)
    if final.exists() and final.stat().st_size > 0 and not refresh:
        return final, True

    partial = final.with_suffix(".part")
    try:
        extract_region(pmtiles, source, bbox, partial)
        partial.replace(final)
    finally:
        if partial.exists():
            partial.unlink()
    return final, False


def cmd_generate(args: argparse.Namespace) -> int:
    """Region in, scenario out. Masks and the town list are temporary."""
    settings = configmod.load(args.config)
    bbox = configmod.parse_bbox(args.bbox)

    template = Path(args.template or settings["template"])
    reference = args.reference or settings["reference"]
    for label, path in (("template", template), ("reference", reference)):
        if path and not Path(path).exists():
            raise configmod.ConfigError(
                "%s scenario %s not found; set '%s:' in %s or pass --%s"
                % (label, path, label, configmod.CONFIG_NAME, label))

    # Passed down as --size so masks and towns don't each load the template.
    size = template_size(template)

    started = time.time()
    print("region  : %s" % ",".join("%g" % v for v in bbox))
    print("output  : %s  (%dx%d%s, from template %s)"
          % (args.out, size, size, ", diagonal" if args.diagonal else "",
             template))
    print("config  : %s" % settings.get("_path", "built-in defaults"))

    work = Path(args.keep_work) if args.keep_work else None
    if work is not None:
        work.mkdir(parents=True, exist_ok=True)
        scratch = None
    else:
        scratch = tempfile.TemporaryDirectory(prefix="openttdgen-")
        work = Path(scratch.name)

    try:
        source = str(settings["source"])
        local = not args.pmtiles_file and "://" not in source
        source_file = Path(args.pmtiles_file) if args.pmtiles_file else None
        if source_file is not None:
            if not source_file.exists():
                raise configmod.ConfigError("no archive at %s" % source_file)
            print("\n==> 1/4  reusing %s" % source_file)
        elif local:
            source_file = Path(source)
            if not source_file.exists():
                raise configmod.ConfigError(
                    "no archive at %s; set 'source:' in %s"
                    % (source_file, configmod.CONFIG_NAME))
            print("\n==> 1/4  reading %s directly (local file, no extract)"
                  % source_file)
        else:
            cache_dir = Path(args.pmtiles_cache or settings["pmtiles_cache"])
            print("\n==> 1/4  region archive  (cache %s)" % cache_dir)
            source_file, hit = cached_extract(
                _resolve_pmtiles(str(settings["pmtiles"])),
                source, bbox, cache_dir,
                refresh=args.refresh)
            print("  %s %s (%.1f MB)"
                  % ("cached, reusing" if hit else "extracted",
                     source_file.name, source_file.stat().st_size / 1e6))
        if args.keep_pmtiles and local:
            print("  --keep-pmtiles ignored: the source is a local file, "
                  "nothing was extracted")
        elif args.keep_pmtiles:
            shutil.copyfile(source_file, args.keep_pmtiles)
            print("  copied to %s" % args.keep_pmtiles)

        masks_dir = work / "masks"
        towns_json = work / "towns.json"
        # masks and towns need the same grid. plant-towns reads it from the
        # town list.
        diagonal = ["--diagonal"] if args.diagonal else []
        # Use the --bbox= form. Before Python 3.14, argparse rejects a value
        # starting with a minus sign.
        region = ["--bbox=" + ",".join(repr(v) for v in bbox)]

        print("\n==> 2/4  masks")
        code = main(["masks", str(source_file), "--out-dir", str(masks_dir),
                     "--size", str(size), "--preview", "0",
                     "--roads", args.roads]
                    + (["--all-waterways"] if args.all_waterways else [])
                    + (["--no-canals"] if args.no_canals else [])
                    + (["--named-waterways"] if args.named_waterways else [])
                    + (["--no-town-waterways"] if args.no_town_waterways else [])
                    + (["--workers", str(args.workers)]
                       if args.workers else [])
                    + diagonal + region)
        if code:
            return code

        print("\n==> 3/4  town list")
        code = main(["towns", str(source_file), "--masks", str(masks_dir),
                     "--size", str(size), "--out", str(towns_json),
                     "--min-population", str(args.min_population),
                     "--subplaces", args.subplaces,
                     "--name", args.name]
                    + (["--latinize"] if args.latinize else [])
                    + diagonal + region)
        if code:
            return code

        print("\n==> 4/4  terrain, roads, water, houses")
        plant = ["plant-towns", str(template), str(args.out),
                 "--towns", str(towns_json), "--masks", str(masks_dir),
                 "--houses",
                 "--dem-cache", str(settings["dem_cache"]),
                 "--meters-per-level", "%g" % args.meters_per_level,
                 "--min-level", str(args.min_level),
                 "--clean-roads", str(args.clean_roads),
                 "--erosion", str(args.erosion),
                 "--erosion-neighbors", str(args.erosion_neighbors),
                 "--density", "%g" % args.density,
                 "--population-shift", "%g" % args.population_shift]
        if reference:
            plant += ["--reference", str(reference)]
        if args.keep_empty_towns:
            plant.append("--keep-empty-towns")
        if not args.no_dem:
            plant.append("--dem")
        if args.workers:
            plant += ["--workers", str(args.workers)]
        if args.verbose:
            plant.append("--verbose")
        # Last, so anything after -- overrides what was set above.
        plant += args.plant_args
        code = main(plant)
        if code:
            return code
    finally:
        if scratch is not None:
            scratch.cleanup()

    print("\nDone in %.0fs: %s" % (time.time() - started, args.out))
    print("Copy it into your OpenTTD scenario folder, usually")
    print("  %s" % SCENARIO_DIRS.get(sys.platform, "~/.local/share/openttd/scenario"))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="openttdgen",
        description="Patch OpenTTD scenarios/savegames in place, preserving "
                    "every chunk the tool does not understand.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser(
        "generate", help="region in, scenario out: the whole pipeline",
        description="Extract a bounding box from a planet build, rasterize it, "
                    "name the towns and write a finished scenario. The masks "
                    "and town list are scratch and live in a temporary "
                    "directory; the elevation cache is shared between runs.")
    p.add_argument("out", help="scenario file to write")
    p.add_argument("bbox", help="min_lon,min_lat,max_lon,max_lat -- for example "
                                "8.19,46.948,9.5086,47.8401")
    p.add_argument("--config", metavar="PATH",
                   help="settings file (default: %s in the working directory "
                        "or beside the package)" % configmod.CONFIG_NAME)
    p.add_argument("--from", "--template", dest="template", metavar="SCENARIO",
                   help="the empty scenario to build from, overriding the "
                        "template setting in %s. Its map size is the size of "
                        "everything the pipeline builds" % configmod.CONFIG_NAME)
    p.add_argument("--reference", help="clone the CITY record from this scenario "
                                       "instead of the built-in one")
    p.add_argument("--pmtiles-file", metavar="PATH",
                   help="use this archive instead of extracting the region "
                        "again (the slow step when iterating on one area)")
    p.add_argument("--keep-pmtiles", metavar="PATH",
                   help="also copy the region archive here")
    p.add_argument("--pmtiles-cache", metavar="DIR",
                   help="where regions extracted from a URL source are kept "
                        "(default: the pmtiles_cache setting). Rerunning the "
                        "same box reuses the archive instead of cutting it "
                        "again. Unused for a local source, which is read "
                        "directly")
    p.add_argument("--refresh", action="store_true",
                   help="re-cut the region even if it is already cached")
    p.add_argument("--keep-work", metavar="DIR",
                   help="keep the masks and town list in DIR instead of a "
                        "temporary directory")
    p.add_argument("--all-waterways", action="store_true", help=ALL_WATERWAYS_HELP)
    p.add_argument("--no-canals", action="store_true", help=NO_CANALS_HELP)
    p.add_argument("--named-waterways", action="store_true",
                   help=NAMED_WATERWAYS_HELP)
    p.add_argument("--no-town-waterways", action="store_true",
                   help=NO_TOWN_WATERWAYS_HELP)
    p.add_argument("--workers", type=int, default=None, metavar="N",
                   help="processes to rasterize the masks with (default: one per CPU)")
    p.add_argument("--diagonal", action="store_true", help=DIAGONAL_HELP)
    p.add_argument("--min-population", type=int, default=0, metavar="P",
                   help="drop settlements below this population (default 0, "
                        "keep everything); their buildings stay on the map and "
                        "go to the nearest surviving town")
    p.add_argument("--subplaces", choices=sorted(SUBPLACE_PRESETS),
                   default="none",
                   help="also treat city districts as towns (default none), "
                        "so one large city becomes several towns instead of "
                        "swallowing the map as a single one")
    p.add_argument("--name", default=DEFAULT_NAME_FIELD, metavar="FIELD",
                   help=NAME_HELP)
    p.add_argument("--latinize", action="store_true",
                   help=LATINIZE_HELP)
    p.add_argument("--roads", choices=list(ROAD_PRESETS), default="all",
                   help=ROADS_HELP)
    p.add_argument("--clean-roads", type=int, default=2, metavar="N",
                   help=CLEAN_ROADS_HELP)
    p.add_argument("--erosion", type=int, default=DEFAULT_EROSION, metavar="N",
                   help=EROSION_HELP)
    p.add_argument("--erosion-neighbors", type=int,
                   default=DEFAULT_EROSION_NEIGHBORS, metavar="K",
                   help=EROSION_NEIGHBORS_HELP)
    p.add_argument("--keep-empty-towns", action="store_true",
                   help="keep towns left with no building tiles by the "
                        "erosion instead of dropping them; their area goes to "
                        "the nearest surviving town")
    p.add_argument("--density", type=_ratio, default=1.0, help=DENSITY_HELP)
    p.add_argument("--population-shift", type=_positive, default=POPULATION_SHIFT,
                   metavar="S", help=POPULATION_SHIFT_HELP)
    p.add_argument("--meters-per-level", type=float,
                   default=DEFAULT_METERS_PER_LEVEL, metavar="M",
                   help=METERS_PER_LEVEL_HELP)
    p.add_argument("--min-level", type=int, default=DEFAULT_MIN_LEVEL,
                   metavar="N", help=MIN_LEVEL_HELP)
    p.add_argument("--no-dem", action="store_true",
                   help="leave the ground flat instead of fetching elevation")
    p.add_argument("--verbose", action="store_true",
                   help="trace the road/water leveling rounds")
    p.add_argument("plant_args", nargs="*", metavar="-- PLANT-ARG",
                   help="anything after -- is passed to plant-towns and "
                        "overrides what generate set, so --house-bias and "
                        "friends work here too")
    p.set_defaults(func=cmd_generate)

    p = sub.add_parser("inspect", help="show the header, map size and chunk table")
    p.add_argument("file")
    p.set_defaults(func=cmd_inspect)

    p = sub.add_parser("chunk", help="dump one chunk")
    p.add_argument("file")
    p.add_argument("id", help="4-character chunk id, e.g. MAPS or TOWN")
    p.add_argument("--limit", type=int, default=16, help="max elements/bytes to show")
    p.set_defaults(func=cmd_chunk)

    p = sub.add_parser("export-heights", help="write tile heights to a binary PGM")
    p.add_argument("file")
    p.add_argument("out")
    p.set_defaults(func=cmd_export_heights)

    p = sub.add_parser("import-heights", help="apply a PGM back onto a template")
    p.add_argument("file", help="template scenario to patch")
    p.add_argument("out", help="output scenario")
    p.add_argument("--heights", required=True, help="binary PGM, same size as the map")
    p.add_argument("--max-height", type=int, default=30,
                   help="clamp heights to this (default 30; the game's own limit "
                        "lives in the PATS chunk, max %d)" % MAX_TILE_HEIGHT)
    p.add_argument("--compression", choices=("none", "zlib", "lzma"),
                   help="override the output compression")
    p.add_argument("--compression-level", type=compression_level, metavar="N",
                   help=LEVEL_HELP)
    p.set_defaults(func=cmd_import_heights)

    p = sub.add_parser("pmtiles-info", help="header, bounds, square crop and layers")
    p.add_argument("file")
    p.add_argument("--map-size", type=int, default=DEFAULT_SIZE,
                   help=f"OpenTTD map side used for the scale figure (default {DEFAULT_SIZE})")
    p.set_defaults(func=cmd_pmtiles_info)

    p = sub.add_parser("places", help="extract place points from a PMTiles archive")
    p.add_argument("file")
    p.add_argument("--out", help="write the full result to this JSON file")
    p.add_argument("--zoom", type=int, help="zoom to scan (default: the archive max)")
    p.add_argument("--crop", action="store_true",
                   help="restrict to the largest centerd square region")
    p.add_argument("--name", default=DEFAULT_NAME_FIELD, metavar="FIELD",
                   help=NAME_HELP)
    p.add_argument("--latinize", action="store_true",
                   help=LATINIZE_HELP)
    p.add_argument("--kinds", choices=("all", "settlement", "subplace", "noise"),
                   default="settlement")
    p.add_argument("--top", type=int, default=20)
    p.set_defaults(func=cmd_places)

    p = sub.add_parser("masks", help="rasterize buildings/landuse/water onto the map grid")
    p.add_argument("file")
    p.add_argument("--bbox", help=BBOX_HELP)
    p.add_argument("--out-dir", default="masks")
    p.add_argument("--size", type=int, default=None, help=SIZE_HELP)
    p.add_argument("--from", "--template", dest="template",
                   metavar="SCENARIO", help=TEMPLATE_HELP)
    p.add_argument("--config", metavar="PATH",
                   help="settings file to read 'template:' from")
    p.add_argument("--zoom", type=int, default=15, help="source zoom (default 15)")
    p.add_argument("--preview", type=int, default=8, metavar="N",
                   help="also write PGM previews downsampled by N (0 to skip)")
    p.add_argument("--all-waterways", action="store_true", help=ALL_WATERWAYS_HELP)
    p.add_argument("--no-canals", action="store_true", help=NO_CANALS_HELP)
    p.add_argument("--named-waterways", action="store_true",
                   help=NAMED_WATERWAYS_HELP)
    p.add_argument("--no-town-waterways", action="store_true",
                   help=NO_TOWN_WATERWAYS_HELP)
    p.add_argument("--roads", choices=list(ROAD_PRESETS), default="all",
                   help=ROADS_HELP)
    p.add_argument("--workers", type=int, default=None, metavar="N",
                   help="processes to rasterize with (default: one per CPU)")
    p.add_argument("--diagonal", action="store_true", help=DIAGONAL_GRID_HELP)
    p.set_defaults(func=cmd_masks)

    p = sub.add_parser("towns", help="build the OpenTTD town list from places + masks")
    p.add_argument("file")
    p.add_argument("--bbox", help=BBOX_HELP)
    p.add_argument("--masks", default="masks", help="directory holding the .grid masks")
    p.add_argument("--out", help="write the town list to this JSON file")
    p.add_argument("--size", type=int, default=None, help=SIZE_HELP)
    p.add_argument("--from", "--template", dest="template",
                   metavar="SCENARIO", help=TEMPLATE_HELP)
    p.add_argument("--config", metavar="PATH",
                   help="settings file to read 'template:' from")
    p.add_argument("--zoom", type=int, help="place zoom (default: the archive max)")
    p.add_argument("--subplaces", choices=sorted(SUBPLACE_PRESETS), default="none",
                   help="also treat city districts as towns (default none)")
    p.add_argument("--merge-distance", type=float, default=None, metavar="M",
                   help="merge centers closer than this many meters "
                        "(default: 20 tiles, the game's town_min_distance)")
    p.add_argument("--snap-radius", type=float, default=DEFAULT_SNAP_RADIUS_M, metavar="M",
                   help="how far a center may be pulled onto urban land")
    p.add_argument("--factor", type=int, default=8,
                   help="coarsening factor for the Voronoi partition")
    p.add_argument("--unweighted", action="store_true",
                   help="give every town equal reach instead of scaling by size")
    p.add_argument("--min-population", type=int, default=0, metavar="P",
                   help="drop settlements below this population (default 0, "
                        "keep everything). Applied after merging, so a cluster "
                        "of hamlets that adds up survives as one, and before "
                        "areas are assigned, so their buildings go to the "
                        "nearest surviving town rather than disappearing")
    p.add_argument("--name", default=DEFAULT_NAME_FIELD, metavar="FIELD",
                   help=NAME_HELP)
    p.add_argument("--latinize", action="store_true",
                   help=LATINIZE_HELP)
    p.add_argument("--diagonal", action="store_true", help=DIAGONAL_GRID_HELP)
    p.add_argument("--top", type=int, default=15)
    p.set_defaults(func=cmd_towns)

    p = sub.add_parser("plant-towns", help="write a town list into a scenario")
    p.add_argument("template", help="scenario saved by OpenTTD")
    p.add_argument("out", help="scenario to write")
    p.add_argument("--towns", required=True, help="towns.json from the towns command")
    p.add_argument("--houses", action="store_true", help="also place house tiles")
    p.add_argument("--reference", metavar="SCENARIO",
                   help="clone the CITY record from this scenario instead of "
                        "the template's first town or the built-in one")
    p.add_argument("--masks", default="masks", help="mask directory, with --houses")
    p.add_argument("--density", type=_ratio, default=1.0, help=DENSITY_HELP)
    p.add_argument("--population-shift", type=_positive, default=POPULATION_SHIFT,
                   metavar="S", help=POPULATION_SHIFT_HELP)
    p.add_argument("--erosion", type=int, default=DEFAULT_EROSION, metavar="N",
                   help=EROSION_HELP)
    p.add_argument("--erosion-neighbors", type=int,
                   default=DEFAULT_EROSION_NEIGHBORS, metavar="K",
                   help=EROSION_NEIGHBORS_HELP)
    p.add_argument("--keep-empty-towns", action="store_true",
                   help="keep towns that own no building tiles once the mask "
                        "has been eroded. They are dropped by default: the "
                        "game would show a named town with nothing in it. "
                        "Needs --houses, which is what loads the masks")
    p.add_argument("--house-bias", type=float,
                   default=DEFAULT_LOW_DENSITY_BIAS, metavar="B",
                   help="above 1 shifts the mix toward low-density housing "
                        "(default %g)" % DEFAULT_LOW_DENSITY_BIAS)
    p.add_argument("--jitter", type=float, default=DEFAULT_JITTER,
                   help="randomness in the zone boundaries (default %g)"
                        % DEFAULT_JITTER)
    p.add_argument("--no-thin", action="store_true",
                   help="keep 2x2 road blocks instead of thinning them to "
                        "single-tile streets")
    p.add_argument("--clean-roads", type=int, default=2, metavar="N",
                   help=CLEAN_ROADS_HELP)
    p.add_argument("--verbose", action="store_true",
                   help="trace the road/water leveling rounds, including how "
                        "many tiles the slope pass visits")
    p.add_argument("--dem", action="store_true",
                   help="fetch elevation and shape the terrain from it")
    p.add_argument("--dem-zoom", type=int,
                   help="elevation tile zoom (default: matched to the map scale)")
    p.add_argument("--min-level", type=int, default=DEFAULT_MIN_LEVEL,
                   metavar="N", help=MIN_LEVEL_HELP)
    p.add_argument("--dem-cache", default="demcache", metavar="DIR",
                   help="where downloaded elevation tiles are kept; shared "
                        "between regions, since a DEM tile never changes")
    p.add_argument("--workers", type=int, default=None, metavar="N",
                   help="processes to decode elevation tiles with (default: one per CPU)")
    p.add_argument("--meters-per-level", type=float, default=DEFAULT_METERS_PER_LEVEL,
                   metavar="M", help=METERS_PER_LEVEL_HELP)
    p.add_argument("--max-height", type=int, default=DEFAULT_MAX_LEVEL,
                   help="height limit, matching the scenario's PATS setting")
    p.add_argument("--empty-probability", type=_ratio, metavar="P",
                   default=DEFAULT_EMPTY_PROBABILITY,
                   help="chance a building-mask tile is left as bare ground "
                        "(default %g)" % DEFAULT_EMPTY_PROBABILITY)
    p.add_argument("--park-probability", type=_ratio, metavar="P",
                   default=DEFAULT_PARK_PROBABILITY,
                   help="chance a house tile becomes a park instead "
                        "(default %g)"
                        % DEFAULT_PARK_PROBABILITY)
    p.add_argument("--no-trees", action="store_true",
                   help="skip planting woodland from the landuse mask")
    p.add_argument("--no-water", action="store_true",
                   help="skip laying rivers and lakes from the water mask")
    p.add_argument("--no-roads", action="store_true",
                   help="skip laying the road network")
    p.add_argument("--unzoned", action="store_true",
                   help="pick house types at random instead of by distance "
                        "from the town center")
    p.add_argument("--house-ids", type=int, nargs="+",
                   help="override the house ids to place")
    p.add_argument("--compression", choices=("none", "zlib", "lzma"))
    p.add_argument("--compression-level", type=compression_level, metavar="N",
                   help=LEVEL_HELP)
    p.set_defaults(func=cmd_plant_towns)

    p = sub.add_parser("house-ids", help="list the house ids present in a scenario")
    p.add_argument("file")
    p.set_defaults(func=cmd_house_ids)

    p = sub.add_parser("roundtrip", help="verify the parse/serialize cycle")
    p.add_argument("file")
    p.add_argument("out", nargs="?")
    p.add_argument("--compression", choices=("none", "zlib", "lzma"))
    p.add_argument("--compression-level", type=compression_level, metavar="N",
                   help=LEVEL_HELP)
    p.set_defaults(func=cmd_roundtrip)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except (configmod.ConfigError, PlantError) as exc:
        # Setup errors need no traceback. Anything else is a bug and should crash.
        print(exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())