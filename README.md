# openttdgen (for OpenTTD JGRPP)

Turn a real-world bounding box into an OpenTTD scenario: terrain, towns, roads,
houses, water and trees, built from OpenStreetMap data and public elevation
tiles.

![The web GUI with the Luxembourg scenario loaded](screenshot.jpg)

## Quick start

requirements:
  * Python >= 3.11 (no packages needed)
  * OpenTTD JGRPP >= 0.73.2
  * pmtiles https://github.com/protomaps/go-pmtiles/releases
  * (optional) pmtiles planet file (~130 GB)


Instructions (GUI, Windows):

1. Run start.bat, which will start a local web interface on http://127.0.0.1:8765/
2. A web browser will open automatically


Instructions (CLI):

1. Install requirements. The first run copies `openttdgen.template.yaml` to `openttdgen.yaml`. There, set `pmtiles:` if the executable is not on PATH, and `source:` to use a local planet file instead of the online build
2. Select a bounding box with your favorite online tool: format is `min_lon,min_lat,max_lon,max_lat`
3. Run the generation with the command as explained below
4. Copy the resulting .scn file into your OpenTTD `scenario/` folder


## Generation example

Each file in `scenarios/` describes one region: the output path, the bounding box
and any `generate` option. `scenarios/toronto_ny_8192.yaml`:

```yaml
out: toronto_ny8192_v0.2.scn
bbox: -84.44,35.71,-67.31,48.26
template: templates/empty8192.scn
min-population: 3500
subplaces: all
meters-per-level: 50
roads: main
diagonal: true
clean-roads: 20
name: "name:en"
```

```
python generate.py scenarios/toronto_ny_8192.yaml
python generate.py out.scn -84.44,35.71,-67.31,48.26 --diagonal --roads=main
```

Options given on the command line are added to the file's. Relative paths
resolve from the repository root.

  * `min-population` removes all towns with population below the threshold. Houses are still placed, but assigned to nearest towns instead.
  * `subplaces` splits large cities into multiple individual towns, `all` is most aggressive. Availability depends on data.
  * `meters-per-level` sets conversion factor between altitude and tile levels
  * `roads` selects which types of roads to use outside of towns
  * `diagonal` 45 degrees rotated coordinate system to compensate for isometric perspective. This makes North point upwards in the game.
  * `clean-roads` clean up of stray roads tile
  * `template` base scenario
  * `name` select which language to use for town names

`python compress.py IN.scn` rewrites a scenario at lzma level 9 as
`IN_lzma9.scn` and checks the round trip.


## Web GUI

`python gui/server.py` opens a page for picking a region on a map and running
the pipeline on it. It needs no packages. Only the map tiles and Leaflet come
from the internet.

`start.bat` on Windows and `./start.sh` on Linux and macOS do the same, and
create `.venv` on the first run. Both pass their arguments on to the server.

  * Draw a box on the map or paste a bbox, then drag its corners or center. The orange outline is the map that gets built, the shaded part is read but not used. With `diagonal` the outline becomes the diamond. `Fit to square` shrinks the box to the square the map is cut from
  * `Railways` in the corner of the map draws the tracks and stations of OpenRailwayMap over it
  * The panel shows the map size in tiles, meters per tile and the ground the map covers, for the selected template
  * Load a file from `scenarios/`, change it and save it back, or save a new one. The options are the ones `generate` takes. Keys the form does not show can go under `Other keys`. The first start loads `luxembourg_2048`, later ones bring back what was open
  * `Save and generate` saves the file and runs `generate.py` on it, with the log under the map. `Cancel` stops it along with its worker processes
  * The full path of the output file shows under `Output`. `Open output folder` at the bottom of the panel shows its folder in the file manager

The server listens on 127.0.0.1:8765 only. `--port` picks another port,
`--no-browser` skips opening a tab. It writes files and starts processes, so
keep it on localhost.

## Pipeline

`generate` runs four steps, each also usable on its own:

| step | what it does                                                                                                        |
|---|---------------------------------------------------------------------------------------------------------------------|
| `masks` | rasterizes buildings, landuse, water and roads onto the tile grid                                                   |
| `towns` | turns place points into a town list: filter, merge, snap, size by a weighted Voronoi partition of the building mask |
| `plant-towns` | writes the towns, fetches elevation, then lays terrain, roads, water, houses and trees                              |


## Options worth knowing

| flag | effect                                                                                                                                                                                                             |
|---|--------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `--diagonal` | turn the map 45° so north points straight **up** instead of up-and-right. The map becomes the diamond inscribed in the bounding box: half the area, so √2 finer per tile, and a box √2 wider covers the same ground |
| `--roads {all,major,main,highway}` | how far down the road hierarchy to draw. Minor roads outnumber the rest five to one, so this is the density lever                                                                                                  |
| `--clean-roads N` | drop road tiles in a 4-connected run shorter than N. Water and town boundaries cut the network, and what is left past a cut can be road in a field connected to nothing; 8 clears those                          |
| `--no-canals`, `--named-waterways`, `--no-town-waterways` | thin out waterway lines, which are drawn a tile wide whatever the real channel is. Leave out canals (in China, every irrigation ditch); keep only named lines; or keep lines off settled land. Water mapped as areas is never touched. At ~130 m/tile around Shanghai the three together take waterway lines from 15.8% of the map to 4.4%; for Tokyo at 245 m/tile, `--no-town-waterways` alone takes them from 13.2% to 0.6%                          |
| `--meters-per-level M` | real meters per height level (default 50). Smaller makes the region look more mountainous than it is                                                                                                               |
| `--name FIELD` | which places attribute names the towns. `--name="name:en"` uses English names: Milano becomes Milan, Zürich loses its umlaut, Chinese, Japanese or Arabic names are latinized if available                         |
| `--latinize` | romanize what is still in Han characters after that — toneless Hanyu Pinyin, joined and capitalized as toponyms are written (Xi'an, Shijiazhuang). `name:en` covers ~98% of Chinese places; this catches the rest. Mandarin readings, so it is right for China and wrong for Japanese kanji                         |
| `--min-population P` | drop small settlements; their buildings go to the nearest surviving town                                                                                                                                           |
| `--erosion N` | erode the building mask N times (default 3) before placing houses, pulling in each town's sparse fringe and leaving its dense core. `--erosion-neighbors K` sets how many of the 8 neighbors a tile needs to survive a round (default 5)                          |
| `--keep-empty-towns` | keep towns the erosion left with no building tiles. They are dropped by default — the game would otherwise show a named town with nothing in it — and their area goes to the nearest surviving town                          |
| `--density D` | share of building-mask tiles that get a house (default 1.0, or a fraction like 1/12). Fewer houses, same mix                          |
| `--population-shift S` | how many people the same house tiles hold (default 2.6). Higher favors cottages over apartment blocks and lowers the population; 1 keeps the game's own mix                          |

Anything after `--` is passed to `plant-towns` and overrides what `generate`
set, so `--house-bias` and friends work through `generate` too.

## Known restrictions

- bridges can currently not be places by the compiled binary, it only works with the MCP integration
- place names for some languages like Arabic don't work currently, use `name:en` to fix most cities
- 8K and 16K scenarios can be huge (>100MB), especially when opened and saved again by ingame scenario editor. To re-compress it then use (slow!):

````commandline
openttdgen.exe roundtrip IN.scn OUT.scn --compression lzma --compression-level max
````

## Library

```python
from openttdgen import Savegame, build_bridge, build_tunnel

sg = Savegame.load("template.scn")
build_bridge(sg, 342, 142, 366, 142)   # a road bridge, ends given as x,y
build_tunnel(sg, 126, 252, 134, 252)   # a road tunnel through a ridge

tiles = sg.map
t = tiles.index(10, 12)
tiles.height[t] = 4          # per-tile arrays: type, height, m1..m8
tiles.make_clear(t)          # erase whatever was built there
sg.save("out.scn")
```

## MCP server

Read, edit and write scenarios from an MCP client over stdio:

```
pip install -e ".[mcp]"
claude mcp add openttdgen -- openttdgen-mcp --root .
```

That one command is all of it: the client spawns the server and talks to it
over stdin/stdout, so there is nothing to start by hand. Give `--root` an
absolute path if the client may start it from another directory; paths outside
the roots are refused. On Windows, or wherever the virtualenv is not on PATH,
point at the script inside it:

```
claude mcp add openttdgen -- <project>\.venv\Scripts\openttdgen-mcp.exe --root <project>
```

To run it on its own instead, as a server you start and leave up:

```
openttdgen-mcp --http --root .          # http://127.0.0.1:8000/mcp
claude mcp add --transport http openttdgen http://127.0.0.1:8000/mcp
```

It binds to localhost and has no authentication, so keep `--host` where it is
unless the network is one you trust. Without installing,
`python -m openttdgen.mcp_server` works the same way from the project
directory.


`open_scn` returns a handle the other tools take, since a scenario is too large
to reload per call. Tools cover inspection (chunks, tile regions, height stats),
terrain edits (fill a region, import a PGM, clear tiles), road bridges and
tunnels (`check_bridge` / `check_tunnel` to probe a site, `build_bridge` /
`build_tunnel` to lay one), and towns (rename, move, delete).

Roads cut by a river end in a dead end on each bank. `find_missing_bridges`
lists those pairs in a region, `check_river_bridge` / `build_river_bridge` join
one pair with a bridge and the road tiles its ramps need when the two ends do
not line up, and `build_missing_bridges` does every pair in a region at once.
`remove_bridge` takes one down again.

`load_real_bridges` reads the road bridges of the real map from the PMTiles
archive. After it, the two `missing_bridges` tools only place a bridge where a
real one covers the gap in the road (`min_cover`, all of it by default). Give it the scenario
yaml, or the bbox, `diagonal` and the `roads` preset, because the scenario
file does not store where it lies on Earth.
Both tools also keep `min_spacing` tiles, 4 by default, between bridges.

`overview` is how you look at a large area: it downsamples any region to an
ASCII picture, one character per block, so a whole 8192 map costs under a
thousand tokens instead of the 16384 exact reads it would otherwise take. It
draws terrain (commonest tile per block), relief (height as digits over the
region's own range), or the density of one tile type such as `water` or
`house`. Deleting a town renumbers the town index on every house and road
tile, which is deferred to `save_scn` so deleting several costs one pass over
the map. See `docs/notes.md` for the details.

## Compiled build

```
python tools/build_exe.py
```

compiles the project with [Nuitka](https://nuitka.net) into `dist/openttdgen/`,
a folder that runs without Python. It needs a C compiler, on Windows that is
Visual Studio. The first run creates `.venv-build` and installs Nuitka there.

The folder holds `openttdgen.exe`, the templates, the scenario files and the
`pmtiles` tool, so it needs nothing else. Settings, scenarios and the caches
live in that folder, as they do in the repository.

```
openttdgen.exe                              start the web GUI
openttdgen.exe generate scenarios/X.yaml    what generate.py does
openttdgen.exe inspect templates/empty.scn  any openttdgen.cli command
```

The MCP server is not part of the build.

On Windows the script also packs the folder into
`dist/openttdgen-VERSION-setup.exe` when [Inno Setup](https://jrsoftware.org/isinfo.php)
is installed (`winget install JRSoftware.InnoSetup`). Without it only the
folder is built. The version comes from `pyproject.toml`, the script is
`tools/installer.iss`.

The installer needs no admin rights. It installs for the current user into
`%LOCALAPPDATA%\Programs\openttdgen`, where the app can write its settings and
caches, and adds a Start Menu entry. An update keeps scenario files that
already exist. Uninstalling leaves the scenario files, the settings and the
caches in place.

## Tests

```
python -m pytest tests -q
```

The suite builds its own synthetic savegame, so it needs no fixture. Set
`OPENTTDGEN_TEST_SCN` to a real `.scn` to also check a byte-exact round trip
against a scenario from your own OpenTTD version.

## Code formatting

````commandline
ruff check --fix
````