import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class Entry(unittest.TestCase):
    def test_copies_twice_byte_for_byte(self):
        with tempfile.TemporaryDirectory() as d:
            shutil.copy(os.path.join(ROOT, "main.py"), d)
            raw = b'{"handle": "fixture",\r\n "note": "test fixture, not a receipt \xc3\xa9"}\n'
            with open(os.path.join(d, "PREDICTED.json"), "wb") as f:
                f.write(raw)
            for _ in range(2):
                subprocess.run([sys.executable, "-c", "import main; main.main('out')"], cwd=d, check=True)
                with open(os.path.join(d, "out", "PREDICTED.json"), "rb") as f:
                    self.assertEqual(f.read(), raw)
