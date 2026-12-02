"""Persistent machine-state transitions controlled by the production engine."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Optional
from uuid import uuid4

from lampline.core.events import FactoryEvent
from lampline.core.models import Machine, MachineState
from lampline.production.stations import StationConfiguration
from lampline.storage.database import Database


def _aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("state transition timestamp must be timezone-aware")
    return value.astimezone(timezone.utc)


@dataclass(frozen=True)
class MachineStateTransition:
    """A persisted change from one machine state to another."""

    machine_id: str
    previous_state: MachineState
    current_state: MachineState
    timestamp: datetime
    reason: str
    event_id: str


class StateManager:
    """Persist state and state-transition events; only its engine may mutate them."""

    EVENT_TYPE = "machine.state_changed"

    def __init__(
        self,
        database: Database,
        engine_authority: object,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        if engine_authority is None:
            raise ValueError("state manager requires an engine authority")
        self.database = database
        self._engine_authority = engine_authority
        self._clock = clock
        self._states: dict[str, MachineState] = {}
        self._state_since: dict[str, datetime] = {}
        for machine in database.list_machines():
            state = MachineState(machine.state)
            self._states[machine.machine_id] = state
            self._state_since[machine.machine_id] = self._last_transition_time(
                machine.machine_id
            ) or _aware_utc(clock())

    def register_station(self, station: StationConfiguration) -> Machine:
        """Create a configured machine row without overwriting its live state."""

        with self.database.transaction() as connection:
            connection.execute(
                """
                INSERT INTO machines (machine_id, name, state, description)
                VALUES (?, ?, ?, '')
                ON CONFLICT(machine_id) DO UPDATE SET name = excluded.name
                """,
                (station.machine_id, station.name, MachineState.IDLE.value),
            )
            row = connection.execute(
                "SELECT machine_id, name, state, description FROM machines "
                "WHERE machine_id = ?",
                (station.machine_id,),
            ).fetchone()
        machine = Machine(
            machine_id=row["machine_id"],
            name=row["name"],
            state=MachineState(row["state"]),
            description=row["description"],
        )
        self._states[machine.machine_id] = machine.state
        self._state_since.setdefault(
            machine.machine_id,
            self._last_transition_time(machine.machine_id) or _aware_utc(self._clock()),
        )
        return machine

    def state(self, machine_id: str) -> MachineState:
        """Return the current persisted runtime state."""

        try:
            return self._states[machine_id]
        except KeyError as error:
            raise ValueError(f"unknown machine: {machine_id}") from error

    def state_since(self, machine_id: str) -> datetime:
        """Return the timestamp when the current state began."""

        try:
            return self._state_since[machine_id]
        except KeyError as error:
            raise ValueError(f"unknown machine: {machine_id}") from error

    def clear_after_factory_reset(self, timestamp: Optional[datetime] = None) -> None:
        """Synchronize cached machine states after the factory-reset transaction."""

        changed_at = _aware_utc(timestamp or self._clock())
        for machine_id in self._states:
            self._states[machine_id] = MachineState.IDLE
            self._state_since[machine_id] = changed_at

    def transitions(self, machine_id: Optional[str] = None) -> tuple[MachineStateTransition, ...]:
        """Return persisted machine-state changes in timestamp order."""

        transitions: list[MachineStateTransition] = []
        for event in self.database.list_events():
            if event.event_type != self.EVENT_TYPE:
                continue
            details = event.details
            if machine_id is not None and details.get("machine_id") != machine_id:
                continue
            try:
                transitions.append(
                    MachineStateTransition(
                        machine_id=str(details["machine_id"]),
                        previous_state=MachineState(details["from_state"]),
                        current_state=MachineState(details["to_state"]),
                        timestamp=event.timestamp,
                        reason=str(details["reason"]),
                        event_id=event.event_id,
                    )
                )
            except (KeyError, ValueError, TypeError) as error:
                raise ValueError(
                    f"invalid persisted state transition event {event.event_id}"
                ) from error
        return tuple(transitions)

    def _transition(
        self,
        machine_id: str,
        new_state: MachineState,
        reason: str,
        *,
        authority: object,
        timestamp: Optional[datetime] = None,
    ) -> Optional[MachineStateTransition]:
        """Change state atomically with its FactoryEvent; private to engine use."""

        if authority is not self._engine_authority:
            raise PermissionError("only the production engine may change machine state")
        if isinstance(new_state, str):
            try:
                new_state = MachineState(new_state)
            except ValueError as error:
                raise ValueError(f"unsupported machine state: {new_state}") from error
        if not isinstance(new_state, MachineState):
            raise ValueError("a valid machine state is required")
        if not reason.strip():
            raise ValueError("state transition reason must not be empty")
        occurred_at = _aware_utc(timestamp or self._clock())
        event = FactoryEvent(
            event_id=str(uuid4()),
            timestamp=occurred_at,
            event_type=self.EVENT_TYPE,
            details={
                "machine_id": machine_id,
                "from_state": self.state(machine_id).value,
                "to_state": new_state.value,
                "reason": reason.strip(),
            },
        )
        previous = self.state(machine_id)
        if previous is new_state:
            return None
        with self.database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE machines SET state = ? WHERE machine_id = ?",
                (new_state.value, machine_id),
            )
            if cursor.rowcount != 1:
                raise ValueError(f"unknown machine: {machine_id}")
            connection.execute(
                """
                INSERT INTO factory_events (event_id, timestamp, event_type, details_json)
                VALUES (?, ?, ?, ?)
                """,
                (
                    event.event_id,
                    occurred_at.isoformat(),
                    event.event_type,
                    json.dumps(event.details, separators=(",", ":")),
                ),
            )
        self._states[machine_id] = new_state
        self._state_since[machine_id] = occurred_at
        return MachineStateTransition(
            machine_id,
            previous,
            new_state,
            occurred_at,
            reason.strip(),
            event.event_id,
        )

    def _last_transition_time(self, machine_id: str) -> Optional[datetime]:
        for event in reversed(self.database.list_events()):
            if (
                event.event_type == self.EVENT_TYPE
                and event.details.get("machine_id") == machine_id
            ):
                return event.timestamp
        return None