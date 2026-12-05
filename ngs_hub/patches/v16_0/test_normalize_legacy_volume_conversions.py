import json
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

from ngs_hub.patches.v16_0 import normalize_legacy_volume_conversions as migration


class TestNormalizeLegacyVolumeConversions(unittest.TestCase):
	def test_fixture_exports_keep_only_canonical_conversion_pairs(self):
		fixtures = Path(__file__).resolve().parents[2] / "fixtures"
		expected = {("mL", "uL"): 1000, ("L", "mL"): 1000}
		exports = [
			json.loads((fixtures / filename).read_text(encoding="utf-8"))
			for filename in ("03_uom_conversion_factor.json", "uom_conversion_factor.json")
		]
		self.assertEqual(*exports)
		self.assertEqual(len(exports[0]), len(expected))
		self.assertEqual({(row["from_uom"], row["to_uom"]): row["value"] for row in exports[0]}, expected)

	def test_migration_removes_exact_reciprocals_idempotently(self):
		frappe = Mock()
		records = {
			"MAT-UOM-CNV-00236": ("mL", "uL", 1000),
			"MAT-UOM-CNV-00237": ("uL", "mL", "0.001"),
			"MAT-UOM-CNV-00238": ("L", "mL", 1000),
			"MAT-UOM-CNV-00239": ("mL", "L", "0.001"),
		}
		frappe.db.exists.side_effect = lambda _, filters: records.get(filters["name"]) == (
			filters["from_uom"], filters["to_uom"], filters["value"],
		)
		frappe.delete_doc.side_effect = lambda _, name, **kwargs: records.pop(name)
		with patch.object(migration, "frappe", frappe):
			migration.execute()
			migration.execute()
		self.assertEqual(frappe.delete_doc.call_args_list, [
			call("UOM Conversion Factor", "MAT-UOM-CNV-00237", ignore_permissions=True),
			call("UOM Conversion Factor", "MAT-UOM-CNV-00239", ignore_permissions=True),
		])

	def test_migration_preserves_noncanonical_or_changed_records(self):
		frappe = Mock()
		frappe.db.exists.side_effect = [False, True, False]
		with patch.object(migration, "frappe", frappe):
			migration.execute()
		frappe.delete_doc.assert_not_called()
