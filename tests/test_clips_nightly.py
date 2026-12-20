import json
import os
import tempfile
import unittest
from unittest import mock

try:
    from clips import nightly
except ImportError:  # fcntl is Unix only
    nightly = None


@unittest.skipIf(nightly is None, "needs a Unix host")
class TestScanCache(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.dem = os.path.join(self.dir, "a.dem")
        open(self.dem, "wb").close()
        self.cache = self.dem + ".scan.json"

    def scan(self):
        info = {"version": nightly.demo.SCAN_VERSION, "kills": []}
        with mock.patch.object(nightly.demo, "scan", return_value=info) as scan:
            out = nightly.scan_demos(self.dir)
        return out, scan

    def test_empty_cache_is_scanned_again(self):
        open(self.cache, "w").close()          # what a crash mid-write left behind
        out, scan = self.scan()
        scan.assert_called_once()
        self.assertIn(self.dem, out)
        self.assertEqual(json.load(open(self.cache))["kills"], [])

    def test_good_cache_is_used(self):
        self.scan()
        out, scan = self.scan()
        scan.assert_not_called()
        self.assertIn(self.dem, out)

    def test_write_json_leaves_no_tmp(self):
        path = os.path.join(self.dir, "x.json")
        nightly.write_json(path, {"a": 1})
        self.assertEqual(json.load(open(path)), {"a": 1})
        self.assertFalse(os.path.exists(path + ".tmp"))


if __name__ == "__main__":
    unittest.main()
