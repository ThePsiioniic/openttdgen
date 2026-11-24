from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

CONFIG_NAME = "openttdgen.yaml"
TEMPLATE_NAME = "openttdgen.template.yaml"
# The repository root, or the folder of a compiled build.
HOME = Path(__file__).resolve().parent.parent

DEFAULTS = {
    # https://github.com/protomaps/go-pmtiles/releases
    "pmtiles": "pmtiles",
    "source": "https://latest.protomaps.com/v4.pmtiles",
    "template": "templates/empty.scn",
    "reference": None,
    "dem_cache": "demcache",
    "pmtiles_cache": "pmtilescache",
}

TRUE = {"true", "yes", "on"}
FALSE = {"false", "no", "off"}
NOTHING = {"", "null", "~", "none"}


class ConfigError(Exception):
    pass


def _scalar(text: str):
    """A YAML scalar. Quoted string, bool, null, int, float, or bare string."""
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "'\"":
        return text[1:-1]
    lowered = text.lower()
    if lowered in TRUE:
        return True
    if lowered in FALSE:
        return False
    if lowered in NOTHING:
        return None
    try:
        return int(text)
    except ValueError:
        pass
    try:
        return float(text)
    except ValueError:
        pass
    return text


def parse(text: str, where: str = "<string>") -> dict:
    """Parse the flat "key: value" subset. Raises on anything else."""
    out = {}
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        if line[0] in " \t":
            raise ConfigError(
                "%s line %d: indented lines are not supported, the file is a "
                "flat list of 'key: value'" % (where, number))
        if line.startswith("- "):
            raise ConfigError("%s line %d: lists are not supported" % (where, number))
        if ":" not in line:
            raise ConfigError("%s line %d: expected 'key: value', got %r"
                              % (where, number, raw.strip()))
        key, _, value = line.partition(":")
        key = key.strip()
        if not key:
            raise ConfigError("%s line %d: empty key" % (where, number))
        out[key] = _scalar(value)
    return out


def find(explicit: str | None = None) -> Path | None:
    """The given path, else the working directory, else beside the package, copied from the template if missing."""
    if explicit:
        path = Path(explicit)
        if not path.exists():
            raise ConfigError("no config file at %s" % path)
        return path
    for candidate in (Path.cwd() / CONFIG_NAME, HOME / CONFIG_NAME):
        if candidate.exists():
            return candidate
    template = HOME / TEMPLATE_NAME
    if not template.exists():
        return None
    path = HOME / CONFIG_NAME
    shutil.copyfile(template, path)
    print("created %s from %s" % (path, TEMPLATE_NAME), file=sys.stderr)
    return path


def load(explicit: str | None = None) -> dict:
    """The defaults, overlaid with the config file and then OPENTTDGEN_* vars."""
    settings = dict(DEFAULTS)
    path = find(explicit)
    if path is not None:
        # utf-8-sig drops the byte order mark Windows editors write.
        found = parse(path.read_text(encoding="utf-8-sig"), str(path))
        unknown = set(found) - set(DEFAULTS)
        if unknown:
            raise ConfigError("%s: unknown setting%s %s (known: %s)"
                              % (path, "" if len(unknown) == 1 else "s",
                                 ", ".join(sorted(unknown)),
                                 ", ".join(sorted(DEFAULTS))))
        settings.update({k: v for k, v in found.items() if v is not None})
        settings["_path"] = str(path)
    for key in DEFAULTS:
        value = os.environ.get("OPENTTDGEN_" + key.upper())
        if value:
            settings[key] = _scalar(value)
    return settings


def parse_bbox(text: str) -> tuple[float, float, float, float]:
    """min_lon,min_lat,max_lon,max_lat, the CSV boundingbox.klokantech.com exports."""
    parts = [p.strip() for p in str(text).split(",")]
    if len(parts) != 4:
        raise ConfigError(
            "expected a bbox as min_lon,min_lat,max_lon,max_lat, got %r" % text)
    try:
        min_lon, min_lat, max_lon, max_lat = (float(p) for p in parts)
    except ValueError:
        raise ConfigError("bbox values must be numbers, got %r" % text) from None
    if not (-180.0 <= min_lon < max_lon <= 180.0):
        raise ConfigError("longitudes must satisfy -180 <= min < max <= 180, "
                          "got %s and %s" % (min_lon, max_lon))
    if not (-85.0 <= min_lat < max_lat <= 85.0):
        raise ConfigError("latitudes must satisfy -85 <= min < max <= 85, "
                          "got %s and %s" % (min_lat, max_lat))
    return min_lon, min_lat, max_lon, max_lat