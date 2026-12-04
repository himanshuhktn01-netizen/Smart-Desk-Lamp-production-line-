"""Core domain enums and data models for the smart lamp production line.

This module contains data-only definitions.  It deliberately has no
dependencies on production control, storage, or HMI code.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Optional
from uuid import uuid4


class MachineState(str, Enum):
    """Operational states of a production machine."""

    IDLE = "Idle"
    RUNNING = "Running"
    BLOCKED_WAITING = "Blocked/Waiting"
    FAULT = "Fault"
    MAINTENANCE = "Maintenance"
    STOPPED = "Stopped"
    PAUSED = "Paused"

    # Friendly aliases that make the enum convenient to use from configuration
    # and interactive code.
    Idle = IDLE
    Running = RUNNING
    BlockedWaiting = BLOCKED_WAITING
    Fault = FAULT
    Maintenance = MAINTENANCE
    Stopped = STOPPED
    Paused = PAUSED


class LampVariant(str, Enum):
    """Available manufactured smart lamp variants."""

    BASIC = "Basic"
    SMART = "Smart"
    PREMIUM = "Premium"

    Basic = BASIC
    Smart = SMART
    Premium = PREMIUM


class FaultSeverity(str, Enum):
    """Severity levels used to classify production faults."""

    INFORMATION = "Information"
    WARNING = "Warning"
    CRITICAL = "Critical"
    EMERGENCY = "Emergency"

    Information = INFORMATION
    Warning = WARNING
    Critical = CRITICAL
    Emergency = EMERGENCY


class ComponentType(str, Enum):
    """The main manufactured components used to build a desk lamp."""

    ALUMINIUM_BASE = "Aluminium Base"
    ADJUSTABLE_ARM = "Adjustable Arm"
    PLASTIC_HOUSING = "Plastic Housing"
    LED_MODULE = "LED Module"

    AluminiumBase = ALUMINIUM_BASE
    AdjustableArm = ADJUSTABLE_ARM
    PlasticHousing = PLASTIC_HOUSING
    LedModule = LED_MODULE
    LEDModule = LED_MODULE


# Descriptive aliases for clients that prefer the longer or shorter name.
Component = ComponentType
ManufacturedComponent = ComponentType


def _utc_now() -> datetime:
    """Return the current time as an aware UTC datetime."""

    return datetime.now(timezone.utc)


@dataclass
class Machine:
    """A machine participating in the desk lamp production line."""

    machine_id: str = field(default_factory=lambda: str(uuid4()))
    name: str = "Machine"
    state: MachineState = MachineState.IDLE
    description: str = ""

    def __post_init__(self) -> None:
        if isinstance(self.state, str):
            self.state = MachineState(self.state)

    @property
    def id(self) -> str:
        """Return the machine's identifier."""

        return self.machine_id


@dataclass
class ProductionItem:
    """A manufactured lamp item and its selected variant."""

    item_id: str = field(default_factory=lambda: str(uuid4()))
    variant: LampVariant = LampVariant.BASIC
    components: tuple[ComponentType, ...] = field(default_factory=tuple)
    created_at: datetime = field(default_factory=_utc_now)

    def __post_init__(self) -> None:
        if isinstance(self.variant, str):
            self.variant = LampVariant(self.variant)
        if self.created_at.tzinfo is None or self.created_at.utcoffset() is None:
            raise ValueError("created_at must be timezone-aware")

    @property
    def id(self) -> str:
        """Return the production item's identifier."""

        return self.item_id

    @property
    def lamp_variant(self) -> LampVariant:
        """Return the lamp variant using an explicit lamp-oriented name."""

        return self.variant


@dataclass
class Fault:
    """A fault associated with a machine or production activity."""

    fault_id: str = field(default_factory=lambda: str(uuid4()))
    severity: FaultSeverity = FaultSeverity.INFORMATION
    description: str = ""
    code: str = ""
    machine_id: Optional[str] = None
    timestamp: datetime = field(default_factory=_utc_now)
    requires_maintenance: bool = False

    def __post_init__(self) -> None:
        if isinstance(self.severity, str):
            self.severity = FaultSeverity(self.severity)
        if self.timestamp.tzinfo is None or self.timestamp.utcoffset() is None:
            raise ValueError("timestamp must be timezone-aware")
        if not isinstance(self.requires_maintenance, bool):
            raise ValueError("requires_maintenance must be a bool")

    @property
    def id(self) -> str:
        """Return the fault identifier."""

        return self.fault_id
