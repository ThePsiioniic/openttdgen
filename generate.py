"""Region in, scenario out.

    python generate.py SCENARIO.yaml [options] [-- plant-towns options]
    python generate.py OUT.scn MIN_LON,MIN_LAT,MAX_LON,MAX_LAT [options] [-- plant-towns options]

A scenario file holds out, bbox and any generate option as "key: value".
Relative paths resolve from the repository root.
For the full option list, run: python -m openttdgen.cli generate -h
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

from openttdgen import cli, config

ROOT = Path(__file__).resolve().parent
SCENARIO_SUFFIXES = (".yaml", ".yml")


def scenario_args(path: Path) -> tuple[str, str, list[str]]:
    settings = config.parse(path.read_text(encoding="utf-8-sig"), str(path))
    missing = [key for key in ("out", "bbox") if key not in settings]
    if missing:
        raise config.ConfigError("%s: missing %s" % (path, " and ".join(missing)))
    out, bbox = str(settings.pop("out")), str(settings.pop("bbox"))
    options = []
    for key, value in settings.items():
        if value is True:
            options.append("--" + key)
        elif value is not False and value is not None:
            options.append("--%s=%s" % (key, value))
    return out, bbox, options


def generate_argv(out: str, bbox: str, rest: list[str]) -> list[str]:
    # Positionals go after --. Before Python 3.14, argparse reads -7.5,... as
    # an option.
    split = rest.index("--") if "--" in rest else len(rest)
    return ["generate", "--verbose", *rest[:split], "--", out, bbox, *rest[split + 1:]]


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] in (["-h"], ["--help"]):
        print(__doc__.strip())
        return 0
    try:
        if argv and argv[0].endswith(SCENARIO_SUFFIXES):
            out, bbox, options = scenario_args(Path(argv[0]).resolve())
            args = generate_argv(out, bbox, options + argv[1:])
        elif len(argv) >= 2:
            args = generate_argv(argv[0], argv[1], argv[2:])
        else:
            print(__doc__.strip(), file=sys.stderr)
            return 2
    except (OSError, config.ConfigError) as exc:
        print(exc, file=sys.stderr)
        return 1
    # Town names are not ASCII, and a piped Windows console is not UTF-8.
    # Line buffered, so the GUI log does not arrive in blocks.
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", line_buffering=True)
    os.chdir(ROOT)
    return cli.main(args)


if __name__ == "__main__":
    raise SystemExit(main())