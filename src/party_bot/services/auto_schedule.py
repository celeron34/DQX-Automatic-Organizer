"""Per-guild automatic scheduling settings, independent of Discord configuration."""
from dataclasses import asdict, dataclass, field
import json
from pathlib import Path

from ..events.definition import DEFAULT_CREATE_FEEDBACK_THREADS


MAX_REFRESH_HOURS = 96


@dataclass
class AutoScheduleSettings:
    enabled: bool = True
    force_ids: list[int] = field(default_factory=list)
    refresh_hours: int = 6
    template: str | None = None
    formation_before: int = 10
    recruit_before: int = 30
    remind_before: int = 0
    end_after: int = 60
    light_party_limit: int | None = None
    create_feedback_threads: bool = DEFAULT_CREATE_FEEDBACK_THREADS

    def validate(self):
        if type(self.enabled) is not bool:
            raise ValueError("有効・無効を指定してください")
        if not isinstance(self.force_ids, list) or any(type(v) is not int or v < 0 for v in self.force_ids):
            raise ValueError("兵団IDは0以上の整数を指定してください")
        if type(self.refresh_hours) is not int or not 1 <= self.refresh_hours <= MAX_REFRESH_HOURS:
            raise ValueError(f"取得間隔は1〜{MAX_REFRESH_HOURS}時間で指定してください")
        if type(self.formation_before) is not int or not 0 <= self.formation_before <= 525600:
            raise ValueError("編成は開始0〜525600分前で指定してください")
        if type(self.recruit_before) is not int or not 1 <= self.recruit_before <= 525600:
            raise ValueError("募集開始は開始1〜525600分前で指定してください")
        if self.recruit_before <= self.formation_before:
            raise ValueError("募集開始は編成より前になるよう指定してください")
        if type(self.remind_before) is not int or not (self.remind_before == 0 or self.formation_before < self.remind_before <= self.recruit_before):
            raise ValueError("リマインドは0（なし）、または募集開始以降・編成前になる分数を指定してください")
        if type(self.end_after) is not int or not 1 <= self.end_after <= 525600:
            raise ValueError("終了は開始1〜525600分後で指定してください")
        if self.light_party_limit is not None and (type(self.light_party_limit) is not int or not 1 <= self.light_party_limit <= 99):
            raise ValueError("小規模定員は1〜99人で指定してください")
        if type(self.create_feedback_threads) is not bool:
            raise ValueError("報告スレッドは作成するか作成しないかを指定してください")


class AutoScheduleStore:
    def __init__(self, path):
        self.path = Path(path)

    def load(self):
        return json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {}

    def get(self, guild_id):
        record = self.load().get(str(guild_id))
        return AutoScheduleSettings(**record) if record is not None else None

    def save(self, guild_id, settings):
        settings.validate()
        records = self.load()
        records[str(guild_id)] = asdict(settings)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(self.path.suffix + '.tmp')
        temporary.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding='utf-8')
        temporary.replace(self.path)
