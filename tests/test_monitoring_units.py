"""Isolated monitoring-module tests; dependencies are replaced with stubs."""

import copy
import unittest
from unittest.mock import Mock

from monitoring.access import AccessControl
from monitoring.alarms import AlarmManager
from monitoring.health import HealthMonitor
from monitoring.inventory import InventoryMonitor


class MemoryStore:
    def __init__(self):
        self.records = {}
        self.audit = Mock()

    def get(self, kind, key):
        return copy.deepcopy(self.records.get((kind, key)))

    def save(self, kind, key, value):
        self.records[(kind, key)] = copy.deepcopy(value)

    def list(self, kind):
        return [copy.deepcopy(value) for (category, _), value in self.records.items()
                if category == kind]


CABINETS = {"A": {"ward": "Ward 1"}, "B": {"ward": "Ward 1"}}


class MonitoringUnitTests(unittest.TestCase):
    def setUp(self):
        self.store = MemoryStore()

    def test_unit_01_communication_timeout_boundary(self):
        """FR-COM-02, SR-MON-01: loss begins at the timeout, not before."""
        health = HealthMonitor(self.store, CABINETS, 15)
        health.record_valid_update("A", 100, "healthy")
        self.assertEqual(health.get_cabinet_status("A", 114)["communication_status"], "Connected")
        lost = health.get_cabinet_status("A", 115)
        self.assertEqual((lost["status"], lost["last_valid_update"]), ("Communication Lost", 100))

    def test_unit_02_recovery_requires_reported_health(self):
        """FR-HLT-03: after timeout a health message restores reported status."""
        health = HealthMonitor(self.store, CABINETS, 15)
        health.record_valid_update("A", 100, "healthy")
        self.assertEqual(health.get_cabinet_status("A", 115)["status"], "Communication Lost")
        health.record_valid_update("A", 116)
        self.assertEqual(health.get_cabinet_status("A", 116)["status"], "Unknown")
        health.record_valid_update("A", 117, "issue")
        self.assertEqual(health.get_cabinet_status("A", 117)["status"], "Needs Attention")

    def test_unit_03_threshold_and_unknown(self):
        """FR-INV-01/02: below threshold is low; equal is not; missing is unknown."""
        access = Mock(); access.authorize.return_value = True
        inventory = InventoryMonitor(self.store, access, CABINETS, {"insulin": 5, "morphine": 3})
        inventory.update_inventory("A", {"insulin": 4}, 100, 100, sequence=1)
        items = {v["medication_id"]: v for v in inventory.get_inventory("staff", ["A"], 100)[0]["items"]}
        self.assertEqual((items["insulin"]["quantity"], items["insulin"]["low_stock"]), (4, True))
        self.assertEqual((items["morphine"]["quantity"], items["morphine"]["low_stock"]), (None, None))
        inventory.update_inventory("A", {"insulin": 5}, 101, 101, sequence=2)
        item = inventory.get_inventory("staff", ["A"], 101)[0]["items"][0]
        self.assertEqual((item["quantity"], item["low_stock"]), (5, False))

    def test_unit_04_inventory_rejects_old_and_equal_sequence(self):
        """FR-INV-02, SR-MON-03: snapshots cannot go backwards or repeat."""
        inventory = InventoryMonitor(self.store, Mock(), CABINETS, {"insulin": 5})
        self.assertTrue(inventory.update_inventory("A", {"insulin": 4}, 100, 100, sequence=10))
        for seq in (9, 10):
            self.assertFalse(inventory.update_inventory("A", {"insulin": 8}, 101, 101, sequence=seq))
        self.assertEqual(self.store.get("inventory", "A")["quantities"], {"insulin": 4})

    def test_unit_05_role_and_cabinet_scope(self):
        """FR-AUT-01, SR-MON-04: both role and cabinet scope must allow access."""
        users = {"nurse": {"role": "nurse", "cabinets": ["A"]}}
        access = AccessControl(self.store, users, {"nurse": ["view_inventory"]}, CABINETS)
        self.assertTrue(access.authorize("nurse", "view_inventory", "A", 100))
        self.assertFalse(access.authorize("nurse", "view_inventory", "B", 100))
        self.assertFalse(access.authorize("nurse", "send_information", "A", 100))
        self.assertEqual(self.store.audit.call_count, 3)

    def test_unit_06_alarm_ack_clear_and_reactivate(self):
        """FR-ALM-02/03/04: acknowledgement, clear and recurring condition."""
        access = Mock(); access.authorize.return_value = True
        alarms = AlarmManager(self.store, access, CABINETS)
        self.assertTrue(alarms.apply_alarm("A", "jam", "Critical", 100, 100, sequence=1))
        self.assertTrue(alarms.acknowledge("nurse", "A", "jam", 101))
        record = alarms.list_alarms("nurse", "Ward 1", 101)[0]
        self.assertEqual((record["state"], record["acknowledged_by"], record["acknowledged_at"]), ("Acknowledged", "nurse", 101))
        self.assertTrue(alarms.apply_alarm("A", "jam", "Critical", 102, 102, sequence=2, cleared=True))
        self.assertEqual(self.store.get("alarms", alarms._key("A", "jam"))["state"], "Cleared")
        self.assertEqual(alarms.list_alarms("nurse", "Ward 1", 102), [])
        self.assertTrue(alarms.apply_alarm("A", "jam", "Critical", 103, 103, sequence=3))
        record = alarms.list_alarms("nurse", "Ward 1", 103)[0]
        self.assertEqual((record["state"], record["acknowledged_by"], record["acknowledged_at"]), ("Active", None, None))


if __name__ == "__main__":
    unittest.main()
