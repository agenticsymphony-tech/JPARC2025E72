"""Portal reuse must preserve a live compatible service and its SSH tunnel."""
import importlib.util
import io
import json
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

SPEC=importlib.util.spec_from_file_location("portal_reuse_test",
    Path(__file__).resolve().parents[1]/"calibration/mip_web/portal_reuse.py")
reuse=importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(reuse)


class PortalReuseTests(unittest.TestCase):
    health={"service":"e72_calib_portal","version":1,"features":["detector_review"]}

    def main_with(self,health):
        with patch.object(reuse.urllib.request,"urlopen",return_value=io.BytesIO(json.dumps(health).encode())), \
             patch.object(reuse.time,"sleep",side_effect=KeyboardInterrupt), \
             patch("sys.stdout",new_callable=io.StringIO) as output:
            rc=reuse.main(["2177","--kaon"])
        return rc,output.getvalue()

    def test_current_server_and_extra_fields_keep_tunnel_open(self):
        rc,text=self.main_with({**self.health,"features":["detector_review","future_feature"],"extra":True})
        self.assertEqual(0,rc)
        self.assertIn("existing calibration portal",text)
        self.assertIn("?run=2177&particle=K",text)

    def test_old_server_without_detector_support_never_starts_duplicate(self):
        rc,text=self.main_with({"service":"e72_calib_portal","version":1})
        self.assertEqual(2,rc)
        self.assertIn("検出器選択",text)

    def test_wrong_service_and_protocol_are_rejected(self):
        for health in ({**self.health,"service":"other"},{**self.health,"version":2},
                       {**self.health,"version":True},[],{**self.health,"features":"detector_review"}):
            with self.subTest(health=health):
                self.assertEqual(2,self.main_with(health)[0])

    def test_connection_refused_allows_only_initial_start(self):
        with patch.object(reuse.urllib.request,"urlopen",side_effect=urllib.error.URLError(ConnectionRefusedError())):
            self.assertEqual(1,reuse.main([]))

    def test_timeout_does_not_assume_port_is_free(self):
        with patch.object(reuse.urllib.request,"urlopen",side_effect=urllib.error.URLError(TimeoutError())), \
             patch("sys.stdout",new_callable=io.StringIO):
            self.assertEqual(2,reuse.main([]))

    def test_other_service_http_error_does_not_assume_port_is_free(self):
        error=urllib.error.HTTPError("http://127.0.0.1",404,"not found",{},None)
        with patch.object(reuse.urllib.request,"urlopen",side_effect=error), \
             patch("sys.stdout",new_callable=io.StringIO):
            self.assertEqual(2,reuse.main([]))

    def test_truncated_health_does_not_assume_port_is_free(self):
        with patch.object(reuse.urllib.request,"urlopen",return_value=io.BytesIO(b"{")), \
             patch("sys.stdout",new_callable=io.StringIO):
            self.assertEqual(2,reuse.main([]))


if __name__=="__main__":
    unittest.main()
