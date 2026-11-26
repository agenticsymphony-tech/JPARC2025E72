"""Run with python3 -m unittest discover -s tests -v."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO = Path(__file__).resolve().parents[1]


class DcQaPathTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        lib = self.root / "common/lib"
        lib.mkdir(parents=True)
        (lib / "__init__.py").touch()
        self.out = self.root / "out"
        (lib / "config.py").write_text(
            "from pathlib import Path\n"
            f"OUTPUT_DIR = Path({str(self.out)!r})\n"
        )
        for name in ("dc_qa_slack.py", "local_notify_config.py", "slack_notify.py",
                     "hodo_qa_pdf.py", "qa_session.py", "calib_state_io.py"):
            shutil.copy(REPO / "common/lib" / name, lib)
        self.env = {**os.environ, "PYTHONPATH": str(self.root)}

    def py(self, code):
        return subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True, text=True, env=self.env, timeout=30,
            cwd=str(self.root))

    def test_bcout_and_bcin_names(self):
        result = self.py(
            "from common.lib import dc_qa_slack as m\n"
            "print([p.name for p in m.source_paths(2580, 't0')])\n"
            "print([p.name for p in m.source_paths(2580, 'drift', bcin=True, kaon=True)])\n"
            "print([p.name for p in m.source_paths(2580, 'reso', all_chambers=True)])\n"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.strip().splitlines()
        self.assertEqual(lines[0], "['run02580_BLC2_TDC_Pi.pdf']")
        self.assertEqual(lines[1], "['run02580_BLC1_DRIFT_K.pdf']")
        self.assertEqual(
            lines[2],
            "['run02580_BLC1_pull_Pi.pdf', 'run02580_BLC2_pull_Pi.pdf']",
        )

    def test_dry_run(self):
        result = self.py(
            "from common.lib import dc_qa_slack as m\n"
            "ok, msg = m.post_dc_qa(1, 'resi', dry_run=True)\n"
            "print(ok); print(msg)\n"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("True", result.stdout)
        self.assertIn("dry-run", result.stdout)

    def test_qa_only_caption_is_explicit(self):
        from common.lib import dc_qa_slack

        pdf = self.root / "run00001_BLC2_pull_K.pdf"
        pdf.write_bytes(b"%PDF-test")
        manifest = {"meta": {"qa_only": True, "fit_rc": 0}}
        with mock.patch.object(dc_qa_slack.slack_notify, "post_pdf", return_value=(True, "posted")) as post:
            ok, message = dc_qa_slack.post_dc_qa(
                1, "reso", kaon=True, manifest=manifest, pdf_paths=[pdf],
            )
        self.assertTrue(ok, message)
        self.assertIn("posted", message)
        caption = post.call_args.args[3]
        self.assertIn("QA-only", caption)
        self.assertIn("書き換えていません", caption)


class RunDcprmSlackRcTests(unittest.TestCase):
    def setUp(self):
        from common.lib import config
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        output_patch = mock.patch.object(config, "OUTPUT_DIR", Path(self.scratch.name))
        output_patch.start()
        self.addCleanup(output_patch.stop)

    def test_after_qa_slack_holds_on_delivery_failure(self):
        if str(REPO) not in sys.path:
            sys.path.insert(0, str(REPO))
        from calibration.scripts import run_dcprm as rd
        from common.lib import runner

        class Args:
            kaon = False
            bcin = False
            all = False

        with mock.patch.object(
            rd.slack_notify, "try_notify_failure", return_value=(True, "mocked"),
        ) as notify, mock.patch.object(
            rd.dc_qa_slack, "try_post_after_dcprm",
            return_value=(False, "network down"),
        ), mock.patch.object(rd.runner, "info"), mock.patch.object(
            rd.runner, "warn"
        ) as warn:
            rc = rd.after_qa_slack(1, "t0", Args(), runner.EXIT_OK)
        self.assertEqual(rc, runner.EXIT_CHECK)
        notify.assert_called_once()
        warn.assert_called()
        self.assertIn("Slack", warn.call_args[0][0])


class RunDcprmQaOnlyTests(unittest.TestCase):
    def test_qa_only_is_limited_to_reso(self):
        if str(REPO) not in sys.path:
            sys.path.insert(0, str(REPO))
        from calibration.scripts import run_dcprm as rd

        with mock.patch.object(sys, "argv", ["run_dcprm.py", "1", "t0", "--qa-only"]), \
             mock.patch.object(rd.runner, "fail", side_effect=SystemExit(1)) as fail:
            with self.assertRaises(SystemExit):
                rd.main()
        fail.assert_called_once_with("--all, --separate, and --qa-only are for mode reso only")

    def test_reso_qa_only_skips_resolution_update(self):
        if str(REPO) not in sys.path:
            sys.path.insert(0, str(REPO))
        from calibration.scripts import run_dcprm as rd
        from common.lib import runner

        class Args:
            all = False
            bcin = True
            kaon = True
            force = False
            qa_only = True
            debug = False
            separate = False

        root = Path("/decode/run00001_BcIn.root")
        session = {"meta": {}}
        with mock.patch.object(rd.runner, "require_bins", return_value=("/bin/BLC_pull",)), \
             mock.patch.object(rd.runner, "input_root", return_value=root) as input_root, \
             mock.patch.object(rd.runner, "step"), mock.patch.object(rd.runner, "sh") as run_fit, \
             mock.patch.object(rd.runner, "update_param") as update_param, \
             mock.patch.object(rd, "_dc_session", return_value=session), \
             mock.patch.object(rd, "after_qa_slack", return_value=runner.EXIT_OK) as post_qa:
            rc = rd.do_reso(1, "K", Args())

        self.assertEqual(rc, runner.EXIT_OK)
        input_root.assert_called_once_with(1, "BcIn", "K", False)
        run_fit.assert_called_once_with(f"/bin/BLC_pull {root} K")
        update_param.assert_not_called()
        post_qa.assert_called_once_with(1, "reso", mock.ANY, runner.EXIT_OK, session=session)
        self.assertTrue(session["meta"]["qa_only"])

    def test_qa_only_cannot_be_combined_with_debug(self):
        if str(REPO) not in sys.path:
            sys.path.insert(0, str(REPO))
        from calibration.scripts import run_dcprm as rd

        with mock.patch.object(sys, "argv", ["run_dcprm.py", "1", "reso", "--qa-only", "--debug"]), \
             mock.patch.object(rd.runner, "fail", side_effect=SystemExit(1)) as fail:
            with self.assertRaises(SystemExit):
                rd.main()
        fail.assert_called_once_with("--qa-only and --debug are separate modes; do not combine them")


class DcSealWithoutSlackTests(unittest.TestCase):
    def test_seals_when_slack_disabled(self):
        if str(REPO) not in sys.path:
            sys.path.insert(0, str(REPO))
        from common.lib import config, dc_qa_slack, qa_session

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        out = root / "out"
        param = root / "param"
        img = out / "img/run00001"
        img.mkdir(parents=True)
        pdir = param / "DCTDC" / "e72"
        pdir.mkdir(parents=True)
        pfile = pdir / "DCTdcParam_run00001_Pi"
        pfile.write_bytes(b"tdc")
        pdf = img / "run00001_BLC2_TDC_Pi.pdf"
        pdf.write_bytes(b"%PDF-before")
        old = {
            "OUTPUT_DIR": config.OUTPUT_DIR,
            "PARAM_DIR": config.PARAM_DIR,
            "SUB_DIR": config.SUB_DIR,
        }
        config.OUTPUT_DIR = out
        config.PARAM_DIR = param
        config.SUB_DIR = "e72"
        self.addCleanup(lambda: [setattr(config, k, v) for k, v in old.items()])
        session = qa_session.begin(
            1, "dc_t0", [pdf],
            input_path=None,
            meta={"family": "dc", "mode": "t0", "particle": "pion", "bcin": False},
        )
        # Simulate fit rewriting the PDF.
        pdf.write_bytes(b"%PDF-after-fit")
        with mock.patch.object(
            dc_qa_slack, "load_slack_config", return_value=({}, "disabled"),
        ), mock.patch.object(dc_qa_slack, "post_dc_qa") as post:
            ok, msg = dc_qa_slack.try_post_after_dcprm(1, "t0", session=session)
        self.assertTrue(ok, msg)
        self.assertIn("slack skip", msg)
        post.assert_not_called()
        man = out / "calib/run00001/qa_manifests" / f"{session['exec_id']}.json"
        self.assertTrue(man.is_file())
        sealed = out / "calib/run00001/qa_manifests" / session["exec_id"] / pdf.name
        self.assertTrue(sealed.is_file())

    def test_qa_only_manifest_has_no_written_param(self):
        if str(REPO) not in sys.path:
            sys.path.insert(0, str(REPO))
        from common.lib import config, dc_qa_slack, qa_session

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        out = root / "out"
        param = root / "param"
        img = out / "img/run00001"
        img.mkdir(parents=True)
        pdir = param / "DCGEO" / "e72"
        pdir.mkdir(parents=True)
        pfile = pdir / "DCGeomParam_run00001_K"
        pfile.write_text("test geometry")
        pdf = img / "run00001_BLC2_pull_K.pdf"
        pdf.write_bytes(b"%PDF-before")
        old = {
            "OUTPUT_DIR": config.OUTPUT_DIR,
            "PARAM_DIR": config.PARAM_DIR,
            "SUB_DIR": config.SUB_DIR,
        }
        config.OUTPUT_DIR = out
        config.PARAM_DIR = param
        config.SUB_DIR = "e72"
        self.addCleanup(lambda: [setattr(config, key, value) for key, value in old.items()])
        session = qa_session.begin(
            1, "dc_reso", [pdf], meta={
                "family": "dc", "mode": "reso", "particle": "kaon",
                "bcin": False, "qa_only": True, "fit_rc": 0,
            },
        )
        qa_session.attach_params(session, [pfile], role="fit_input")
        pdf.write_bytes(b"%PDF-after-fit")
        with mock.patch.object(
            dc_qa_slack, "load_slack_config", return_value=({}, "disabled"),
        ), mock.patch("common.lib.dcgeo_scope.manifest_scope", return_value={"schema": 1}):
            ok, msg = dc_qa_slack.try_post_after_dcprm(
                1, "reso", kaon=True, session=session,
            )
        self.assertTrue(ok, msg)
        manifest_path = out / "calib/run00001/qa_manifests" / f"{session['exec_id']}.json"
        manifest = qa_session.load_manifest(manifest_path)
        self.assertTrue(manifest["meta"]["qa_only"])
        self.assertEqual(manifest["params_written"], [])
        self.assertEqual([entry["role"] for entry in manifest["params"]], ["fit_input"])


if __name__ == "__main__":
    unittest.main()
