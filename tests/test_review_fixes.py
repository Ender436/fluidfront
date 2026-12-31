"""Regression locks for the post-review fixes: numeric snapshot ordering,
case-name containment, build cancellation / missing-engine errors, compiler
pipe-drain (no deadlock on verbose output), the watertight gate, schema
guard rails, the streamline work cap, autolayout's VRAM cap under widening,
and export-finish validation. All CPU-only: no GPU, no engine build."""

import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

from fluidfront.gen import build as gbuild
from fluidfront.gen.schema import CaseError, load_case
from fluidfront.gen.units import CaseError as UnitsCaseError, derive


def _write_case(d: Path, case: dict) -> Path:
    d.mkdir(parents=True, exist_ok=True)
    (d / "case.json").write_text(json.dumps(case))
    return d


BASE = {
    "name": "t", "domain": {"nx": 64, "ny": 128, "nz": 1},
    "geometry": {"kind": "cylinder", "size_lu": 32, "center": [0.5, 0.25, 0.5]},
    "fluid": {"kind": "air"},
    "flow": {"mode": "tunnel", "u_si": 1.0, "length_si": 0.05, "u_lu": 0.1},
    "options": {"velocity_set": "d2q9", "precision": "fp32"},
    "run": {"t_steps": 100, "force_every": 10, "snapshot_every": 50},
}


class TestSnapshotOrdering(unittest.TestCase):
    def test_numeric_not_lexicographic(self):
        from fluidfront.server.jobs import NotFound, _pick_vtk, _vtk_candidates
        with tempfile.TemporaryDirectory() as td:
            out = Path(td)
            for step in (100, 200, 1000, 2000):
                (out / f"u-{step}.vtk").write_text("x")
            self.assertEqual(_pick_vtk(out, "u", None).name, "u-2000.vtk")
            self.assertEqual(_pick_vtk(out, "u", 250).name, "u-200.vtk")
            self.assertEqual(_pick_vtk(out, "u", 1000).name, "u-1000.vtk")
            self.assertEqual([f.name for f in _vtk_candidates(out, "u", 1000)],
                             ["u-100.vtk", "u-200.vtk", "u-1000.vtk"])
            with self.assertRaises(NotFound):  # no frame at/before t -> 404
                _pick_vtk(out, "u", 50)
            # non-numeric suffixes are not snapshots at all
            (out / "u-final.vtk").write_text("x")
            self.assertEqual(_pick_vtk(out, "u", None).name, "u-2000.vtk")


class TestCaseNameContainment(unittest.TestCase):
    def test_traversal_rejected(self):
        from fluidfront.server import jobs
        with tempfile.TemporaryDirectory() as td:
            jobs.CASES = Path(td)
            outside = Path(td).parent / "escape"
            outside.mkdir(exist_ok=True)
            (outside / "case.json").write_text("{}")
            for bad in ("..", "../escape", "a/b", ".hidden", "UPPER", ""):
                with self.assertRaises(jobs.NotFound, msg=bad):
                    jobs.case_dir(bad)
            with self.assertRaises(jobs.NotFound):
                jobs.case_dir("escape")  # valid shape, but not under CASES
            # and status IO never escapes either
            self.assertIsNone(jobs.JobManager().read_status(".."))

    def test_normal_case_still_resolves(self):
        from fluidfront.server import jobs
        with tempfile.TemporaryDirectory() as td:
            jobs.CASES = Path(td)
            (Path(td) / "tiny").mkdir()
            (Path(td) / "tiny" / "case.json").write_text("{}")
            self.assertEqual(jobs.case_dir("tiny").name, "tiny")


class TestBuildErrors(unittest.TestCase):
    def test_missing_engine_is_build_error(self):
        spec = mock.Mock()
        with mock.patch.object(gbuild, "ENGINE", Path("/definitely/not/here")):
            with self.assertRaises(gbuild.BuildError):
                gbuild.write_case_files(spec)

    def test_non_git_engine_is_build_error(self):
        with tempfile.TemporaryDirectory() as td:
            eng = Path(td) / "FluidX3D"
            (eng / "src").mkdir(parents=True)
            spec = mock.Mock()
            spec.case_dir = Path(td) / "case"
            with mock.patch.object(gbuild, "ENGINE", eng), \
                    mock.patch.object(gbuild, "SRC", eng / "src"), \
                    mock.patch.object(gbuild, "generate_setup", return_value=""):
                with self.assertRaises(gbuild.BuildError):
                    gbuild.write_case_files(spec)

    def test_presets_cancel_raises_before_toolchain_lookup(self):
        with tempfile.TemporaryDirectory() as td:
            cancel = threading.Event()
            cancel.set()
            with mock.patch.object(gbuild, "ENGINE", Path(td)):
                with self.assertRaises(gbuild.BuildCancelled):
                    gbuild.build(cancel=cancel)


class TestCompilerDrain(unittest.TestCase):
    """_run_compiler must never deadlock on verbose compiler output: the
    child writes far more than any OS pipe buffer, so a poll-only loop
    (no reader thread) would block forever."""

    def test_volatile_output_does_not_deadlock(self):
        # ~5 MB of output through a PIPE; chr(10) keeps the source escape-free
        script = ("import sys\nnl = chr(10)\nline = 'x' * 8192 + nl\n"
                  "for _ in range(600):\n    sys.stdout.write(line)\n")
        done, errors = threading.Event(), []

        def run():
            try:
                gbuild._run_compiler([sys.executable, "-c", script],
                                     Path.cwd())
            except BaseException as e:  # noqa: BLE001
                errors.append(e)
            finally:
                done.set()

        t = threading.Thread(target=run, daemon=True)
        t.start()
        self.assertTrue(done.wait(60),
                        "_run_compiler deadlocked on a full pipe")
        self.assertEqual(errors, [])

    def test_failure_keeps_output_tail(self):
        script = ("import sys\nnl = chr(10)\n"
                  "for i in range(200):\n"
                  "    sys.stdout.write('line%d' % i + nl)\n"
                  # flush stdout BEFORE stderr: on exit the block-buffered
                  # stdout would otherwise land after the line-flushed
                  # stderr and push 'boom' out of the 40-line tail
                  "sys.stdout.flush()\n"
                  "sys.stderr.write('boom' + nl)\n"
                  "sys.exit(3)\n")
        with self.assertRaises(gbuild.BuildError) as cm:
            gbuild._run_compiler([sys.executable, "-c", script], Path.cwd())
        msg = str(cm.exception)
        self.assertIn("boom", msg)      # stderr merged in
        self.assertIn("line199", msg)   # tail of stdout kept

    def test_cancel_terminates_running_compiler(self):
        script = "import time\ntime.sleep(120)\n"
        cancel = threading.Event()
        result = []

        def run():
            try:
                gbuild._run_compiler([sys.executable, "-c", script],
                                     Path.cwd(), cancel)
            except gbuild.BuildCancelled:
                result.append("cancelled")

        t = threading.Thread(target=run, daemon=True)
        t.start()
        time.sleep(1.0)  # let the child get going
        cancel.set()
        t.join(timeout=30)
        self.assertEqual(result, ["cancelled"])


class TestWatertightGate(unittest.TestCase):
    """'fail'-severity mesh problems (open shell) must abort case building
    with GeometryError instead of voxelizing a broken solid."""

    def test_open_shell_is_rejected(self):
        import numpy as np
        import trimesh
        from fluidfront.geometry.loaders import GeometryError
        from fluidfront.geometry.pipeline import build_tunnel_case
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            m = trimesh.creation.box(extents=(1.0, 0.5, 0.5))
            mask = np.ones(len(m.faces), dtype=bool)
            mask[0] = False  # one face gone -> open shell with boundary edges
            m.update_faces(mask)
            m.remove_unreferenced_vertices()
            p = d / "open.stl"
            m.export(p)
            with self.assertRaises(GeometryError):
                build_tunnel_case(p, d / "case", u_si=1.0, tier="preview")

    def test_watertight_model_still_builds(self):
        import trimesh
        from fluidfront.geometry.pipeline import build_tunnel_case
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            p = d / "box.stl"
            trimesh.creation.box(extents=(1.0, 0.5, 0.5)).export(p)
            case, report = build_tunnel_case(p, d / "case", u_si=1.0,
                                             tier="preview")
            self.assertIn("run", case)
            self.assertIn("stats", report)
            self.assertTrue((d / "case" / "model.stl").is_file())


class TestSchemaGuards(unittest.TestCase):
    def _load(self, **over):
        case = json.loads(json.dumps(BASE))
        for k, v in over.items():
            case[k] = v
        with tempfile.TemporaryDirectory() as td:
            return load_case(_write_case(Path(td), case))

    def test_missing_u_si_is_case_error(self):
        with self.assertRaises(UnitsCaseError):
            self._load(flow={"mode": "tunnel", "length_si": 0.05})

    def test_non_dict_fluid_is_case_error(self):
        with self.assertRaises(UnitsCaseError):
            derive({**json.loads(json.dumps(BASE)), "fluid": "air"})

    def test_non_dict_section_is_case_error(self):
        with self.assertRaises(CaseError):
            self._load(domain=[64, 128, 1])

    def test_bad_run_types_are_case_error(self):
        with self.assertRaises(CaseError):
            self._load(run={"t_steps": "many", "force_every": 10})

    def test_binary_stl_header_starting_solid_is_not_ascii(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            header = b"solid" + b"\0" * 75  # 80-byte header, count=0 -> 84 B
            (d / "model.stl").write_bytes(header + (0).to_bytes(4, "little"))
            case = json.loads(json.dumps(BASE))
            case["domain"] = {"nx": 64, "ny": 128, "nz": 64}
            case["geometry"] = {"kind": "stl", "path": "model.stl",
                                "size_lu": 32, "center": [0.5, 0.25, 0.5]}
            case["options"] = {"velocity_set": "d3q19", "precision": "fp32"}
            spec = load_case(_write_case(d, case))  # must not raise ASCII error
            self.assertEqual(spec.geometry["kind"], "stl")


class TestStreamlineWorkCap(unittest.TestCase):
    def test_work_cap_bounds_steps(self):
        from fluidfront import viz
        u = np.zeros((3, 32, 64, 32), np.float32)
        u[1] = 2.0
        with mock.patch.object(viz, "_MAX_WORK", 1000):
            res = viz.streamlines(u, None, n_lines=64)  # n=64 -> <=15 steps
        # 15 steps -> <=16 points/line + 1 NaN separator per line
        self.assertLessEqual(res["total"], 64 * 17)


class TestAutolayoutWideningCap(unittest.TestCase):
    def test_widening_respects_max_cells(self):
        from fluidfront.geometry import autolayout
        # SIDE_CLEARANCE=0 forces blockage ~1.0, so widening would normally
        # explode the domain; with max_cells == initial cells it must stop.
        with mock.patch.object(autolayout, "SIDE_CLEARANCE", 0.0):
            lay = autolayout.fit_tunnel((1.0, 0.5, 1.0), tier="preview",  # 48
                                        max_cells=48 * 360 * 48)
        self.assertEqual(lay.nx * lay.ny * lay.nz, 48 * 360 * 48)
        self.assertGreater(lay.blockage, 0.10)
        self.assertTrue(any("halted" in n for n in lay.notes))


class TestExportFinishValidation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from fastapi.testclient import TestClient
        import fluidfront.server.app as app_module
        from fluidfront.server import jobs
        cls.jobs = jobs
        cls._cases = jobs.CASES
        cls._tmp = tempfile.TemporaryDirectory()
        jobs.CASES = Path(cls._tmp.name)
        (jobs.CASES / "tiny").mkdir()
        (jobs.CASES / "tiny" / "case.json").write_text("{}")
        cls.client = TestClient(app_module.app)

    @classmethod
    def tearDownClass(cls):
        cls.jobs.CASES = cls._cases
        cls._tmp.cleanup()

    def test_field_which_whitelist(self):
        self.assertEqual(
            self.client.get("/api/cases/tiny/field?which=..%2Fetc").status_code,
            422)

    def test_finish_rejects_bad_fps(self):
        self.assertEqual(
            self.client.post("/api/cases/tiny/export/finish",
                             json={"fps": "fast", "fmt": "mp4"}).status_code, 400)

    def test_finish_rejects_gapped_frames(self):
        c = self.client
        self.assertEqual(c.post("/api/cases/tiny/export/begin").status_code, 200)
        body = b"x" * 200
        for i in (0, 2):  # gap: no frame 1
            self.assertEqual(
                c.post(f"/api/cases/tiny/export/frame?i={i}", content=body,
                       headers={"content-type": "image/jpeg"}).status_code, 200)
        self.assertEqual(
            c.post("/api/cases/tiny/export/finish",
                   json={"fps": 8, "fmt": "mp4"}).status_code, 400)


if __name__ == "__main__":
    unittest.main()
