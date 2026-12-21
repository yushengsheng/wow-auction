"""Capability boundary for focus-independent stopping, without a driver."""
import json
import unittest

import wow_auction.desktop as desktop
from tests.test_desktop import snapshot


class StopKeyCapabilityTests(unittest.TestCase):
    def test_new_stop_key_capability_and_key_survive_normal_snapshot_parsing(self):
        value = snapshot()
        value["telemetry"]["keys"] = {"stop": "F19"}
        parsed = desktop.parse_snapshot(json.dumps(value))
        self.assertEqual(parsed["telemetry"]["stopKeyVersion"], 1)
        self.assertEqual(parsed["telemetry"]["keys"]["stop"], "F19")
        desktop.check_automation_capabilities(parsed)

    def test_old_addon_remains_readable_but_cannot_start_unsafe_automation(self):
        value = snapshot()
        value["telemetry"].pop("stopKeyVersion")
        parsed = desktop.parse_snapshot(json.dumps(value))
        self.assertEqual(parsed["telemetry"]["stopKeyVersion"], 0)
        with self.assertRaisesRegex(desktop.ValidationError, "无焦点停止通道"):
            desktop.check_automation_capabilities(parsed)


if __name__ == "__main__":
    unittest.main()
