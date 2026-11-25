from __future__ import annotations

import argparse
import codecs
import json
import lzma
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import webbrowser
import zlib
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import generate
from openttdgen import cli, config
from openttdgen.map.geo import bounds_size_m
from openttdgen.map.project import Projection
from openttdgen.openttd.binary import BinaryError
from openttdgen.openttd.chunks import ChunkError
from openttdgen.openttd.container import ContainerError
from openttdgen.openttd.tiles import MapError
from openttdgen.scenario.plant import map_size

ROOT = Path(__file__).resolve().parent.parent
STATIC = Path(__file__).resolve().parent / "static"
TEMPLATES = ROOT / "templates"
# Set by Nuitka. The build has no generate.py to run, only its own executable.
COMPILED = "__compiled__" in globals()
SCENARIOS = ROOT / "scenarios"
# Where the page puts a scenario that names no output.
OUTPUT = ROOT / "scenarios" / "output"
PORT = 8765

# Shown first, and written to a new file even at their defaults, like the
# files in scenarios/ have them.
COMMON = ("min-population", "subplaces", "density", "population-shift",
          "meters-per-level", "roads", "clean-roads", "name", "latinize")

# Keys the page sets outside the options form.
PAGE_KEYS = ("out", "bbox", "template", "diagonal")

# generate options left out of the form: set elsewhere on the page, or about
# one run rather than the region. A file may still hold them as other keys.
NOT_IN_FORM = {*PAGE_KEYS, "help", "config", "pmtiles-file", "keep-pmtiles",
               "pmtiles-cache", "refresh", "keep-work", "workers", "verbose",
               "plant_args"}

NAME_PATTERN = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*")

# Points per side of the map outline. A diamond side is straight in lon/lat
# but curved in the Web Mercator the page draws in.
EDGE_POINTS = 32

# What a .scn that is not a readable scenario raises.
UNREADABLE = (OSError, EOFError, ContainerError, ChunkError, BinaryError,
              MapError, lzma.LZMAError, zlib.error)

CONTENT_TYPES = {".html": "text/html; charset=utf-8",
                 ".js": "text/javascript; charset=utf-8",
                 ".css": "text/css; charset=utf-8"}


def latlng(lonlat: tuple[float, float]) -> list[float]:
    return [lonlat[1], lonlat[0]]


def ring(bounds) -> list[list[float]]:
    min_lon, min_lat, max_lon, max_lat = bounds
    return [[min_lat, min_lon], [max_lat, min_lon], [max_lat, max_lon], [min_lat, max_lon]]


def map_outline(projection: Projection) -> list[list[float]]:
    # Walks the grid edge from tile 0,0, so the first point of each side is a
    # map corner.
    sx, sy = projection.size_x, projection.size_y
    corners = [(0, 0), (sx, 0), (sx, sy), (0, sy)]
    points = []
    for (x0, y0), (x1, y1) in zip(corners, corners[1:] + corners[:1], strict=True):
        for i in range(EDGE_POINTS):
            t = i / EDGE_POINTS
            points.append(latlng(projection.grid_to_lonlat(x0 + (x1 - x0) * t,
                                                           y0 + (y1 - y0) * t)))
    return points


def preview(bbox_text: str, size: int, diagonal: bool) -> dict:
    bbox = config.parse_bbox(bbox_text)
    if size <= 0:
        raise ValueError("map size must be positive, got %d" % size)
    projection = Projection.for_bounds(bbox, size, diagonal=diagonal)
    per_x, per_y = projection.meters_per_tile
    width, height = bounds_size_m(bbox)
    return {
        "diagonal": diagonal,
        "size": size,
        "box": ring(bbox),
        "square": ring(projection.bounds),
        "outline": map_outline(projection),
        "top": latlng(projection.grid_to_lonlat(0, 0)),
        "meters_per_tile": per_x,
        # Same order as Projection.describe.
        "map_km": [size * per_y / 1000, size * per_x / 1000],
        "box_km": [width / 1000, height / 1000],
        "dropped_km": abs(width - height) / 1000,
        "dropped": "longitude" if width > height else "latitude",
    }


def templates(folder: Path) -> list[dict]:
    found = []
    for path in folder.glob("*.scn"):
        try:
            size_x, size_y = map_size(path)
        except UNREADABLE:
            continue
        # The pipeline only builds square maps.
        if size_x == size_y:
            found.append({"name": path.name, "path": relative(path), "size": size_x})
    return sorted(found, key=lambda t: (t["size"], t["name"]))


class OptionError(ValueError):
    pass


def refuse(message: str):
    raise OptionError(message)


def generate_parser(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    # argparse has no public way to reach a subparser.
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return action.choices["generate"]
    raise LookupError("openttdgen has no generate command")


def option_key(action: argparse.Action) -> str:
    # The last spelling, so --from/--template gives template.
    return action.option_strings[-1][2:] if action.option_strings else action.dest


def form_options() -> list[dict]:
    options = []
    for action in generate_parser(cli.build_parser())._actions:
        key = option_key(action)
        if key in NOT_IN_FORM:
            continue
        if isinstance(action, argparse._StoreTrueAction):
            kind = "flag"
        elif action.choices:
            kind = "choice"
        else:
            kind = {int: "int", float: "float"}.get(action.type, "text")
        options.append({"key": key, "kind": kind, "choices": list(action.choices or ()),
                        "default": action.default, "help": action.help,
                        "common": key in COMMON})
    # Stable, so the rest keep the order of generate -h.
    return sorted(options, key=lambda o: COMMON.index(o["key"]) if o["common"] else len(COMMON))


def check_name(name) -> str:
    name = str(name or "").strip().removesuffix(".yaml")
    if not NAME_PATTERN.fullmatch(name):
        raise ValueError("a scenario name is letters, digits, '_', '-' and '.', got %r" % name)
    return name


def resolve(path_text: str) -> Path:
    path = Path(path_text)
    return path if path.is_absolute() else ROOT / path


def relative(path: Path) -> str:
    return path.relative_to(ROOT).as_posix() if path.is_relative_to(ROOT) else str(path)


def yaml_value(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    text = str(value).strip()
    # config.parse cuts comments at any '#' and has no escapes.
    if any(c in text for c in '#"\n'):
        raise ValueError("%r: a value cannot hold '#', '\"' or a line break" % text)
    # Quoted the way the files in scenarios/ quote "name:en".
    return '"%s"' % text if ":" in text else text


def as_read(text: str):
    # The value generate.py gets. The subplaces default "none" reads as null.
    return config.parse("v: " + text)["v"]


def form_value(value):
    if isinstance(value, bool):
        return value
    return "" if value is None else str(value)


def scenario_names(folder: Path) -> list[str]:
    return sorted(path.stem for path in folder.glob("*.yaml"))


def load_scenario(folder: Path, name: str, options: list[dict]) -> dict:
    path = folder / (check_name(name) + ".yaml")
    settings = config.parse(path.read_text(encoding="utf-8-sig"), relative(path))
    form_keys = {o["key"] for o in options}
    template = settings.get("template")
    size = None
    if template:
        try:
            size = map_size(resolve(str(template)))[0]
        except UNREADABLE:
            pass
    return {
        "name": path.stem,
        "out": form_value(settings.get("out")),
        "bbox": form_value(settings.get("bbox")),
        "template": form_value(template),
        "template_size": size,
        "diagonal": settings.get("diagonal") is True,
        "options": {k: form_value(v) for k, v in settings.items() if k in form_keys},
        "extra": "".join("%s: %s\n" % (k, yaml_value(v)) for k, v in settings.items()
                         if k not in form_keys and k not in PAGE_KEYS),
    }


def scenario_text(data: dict, options: list[dict], previous: dict | None) -> str:
    out = str(data.get("out") or "").strip()
    if not out.endswith(".scn"):
        raise ValueError("the output must be a .scn file, got %r" % out)
    bbox = str(data.get("bbox") or "").strip()
    config.parse_bbox(bbox)
    template = str(data.get("template") or "").strip()
    if not resolve(template).is_file():
        raise ValueError("no template scenario at %r" % template)

    entries = {"out": yaml_value(out), "bbox": yaml_value(bbox), "template": yaml_value(template)}
    if data.get("diagonal"):
        entries["diagonal"] = "true"
    # A file keeps the keys it had; a new one gets the common ones.
    kept = previous if previous is not None else COMMON
    values = data.get("options") or {}
    for option in options:
        key = option["key"]
        value = values.get(key, option["default"])
        if option["kind"] == "flag":
            if value is True:
                entries[key] = "true"
            continue
        text = yaml_value(value)
        if text and (as_read(text) != as_read(yaml_value(option["default"])) or key in kept):
            entries[key] = text

    form_keys = {o["key"] for o in options}
    for key, value in config.parse(str(data.get("extra") or ""), "other keys").items():
        if key in form_keys or key in PAGE_KEYS:
            raise ValueError("%s is set in the form, not under other keys" % key)
        entries[key] = yaml_value(value)

    # Keys the file had stay where they were, so a save changes few lines.
    order = list(previous or ())
    added = list(entries)
    keys = sorted(entries, key=lambda k: (order.index(k) if k in order else len(order), added.index(k)))
    return "".join(("%s: %s" % (key, entries[key])).rstrip() + "\n" for key in keys)


def check_scenario(path: Path) -> None:
    out, bbox, options = generate.scenario_args(path)
    parser = cli.build_parser()
    parser.error = generate_parser(parser).error = refuse
    try:
        parser.parse_args(generate.generate_argv(out, bbox, options))
    except SystemExit:
        # error() raises instead, so only --help gets here.
        raise OptionError("help is not a scenario option") from None


class Busy(Exception):
    pass


def screen_line(text: str) -> str:
    # What a terminal shows: a carriage return starts the line over. Windows
    # ends every line with one too.
    return text.removesuffix("\r").rsplit("\r", 1)[-1]


class Job:
    def __init__(self, name: str, argv: list[str]) -> None:
        self.id = uuid.uuid4().hex
        self.name = name
        self.lines = ["$ %s %s" % (Path(argv[0]).stem, " ".join(argv[1:]))]
        self.partial = ""
        self.cancelled = False
        self.returncode = None
        self.started = time.time()
        self.ended = None
        self.lock = threading.Lock()
        self.done = threading.Event()
        # A new session on POSIX, so cancel can signal the whole group.
        self.proc = subprocess.Popen(
            argv, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, start_new_session=True,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        threading.Thread(target=self.pump, daemon=True).start()

    def pump(self) -> None:
        # Chunks, not lines: a progress count redraws one line with \r and
        # only ends it when done.
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        while chunk := self.proc.stdout.read1(1 << 16):
            self.feed(decoder.decode(chunk))
        self.feed(decoder.decode(b"", final=True))
        if self.partial:
            self.feed("\n")
        self.returncode = self.proc.wait()
        self.ended = time.time()
        self.done.set()

    def feed(self, text: str) -> None:
        with self.lock:
            *ended, self.partial = (self.partial + text).split("\n")
            self.lines.extend(screen_line(line) for line in ended)

    def state(self, since: int) -> dict:
        # Read first: once done is set, every line is in.
        running = not self.done.is_set()
        with self.lock:
            lines = self.lines[since:]
            count = len(self.lines)
            partial = screen_line(self.partial)
        return {"id": self.id, "name": self.name, "lines": lines, "next": count,
                "partial": partial, "running": running, "returncode": self.returncode,
                "cancelled": self.cancelled,
                "elapsed": (self.ended or time.time()) - self.started}

    def cancel(self) -> None:
        if self.done.is_set():
            return
        self.cancelled = True
        # The pipeline runs worker processes and pmtiles; they go too.
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(self.proc.pid)],
                           capture_output=True)
        else:
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass


class Runner:
    def __init__(self) -> None:
        self.job: Job | None = None
        self.lock = threading.Lock()

    @property
    def running(self) -> bool:
        return self.job is not None and not self.job.done.is_set()

    def start(self, name: str, argv: list[str]) -> Job:
        with self.lock:
            if self.running:
                raise Busy("%s is still generating" % self.job.name)
            self.job = Job(name, argv)
            return self.job

    def state(self, since: int = 0) -> dict:
        job = self.job
        if job is None:
            return {"id": None, "running": False, "lines": [], "next": 0}
        return job.state(since)

    def cancel(self) -> dict:
        running = self.running
        if running:
            self.job.cancel()
        return {"cancelled": running}


RUNNER = Runner()


def generate_command(path: Path) -> list[str]:
    if COMPILED:
        return [sys.executable, "generate", relative(path)]
    # -u, or the log would arrive in blocks.
    return [sys.executable, "-u", "generate.py", relative(path)]


def start_job(runner: Runner, folder: Path, data: dict) -> dict:
    name = check_name(data.get("name"))
    path = folder / (name + ".yaml")
    out, _, _ = generate.scenario_args(path)
    target = resolve(out)
    if runner.running:
        raise Busy("%s is still generating" % runner.job.name)
    if target.exists() and not data.get("overwrite"):
        raise FileExistsError(relative(target))
    # Found missing only when the scenario is written, at the very end.
    target.parent.mkdir(parents=True, exist_ok=True)
    return runner.start(name, generate_command(path)).state(0)


def output_paths(out_text) -> dict:
    out = str(out_text or "").strip()
    if not out:
        return {"path": "", "folder": str(OUTPUT)}
    path = Path(os.path.normpath(resolve(out)))
    return {"path": str(path), "folder": str(path.parent)}


def show_folder(folder: Path) -> None:
    if sys.platform == "win32":
        os.startfile(folder)
    else:
        subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(folder)])


def open_output_folder(data: dict) -> dict:
    folder = Path(output_paths(data.get("out"))["folder"])
    try:
        # Not there before the first run.
        folder.mkdir(parents=True, exist_ok=True)
        show_folder(folder)
    except OSError as exc:
        raise ValueError("cannot open %s: %s" % (folder, exc.strerror or exc)) from None
    return {"folder": str(folder)}


def json_object(body: bytes) -> dict:
    data = json.loads(body or b"null")
    if not isinstance(data, dict):
        raise ValueError("expected a JSON object")
    return data


def save_scenario(folder: Path, data: dict, options: list[dict]) -> dict:
    name = check_name(data.get("name"))
    path = folder / (name + ".yaml")
    previous = None
    if path.exists():
        if not data.get("overwrite"):
            raise FileExistsError(relative(path))
        previous = config.parse(path.read_text(encoding="utf-8-sig"), relative(path))
    text = scenario_text(data, options, previous)
    # Written beside the target and read back the way generate.py reads it, so
    # a file it would refuse never replaces a good one.
    fd, tmp = tempfile.mkstemp(dir=folder, prefix="." + name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        check_scenario(Path(tmp))
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return {"name": name, "path": relative(path), "text": text}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if not self.host_allowed():
            return
        url = urlsplit(self.path)
        query = {key: values[-1] for key, values in parse_qs(url.query).items()}
        if url.path == "/api/templates":
            self.answer(lambda: {"templates": templates(TEMPLATES),
                                 "default": config.load()["template"]})
        elif url.path == "/api/preview":
            self.answer(lambda: preview(query.get("bbox", ""),
                                        int(query.get("size", "0")),
                                        query.get("diagonal") == "1"))
        elif url.path == "/api/options":
            self.answer(lambda: {"options": form_options()})
        elif url.path == "/api/scenarios":
            self.answer(lambda: {"scenarios": scenario_names(SCENARIOS)})
        elif url.path == "/api/scenario":
            self.answer(lambda: load_scenario(SCENARIOS, query.get("name", ""), form_options()))
        elif url.path == "/api/output":
            self.answer(lambda: output_paths(query.get("out")))
        elif url.path == "/api/job":
            self.answer(lambda: RUNNER.state(int(query.get("since", "0"))))
        else:
            self.send_static(url.path)

    def do_POST(self) -> None:
        if not self.host_allowed():
            return
        routes = {
            "/api/scenario": lambda data: save_scenario(SCENARIOS, data, form_options()),
            "/api/generate": lambda data: start_job(RUNNER, SCENARIOS, data),
            "/api/job/cancel": lambda data: RUNNER.cancel(),
            "/api/output/open": open_output_folder,
        }
        route = routes.get(urlsplit(self.path).path)
        if route is None:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        # Another site's page can post a form here, but not JSON: that needs a
        # CORS preflight, which this server never answers.
        if self.headers.get_content_type() != "application/json":
            self.send_json({"error": "expected application/json"}, HTTPStatus.UNSUPPORTED_MEDIA_TYPE)
            return
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.answer(lambda: route(json_object(body)))

    def host_allowed(self) -> bool:
        # A site can point a name it owns at 127.0.0.1, but its requests then
        # still carry that name as Host.
        port = self.server.server_address[1]
        if self.headers.get("Host") in ("127.0.0.1:%d" % port, "localhost:%d" % port):
            return True
        self.send_error(HTTPStatus.FORBIDDEN)
        return False

    def answer(self, produce) -> None:
        try:
            self.send_json(produce())
        except FileNotFoundError as exc:
            where = relative(Path(exc.filename)) if exc.filename else exc
            self.send_json({"error": "no such file: %s" % where}, HTTPStatus.NOT_FOUND)
        except FileExistsError as exc:
            self.send_json({"error": "%s exists" % exc, "exists": True}, HTTPStatus.CONFLICT)
        except Busy as exc:
            self.send_json({"error": str(exc)}, HTTPStatus.CONFLICT)
        except (config.ConfigError, ValueError) as exc:
            self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)

    def send_json(self, data, status: HTTPStatus = HTTPStatus.OK) -> None:
        self.send_body(json.dumps(data).encode("utf-8"), "application/json", status)

    def send_static(self, path: str) -> None:
        file = (STATIC / ("index.html" if path == "/" else path.lstrip("/"))).resolve()
        if file.parent != STATIC or file.suffix not in CONTENT_TYPES or not file.is_file():
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        self.send_body(file.read_bytes(), CONTENT_TYPES[file.suffix])

    def send_body(self, body: bytes, content_type: str,
                  status: HTTPStatus = HTTPStatus.OK) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_request(self, code="-", size="-") -> None:
        # The page asks for a preview on every drag. Errors still get logged.
        pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Pick a region on a map and see the scenario it makes.")
    parser.add_argument("--port", type=int, default=PORT, help="default %d, 0 for any free port" % PORT)
    parser.add_argument("--no-browser", action="store_true", help="don't open a browser tab")
    args = parser.parse_args(argv)
    # Config and relative paths resolve from the repository root, as in generate.py.
    os.chdir(ROOT)
    # Only this machine: the page writes files and starts processes.
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    url = "http://127.0.0.1:%d/" % server.server_address[1]
    print("serving %s, Ctrl+C to stop" % url)
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if RUNNER.running:
            print("stopping %s" % RUNNER.job.name)
            RUNNER.cancel()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())