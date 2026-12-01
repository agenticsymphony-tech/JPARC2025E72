"""caliblist DEFAULT+RUN loader and particle aliases."""
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


class CalibListTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        if str(REPO) not in sys.path:
            sys.path.insert(0, str(REPO))
        sys.path.insert(0, str(REPO / "calibration" / "scripts"))
        from common.lib import calib_list
        import calib_session as cs

        self.calib_list = calib_list
        self.cs = cs

    def test_particle_aliases(self):
        self.assertEqual(self.cs.normalize_calib_particle("pi"), "pion")
        self.assertEqual(self.cs.normalize_calib_particle("K"), "kaon")
        self.assertEqual(self.cs.normalize_beam_particle("p"), "proton")

    def test_d5_forces_bc(self):
        steps, target = self.cs.steps_from_flags(d5=True)
        self.assertEqual(target, "chamber")
        self.assertEqual(len(steps), 3)

    def test_load_caliblist(self):
        path = Path(self.tmp.name) / "batch.yml"
        path.write_text(
            "DEFAULT:\n"
            "  calib_particle: pi\n"
            "  hodo: true\n"
            "  local: false\n"
            "RUN:\n"
            "  10:\n"
            "  11:\n"
            "    calib_particle: k\n"
            "    d5: true\n"
            "    local: true\n",
            encoding="utf-8",
        )
        entries = self.calib_list.load_caliblist(path)
        self.assertEqual(len(entries), 2)
        run0, opts0 = entries[0]
        self.assertEqual(run0, 10)
        self.assertEqual(opts0["calib_particle"], "pi")
        self.assertTrue(opts0["hodo"])
        self.assertFalse(opts0["d5"])
        self.assertEqual(opts0["hdphc_iter"], 10)
        run1, opts1 = entries[1]
        self.assertEqual(run1, 11)
        self.assertEqual(opts1["calib_particle"], "k")
        self.assertTrue(opts1["d5"])
        self.assertTrue(opts1["bcin"])
        self.assertTrue(opts1["bcout"])
        self.assertTrue(opts1["local"])

    def test_hodo_group_list_routes_hodo_once_and_keeps_per_run_dc(self):
        import json
        from unittest.mock import patch
        import calib

        path = Path(self.tmp.name) / "htof.yml"
        path.write_text(
            "DEFAULT:\n  calib_particle: pi\n  local: true\n"
            "  bcout: false\n  bcin: false\n  d5: false\n  hodo: true\n"
            "RUN:\n  2601: {bcout: true}\n  2602: {bcin: true}\n  2603: {}\n"
            "HODO_GROUP:\n  runs: [2601, 2602, 2603]\n"
            "  representative_run: 2601\n  calib_particle: pion\n",
            encoding="utf-8",
        )
        launched = []

        class Child:
            pass

        def capture_pool(entries, *, spawn, **_kwargs):
            for run, opts in entries:
                spawn(run, opts)
            return 0, [(run, 0) for run, _opts in entries]

        def capture_popen(argv, **_kwargs):
            launched.append((int(argv[argv.index(str(calib.CALIB_SCRIPT)) + 1]),
                             json.loads(argv[argv.index("--list-entry") + 1])))
            return Child()

        with patch.object(calib.subprocess, "Popen", side_effect=capture_popen), \
             patch.object(calib.calib_runlist, "tdc_windows_ready", return_value=(True, None, "configured")), \
             patch.object(calib.calib_list, "run_caliblist_pool", side_effect=capture_pool):
            with self.assertRaises(SystemExit) as raised:
                calib.do_list(path, cli_local=True)
        self.assertEqual(raised.exception.code, 0)
        entries = {run: opts for run, opts in launched}
        self.assertEqual(set(entries), {2601, 2602})
        self.assertEqual(entries[2601]["hodo_group_config"], str(path.resolve()))
        self.assertTrue(entries[2601]["hodo"])
        self.assertTrue(entries[2601]["bcout"])
        self.assertFalse(entries[2602]["hodo"])
        self.assertTrue(entries[2602]["bcin"])

    def test_list_entry_keeps_hodo_group_config_on_hodo_only(self):
        from types import SimpleNamespace
        import calib

        args = SimpleNamespace(
            hodo=True, bcout=False, bcin=False, d5=True, auto=False,
            list_entry={"hodo_group_config": "/tmp/htof.yml"},
            hodo_group_config="/tmp/htof.yml",
        )
        steps, _target = calib.steps_for_args(
            args, hdphc_iter=2, max_iter=10,
        )
        expanded = self.cs.expand_coarse_steps(steps, auto=False, hdphc_iter=2)
        self.assertEqual(
            expanded[0], {"hodo_hdprm": {"group_config": "/tmp/htof.yml"}},
        )
        self.assertEqual(
            expanded[1], {"hodo_t0": {"group_config": "/tmp/htof.yml"}},
        )
        self.assertTrue(all(
            step.get("hodo_hdphc", {}).get("group_config") == "/tmp/htof.yml"
            for step in expanded[2:4]
        ))
        self.assertEqual(
            expanded[4],
            {"hodo_hdphc_adopt": {"adopt": "auto", "group_config": "/tmp/htof.yml"}},
        )
        self.assertEqual(expanded[5], "dc_t0")

    def test_group_config_expands_to_every_hodo_fine_step(self):
        steps = self.cs.expand_coarse_steps(
            [{"hodo": {"group_config": "/tmp/htof.yml"}}],
            auto=False, hdphc_iter=2,
        )
        self.assertEqual(len(steps), 5)
        self.assertEqual(steps[0], {"hodo_hdprm": {"group_config": "/tmp/htof.yml"}})
        self.assertEqual(steps[1], {"hodo_t0": {"group_config": "/tmp/htof.yml"}})
        hdphc_steps = [step["hodo_hdphc"] for step in steps[2:4]]
        self.assertEqual([row["hdphc_round"] for row in hdphc_steps], [1, 2])
        self.assertTrue(all(row["group_config"] == "/tmp/htof.yml" for row in hdphc_steps))
        self.assertEqual(steps[4], {"hodo_hdphc_adopt": {"adopt": "auto", "group_config": "/tmp/htof.yml"}})

    def test_pool_local_cap(self):
        alive = set()
        local_of = {}
        peak_local = {"n": 0}
        spawn_order = []
        age = {}

        class Handle:
            def __init__(self, run):
                self.run = run

        def spawn(run, opts):
            local = bool(opts.get("local"))
            local_of[run] = local
            spawn_order.append(run)
            alive.add(run)
            age[run] = 0
            n_local = sum(1 for r in alive if local_of.get(r))
            peak_local["n"] = max(peak_local["n"], n_local)
            return Handle(run)

        def is_alive(handle):
            # Age every alive run once per outer-style sweep: finish bsub
            # immediately; finish locals after they have been alive one reap.
            for r in list(alive):
                age[r] = age.get(r, 0) + 1
                if not local_of.get(r) or age[r] > 1:
                    alive.discard(r)
            return handle.run in alive

        entries = [
            (1, {"local": True}),
            (2, {"local": True}),
            (3, {"local": True}),
            (4, {"local": False}),
            (5, {"local": True}),
        ]
        agg, finished = self.calib_list.run_caliblist_pool(
            entries,
            max_parallel_local=2,
            spawn=spawn,
            poll_s=0.0,
            is_alive=is_alive,
            wait_rc=lambda h: 0,
        )
        self.assertEqual(agg, 0)
        self.assertEqual(len(finished), 5)
        self.assertLessEqual(peak_local["n"], 2)
        self.assertEqual(set(spawn_order), {1, 2, 3, 4, 5})
        self.assertLess(spawn_order.index(4), spawn_order.index(5))

    def test_beam_caliblist_resolves_without_existing_userparam(self):
        from common.lib import beam_run_condition

        entries = self.calib_list.load_caliblist(
            REPO / "calibration/caliblist/beam_table_2489_2535.yml",
        )
        _, ranges = beam_run_condition.load_table(
            REPO / "calibration/config/beam_run_condition.yml",
        )
        self.assertEqual(len(entries), 16)
        for run, _ in entries:
            condition = beam_run_condition.find_in_ranges(ranges, run)
            self.assertIsNotNone(condition, f"missing beam condition: run{run:05d}")
            self.assertGreater(condition["momentum_gev_c"], 0)
            self.assertEqual(condition["charge"], -1 if run <= 2514 else 1)


if __name__ == "__main__":
    unittest.main()
