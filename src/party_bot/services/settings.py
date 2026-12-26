"""Local settings, separate from credentials and event runtime state."""
from dataclasses import asdict, dataclass
import json
from pathlib import Path


PARTY_CHANNEL_SETTINGS = {
    "party": ("募集", "PARTY_CH"),
    "recruit-log": ("募集ログ", "RECRUIT_LOG_CH"),
    "party-log": ("パーティログ", "PARTY_LOG"),
    "develop": ("開発", "DEV_CH"),
    "party-feedback": ("感想", None),
}


def load_selections(path):
    path = Path(path)
    if not path.exists():
        return {}
    return {
        int(guild_id): {None if value is None else int(value) for value in values}
        for guild_id, values in json.loads(path.read_text(encoding="utf-8")).items()
    }


def save_selections(path, states):
    path = Path(path)
    data = {str(key): sorted(state.selected_force_ids, key=lambda v: -1 if v is None else v)
            for key, state in states.items()}
    _write_settings(path, data)


def _write_settings(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


@dataclass(frozen=True)
class ChannelSetting:
    channel_id: int | None = None
    tag_id: int | None = None


class ChannelSettingsStore:
    def __init__(self, path):
        self.path = Path(path)
        self.legacy_feedback_path = self.path.with_name("feedback_settings.json")

    def load(self):
        return json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {}

    def get(self, guild_id):
        key = str(guild_id)
        records = self.load().get(key, {})
        if "party-feedback" not in records and self.legacy_feedback_path.exists():
            legacy = json.loads(self.legacy_feedback_path.read_text(encoding="utf-8")).get(key)
            if legacy is not None:
                records["party-feedback"] = legacy
        return {target: ChannelSetting(**record) for target, record in records.items()}

    def save(self, guild_id, target, setting):
        records = self.load()
        records.setdefault(str(guild_id), {})[target] = asdict(setting)
        _write_settings(self.path, records)


def force_label(force_id, names=None):
    key = 0 if force_id is None else force_id
    return (names or {}).get(key, "全兵団" if key == 0 else f"兵団ID {key}")
