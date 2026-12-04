"""Read-only controller joining maintenance records to live HMI machine states."""

from __future__ import annotations

from collections.abc import Mapping

from CMMS.services.maintenance_service import MaintenanceService


class MaintenanceController:
    """Compose CMMS dashboard data without owning or changing the engine."""

    def __init__(self, service: MaintenanceService) -> None:
        self.service = service

    def dashboard_snapshot(
        self,
        production_states: Mapping[str, str],
        *,
        machine_contexts: Mapping[str, Mapping[str, object]] | None = None,
        simulation_seconds: float = 0.0,
    ) -> dict[str, object]:
        snapshot = self.service.dashboard_snapshot(simulation_seconds)
        machines = snapshot["machines"]
        if not isinstance(machines, list):
            raise TypeError("maintenance service returned an invalid machine list")
        if any(not isinstance(machine, dict) for machine in machines):
            raise TypeError("maintenance service returned an invalid machine record")
        snapshot["machines"] = [
            {
                **machine,
                "production_state": production_states.get(
                    str(machine["machine_id"]), "Unavailable"
                ),
                **(
                    {}
                    if machine_contexts is None
                    else machine_contexts.get(str(machine["machine_id"]), {})
                ),
            }
            for machine in machines
        ]
        dashboard_kpis = snapshot.get("dashboard_kpis")
        if isinstance(dashboard_kpis, dict):
            dashboard_kpis["machines_under_maintenance"] = sum(
                machine.get("production_state") == "Maintenance"
                for machine in snapshot["machines"]
            )
        notifications = snapshot.get("notifications")
        if isinstance(notifications, list):
            notification_ids = {
                item.get("notification_id")
                for item in notifications
                if isinstance(item, dict)
            }
            for machine in snapshot["machines"]:
                machine_id = str(machine["machine_id"])
                if machine.get("production_state") == "Maintenance":
                    notification_id = f"machine-maintenance:{machine_id}"
                    if notification_id not in notification_ids:
                        notifications.append(
                            {
                                "notification_id": notification_id,
                                "status": "IN_MAINTENANCE",
                                "message": f"{machine_id} is currently under maintenance.",
                                "machine_id": machine_id,
                                "work_order_id": None,
                            }
                        )
                faults = machine.get("outstanding_faults", ())
                if isinstance(faults, (tuple, list)):
                    for fault in faults:
                        if not isinstance(fault, Mapping):
                            continue
                        fault_id = str(fault.get("fault_id", "unknown"))
                        severity = str(fault.get("severity", "")).upper()
                        maintenance_required = bool(
                            fault.get("requires_maintenance")
                        )
                        blocks_release = maintenance_required or severity in {
                            "CRITICAL",
                            "EMERGENCY",
                        }
                        if fault.get("active") and blocks_release:
                            breakdown_id = f"active-breakdown:{fault_id}"
                            if breakdown_id not in notification_ids:
                                notifications.append(
                                    {
                                        "notification_id": breakdown_id,
                                        "status": "ACTIVE_BREAKDOWN",
                                        "message": (
                                            f"Active {severity.lower()} fault "
                                            f"{fault_id} is recorded for {machine_id}."
                                        ),
                                        "machine_id": machine_id,
                                        "work_order_id": None,
                                    }
                                )
                                notification_ids.add(breakdown_id)
                        if not blocks_release:
                            continue
                        notification_id = f"fault-release:{fault_id}"
                        if notification_id not in notification_ids:
                            notifications.append(
                                {
                                    "notification_id": notification_id,
                                    "status": "FAULT_RESTRICTION",
                                    "message": (
                                        f"Unresolved fault {fault_id} restricts "
                                        f"{machine_id}."
                                    ),
                                    "machine_id": machine_id,
                                    "work_order_id": None,
                                }
                            )
                            notification_ids.add(notification_id)
        return snapshot
