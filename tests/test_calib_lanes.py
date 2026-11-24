"""Lane split and d5 readiness."""
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


class CalibLanesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if str(REPO) not in sys.path:
            sys.path.insert(0, str(REPO))
        from common.lib import calib_lanes

        cls.lanes = calib_lanes

    def test_split_and_ready(self):
        steps = [
            "hodo_hdprm",
            "hodo_t0",
            "dc_t0",
            {"dc_t0": {"bcin": True}},
            {"d5_pass": {"pass": 1, "allow_skip": True}},
        ]
        split = self.lanes.split_steps_by_lane(steps)
        self.assertEqual(list(split), ["hodo", "bcout", "bcin", "d5"])
        self.assertEqual(len(split["hodo"]), 2)
        self.assertEqual(
            self.lanes.parallel_ready_lanes(split),
            ["hodo", "bcout", "bcin"],
        )
        status = {
            "hodo": "running", "bcout": "awaiting_final_approval",
            "bcin": "approved", "d5": "pending",
        }
        self.assertFalse(self.lanes.d5_ready(status, split))
        status["bcout"] = "approved"
        self.assertTrue(self.lanes.d5_ready(status, split))

    def test_hodo_bcin_only(self):
        split = self.lanes.split_steps_by_lane(
            ["hodo", {"dc_chamber": {"bcin": True}}],
        )
        self.assertEqual(set(split), {"hodo", "bcin"})
        self.assertFalse(
            self.lanes.d5_ready({"hodo": "running", "bcin": "approved"}, split),
        )

    def test_busy_and_overlap(self):
        busy = self.lanes.busy_lanes(
            {"hodo": "held", "bcout": "pending", "bcin": "running"},
        )
        self.assertEqual(busy, {"hodo", "bcin"})
        self.assertEqual(
            self.lanes.overlap_lanes(["bcout", "bcin"], busy),
            ["bcin"],
        )
        self.assertEqual(
            self.lanes.overlap_lanes(["bcout"], busy),
            [],
        )
        self.assertEqual(
            self.lanes.requested_lanes(
                ["hodo_hdprm", {"dc_t0": {"bcin": True}}],
            ),
            ["hodo", "bcin"],
        )

    def test_running_held_free_split(self):
        status = {
            "hodo": "held",
            "bcout": "running",
            "bcin": "running",
        }
        self.assertEqual(
            self.lanes.running_lanes(status), {"bcout", "bcin"},
        )
        self.assertEqual(self.lanes.held_lanes(status), {"hodo"})
        self.assertEqual(
            self.lanes.free_requested_lanes(["hodo", "d5"], status),
            ["d5"],
        )
        self.assertEqual(
            self.lanes.free_requested_lanes(["hodo"], status),
            [],
        )
        self.assertEqual(
            self.lanes.free_requested_lanes(
                ["hodo"], {"bcout": "running", "bcin": "running"},
            ),
            ["hodo"],
        )

    def test_complete_for_deps_and_attach_block(self):
        self.assertTrue(self.lanes.lane_complete_for_deps("done"))
        self.assertTrue(
            self.lanes.lane_complete_for_deps("awaiting_final_approval"),
        )
        self.assertFalse(self.lanes.lane_complete_for_deps("held"))
        self.assertFalse(self.lanes.lane_complete_for_deps("stopped"))
        split = self.lanes.split_steps_by_lane(
            ["dc_t0", {"dc_t0": {"bcin": True}}, "d5_align"],
        )
        self.assertFalse(
            self.lanes.d5_ready(
                {
                    "bcout": "awaiting_final_approval",
                    "bcin": "approved",
                },
                split,
            ),
        )
        self.assertTrue(
            self.lanes.d5_ready(
                {"bcout": "approved", "bcin": "approved"}, split,
            ),
        )
        self.assertTrue(
            self.lanes.d5_ready(
                {"bcout": "done", "bcin": "done"}, split,
                automatic=True,
            ),
        )
        self.assertFalse(
            self.lanes.d5_ready(
                {"bcout": "done", "bcin": "done"}, split,
            ),
        )
        self.assertEqual(
            self.lanes.free_requested_lanes(
                ["hodo", "bcin"],
                {"bcin": "stopped", "bcout": "held"},
            ),
            ["hodo"],
        )
        self.assertEqual(
            self.lanes.free_requested_lanes(
                ["bcin"],
                {"bcin": "awaiting_final_approval"},
            ),
            [],
        )


if __name__ == "__main__":
    unittest.main()
