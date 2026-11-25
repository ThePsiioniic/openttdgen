from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "gui"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import server
from test_openttdgen import SIZE_X, SL_VERSION, _synthetic_payload

from openttdgen.config import ConfigError, parse_bbox
from openttdgen.map.project import Projection
from openttdgen.openttd.container import Container, write_container

BBOX = "8.19,46.948,9.5086,47.8401"
OPTIONS = server.form_options()
SCENARIO_FILES = sorted((Path(__file__).resolve().parents[1] / "scenarios").glob("*.yaml"))


def page_payload(loaded: dict, **changes) -> dict:
    # What the page sends: every form option, at its default unless set.
    data = {key: loaded[key] for key in ("name", "out", "bbox", "template", "diagonal", "extra")}
    data["options"] = {o["key"]: loaded["options"].get(o["key"], server.form_value(o["default"]))
                       for o in OPTIONS}
    data["options"].update(changes.pop("options", {}))
    data.update(changes)
    return data


def new_payload(**changes) -> dict:
    loaded = {"name": "new", "out": "scenarios/output/new.scn", "bbox": BBOX,
              "template": "templates/empty4096.scn", "diagonal": True, "extra": "",
              # The page shows the float defaults 50.0 and 1.0 as 50 and 1.
              "options": {"meters-per-level": "50", "density": "1"}}
    return page_payload(loaded, **changes)


def square_sides(data: dict) -> tuple[float, float, float, float]:
    lats = [p[0] for p in data["square"]]
    lons = [p[1] for p in data["square"]]
    return min(lats), min(lons), max(lats), max(lons)


def map_corners(data: dict) -> list[float]:
    # Flat, since approx does not compare nested lists.
    return [v for point in data["outline"][::server.EDGE_POINTS] for v in point]


def test_upright_outline_is_the_square() -> None:
    data = server.preview(BBOX, 2048, False)
    south, west, north, east = square_sides(data)
    assert map_corners(data) == pytest.approx([north, west, south, west, south, east, north, east])
    assert data["top"] == pytest.approx([north, west])


def test_diagonal_corners_are_the_square_edge_midpoints() -> None:
    data = server.preview(BBOX, 2048, True)
    south, west, north, east = square_sides(data)
    mid_lat, mid_lon = (south + north) / 2, (west + east) / 2
    assert map_corners(data) == pytest.approx(
        [north, mid_lon, mid_lat, west, south, mid_lon, mid_lat, east])
    assert data["top"] == pytest.approx([north, mid_lon])


@pytest.mark.parametrize("diagonal", [False, True])
def test_readout_matches_the_projection(diagonal: bool) -> None:
    data = server.preview(BBOX, 4096, diagonal)
    projection = Projection.for_bounds(parse_bbox(BBOX), 4096, diagonal=diagonal)
    per_x, per_y = projection.meters_per_tile
    assert data["meters_per_tile"] == pytest.approx(per_x)
    assert data["map_km"] == pytest.approx([4096 * per_y / 1000, 4096 * per_x / 1000])


def test_diagonal_tiles_are_finer_by_root_two() -> None:
    upright = server.preview(BBOX, 4096, False)["meters_per_tile"]
    diagonal = server.preview(BBOX, 4096, True)["meters_per_tile"]
    assert upright / diagonal == pytest.approx(2 ** 0.5)


def test_crop_reports_the_longer_side() -> None:
    data = server.preview(BBOX, 4096, False)
    width, height = data["box_km"]
    assert data["dropped"] == ("longitude" if width > height else "latitude")
    assert data["dropped_km"] == pytest.approx(abs(width - height))


def test_bad_input_is_refused() -> None:
    with pytest.raises(Exception, match="bbox"):
        server.preview("1,2,3", 4096, False)
    with pytest.raises(ValueError, match="positive"):
        server.preview(BBOX, 0, False)


def test_templates_skip_what_is_not_a_scenario(tmp_path: Path) -> None:
    write_container(tmp_path / "t.scn", Container("lzma", SL_VERSION, 0, _synthetic_payload()))
    (tmp_path / "junk.scn").write_bytes(b"not a savegame")
    (tmp_path / "empty.scn").write_bytes(b"")
    assert server.templates(tmp_path) == [
        {"name": "t.scn", "path": str(tmp_path / "t.scn"), "size": SIZE_X}]


def test_form_leaves_out_page_and_run_keys() -> None:
    keys = [o["key"] for o in OPTIONS]
    assert keys[:len(server.COMMON)] == list(server.COMMON)
    assert not set(keys) & server.NOT_IN_FORM
    roads = next(o for o in OPTIONS if o["key"] == "roads")
    assert roads["kind"] == "choice" and "main" in roads["choices"]


@pytest.mark.parametrize("path", SCENARIO_FILES, ids=lambda p: p.stem)
def test_every_scenario_file_round_trips(path: Path, tmp_path: Path) -> None:
    original = path.read_text(encoding="utf-8")
    (tmp_path / path.name).write_text(original, encoding="utf-8")
    loaded = server.load_scenario(tmp_path, path.stem, OPTIONS)
    saved = server.save_scenario(tmp_path, page_payload(loaded, overwrite=True), OPTIONS)
    assert saved["text"].splitlines() == original.splitlines()
    assert (tmp_path / path.name).read_text(encoding="utf-8") == saved["text"]


def test_new_file_gets_the_common_keys_and_the_changes(tmp_path: Path) -> None:
    saved = server.save_scenario(
        tmp_path, new_payload(options={"erosion": "1", "no-canals": True, "name": "name:en"}), OPTIONS)
    assert saved["text"].splitlines() == [
        "out: scenarios/output/new.scn", "bbox: " + BBOX, "template: templates/empty4096.scn",
        "diagonal: true", "min-population: 0", "subplaces: none", "density: 1",
        "population-shift: 2.6", "meters-per-level: 50", "roads: all", "clean-roads: 2",
        'name: "name:en"', "no-canals: true", "erosion: 1"]
    assert server.scenario_names(tmp_path) == ["new"]


def test_other_keys_are_kept(tmp_path: Path) -> None:
    text = "out: o.scn\nbbox: %s\ntemplate: templates/empty4096.scn\nworkers: 4\nroads: main\nrefresh: true\n" % BBOX
    (tmp_path / "s.yaml").write_text(text, encoding="utf-8")
    loaded = server.load_scenario(tmp_path, "s", OPTIONS)
    assert loaded["extra"] == "workers: 4\nrefresh: true\n"
    assert loaded["options"] == {"roads": "main"} and loaded["template_size"] == 4096
    saved = server.save_scenario(tmp_path, page_payload(loaded, overwrite=True), OPTIONS)
    assert saved["text"] == text


def test_an_existing_file_needs_overwrite(tmp_path: Path) -> None:
    server.save_scenario(tmp_path, new_payload(), OPTIONS)
    with pytest.raises(FileExistsError):
        server.save_scenario(tmp_path, new_payload(), OPTIONS)
    server.save_scenario(tmp_path, new_payload(overwrite=True, bbox="8,46,9,47"), OPTIONS)
    assert "bbox: 8,46,9,47" in (tmp_path / "new.yaml").read_text(encoding="utf-8")


@pytest.mark.parametrize("changes, message", [
    ({"options": {"roads": "nowhere"}}, "invalid choice"),
    ({"options": {"erosion": "lots"}}, "invalid int"),
    ({"options": {"population-shift": "0"}}, "positive"),
    ({"options": {"density": "1/0"}}, "divides by zero"),
    ({"options": {"name": "a#b"}}, "'#'"),
    ({"extra": "colour: blue"}, "unrecognized"),
    ({"extra": "help: true"}, "help"),
    ({"extra": "roads: main"}, "set in the form"),
    ({"bbox": "1,2,3"}, "bbox"),
    ({"out": "new.txt"}, ".scn"),
    ({"template": "missing.scn"}, "template"),
    ({"name": "../escape"}, "name"),
])
def test_a_bad_scenario_writes_nothing(tmp_path: Path, changes: dict, message: str) -> None:
    with pytest.raises((ValueError, ConfigError), match=message):
        server.save_scenario(tmp_path, new_payload(**changes), OPTIONS)
    assert list(tmp_path.iterdir()) == []


def script(source: str) -> list[str]:
    return [sys.executable, "-u", "-c", source]


def wait_for(condition, timeout: float = 20) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return False


def alive(pid: int) -> bool:
    if sys.platform == "win32":
        # Bytes: tasklist writes the console code page.
        found = subprocess.run(["tasklist", "/FI", "PID eq %d" % pid, "/NH", "/FO", "CSV"],
                               capture_output=True).stdout
        return b'"%d"' % pid in found
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_job_log_reads_like_the_terminal() -> None:
    runner = server.Runner()
    job = runner.start("t", script(
        "import sys\n"
        "print('Zürich')\n"
        "for i in range(3): print('\\r  step %d/3' % (i + 1), end='')\n"
        "print('\\r' + ' ' * 10)\n"
        "print('last', end='')\n"
        "sys.exit(3)\n"))
    assert job.done.wait(20)
    state = runner.state()
    assert state["lines"][1:] == ["Zürich", " " * 10, "last"]
    assert (state["running"], state["returncode"], state["cancelled"]) == (False, 3, False)
    assert runner.state(2)["lines"] == [" " * 10, "last"]


def test_cancel_stops_the_whole_tree() -> None:
    runner = server.Runner()
    job = runner.start("t", script(
        "import subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "print(child.pid)\n"
        "print('\\r  step 1', end='')\n"
        "print('\\r  step 2', end='')\n"
        "time.sleep(60)\n"))
    assert wait_for(lambda: runner.state()["partial"] == "  step 2")
    child = int(runner.state()["lines"][1])
    with pytest.raises(server.Busy):
        runner.start("u", script("print(1)"))
    try:
        assert runner.cancel() == {"cancelled": True}
        assert job.done.wait(20)
        assert runner.state()["cancelled"] and not runner.running
        assert wait_for(lambda: not alive(child))
    finally:
        if alive(child):
            os.kill(child, 9)
    assert runner.cancel() == {"cancelled": False}


def test_start_job_asks_before_replacing_the_output(tmp_path: Path, monkeypatch) -> None:
    out = tmp_path / "made" / "x.scn"
    (tmp_path / "s.yaml").write_text("out: %s\nbbox: %s\n" % (out, BBOX), encoding="utf-8")
    runs = []
    monkeypatch.setattr(server, "generate_command",
                        lambda path: runs.append(path) or script("print('ok')"))
    runner = server.Runner()
    state = server.start_job(runner, tmp_path, {"name": "s"})
    assert state["name"] == "s" and out.parent.is_dir() and runs == [tmp_path / "s.yaml"]
    assert runner.job.done.wait(20) and runner.state()["lines"][1:] == ["ok"]
    out.write_bytes(b"")
    with pytest.raises(FileExistsError):
        server.start_job(runner, tmp_path, {"name": "s"})
    server.start_job(runner, tmp_path, {"name": "s", "overwrite": True})
    assert runner.job.done.wait(20)
    with pytest.raises(FileNotFoundError):
        server.start_job(runner, tmp_path, {"name": "missing"})


def test_output_paths_are_absolute() -> None:
    made = server.output_paths("scenarios/output/../made/x.scn")
    assert made == {"path": str(server.ROOT / "scenarios" / "made" / "x.scn"),
                    "folder": str(server.ROOT / "scenarios" / "made")}
    assert server.output_paths(" ") == {"path": "", "folder": str(server.OUTPUT)}


def test_open_output_folder_makes_and_shows_it(tmp_path: Path, monkeypatch) -> None:
    shown = []
    monkeypatch.setattr(server, "show_folder", shown.append)
    folder = tmp_path / "made"
    assert server.open_output_folder({"out": str(folder / "x.scn")}) == {"folder": str(folder)}
    assert folder.is_dir() and shown == [folder]
    (tmp_path / "file").write_bytes(b"")
    with pytest.raises(ValueError, match="cannot open"):
        server.open_output_folder({"out": str(tmp_path / "file" / "x.scn")})
    assert shown == [folder]


@pytest.fixture
def base_url():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield "http://127.0.0.1:%d" % httpd.server_address[1]
    httpd.shutdown()
    httpd.server_close()


def post(url: str, data: dict, content_type: str = "application/json"):
    return urlopen(Request(url, data=json.dumps(data).encode("utf-8"), method="POST",
                           headers={"Content-Type": content_type}))


def http_error(call) -> tuple[int, bytes]:
    with pytest.raises(HTTPError) as caught:
        call()
    with caught.value as error:
        return error.code, error.read()


def test_http_preview_and_errors(base_url: str) -> None:
    with urlopen(base_url + "/api/preview?size=2048&diagonal=1&bbox=" + BBOX) as response:
        assert json.load(response)["diagonal"] is True
    code, body = http_error(lambda: urlopen(base_url + "/api/preview?size=2048&bbox=1,2"))
    assert code == 400 and "bbox" in json.loads(body)["error"]


def test_http_save_and_load(base_url: str, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(server, "SCENARIOS", tmp_path)
    with post(base_url + "/api/scenario", new_payload()) as response:
        assert json.load(response)["path"] == str(tmp_path / "new.yaml")
    code, body = http_error(lambda: post(base_url + "/api/scenario", new_payload()))
    assert code == 409 and json.loads(body)["exists"] is True
    with urlopen(base_url + "/api/scenarios") as response:
        assert json.load(response)["scenarios"] == ["new"]
    with urlopen(base_url + "/api/scenario?name=new") as response:
        assert json.load(response)["bbox"] == BBOX
    assert http_error(lambda: urlopen(base_url + "/api/scenario?name=gone"))[0] == 404


def test_http_generate_and_follow(base_url: str, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(server, "SCENARIOS", tmp_path)
    monkeypatch.setattr(server, "RUNNER", server.Runner())
    monkeypatch.setattr(server, "generate_command",
                        lambda path: script("import time\nprint('one')\ntime.sleep(60)"))
    (tmp_path / "s.yaml").write_text("out: %s\nbbox: %s\n" % (tmp_path / "x.scn", BBOX),
                                     encoding="utf-8")
    with urlopen(base_url + "/api/job") as response:
        assert json.load(response)["id"] is None
    with post(base_url + "/api/generate", {"name": "s"}) as response:
        assert json.load(response)["running"] is True
    code, body = http_error(lambda: post(base_url + "/api/generate", {"name": "s"}))
    assert code == 409 and "still generating" in json.loads(body)["error"]

    def lines() -> list[str]:
        with urlopen(base_url + "/api/job?since=1") as response:
            return json.load(response)["lines"]
    assert wait_for(lambda: lines() == ["one"])
    with post(base_url + "/api/job/cancel", {}) as response:
        assert json.load(response) == {"cancelled": True}
    assert server.RUNNER.job.done.wait(20)


def test_http_refuses_forms_and_foreign_hosts(base_url: str, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(server, "SCENARIOS", tmp_path)
    form = http_error(lambda: post(base_url + "/api/scenario", new_payload(),
                                   "application/x-www-form-urlencoded"))
    assert form[0] == 415
    foreign = Request(base_url + "/api/scenarios", headers={"Host": "attacker.example:8765"})
    assert http_error(lambda: urlopen(foreign))[0] == 403
    assert list(tmp_path.iterdir()) == []


def test_http_serves_only_the_static_folder(base_url: str) -> None:
    with urlopen(base_url + "/") as response:
        assert b"app.js" in response.read()
    for path in ("/../server.py", "/app.py", "/nothing.js"):
        assert http_error(lambda url=base_url + path: urlopen(url))[0] == 404