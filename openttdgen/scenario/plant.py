from __future__ import annotations

from dataclasses import dataclass

from ..openttd.binary import BinaryError, Reader
from ..openttd.chunks import (
    RAW_KEY,
    SLE_FILE_STRING,
    SLE_FILE_STRUCT,
    ChunkError,
    Field,
    build_table_chunk,
    decode_record,
    read_chunk,
)
from ..openttd.container import read_container_head
from ..openttd.savegame import Savegame
from ..openttd.tiles import MapError, read_map_dimensions
from .towns import Town

TOWN_CHUNK = b"CITY"
TL_ORIGINAL = 0

# Payload bytes map_size reads first. MAPS comes after SLXI and GLOG, about
# 6 KB in.
MAP_SIZE_HEAD = 1 << 16


class PlantError(Exception):
    pass


def default_value(field: Field):
    if field.has_length_field:
        return []
    if field.base_type == SLE_FILE_STRING:
        return ""
    if field.base_type == SLE_FILE_STRUCT:
        return {sub.name: default_value(sub) for sub in (field.sub or [])}
    return 0


def default_record(fields: list[Field]) -> dict:
    return {f.name: default_value(f) for f in fields}


# Entries per cargo in a town's supplied history.
HISTORY_LENGTH = 61


def cargo_history(*production: int) -> list[dict]:
    padded = list(production) + [0] * (HISTORY_LENGTH - len(production))
    return [{"production": p, "transported": 0} for p in padded]


# A town record the game wrote, reduced to the fields that differ from the
# type defaults. Cloned when neither the template nor --reference has a town.
REFERENCE_TOWN = {
    "townnametype": 8386,
    "church_count": 1,
    "stadium_count": 1,
    "ratings": [500] * 15,
    "unwanted": [0] * 15,
    "goal": [0] * 6,
    "text": "",
    "time_until_rebuild": 10,
    "growth_rate": 2869,
    "exclusivity": 255,
    "supplied": [{"cargo": 0, "history": cargo_history(692, 496)},
                 {"cargo": 2, "history": cargo_history(297, 248)}],
    "received": [{"old_max": 0, "new_max": 0, "old_act": 0, "new_act": 0}
                 for _ in range(6)],
    "setting_overrides": [{"override_flags": 0, "override_values": 0,
                           "build_tunnels": 0, "max_road_slope": 0}],
}


def reference_town(fields: list[Field]) -> dict:
    record = default_record(fields)
    record.update((k, v) for k, v in REFERENCE_TOWN.items() if k in record)
    return record


def town_record(town: Town, fields: list[Field],
                template: dict | None = None) -> dict:
    record = dict(template) if template else default_record(fields)
    names = {f.name for f in fields}
    if "xy" in names:
        record["xy"] = town.tile
    if "name" in names:
        record["name"] = town.name
    if template is None:
        for key in ("townnamegrfid", "townnametype", "townnameparts"):
            if key in names:
                record[key] = 0
    elif "townnameparts" in names:
        record["townnameparts"] = (town.tile * 2654435761) & 0xFFFFFFFF
    if "larger_town" in names:
        record["larger_town"] = 1 if town.is_city else 0
    if "layout" in names:
        record["layout"] = TL_ORIGINAL
    return record


def reference_record(savegame: Savegame) -> dict | None:
    chunk = savegame.get(TOWN_CHUNK)
    if chunk is None:
        return None
    fields = chunk.table_header()
    if fields is None:
        return None
    for block in chunk.blocks():
        if not block.is_header:
            record = decode_record(fields, block.data)
            return None if RAW_KEY in record else record
    return None


@dataclass
class PlantResult:
    towns: int
    previous_towns: int


def plant_towns(savegame: Savegame, towns: list[Town],
                template: dict | None = None) -> PlantResult:
    chunk = savegame.get(TOWN_CHUNK)
    if chunk is None:
        raise PlantError("scenario has no CITY chunk to write towns into")
    fields = chunk.table_header()
    if fields is None:
        raise PlantError("could not read the CITY table header")
    if chunk.is_sparse:
        raise PlantError("the CITY chunk is a sparse table, which is not supported")

    existing = [b for b in chunk.blocks() if not b.is_header]
    if template is None:
        template = reference_record(savegame) or reference_town(fields)

    records = [town_record(t, fields, template) for t in towns]
    rebuilt = build_table_chunk(TOWN_CHUNK, fields, records)
    for index, current in enumerate(savegame.chunks):
        if current.id == TOWN_CHUNK:
            savegame.chunks[index] = rebuilt
            break

    return PlantResult(towns=len(records), previous_towns=len(existing))


def map_size(path) -> tuple[int, int]:
    # Decompresses only up to MAPS. The whole payload of a 16384 map is 3 GB.
    limit = MAP_SIZE_HEAD
    while True:
        head = read_container_head(path, limit)
        r = Reader(head.payload)
        try:
            while (chunk := read_chunk(r)) is not None:
                if chunk.id == b"MAPS":
                    return read_map_dimensions(chunk, head.version)
        except (BinaryError, ChunkError):
            if len(head.payload) < limit:
                raise
            limit *= 8
            continue
        raise MapError("savegame has no MAPS chunk")


def check_map_size(savegame: Savegame, size_x: int, size_y: int) -> None:
    tiles = savegame.map
    if (tiles.size_x, tiles.size_y) != (size_x, size_y):
        raise PlantError(
            "town list was built for a %dx%d map but the scenario is %dx%d; "
            "rebuild the masks and town list with --size %d, or point "
            "--template at the %dx%d scenario they were built for"
            % (size_x, size_y, tiles.size_x, tiles.size_y, tiles.size_x,
               size_x, size_y))