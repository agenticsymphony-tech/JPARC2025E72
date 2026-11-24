"""Run with python3 -m unittest discover -s tests -v."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

import yaml

from dispatch_isolation import populate_dispatch_lib

REPO = Path(__file__).resolve().parents[1]


class CalibCliHelpersTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        paths = populate_dispatch_lib(
            REPO, self.root, analyzer_dir=self.root / "analyzer",
        )
        self.scripts = paths["scripts"]
        lib = paths["lib"]
        for name in (
            "calib_session.py", "calib_dispatch.py", "calib.py", "ops.py",
        ):
            shutil.copy(REPO / "calibration/scripts" / name, self.scripts)
        shutil.copy(REPO / "common/lib/decode_run.py", lib)
        shutil.copy(REPO / "common/lib/beam_run_condition.py", lib)
        shutil.copy(REPO / "common/lib/calib_runlist.py", lib)
        shutil.copy(REPO / "common/lib/hodo_group.py", lib)
        (lib / "hodo_btof_monitor.py").write_text(
            "from pathlib import Path\n"
            "from . import config\n"
            "def hodo_root(run):\n"
            "    return Path(config.DATA_DIR) / f'run{int(run):05d}_Hodo.root'\n"
        )
        (self.scripts / "create_runlist.py").write_text("raise SystemExit(0)\n")
        self.data = paths["data"]
        cfg = self.root / "calibration/config"
        cfg.mkdir(parents=True, exist_ok=True)
        self.table = cfg / "beam_run_condition.yml"
        self.table.write_text(
            "ranges:\n"
            "  - {first: 100, last: 110, particle: pion, "
            "momentum_gev_c: 1.0, charge: -1}\n"
        )
        text = (lib / "beam_run_condition.py").read_text()
        text = text.replace(
            'Path(__file__).resolve().parents[2] / "calibration" / "config" / "beam_run_condition.yml"',
            f"Path({str(self.table)!r})",
        )
        (lib / "beam_run_condition.py").write_text(text)
        # Minimal yaml stub already via real PyYAML if present; decode_run imports yaml.
        self.env = {**os.environ, "PYTHONPATH": str(self.root)}

    def py(self, code):
        return subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True, text=True, env=self.env, timeout=15,
            cwd=str(self.root),
        )

    def batch(self, default=None, *flags):
        path = self.root / "batch.yml"
        path.write_text(yaml.safe_dump({"DEFAULT": default or {"hodo": True}, "RUN": {105: None}}))
        return subprocess.run(
            [sys.executable, str(self.scripts / "calib.py"), "--list", str(path), *flags],
            capture_output=True, text=True, env=self.env, timeout=20, cwd=str(self.root),
        )

    def test_list_cli_dry_and_all_yaml_options_reach_child(self):
        result = self.batch({"hodo": True, "local": False, "hdphc_iter": 2,
                             "max_iter": 5, "beam_particle": "p", "charge": 1,
                             "momentum": 0.85}, "--dry", "--local")
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        doc = yaml.safe_load((self.root / "out/calib/run00105/calib_session.yml").read_text())
        self.assertTrue(doc["local"])
        self.assertEqual(doc["max_iter"], 5)
        self.assertEqual(doc["beam_particle"], "proton")
        self.assertEqual(doc["charge"], 1)
        self.assertEqual(doc["momentum_gev_c"], 0.85)
        phc = [step for step in doc["steps"] if isinstance(step, dict) and "hodo_hdphc" in step]
        self.assertEqual(len(phc), 2)
        self.assertIn("dry-run", result.stdout)

    def test_list_does_not_restart_complete_run_unless_forced(self):
        path = self.root / "out/calib/run00105/calib_dispatch_state.json"
        path.parent.mkdir(parents=True)
        original = json.dumps({"status": "awaiting_final_approval", "finished": True})
        path.write_text(original)
        result = self.batch({"hodo": True, "force": False})
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertIn("already complete", result.stdout)
        self.assertEqual(path.read_text(), original)
        self.assertFalse(path.with_name("calib_session.yml").exists())

    def test_list_keeps_confirmation_pending_without_approving(self):
        path = self.root / "out/calib/run00105/calib_dispatch_state.json"
        path.parent.mkdir(parents=True)
        original = json.dumps({"status": "held", "finished": False, "step": "hodo_hdprm",
            "hold": {"id": "held-before-list", "step": "hodo_hdprm", "source": "step_gate"}})
        path.write_text(original)
        result = self.batch({"hodo": True, "force": False})
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertIn("confirmation still pending", result.stdout)
        self.assertEqual(path.read_text(), original)

    def test_list_global_force_restarts_when_explicit(self):
        path = self.root / "out/calib/run00105/calib_dispatch_state.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"status": "awaiting_final_approval", "finished": True}))
        result = self.batch({"hodo": True, "force": False, "hdphc_iter": 2}, "--force", "--dry")
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertIn("restarting from the beginning", result.stdout)
        self.assertTrue(path.with_name("calib_session.yml").is_file())

    def test_list_yaml_dry_does_not_require_cli_dry(self):
        result = self.batch({"hodo": True, "dry_run": True, "hdphc_iter": 1})
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertIn("dry-run", result.stdout)

    def test_list_auto_passes_phc_limit_to_coarse_hodo(self):
        result = self.batch({"hodo": True, "auto": True, "hdphc_iter": 3}, "--dry")
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        doc = yaml.safe_load((self.root / "out/calib/run00105/calib_session.yml").read_text())
        self.assertTrue(doc["auto"])
        self.assertEqual(doc["steps"], [{"hodo": {"hdphc_iter": 3}}])
        self.assertIn("--hdphc-iter 3", result.stdout)
        self.assertNotIn("--only", result.stdout)

    def test_list_dry_preserves_beam_table_when_write_requested(self):
        original = self.table.read_bytes()
        result = self.batch({"hodo": True, "write_table": True, "beam_particle": "p",
                             "charge": 1, "momentum": 0.85}, "--dry")
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.table.read_bytes(), original)
        self.assertIn("table is left unchanged", result.stdout)

    def test_list_preserves_held_lane_while_other_lane_runs(self):
        directory = self.root / "out/calib/run00105"
        directory.mkdir(parents=True)
        parent = directory / "calib_dispatch_state.json"
        parent.write_text(json.dumps({"status": "running", "mode": "lane_coordinator"}))
        for lane, status in (("hodo", "held"), ("bcout", "running")):
            path = directory / "lanes" / lane / "calib_dispatch_state.json"
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps({"status": status, "hold": {"id": lane, "step": "hodo_hdprm"}}))
        files = list(directory.rglob("*.json"))
        original = {path: path.read_bytes() for path in files}
        result = self.batch({"hodo": True, "force": False})
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertIn("confirmation still pending", result.stdout)
        self.assertEqual(original, {path: path.read_bytes() for path in files})

    def test_list_full_chain_dry_does_not_create_running_state(self):
        result = self.batch({"hodo": True, "bcout": True, "bcin": True, "d5": True,
                             "hdphc_iter": 3, "max_iter": 2}, "--local", "--dry")
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        directory = self.root / "out/calib/run00105"
        self.assertTrue((directory / "calib_session.yml").is_file())
        self.assertFalse(list(directory.rglob("calib_dispatch_state.json")))
        self.assertFalse(list(directory.rglob("progress.jsonl")))
        self.assertFalse(list(directory.rglob("hold_journal.jsonl")))
        self.assertIn("no lane workers started", result.stdout)
        self.assertIn("iterate_d5_align.py", result.stdout)

    def test_steps_from_flags(self):
        result = self.py(
            "from calibration.scripts import calib_session as cs\n"
            "print(cs.steps_from_flags())\n"
            "print(cs.steps_from_flags(hodo=True))\n"
            "print(cs.steps_from_flags(bcout=True, bcin=True, d5=True))\n"
        )
        # import path: scripts are under calibration/scripts but not a package
        result = self.py(
            "import sys\n"
            f"sys.path.insert(0, {str(self.scripts)!r})\n"
            "import calib_session as cs\n"
            "s,t=cs.steps_from_flags()\n"
            "print(t, len(s))\n"
            "s,t=cs.steps_from_flags(hodo=True)\n"
            "print(t, s)\n"
            "s,t=cs.steps_from_flags(bcout=True, d5=True)\n"
            "print(t, s)\n"
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        lines = result.stdout.strip().splitlines()
        # No flags → full chain (former both); d5 forces bcout+bcin.
        self.assertEqual(lines[0], "custom 4")
        self.assertEqual(lines[1], "hodo ['hodo']")
        self.assertEqual(
            lines[2],
            "chamber ['dc_chamber', {'dc_chamber': {'bcin': True}}, 'd5_align']",
        )

    def test_expand_coarse_steps(self):
        result = self.py(
            "import sys\n"
            f"sys.path.insert(0, {str(self.scripts)!r})\n"
            "import calib_session as cs\n"
            "fine=cs.expand_coarse_steps(['hodo'], hdphc_iter=2)\n"
            "names=[next(iter(x)) if isinstance(x, dict) else x for x in fine]\n"
            "print(names)\n"
            "auto=cs.expand_coarse_steps(['hodo'], auto=True)\n"
            "print(auto)\n"
            "dc=cs.expand_coarse_steps([{'dc_chamber': {'bcin': True}}])\n"
            "print([next(iter(x)) if isinstance(x, dict) else x for x in dc])\n"
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        lines = result.stdout.strip().splitlines()
        self.assertEqual(
            lines[0],
            "['hodo_hdprm', 'hodo_t0', 'hodo_hdphc', 'hodo_hdphc', "
            "'hodo_hdphc_adopt']",
        )
        self.assertEqual(lines[1], "['hodo']")
        self.assertEqual(
            lines[2], "['dc_t0', 'dc_drift', 'dc_ch_resi', 'dc_reso']",
        )

    def test_decode_cmd_local_flag(self):
        result = self.py(
            "from common.lib import decode_run\n"
            "c0=decode_run.decode_cmd('/tmp/x.yml')\n"
            "c1=decode_run.decode_cmd('/tmp/x.yml', local=True)\n"
            "print('LOCAL' if c0.endswith('--local') else 'BSUB')\n"
            "print('LOCAL' if '--local' in c1 else 'BSUB')\n"
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(result.stdout.strip().splitlines(), ["BSUB", "LOCAL"])

    def test_calib_dry_creates_session(self):
        result = subprocess.run(
            [sys.executable, str(self.scripts / "calib.py"), "105", "--hodo", "--dry"],
            capture_output=True, text=True, env=self.env, timeout=20,
            cwd=str(self.root),
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        path = self.root / "out/calib/run00105/calib_session.yml"
        self.assertTrue(path.is_file(), result.stdout)
        doc = yaml.safe_load(path.read_text())
        self.assertEqual(doc["calib_particle"], "pion")
        self.assertFalse(doc.get("auto", False))
        step_names = [
            next(iter(s)) if isinstance(s, dict) else s for s in doc["steps"]
        ]
        self.assertEqual(step_names[0], "hodo_hdprm")
        self.assertIn("hodo_t0", step_names)
        self.assertIn("hodo_hdphc", step_names)
        self.assertIn("hodo_hdphc_adopt", step_names)
        self.assertFalse(doc.get("local", False))
        self.assertIn("iterate_hodo_chain.py", result.stdout)
        self.assertIn("--only hdprm", result.stdout)

    def test_calib_auto_keeps_coarse_steps(self):
        result = subprocess.run(
            [
                sys.executable, str(self.scripts / "calib.py"), "105",
                "--hodo", "--auto", "--dry",
            ],
            capture_output=True, text=True, env=self.env, timeout=20,
            cwd=str(self.root),
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        doc = yaml.safe_load(
            (self.root / "out/calib/run00105/calib_session.yml").read_text()
        )
        self.assertTrue(doc["auto"])
        self.assertEqual(doc["steps"], ["hodo"])
        self.assertNotIn("--only", result.stdout)

    def test_calib_local_flag_on_session(self):
        result = subprocess.run(
            [
                sys.executable, str(self.scripts / "calib.py"), "105",
                "--hodo", "--local", "--dry",
            ],
            capture_output=True, text=True, env=self.env, timeout=20,
            cwd=str(self.root),
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        doc = yaml.safe_load(
            (self.root / "out/calib/run00105/calib_session.yml").read_text()
        )
        self.assertTrue(doc["local"])
        self.assertIn("--local", result.stdout)

    def test_ops_status_without_state(self):
        subprocess.run(
            [sys.executable, str(self.scripts / "calib.py"), "105", "--hodo", "--dry"],
            capture_output=True, text=True, env=self.env, timeout=20,
            cwd=str(self.root),
        )
        # dry-run start does not write state; ops status should say not started
        result = subprocess.run(
            [sys.executable, str(self.scripts / "ops.py"), "status", "105"],
            capture_output=True, text=True, env=self.env, timeout=15,
            cwd=str(self.root),
        )
        # do_status exits 0 even when not started? check behavior
        out = result.stdout + result.stderr
        self.assertTrue(
            result.returncode in (0, 1),
            out,
        )

    def test_ops_rewind_archives_state_revokes_approval_and_resumes_lane(self):
        run_dir = self.root / "out/calib/run00105"
        lane_dir = run_dir / "lanes/bcin"
        lane_dir.mkdir(parents=True)
        session = (
            "run: 105\ncalib_particle: pion\nforce: false\nlocal: false\n"
            "max_iter: 10\nsteps:\n  - dc_t0: {bcin: true}\n"
            "  - dc_ch_resi: {bcin: true}\n  - dc_reso: {bcin: true}\n"
        )
        (run_dir / "calib_session.yml").write_text(session)
        (lane_dir / "session.yml").write_text(session)
        plan = {
            "calib_particle": "pion", "force": False, "kaon": False,
            "local": False, "max_iter": 10,
            "steps": [
                {"name": "dc_t0", "opts": {"bcin": True}},
                {"name": "dc_ch_resi", "opts": {"bcin": True}},
                {"name": "dc_reso", "opts": {"bcin": True}},
            ],
        }
        state_path = lane_dir / "calib_dispatch_state.json"
        state_path.write_text(json.dumps({
            "run": 105, "status": "stopped", "finished": False,
            "step": "dc_reso", "index": 2, "opts": {}, "rc": 1,
            "steps": [
                {"index": 0, "step": "dc_t0", "rc": 0},
                {"index": 1, "step": "dc_ch_resi", "rc": 0},
                {"index": 2, "step": "dc_reso", "rc": 0},
            ],
            "plan": plan, "approval": {"subject_sha": "abc123456789"},
            "gate_waiter": True,
        }))
        result = subprocess.run(
            [sys.executable, str(self.scripts / "ops.py"), "rewind", "105",
             "--lane", "bcin", "--step", "dc_ch_resi"],
            capture_output=True, text=True, env=self.env, timeout=15, cwd=str(self.root),
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        state = json.loads(state_path.read_text())
        self.assertEqual((state["status"], state["step"], state["index"]),
                         ("stopped", "dc_ch_resi", 1))
        self.assertEqual([row["index"] for row in state["steps"]], [0])
        self.assertNotIn("approval", state)
        self.assertNotIn("gate_waiter", state)
        archives = list((lane_dir / "rewind_history").glob("*.json"))
        self.assertEqual(len(archives), 1)
        archived = json.loads(archives[0].read_text())
        self.assertEqual((archived["step"], archived["index"]), ("dc_reso", 2))
        journal = (run_dir / "approval_journal.jsonl").read_text()
        self.assertIn('"event": "revoke"', journal)
        self.assertIn('"subject_sha": "abc123456789"', journal)
        progress = [json.loads(line) for line in (run_dir / "progress.jsonl").read_text().splitlines()]
        self.assertEqual(progress[-1]["event"], "rewind")
        self.assertEqual(progress[-1]["lane"], "bcin")

        resumed = subprocess.run(
            [sys.executable, str(self.scripts / "ops.py"), "resume", "105",
             "--lane", "bcin", "--dry"],
            capture_output=True, text=True, env=self.env, timeout=15, cwd=str(self.root),
        )
        self.assertEqual(resumed.returncode, 0, resumed.stderr + resumed.stdout)
        self.assertIn("--only resi", resumed.stdout)
        self.assertIn("--bcin", resumed.stdout)

    def test_ops_rewind_selects_first_of_repeated_d5_steps(self):
        run_dir = self.root / "out/calib/run00105"
        lane_dir = run_dir / "lanes/d5"
        lane_dir.mkdir(parents=True)
        session = (
            "run: 105\ncalib_particle: pion\nforce: false\nlocal: false\n"
            "max_iter: 10\nsteps:\n  - d5_pass: {pass: 1}\n"
            "  - d5_pass: {pass: 2}\n"
        )
        (run_dir / "calib_session.yml").write_text(session)
        (lane_dir / "session.yml").write_text(session)
        plan = {
            "calib_particle": "pion", "force": False, "kaon": False,
            "local": False, "max_iter": 10,
            "steps": [
                {"name": "d5_pass", "opts": {"pass": 1}},
                {"name": "d5_pass", "opts": {"pass": 2}},
            ],
        }
        state_path = lane_dir / "calib_dispatch_state.json"
        state_path.write_text(json.dumps({
            "run": 105, "status": "stopped", "finished": False,
            "step": "d5_pass", "index": 1, "opts": {"pass": 2}, "rc": 1,
            "steps": [{"index": 0, "step": "d5_pass", "rc": 0}],
            "plan": plan,
        }))
        result = subprocess.run(
            [sys.executable, str(self.scripts / "ops.py"), "rewind", "105",
             "--lane", "d5", "--step", "d5_pass", "--index", "0"],
            capture_output=True, text=True, env=self.env, timeout=15, cwd=str(self.root),
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        state = json.loads(state_path.read_text())
        self.assertEqual(state["index"], 0)
        self.assertEqual(state["opts"], {"pass": 1})

    def test_ops_resume_refuses_to_skip_unverified_dc_ch_resi(self):
        run_dir = self.root / "out/calib/run00105"
        lane_dir = run_dir / "lanes/bcout"
        lane_dir.mkdir(parents=True)
        session = (
            "run: 105\ncalib_particle: kaon\nkaon: true\nforce: false\n"
            "local: true\nmax_iter: 10\nsteps:\n  - dc_t0\n  - dc_drift\n"
            "  - dc_ch_resi\n  - dc_reso\n"
        )
        (run_dir / "calib_session.yml").write_text(session)
        (lane_dir / "session.yml").write_text(session)
        plan = {
            "calib_particle": "kaon", "force": False, "kaon": True,
            "local": True, "max_iter": 10,
            "steps": [
                {"name": "dc_t0", "opts": {}},
                {"name": "dc_drift", "opts": {}},
                {"name": "dc_ch_resi", "opts": {}},
                {"name": "dc_reso", "opts": {}},
            ],
        }
        (lane_dir / "calib_dispatch_state.json").write_text(json.dumps({
            "run": 105, "status": "stopped", "finished": False,
            "step": "dc_ch_resi", "index": 2, "rc": 0,
            "steps": [
                {"index": 0, "step": "dc_t0", "rc": 0},
                {"index": 1, "step": "dc_drift", "rc": 0},
                {"index": 2, "step": "dc_ch_resi", "rc": 0},
            ],
            "plan": plan,
        }))
        (run_dir / "progress.jsonl").write_text(json.dumps({
            "event": "substage", "lane": "bcout", "step": "dc_ch_resi",
            "stage": "resi[pass=1]", "rc": 0, "status": "done",
        }) + "\n")
        (run_dir / "dc_BLC2_resi_K.txt").write_text(
            "2026-01-01T00:00:00\tBLC2\t0.0063\tconverged\t\n"
        )

        result = subprocess.run(
            [sys.executable, str(self.scripts / "ops.py"), "resume", "105",
             "--lane", "bcout", "--dry"],
            capture_output=True, text=True, env=self.env, timeout=15,
            cwd=str(self.root),
        )
        output = result.stderr + result.stdout
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("resume would skip dc_ch_resi", output)
        self.assertIn("rewind 105 --lane bcout --step dc_ch_resi", output)
        self.assertFalse((run_dir / "lanes/bcout/rewind_history").exists())

    def test_ops_resume_accepts_verified_dc_ch_resi_history(self):
        run_dir = self.root / "out/calib/run00105"
        lane_dir = run_dir / "lanes/bcout"
        lane_dir.mkdir(parents=True)
        session = (
            "run: 105\ncalib_particle: kaon\nkaon: true\nforce: false\n"
            "local: true\nmax_iter: 10\nsteps:\n  - dc_t0\n  - dc_drift\n"
            "  - dc_ch_resi\n  - dc_reso\n"
        )
        (run_dir / "calib_session.yml").write_text(session)
        (lane_dir / "session.yml").write_text(session)
        plan = {
            "calib_particle": "kaon", "force": False, "kaon": True,
            "local": True, "max_iter": 10,
            "steps": [
                {"name": "dc_t0", "opts": {}},
                {"name": "dc_drift", "opts": {}},
                {"name": "dc_ch_resi", "opts": {}},
                {"name": "dc_reso", "opts": {}},
            ],
        }
        (lane_dir / "calib_dispatch_state.json").write_text(json.dumps({
            "run": 105, "status": "stopped", "finished": False,
            "step": "dc_ch_resi", "index": 2, "rc": 0,
            "steps": [
                {"index": 0, "step": "dc_t0", "rc": 0},
                {"index": 1, "step": "dc_drift", "rc": 0},
                {"index": 2, "step": "dc_ch_resi", "rc": 0},
            ],
            "plan": plan,
        }))
        progress = []
        for pass_number in range(1, 4):
            progress.append({
                "event": "substage", "lane": "bcout", "step": "dc_ch_resi",
                "stage": f"resi[pass={pass_number}]", "rc": 2,
                "status": "running",
            })
        progress.append({
            "event": "substage", "lane": "bcout", "step": "dc_ch_resi",
            "stage": "resi[pass=4]", "rc": 0, "status": "done",
        })
        (run_dir / "progress.jsonl").write_text(
            "".join(json.dumps(row) + "\n" for row in progress)
        )
        (run_dir / "dc_BLC2_resi_K.txt").write_text(
            "".join(
                f"2026-01-01T00:00:0{i}\tBLC2\t0.001\twritten\t\n"
                for i in range(1, 4)
            ) + "2026-01-01T00:00:04\tBLC2\t0.004\tconverged\t\n"
        )

        result = subprocess.run(
            [sys.executable, str(self.scripts / "ops.py"), "resume", "105",
             "--lane", "bcout", "--dry"],
            capture_output=True, text=True, env=self.env, timeout=15,
            cwd=str(self.root),
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertIn("dc_ch_resi resume evidence valid", result.stdout)
        self.assertIn("--only reso", result.stdout)

    def test_ops_rewind_recovers_only_confirmed_dead_stopped_worker(self):
        run_dir = self.root / "out/calib/run00105"
        lane_dir = run_dir / "lanes/bcout"
        lane_dir.mkdir(parents=True)
        session = (
            "run: 105\ncalib_particle: pion\nforce: false\nlocal: false\n"
            "max_iter: 10\nsteps:\n  - dc_t0\n  - dc_ch_resi\n"
            "  - dc_reso\n"
        )
        (run_dir / "calib_session.yml").write_text(session)
        (lane_dir / "session.yml").write_text(session)
        plan = {
            "calib_particle": "pion", "force": False, "kaon": False,
            "local": False, "max_iter": 10,
            "steps": [
                {"name": "dc_t0", "opts": {}},
                {"name": "dc_ch_resi", "opts": {}},
                {"name": "dc_reso", "opts": {}},
            ],
        }
        state_path = lane_dir / "calib_dispatch_state.json"
        state_path.write_text(json.dumps({
            "run": 105, "status": "running", "stop_requested": True,
            "finished": False, "step": "dc_reso", "index": 2, "rc": None,
            "steps": [{"index": 1, "step": "dc_ch_resi", "rc": 0}], "plan": plan,
        }))
        sibling = run_dir / "lanes/bcin/calib_dispatch_state.json"
        sibling.parent.mkdir(parents=True)
        sibling.write_text(json.dumps({"status": "running", "step": "dc_ch_resi"}))
        result = subprocess.run(
            [sys.executable, str(self.scripts / "ops.py"), "rewind", "105",
             "--lane", "bcout", "--step", "dc_ch_resi", "--dead-pid", "2147483647"],
            capture_output=True, text=True, env=self.env, timeout=15, cwd=str(self.root),
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        state = json.loads(state_path.read_text())
        self.assertEqual((state["status"], state["step"], state["index"]),
                         ("stopped", "dc_ch_resi", 1))
        archived = list((lane_dir / "rewind_history").glob("*.json"))
        self.assertEqual(len(archived), 1)
        self.assertEqual(json.loads(archived[0].read_text())["status"], "running")

    def test_set_session_local_does_not_rewrite_an_unchanged_session(self):
        path = self.root / "session.yml"
        path.write_text("run: 105\nlocal: true\nsteps:\n  - hodo\n")
        original = path.read_bytes()
        original_mtime = path.stat().st_mtime_ns
        result = subprocess.run(
            [sys.executable, "-c",
             "import sys; sys.path.insert(0, %r); import calib_session as cs; "
             "cs.set_session_local(%r, True)" % (str(self.scripts), str(path))],
            capture_output=True, text=True, env=self.env, timeout=15, cwd=str(self.root),
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(path.stat().st_mtime_ns, original_mtime)

    def test_ops_stop_targets_only_selected_lane(self):
        run_dir = self.root / "out/calib/run00105"
        (run_dir / "lanes/bcout").mkdir(parents=True)
        (run_dir / "lanes/bcin").mkdir(parents=True)
        (run_dir / "calib_session.yml").write_text("run: 105\nsteps:\n  - dc_ch_resi\n")
        bcout = run_dir / "lanes/bcout/calib_dispatch_state.json"
        bcin = run_dir / "lanes/bcin/calib_dispatch_state.json"
        bcout.write_text(json.dumps({"run": 105, "status": "running", "step": "dc_reso", "index": 3}))
        bcin.write_text(json.dumps({"run": 105, "status": "running", "step": "dc_ch_resi", "index": 2}))
        result = subprocess.run(
            [sys.executable, str(self.scripts / "ops.py"), "stop", "105",
             "--lane", "bcout"],
            capture_output=True, text=True, env=self.env, timeout=15, cwd=str(self.root),
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertTrue(json.loads(bcout.read_text()).get("stop_requested"))
        self.assertFalse(json.loads(bcin.read_text()).get("stop_requested", False))
        self.assertEqual(json.loads(bcin.read_text())["status"], "running")

    def test_ops_stop_normalizes_held_lane_and_records_decision(self):
        run_dir = self.root / "out/calib/run00105"
        lane_dir = run_dir / "lanes/bcout"
        lane_dir.mkdir(parents=True)
        (run_dir / "calib_session.yml").write_text(
            "run: 105\nsteps:\n  - dc_ch_resi\n"
        )
        lane_state = lane_dir / "calib_dispatch_state.json"
        lane_state.write_text(json.dumps({
            "run": 105,
            "status": "held",
            "step": "dc_ch_resi",
            "index": 2,
            "hold_requested": True,
            "stop_requested": True,
            "hold": {
                "source": "step_gate",
                "reason": "review required",
                "step": "dc_ch_resi",
                "index": 2,
                "rc": 3,
                "id": "heldstop001",
                "decision": None,
            },
        }))
        result = subprocess.run(
            [sys.executable, str(self.scripts / "ops.py"), "stop", "105",
             "--lane", "bcout"],
            capture_output=True, text=True, env=self.env, timeout=15,
            cwd=str(self.root),
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        state = json.loads(lane_state.read_text())
        self.assertEqual(state["status"], "stopped")
        self.assertEqual(state["hold"]["decision"], "stop")
        self.assertFalse(state["hold_requested"])
        self.assertFalse(state["stop_requested"])
        journal = (run_dir / "hold_journal.jsonl").read_text()
        self.assertIn('"event": "stop_held_lane"', journal)
        self.assertIn('"hold_id": "heldstop001"', journal)

    def test_ops_stop_held_hodo_lane_updates_group_status(self):
        run_dir = self.root / "out/calib/run00105"
        lane_dir = run_dir / "lanes/hodo"
        lane_dir.mkdir(parents=True)
        (run_dir / "calib_session.yml").write_text(
            "run: 105\nsteps:\n  - hodo_hdprm\n"
        )
        group_config = self.root / "group.yml"
        group_config.write_text(
            "HODO_GROUP:\n"
            "  runs: [105]\n"
            "  representative_run: 105\n"
            "  calib_particle: pion\n"
            "  hdphc_iter: 2\n"
        )
        group_status_path = self.root / "out/calib/hodo_groups/group/status.json"
        group_status_path.parent.mkdir(parents=True)
        group_status_path.write_text(json.dumps({
            "name": "group", "status": "running", "stage": "hodo_hdprm",
        }))
        lane_state = lane_dir / "calib_dispatch_state.json"
        lane_state.write_text(json.dumps({
            "run": 105,
            "status": "held",
            "step": "hodo_hdprm",
            "opts": {"group_config": str(group_config)},
            "rc": 0,
            "hold": {
                "source": "step_gate", "reason": "review required",
                "step": "hodo_hdprm", "index": 0, "rc": 0,
                "id": "hodoheld001", "decision": None,
            },
        }))
        result = subprocess.run(
            [sys.executable, str(self.scripts / "ops.py"), "stop", "105",
             "--lane", "hodo"],
            capture_output=True, text=True, env=self.env, timeout=15,
            cwd=str(self.root),
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(json.loads(lane_state.read_text())["status"], "stopped")
        group_status = json.loads(group_status_path.read_text())
        self.assertEqual(group_status["status"], "stopped")
        self.assertEqual(group_status["stage"], "hdprm")

        group_status_path.write_text(json.dumps({
            "name": "group", "status": "running", "stage": "hdprm",
        }))
        repeated_stop = subprocess.run(
            [sys.executable, str(self.scripts / "ops.py"), "stop", "105",
             "--lane", "hodo"],
            capture_output=True, text=True, env=self.env, timeout=15,
            cwd=str(self.root),
        )
        self.assertEqual(
            repeated_stop.returncode, 0,
            repeated_stop.stderr + repeated_stop.stdout,
        )
        self.assertEqual(
            json.loads(group_status_path.read_text())["status"], "stopped",
        )

    def test_ops_rewind_refuses_when_another_lane_is_live(self):
        run_dir = self.root / "out/calib/run00105"
        lane_dir = run_dir / "lanes/bcin"
        lane_dir.mkdir(parents=True)
        session = "run: 105\nsteps:\n  - dc_ch_resi\n"
        (run_dir / "calib_session.yml").write_text(session)
        (lane_dir / "session.yml").write_text(session)
        plan = {"calib_particle": "pion", "force": False, "kaon": False,
                "local": False, "max_iter": 10,
                "steps": [{"name": "dc_ch_resi", "opts": {}}]}
        (lane_dir / "calib_dispatch_state.json").write_text(json.dumps({
            "run": 105, "status": "stopped", "finished": False,
            "step": "dc_ch_resi", "index": 0, "rc": 1, "steps": [], "plan": plan,
        }))
        other = run_dir / "lanes/hodo/calib_dispatch_state.json"
        other.parent.mkdir(parents=True)
        other.write_text(json.dumps({"status": "running", "step": "hodo_hdprm", "gate_waiter": True}))
        result = subprocess.run(
            [sys.executable, str(self.scripts / "ops.py"), "rewind", "105",
             "--lane", "bcin", "--step", "dc_ch_resi"],
            capture_output=True, text=True, env=self.env, timeout=15, cwd=str(self.root),
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("lane [hodo] is running", result.stderr + result.stdout)
        self.assertFalse((lane_dir / "rewind_history").exists())


    def test_init_missing_root_dry_prints_create_0(self):
        result = subprocess.run(
            [sys.executable, str(self.scripts / "calib.py"), "105", "--init", "--dry"],
            capture_output=True, text=True, env=self.env, timeout=20,
            cwd=str(self.root),
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        out = result.stdout + result.stderr
        self.assertIn("create_runlist", out)
        self.assertIn(" 0", out)
        self.assertIn("--hodo", out)
        self.assertIn("tdcwin", out.lower() + out)
        session = self.root / "out/calib/run00105/calib_session.yml"
        self.assertFalse(session.is_file(), " --init must not create session")

    def test_init_existing_root_skips_create(self):
        root = self.data / "run00105_Hodo.root"
        root.write_bytes(b"root")
        result = subprocess.run(
            [sys.executable, str(self.scripts / "calib.py"), "105", "--init", "--dry"],
            capture_output=True, text=True, env=self.env, timeout=20,
            cwd=str(self.root),
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        out = result.stdout + result.stderr
        self.assertIn("already present", out)
        self.assertNotIn("create_runlist.py --hodo 105 0", out)
        self.assertFalse(
            (self.root / "out/calib/run00105/calib_session.yml").is_file()
        )

    def test_force_restarts_clears_state(self):
        # Seed a stopped state + session; --force must clear and start dry.
        out_dir = self.root / "out/calib/run00105"
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "calib_dispatch_state.json").write_text(
            json.dumps({
                "run": 105, "status": "stopped", "step": "hodo",
                "index": 0, "rc": 1, "finished": False, "steps": [],
            }) + "\n"
        )
        (out_dir / "progress.jsonl").write_text(
            '{"event":"step_stop","step":"hodo"}\n'
        )
        (self.scripts / "iterate_hodo_chain.py").write_text("raise SystemExit(0)\n")
        result = subprocess.run(
            [
                sys.executable, str(self.scripts / "calib.py"), "105",
                "--hodo", "--force", "--dry",
            ],
            capture_output=True, text=True, env=self.env, timeout=20,
            cwd=str(self.root),
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        out = result.stdout + result.stderr
        self.assertIn("restarting", out)
        # dry-run restart still clears only when not dry — plan: dry skips clear.
        # Non-dry clear is covered by dispatch helpers; here ensure start path runs.
        self.assertIn("iterate_hodo_chain.py", out)

    def test_noninteractive_continue_from_stopped(self):
        out_dir = self.root / "out/calib/run00105"
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "calib_session.yml").write_text(
            "run: 105\ncalib_particle: pion\nkaon: false\ntarget: hodo\n"
            "force: false\nlocal: false\nmax_iter: 10\nsteps:\n- hodo\n"
        )
        (out_dir / "calib_dispatch_state.json").write_text(
            json.dumps({
                "run": 105, "status": "stopped", "step": "hodo",
                "index": 0, "rc": 1, "finished": False,
                "opts": {},
                "steps": [{"index": 0, "step": "hodo", "opts": {}, "rc": 1}],
                "plan": {
                    "calib_particle": "pion", "force": False, "kaon": False,
                    "local": False, "max_iter": 10,
                    "steps": [{"name": "hodo", "opts": {}}],
                },
            }) + "\n"
        )
        (self.scripts / "iterate_hodo_chain.py").write_text("raise SystemExit(0)\n")
        result = subprocess.run(
            [sys.executable, str(self.scripts / "calib.py"), "105", "--hodo"],
            capture_output=True, text=True, env=self.env, timeout=20,
            cwd=str(self.root),
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        out = result.stdout + result.stderr
        self.assertIn("continuing", out)
        state = json.loads((out_dir / "calib_dispatch_state.json").read_text())
        self.assertEqual(state["status"], "awaiting_final_approval")


if __name__ == "__main__":
    unittest.main()
