"""Discord-independent event configuration and legacy schedule phases."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from typing import Any
import asyncio
from secrets import randbelow
from uuid import uuid4
from contextlib import asynccontextmanager


DEFAULT_CREATE_FEEDBACK_THREADS = False


def random_event_color():
    """Avoid very dark RGB channels so event accents remain visible."""
    return ((64 + randbelow(192)) << 16) | ((64 + randbelow(192)) << 8) | (64 + randbelow(192))


class EventPhase(Enum):
    """A phase boundary shared by every event instance."""

    RECRUITING = "recruiting"
    REMINDER = "reminder"
    FORMATION = "formation"
    START = "start"
    FINISH = "finish"

    @property
    def offset(self) -> timedelta:
        return timedelta(minutes={self.RECRUITING: -30, self.REMINDER: -15,
                                  self.FORMATION: -10, self.START: 0, self.FINISH: 60}[self])

    @classmethod
    def due(cls, now: datetime, starts_at: datetime) -> list[EventPhase]:
        """Catch up phases when a loop iteration is delayed."""
        if now >= starts_at + cls.FINISH.offset:
            return [cls.FINISH]
        return [phase for phase in cls if now >= starts_at + phase.offset]

    @classmethod
    def at(cls, now: datetime, starts_at: datetime) -> EventPhase | None:
        """Return the phase matching this minute, preserving current timing."""
        offsets = {
            cls.RECRUITING: timedelta(minutes=-30),
            cls.REMINDER: timedelta(minutes=-15),
            cls.FORMATION: timedelta(minutes=-10),
            cls.START: timedelta(),
            cls.FINISH: timedelta(minutes=60),
        }
        return next(
            (phase for phase, offset in offsets.items() if now == starts_at + offset),
            None,
        )


@dataclass
class EventDefinition:
    """Editable event data; unset values represent a new, empty draft."""

    title: str = ""
    starts_at: datetime | None = None
    description: str = ""
    recruitment_text: str = ""
    force_id: int | None = None
    channel_id: int | None = None
    formation_before: int = 10
    recruit_before: int = 30
    remind_before: int | None = None
    end_after: int = 60
    light_party_limit: int = 4
    formation: dict[int, int] | None = None
    create_feedback_threads: bool = DEFAULT_CREATE_FEEDBACK_THREADS

    @property
    def is_configured(self) -> bool:
        return bool(self.title.strip()) and self.starts_at is not None

    def update(
        self,
        *,
        title: str | None = None,
        starts_at: datetime | None = None,
        description: str | None = None,
        recruitment_text: str | None = None,
        force_id: int | None | object = ...,
        formation_before: int | None = None,
        recruit_before: int | None = None,
        remind_before: int | None = None,
        end_after: int | None = None,
        light_party_limit: int | None = None,
        create_feedback_threads: bool | None = None,
    ) -> None:
        """Update only supplied settings so Discord controls can configure incrementally."""
        if title is not None:
            self.title = title.strip()
        if starts_at is not None:
            self.starts_at = starts_at
        if description is not None:
            self.description = description
        if recruitment_text is not None:
            self.recruitment_text = recruitment_text
        if force_id is not ...:
            self.force_id = force_id
        for name, value in (("formation_before", formation_before), ("recruit_before", recruit_before), ("remind_before", remind_before),
                            ("end_after", end_after), ("light_party_limit", light_party_limit),
                            ("create_feedback_threads", create_feedback_threads)):
            if value is not None:
                setattr(self, name, None if name == "remind_before" and value == 0 else value)


@dataclass
class EventInstance:
    """Mutable, independent runtime state for one scheduled event."""

    definition: EventDefinition
    recruiting_members: list[Any] = field(default_factory=list)
    parties: list[Any] | None = None
    recruiting_message: Any = None
    processed_phases: set[EventPhase] = field(default_factory=set)
    recruitment_template: str = ""
    event_id: str = field(default_factory=lambda: uuid4().hex)
    color: int = field(default_factory=random_event_color)
    scheduled: bool = False
    completed: bool = False
    failed_phase: EventPhase | None = None
    error: str | None = None
    persistent: bool = False
    cancelled: bool = False
    phase_in_progress: EventPhase | None = None
    formation_message: Any = None
    created_channel: Any = None
    schedule_starts_at: datetime | None = None
    schedule_override: bool = False
    recruiting_emoji: Any = None
    publish_to_discord: bool = False
    feedback_threads: dict[int, int | tuple[int, int]] = field(default_factory=dict)  # Thread ID to party numbers
    checkpoint: Any = field(default=lambda: None, repr=False, compare=False)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False, compare=False)
    interaction_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False, compare=False)

    @property
    def is_live(self) -> bool:
        return not self.completed and bool(self.processed_phases or self.recruiting_message
                                          or self.parties is not None or self.failed_phase or self.lock.locked())

    @property
    def title(self) -> str:
        return self.definition.title or ("全兵団" if self.definition.force_id is None
                                         else f"兵団ID {self.definition.force_id}")

    @property
    def schedule_key(self) -> tuple[datetime, int | None]:
        return self.schedule_starts_at or self.starts_at, self.definition.force_id

    @property
    def starts_at(self) -> datetime:
        if self.definition.starts_at is None:
            raise ValueError("An event instance needs a start time")
        return self.definition.starts_at

    @property
    def ends_at(self) -> datetime:
        return self.starts_at + timedelta(minutes=self.definition.end_after)

    @property
    def recruit_at(self) -> datetime:
        return self.starts_at - timedelta(minutes=self.definition.recruit_before)

    @property
    def remind_at(self) -> datetime | None:
        return (self.starts_at - timedelta(minutes=self.definition.remind_before)
                if self.definition.remind_before is not None else None)

    @property
    def formation_at(self) -> datetime:
        return self.starts_at - timedelta(minutes=self.definition.formation_before)

    def channel(self, guild):
        if self.created_channel is not None:
            return self.created_channel
        if self.definition.channel_id is None:
            return getattr(self.recruiting_message, "channel", None) or guild.PARTY_CH
        channel = guild.GUILD.get_channel(self.definition.channel_id)
        if channel is None:
            raise ValueError("イベントの投稿先チャンネルが見つかりません")
        return channel

    def roles(self, guild):
        if self.definition.formation is None:
            return guild.ROLES
        from ..parties.models import RoleInfo
        roles = {}
        for role_id, count in self.definition.formation.items():
            role = guild.GUILD.get_role(role_id)
            if role is None:
                raise ValueError(f"イベントの編成ロール {role_id} が見つかりません")
            original = guild.ROLES.get(role)
            roles[role] = RoleInfo(original.emoji if original else "", role.name, count)
        return roles

    def recruitment_emoji(self, guild):
        return self.recruiting_emoji if self.recruiting_emoji is not None else guild.RECRUITING_EMOJI

    def due_phases(self, now):
        if now >= self.ends_at:
            return [EventPhase.FINISH]
        times = {EventPhase.RECRUITING: self.recruit_at, EventPhase.REMINDER: self.remind_at,
                 EventPhase.FORMATION: self.formation_at, EventPhase.START: self.starts_at}
        return [phase for phase, at in times.items() if at is not None and now >= at]

    @asynccontextmanager
    async def mutation(self):
        async with self.interaction_lock:
            try:
                yield
            finally:
                self.checkpoint()

    def claim_phase(self, phase: EventPhase) -> bool:
        """Ensure a phase is processed at most once by the minute loop."""
        if phase in self.processed_phases:
            return False
        self.processed_phases.add(phase)
        return True
