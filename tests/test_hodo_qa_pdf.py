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


def _make_pdf(path, pages):
    """Minimal multi-page PDF via ghostscript."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    # one blank page repeated
    cmd = [
        "gs", "-q", "-dNOPAUSE", "-dBATCH", "-sDEVICE=pdfwrite",
        f"-sOutputFile={path}",
    ]
    for _ in range(pages):
        cmd.append("-c")
        cmd.append("showpage")
    subprocess.run(cmd, check=True, timeout=30)


class HodoQaPdfTests(unittest.TestCase):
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
            "HODO_DETECTORS = {\n"
            "  'hdprm': {'beam': ['BHT', 'BH2', 'CVC'], 'ftof': ['BHT', 'CVC']},\n"
            "  'hdphc': {'beam': ['BHT'], 'ftof': ['BHT', 'CVC']},\n"
            "}\n"
            "def hodo_detectors(mode, ftof):\n"
            "  return HODO_DETECTORS[mode]['ftof' if ftof else 'beam']\n"
        )
        shutil.copy(REPO / "common/lib/hodo_qa_pdf.py", lib)
        shutil.copy(REPO / "common/lib/qa_session.py", lib)
        self.env = {**os.environ, "PYTHONPATH": str(self.root)}

    def py(self, code):
        return subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True, text=True, env=self.env, timeout=60,
            cwd=str(self.root))

    def test_missing_pdf_fails(self):
        result = self.py(
            "from common.lib import hodo_qa_pdf as m\n"
            "ok, msg, _ = m.merge(1, 'hdprm')\n"
            "print(ok); print(msg)\n"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.strip().splitlines()
        self.assertEqual(lines[0], "False")
        self.assertIn("missing PDF", lines[1])

    def test_merge_order_and_page_count(self):
        img = self.out / "img/run00001"
        _make_pdf(img / "run00001_BHT_HDPRM_Pi.pdf", 2)
        _make_pdf(img / "run00001_BH2_HDPRM_Pi.pdf", 3)
        _make_pdf(img / "run00001_CVC_HDPRM_Pi.pdf", 1)
        result = self.py(
            "from common.lib import hodo_qa_pdf as m\n"
            "ok, msg, out = m.merge(1, 'hdprm')\n"
            "print(ok); print(out); print(m.pdf_page_count(out)); print(msg)\n"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.strip().splitlines()
        self.assertEqual(lines[0], "True")
        self.assertTrue(lines[1].endswith("run00001_hodo_hdprm_Pi.pdf"))
        self.assertEqual(lines[2], "6")
        # originals kept
        self.assertTrue((img / "run00001_BHT_HDPRM_Pi.pdf").is_file())
        self.assertTrue((img / "run00001_BH2_HDPRM_Pi.pdf").is_file())
        self.assertTrue((img / "run00001_CVC_HDPRM_Pi.pdf").is_file())

    def test_session_merges_fresh_sources_and_marks_stale_or_missing(self):
        from common.lib import hodo_qa_pdf, qa_session

        with mock.patch.object(hodo_qa_pdf.config, "OUTPUT_DIR", self.out), \
             mock.patch.object(
                 hodo_qa_pdf.config, "hodo_detectors",
                 return_value=["BHT", "BH2", "CVC"],
             ):
            return self._check_partial_merge(hodo_qa_pdf, qa_session)

    def _check_partial_merge(self, hodo_qa_pdf, qa_session):
        img = self.out / "img/run00003"
        bht = img / "run00003_BHT_HDPRM_Pi.pdf"
        bh2 = img / "run00003_BH2_HDPRM_Pi.pdf"
        cvc = img / "run00003_CVC_HDPRM_Pi.pdf"
        _make_pdf(bht, 1)
        _make_pdf(bh2, 1)
        session = qa_session.begin(3, "hdprm", hodo_qa_pdf.source_paths(3, "hdprm", False))
        _make_pdf(bh2, 2)

        ok, message, out = hodo_qa_pdf.merge(3, "hdprm", session=session)

        self.assertTrue(ok, message)
        self.assertEqual(hodo_qa_pdf.pdf_page_count(out), 2)
        self.assertIn("stale: run00003_BHT_HDPRM_Pi.pdf", message)
        self.assertIn("missing: run00003_CVC_HDPRM_Pi.pdf", message)
        self.assertEqual(
            session["meta"]["partial_qa"]["omitted"],
            ["stale: run00003_BHT_HDPRM_Pi.pdf", "missing: run00003_CVC_HDPRM_Pi.pdf"],
        )

    def test_session_with_no_fresh_source_does_not_publish_partial_pdf(self):
        from common.lib import hodo_qa_pdf, qa_session

        with mock.patch.object(hodo_qa_pdf.config, "OUTPUT_DIR", self.out), \
             mock.patch.object(
                 hodo_qa_pdf.config, "hodo_detectors",
                 return_value=["BHT", "BH2", "CVC"],
             ):
            return self._check_no_fresh_merge(hodo_qa_pdf, qa_session)

    def _check_no_fresh_merge(self, hodo_qa_pdf, qa_session):
        img = self.out / "img/run00004"
        bht = img / "run00004_BHT_HDPRM_Pi.pdf"
        bh2 = img / "run00004_BH2_HDPRM_Pi.pdf"
        cvc = img / "run00004_CVC_HDPRM_Pi.pdf"
        _make_pdf(bht, 1)
        _make_pdf(bh2, 1)
        _make_pdf(cvc, 1)
        session = qa_session.begin(4, "hdprm", hodo_qa_pdf.source_paths(4, "hdprm", False))
        target = self.out / "img/run00004/run00004_hodo_hdprm_Pi.pdf"
        target.write_text("previous output")

        ok, message, out = hodo_qa_pdf.merge(4, "hdprm", session=session)

        self.assertFalse(ok)
        self.assertIn("no fresh Hodo QA PDF", message)
        self.assertEqual(out, target)
        self.assertEqual(target.read_text(), "previous output")

    def test_hdphc_merge_keeps_original_detector_histograms(self):
        from common.lib import hodo_qa_pdf

        with mock.patch.object(hodo_qa_pdf.config, "OUTPUT_DIR", self.out), \
             mock.patch.object(
                 hodo_qa_pdf.config, "hodo_detectors",
                 return_value=["BHT", "BH2", "T1"],
             ):
            img = self.out / "img/run00005"
            _make_pdf(img / "run00005_BHT_PHC_K.pdf", 2)
            _make_pdf(img / "run00005_BH2_PHC_K.pdf", 3)
            _make_pdf(img / "run00005_T1_PHC_K.pdf", 1)
            shared = img / "run00005_PHC_Shared_K.pdf"
            cover = img / "run00005_hodo_selection_hdphc_K.pdf"
            btof = img / "run00005_hodo_btof0.pdf"
            _make_pdf(shared, 4)
            _make_pdf(cover, 1)
            _make_pdf(btof, 1)
            session = {
                "before": {},
                "meta": {"extra_qa_paths": [str(shared), str(cover)]},
            }

            from common.lib import hodo_btof_qa
            with mock.patch.object(
                hodo_btof_qa, "ensure_btof0_pdf",
                return_value=(True, "reuse run00005_hodo_btof0.pdf", btof),
            ):
                dry_ok, listing, _ = hodo_qa_pdf.merge(
                    5, "hdphc", kaon=True, dry_run=True, session=session,
                )
                ok, message, out = hodo_qa_pdf.merge(
                    5, "hdphc", kaon=True, session=session,
                )

        self.assertTrue(dry_ok, listing)
        self.assertLess(
            listing.index("run00005_hodo_btof0.pdf"),
            listing.index("run00005_hodo_selection_hdphc_K.pdf"),
        )
        self.assertLess(
            listing.index("run00005_hodo_selection_hdphc_K.pdf"),
            listing.index("run00005_BHT_PHC_K.pdf"),
        )
        self.assertNotIn("run00005_PHC_Shared_K.pdf", listing)
        self.assertTrue(ok, message)
        self.assertEqual(hodo_qa_pdf.pdf_page_count(out), 8)
        self.assertEqual(out.name, "run00005_hodo_hdphc_K.pdf")

    def test_hdphc_btof0_uses_group_input_root(self):
        result = self.py(
            "import sys, types\n"
            "fake = types.ModuleType('common.lib.hodo_btof_qa')\n"
            "fake.ensure_btof0_pdf = lambda run, **kw: (True, str(kw.get('root_path')), None)\n"
            "sys.modules['common.lib.hodo_btof_qa'] = fake\n"
            "from common.lib import hodo_qa_pdf as m\n"
            "print(m.prepend_btof0_source(2601, [], root_path='/scratch/merged.root')[1])\n"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("/scratch/merged.root", result.stdout)

    def test_ftof_detector_set(self):
        img = self.out / "img/run00002"
        _make_pdf(img / "run00002_BHT_HDPRM_Pi.pdf", 1)
        _make_pdf(img / "run00002_CVC_HDPRM_Pi.pdf", 1)
        result = self.py(
            "from common.lib import hodo_qa_pdf as m\n"
            "srcs = m.source_paths(2, 'hdprm', False, True)\n"
            "print([p.name for p in srcs])\n"
            "ok, msg, out = m.merge(2, 'hdprm', ftof=True)\n"
            "print(ok, out.name if out else None)\n"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("['run00002_BHT_HDPRM_Pi.pdf', 'run00002_CVC_HDPRM_Pi.pdf']",
                      result.stdout)
        self.assertIn("run00002_hodo_hdprm_ftof_Pi.pdf", result.stdout)


if __name__ == "__main__":
    unittest.main()
