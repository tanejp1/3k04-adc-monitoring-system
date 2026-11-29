"""Safety checks using the gateway, monitoring modules, and temporary storage."""

import os
import tempfile
import unittest
from unittest.mock import patch

import registry
from gateway import Gateway
from monitoring import AccessControl, AlarmManager, HealthMonitor, InventoryMonitor
from monitoring.storage import SQLiteStore


class SafetyBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = SQLiteStore(os.path.join(self.tmp.name, "test.db"))
        users = {"nurse_a": {"role": "nurse", "cabinets": ["A"]},
                 "limited": {"role": "limited", "cabinets": ["A"]},
                 "admin": {"role": "admin", "cabinets": None}}
        roles = {"nurse": ["view_inventory", "view_history", "view_alarms"],
                 "limited": ["view_alarms"],
                 "admin": ["view_inventory", "view_history", "view_alarms", "send_information"]}
        self.access = AccessControl(self.store, users, roles, registry.CABINETS)
        self.alarms = AlarmManager(self.store, self.access, registry.CABINETS)
        self.health = HealthMonitor(self.store, registry.CABINETS, 15)
        self.inventory = InventoryMonitor(self.store, self.access, registry.CABINETS,
                                          {"insulin": 5}, self.health)
        self.gateway = Gateway(self.store, self.alarms, self.health, self.inventory,
                               self.access, {"insulin": 5}, ("Critical", "Warning", "Info"))

    def message(self, event_id, cabinet="A", kind="inventory", sequence=1, payload=None):
        return {"version": 1, "event_id": event_id, "cabinet_id": cabinet, "type": kind,
                "occurred_at": 100, "sequence": sequence,
                "payload": {"quantities": {"insulin": 4}} if payload is None else payload}

    def test_11_inventory_scope_allowed_and_denied(self):
        """SR-MON-04 / FR-AUT-01: an unauthorized cabinet returns no inventory."""
        self.gateway.receive_message(self.message("a"), 100)
        self.gateway.receive_message(self.message("b", "B"), 100)
        view = self.inventory.get_inventory("nurse_a", ["A"], now=101)
        self.assertEqual((view[0]["cabinet_id"], view[0]["items"][0]["quantity"]), ("A", 4))
        for targets in (["B"], ["A", "B"]):
            with self.subTest(targets=targets), self.assertRaises(PermissionError):
                self.inventory.get_inventory("nurse_a", targets, now=101)

    def test_12_history_scope_allowed_and_denied(self):
        """SR-MON-04 / FR-AUT-01: permitted history is returned, denied history isn't."""
        self.gateway.receive_message(self.message("a"), 100)
        self.gateway.receive_message(self.message("b", "B"), 100)
        allowed = self.gateway.get_history("nurse_a", "A", now=101)
        denied = self.gateway.get_history("nurse_a", "B", now=101)
        self.assertEqual((allowed["status"], len(allowed["rows"])), ("ok", 1))
        self.assertEqual(denied, {"status": "denied", "rows": []})

    def test_13_role_denies_inventory_and_history(self):
        """SR-MON-04 / FR-AUT-01: cabinet scope alone does not grant either view."""
        self.gateway.receive_message(self.message("a"), 100)
        with self.assertRaises(PermissionError):
            self.inventory.get_inventory("limited", ["A"], now=101)
        self.assertEqual(self.gateway.get_history("limited", "A", now=101),
                         {"status": "denied", "rows": []})

    def test_14_invalid_alarm_fields_do_not_refresh_or_save(self):
        """SR-MON-01/02: reject each invalid alarm field without refreshing health."""
        self.gateway.receive_message(self.message("baseline", kind="status", payload={}), 100)
        good = {"alarm_id": "jam", "severity": "Critical", "state": "raised"}
        cases = [("unknown cabinet", "Z", good),
                 ("empty alarm ID", "A", dict(good, alarm_id="")),
                 ("bad severity", "A", dict(good, severity="Emergency")),
                 ("bad state", "A", dict(good, state="unknown"))]
        for i, (name, cabinet, payload) in enumerate(cases):
            with self.subTest(field=name):
                result = self.gateway.receive_message(
                    self.message("invalid" + str(i), cabinet, "alarm", payload=payload), 110)
                self.assertFalse(result["accepted"])
        self.assertEqual(self.health.get_cabinet_status("A", 110)["last_valid_update"], 100)
        self.assertEqual(self.store.query_events("A", "alarm"), [])
        self.assertEqual(self.alarms.list_alarms("admin", "Ward 1", now=110), [])

    def test_15_mismatched_confirmation_is_uncertain_and_recorded(self):
        """SR-MON-05 / FR-COM-04: another request's reply cannot confirm this one."""
        self.gateway.set_transport(lambda cabinet, request, timeout:
                                   {"request_id": "wrong-id", "result": "confirmed"})
        with patch("gateway.T_RESP", 0.01):
            result = self.gateway.send_information("admin", "A", "update", now=100)
        events = self.store.query_events("A", "outbound")
        self.assertEqual((result, events[0]["payload"]["outcome"]), ("Uncertain", "Uncertain"))

    def test_16_inventory_write_failure_rolls_back_and_can_retry(self):
        """SR-MON-05: failure after an inventory write rolls back the entire event."""
        msg = self.message("inventory")
        original = self.inventory.update_inventory

        def fail_after_write(*args, **kwargs):
            original(*args, **kwargs)
            raise OSError("injected inventory failure")

        with patch.object(self.inventory, "update_inventory", side_effect=fail_after_write):
            with self.assertRaises(OSError):
                self.gateway.receive_message(msg, 100)
        self.assertEqual(self.store.query_events("A", "inventory"), [])
        self.assertIsNone(self.store.get("inventory", "A"))
        self.assertIsNone(self.health.get_cabinet_status("A", 101)["last_valid_update"])
        self.assertTrue(self.gateway.receive_message(msg, 101)["applied"])
        self.assertEqual(self.store.get("inventory", "A")["quantities"], {"insulin": 4})


if __name__ == "__main__":
    unittest.main()
