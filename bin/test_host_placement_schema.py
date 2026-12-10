"""Guard the placement vocabulary shared by service and host policies."""
import json
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parent.parent


class HostPlacementSchemaTests(unittest.TestCase):
    def test_pinned_is_supported_without_opening_unknown_placement_classes(self):
        schema = json.loads((ROOT / "schema/host-placement-policy.v1.json").read_text())
        allowed = schema["$defs"]["host"]["properties"]["allowed_placement"]["items"]["enum"]
        self.assertEqual(set(allowed), {"pinned", "replicable"})

    def test_existing_policy_uses_known_placement_classes(self):
        schema = json.loads((ROOT / "schema/host-placement-policy.v1.json").read_text())
        allowed = set(schema["$defs"]["host"]["properties"]["allowed_placement"]["items"]["enum"])
        policy = json.loads((ROOT / "host-placement-policy.json").read_text())
        for host, settings in policy["hosts"].items():
            with self.subTest(host=host):
                self.assertLessEqual(set(settings["allowed_placement"]), allowed)


if __name__ == "__main__":
    unittest.main()
