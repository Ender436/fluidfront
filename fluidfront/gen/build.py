"""Write generated case files into the engine and compile it.

Single shared build tree (engine/FluidX3D): cases build serially. The
generator only writes src/setup.cpp + src/defines.hpp; the solver core
stays untouched. Copies of both are kept under <case>/gen/ for
reproducibility (diff against upstream: `git -C engine/FluidX3D diff`).

Two build backends: Linux/macOS use `make Linux` (g++); Windows uses
MSBuild against the upstream FluidX3D.vcxproj (Release|x64) - found via
Microsoft's vswhere helper. FluidX3D bundles OpenCL headers + import lib,
so the only Windows prerequisite is the Visual Studio C++ toolchain.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from collections import deque
from pathlib import Path

from .schema import CaseSpec
from .setup_cpp import generate_defines, generate_setup

ROOT = Path(__file__).resolve().parents[2]
ENGINE = ROOT / "engine" / "FluidX3D"
SRC = ENGINE / "src"
IS_WINDOWS = sys.platform == "win32"
BIN = ENGINE / "bin" / ("FluidX3D.exe" if IS_WINDOWS else "FluidX3D")


class BuildError(Exception):
    pass


class BuildCancelled(BuildError):
    """Build aborted via the cancel event (user Stop) - not a failure."""


def write_case_files(spec: CaseSpec) -> None:
    # Guard first: without a cloned engine there is nothing to generate
    # into, and the git call below would otherwise surface as a bare
    # CalledProcessError instead of this actionable BuildError.
    if not ENGINE.is_dir():
        raise BuildError(f"engine not found at {ENGINE} - clone it first "
                         "(see README: git clone ... engine/FluidX3D)")
    if not SRC.is_dir():
        raise BuildError(f"engine source tree missing at {SRC} - re-clone "
                         "engine/FluidX3D")
    gen_dir = spec.case_dir / "gen"
    gen_dir.mkdir(parents=True, exist_ok=True)

    setup = generate_setup(spec)
    # defines must always be regenerated from the pristine upstream file;
    # the engine is pinned, so read the original straight from its git object.
    try:
        base_defines = subprocess.run(
            ["git", "-C", str(ENGINE), "show", "HEAD:src/defines.hpp"],
            capture_output=True, text=True, check=True,
        ).stdout
    except (subprocess.CalledProcessError, OSError) as e:
        raise BuildError(f"could not read pristine src/defines.hpp from the "
                         f"engine git repo at {ENGINE} ({e}); is "
                         f"engine/FluidX3D a complete clone?") from e
    defines = generate_defines(spec, base_defines)

    (gen_dir / "setup.cpp").write_text(setup)
    (gen_dir / "defines.hpp").write_text(defines)
    (SRC / "setup.cpp").write_text(setup)
    (SRC / "defines.hpp").write_text(defines)


def _msbuild() -> str:
    """Locate MSBuild.exe via vswhere; clear guidance if the toolchain is
    missing (the #1 Windows setup pitfall)."""
    pf = (os.environ.get("ProgramFiles(x86)")
          or os.environ.get("ProgramFiles", r"C:\Program Files (x86)"))
    vswhere = Path(pf) / "Microsoft Visual Studio" / "Installer" / "vswhere.exe"
    if not vswhere.is_file():
        raise BuildError(
            "no Visual Studio / MSVC found. Install 'Visual Studio 2022 Build "
            "Tools' with the 'Desktop development with C++' workload: "
            "https://visualstudio.microsoft.com/downloads/")
    r = subprocess.run(
        [str(vswhere), "-latest", "-products", "*",
         "-requires", "Microsoft.Component.MSBuild",
         "-property", "installationPath"],
        capture_output=True, text=True)
    root = r.stdout.strip()
    if not root:
        raise BuildError(
            "Visual Studio found but MSBuild is missing - add the 'Desktop "
            "development with C++' workload in Visual Studio Installer.")
    for sub in (Path("MSBuild") / "Current" / "Bin" / "MSBuild.exe",
                Path("MSBuild") / "15.0" / "Bin" / "MSBuild.exe"):
        p = Path(root) / sub
        if p.is_file():
            return str(p)
    raise BuildError(f"MSBuild.exe not found under {root}")


def _run_compiler(cmd: list[str], cwd: Path,
                  cancel: threading.Event | None = None) -> None:
    """Run the compiler to completion, draining its output on a reader
    thread into a bounded tail buffer.

    The drain matters: a poll-only loop over a PIPE lets the OS pipe buffer
    fill (MSBuild/make are verbose, buffers are KiB-scale), after which the
    child blocks on write and poll() never returns - build() would hang
    forever unless the user happened to press Stop. Raises BuildCancelled
    when `cancel` is set, BuildError (with the last 40 output lines) when
    the compiler exits nonzero."""
    proc = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True,
                            errors="replace")
    tail: deque[str] = deque(maxlen=40)

    def _drain() -> None:
        if proc.stdout is not None:
            for line in proc.stdout:
                tail.append(line)

    reader = threading.Thread(target=_drain, daemon=True)
    reader.start()
    try:
        while proc.poll() is None:
            if cancel is not None and cancel.wait(0.25):
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=10)
                raise BuildCancelled("engine build cancelled")
    except BaseException:
        if proc.poll() is None:
            proc.kill()
        raise
    finally:
        reader.join(timeout=10)  # the pipe closes once the child is gone
    if proc.returncode != 0:
        raise BuildError("engine build failed:\n" + "".join(tail))


def build(jobs: int | None = None,
           cancel: threading.Event | None = None) -> Path:
    """Compile the engine (make Linux / MSBuild). Returns binary path.

    `cancel`: if a threading.Event is given and set, the compiler is
    terminated (case Stop during the 1-2 min build) and BuildCancelled is
    raised - a subprocess.run() here would ignore Stop entirely."""
    if not ENGINE.is_dir():
        raise BuildError(f"engine not found at {ENGINE} - clone it first "
                         "(see README: git clone ... engine/FluidX3D)")
    if cancel is not None and cancel.is_set():
        raise BuildCancelled("engine build cancelled")
    if IS_WINDOWS:
        cmd = [_msbuild(), "FluidX3D.vcxproj",
               "/p:Configuration=Release", "/p:Platform=x64",
               # vcxproj writes to $(SolutionDir)bin\; SolutionDir is not
               # guaranteed when MSBuild targets the project directly
               f"/p:SolutionDir={ENGINE}\\",
               "/m", "/nologo", "/v:minimal"]
    else:
        nproc = jobs or (os.cpu_count() or 4)
        cmd = ["make", "Linux", f"-j{nproc}"]
    _run_compiler(cmd, ENGINE, cancel)
    if not BIN.is_file():
        raise BuildError(f"build succeeded but {BIN} missing")
    return BIN
