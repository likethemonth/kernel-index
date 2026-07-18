from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from kernel_index.index import IndexValidationError, build_index, load_app, validate_app


ROOT = Path(__file__).resolve().parents[1]


class IndexTests(unittest.TestCase):
    def test_whatsapp_index_loads_and_translates_regions(self) -> None:
        app = load_app(ROOT / "apps" / "whatsapp.json")
        self.assertEqual(app.app_id, "whatsapp")
        self.assertEqual(app.region("message_body", (2110, 418)), (2554, 466, 836, 700))
        self.assertEqual(app.anchor("profile_done", (2110, 418)), (3054, 1043))

    def test_validation_rejects_missing_contract(self) -> None:
        with self.assertRaises(IndexValidationError):
            validate_app({"schema_version": 1}, "broken.json")

    def test_build_is_deterministic(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            first = Path(directory) / "first.json"
            second = Path(directory) / "second.json"
            build_index(ROOT / "apps", first)
            build_index(ROOT / "apps", second)
            self.assertEqual(first.read_bytes(), second.read_bytes())
            compiled = json.loads(first.read_text())
            self.assertEqual(list(compiled["applications"]), ["whatsapp"])


if __name__ == "__main__":
    unittest.main()
