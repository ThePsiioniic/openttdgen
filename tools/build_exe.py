"""Compile the project with Nuitka into dist/openttdgen.

    python tools/build_exe.py

Needs a C compiler Nuitka accepts, on Windows that is Visual Studio.
Set PMTILES to bundle a pmtiles tool other than the configured one.

On Windows it also builds dist/openttdgen-VERSION-setup.exe when Inno Setup
is installed. Set ISCC to use a compiler that is not in the usual place.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tomllib
import venv
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from openttdgen import cli, config  # noqa: E402

VENV = ROOT / ".venv-build"
BUILD = ROOT / "build"
DIST = ROOT / "dist" / "openttdgen"
WINDOWS = os.name == "nt"
EXE = "openttdgen.exe" if WINDOWS else "openttdgen"

# Folders shipped beside the executable. Only files git tracks are copied.
SHIPPED_FOLDERS = ("templates", "scenarios")
SHIPPED_FILES = ("openttdgen.template.yaml", "README.md")
PMTILES_LICENSE = ROOT / "tools" / "third_party" / "pmtiles-LICENSE.txt"
INSTALLER_SCRIPT = ROOT / "tools" / "installer.iss"


def run(argv: list) -> None:
    print("+ " + " ".join(str(part) for part in argv), flush=True)
    subprocess.run(argv, cwd=ROOT, check=True)


def build_python() -> Path:
    python = VENV / ("Scripts/python.exe" if WINDOWS else "bin/python")
    if not python.exists():
        print("creating %s" % VENV)
        venv.create(VENV, with_pip=True)
        run([python, "-m", "pip", "install", "nuitka"])
    return python


def compile_app(python: Path) -> Path:
    run([python, "-m", "nuitka", "app.py",
         "--mode=standalone",
         "--output-dir=%s" % BUILD,
         "--output-filename=%s" % EXE,
         # The page is read from disk at runtime.
         "--include-data-dir=gui/static=gui/static",
         # The MCP server stays a Python-only feature.
         "--nofollow-import-to=mcp",
         "--windows-console-mode=force",
         "--assume-yes-for-downloads"])
    return BUILD / "app.dist"


def tracked(folder: str) -> list[str]:
    out = subprocess.run(["git", "ls-files", folder], cwd=ROOT, check=True,
                         capture_output=True, text=True).stdout
    return [line for line in out.splitlines() if line]


def assemble(compiled: Path) -> None:
    if DIST.exists():
        shutil.rmtree(DIST)
    DIST.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(compiled, DIST)
    for folder in SHIPPED_FOLDERS:
        for name in tracked(folder):
            target = DIST / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / name, target)
    for name in SHIPPED_FILES:
        shutil.copyfile(ROOT / name, DIST / name)


def bundle_pmtiles() -> None:
    tool = os.environ.get("PMTILES") or cli._resolve_pmtiles(config.load()["pmtiles"])
    shutil.copyfile(tool, DIST / ("pmtiles.exe" if WINDOWS else "pmtiles"))
    shutil.copyfile(PMTILES_LICENSE, DIST / PMTILES_LICENSE.name)
    print("bundled %s" % tool)


def smoke_test() -> None:
    run([DIST / EXE, "inspect", DIST / "templates" / "empty.scn"])


def find_iscc() -> str | None:
    if os.environ.get("ISCC"):
        return os.environ["ISCC"]
    found = shutil.which("iscc")
    if found:
        return found
    for base in ("LOCALAPPDATA", "ProgramFiles(x86)", "ProgramFiles"):
        root = os.environ.get(base)
        if not root:
            continue
        # A per user install sits under Programs.
        for folder in (Path(root) / "Programs", Path(root)):
            path = folder / "Inno Setup 6" / "ISCC.exe"
            if path.exists():
                return str(path)
    return None


def build_installer() -> None:
    if not WINDOWS:
        return
    iscc = find_iscc()
    if iscc is None:
        print("no installer built, Inno Setup not found: winget install JRSoftware.InnoSetup")
        return
    with open(ROOT / "pyproject.toml", "rb") as handle:
        version = tomllib.load(handle)["project"]["version"]
    run([iscc, "/Qp",
         "/DAppVersion=%s" % version,
         "/DSourceDir=%s" % DIST,
         "/DOutputDir=%s" % DIST.parent,
         INSTALLER_SCRIPT])
    print("built %s" % (DIST.parent / ("openttdgen-%s-setup.exe" % version)))


def main() -> int:
    compiled = compile_app(build_python())
    assemble(compiled)
    bundle_pmtiles()
    smoke_test()
    print("built %s" % DIST)
    build_installer()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
