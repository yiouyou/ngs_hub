"""The four legacy QC emails must not run alongside publication notices."""

import json
import unittest
from pathlib import Path


class QCNotificationFixturesTest(unittest.TestCase):
    def test_submit_time_qc_emails_are_disabled(self):
        fixture = Path(__file__).resolve().parents[1] / "ngs_hub/fixtures/server_script.json"
        scripts = {row["name"]: row for row in json.loads(fixture.read_text(encoding="utf-8"))}
        for kind in ("DNAseq", "RNAseq", "SingleCell", "Meta"):
            with self.subTest(kind=kind):
                script = scripts[f"Send Email on {kind} LIB QC PASS"]
                self.assertEqual(script["reference_doctype"], f"NGS {kind} Library Construction")
                self.assertEqual(script["doctype_event"], "After Submit")
                self.assertEqual(script["disabled"], 1)
