"""Entry point of the compiled build.

    openttdgen                      start the web GUI
    openttdgen gui [options]        the same, with --port and --no-browser
    openttdgen generate SCENARIO.yaml [options]
    openttdgen generate OUT.scn MIN_LON,MIN_LAT,MAX_LON,MAX_LAT [options]
    openttdgen COMMAND [options]    any openttdgen.cli command, see: openttdgen cli -h
"""
from __future__ import annotations

import multiprocessing
import sys

import generate
from gui import server
from openttdgen import cli


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        return server.main([])
    command, rest = argv[0], argv[1:]
    if command in ("-h", "--help"):
        print(__doc__.strip())
        return 0
    if command == "gui":
        return server.main(rest)
    if command == "generate":
        return generate.main(rest)
    if command == "cli":
        return cli.main(rest)
    return cli.main(argv)


if __name__ == "__main__":
    multiprocessing.freeze_support()
    raise SystemExit(main())
