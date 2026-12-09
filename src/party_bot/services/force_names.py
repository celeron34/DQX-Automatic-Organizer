"""Persistent, per-guild names for schedule force IDs (0 means all forces)."""
import json
from pathlib import Path


class ForceNameStore:
    def __init__(self, path):
        self.path = Path(path)

    def load(self):
        return json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {}

    def get(self, guild_id):
        return {int(key): value for key, value in self.load().get(str(guild_id), {}).items()}

    def save(self, guild_id, names):
        if any(type(key) is not int or key < 0 or not isinstance(value, str)
               or not value.strip() or len(value) > 100 or '\n' in value or '\r' in value
               for key, value in names.items()):
            raise ValueError("兵団IDは0以上、表示名は改行なしの1〜100文字で指定してください")
        records = self.load()
        records[str(guild_id)] = {str(key): value.strip() for key, value in names.items()}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(self.path.suffix + '.tmp')
        temporary.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding='utf-8')
        temporary.replace(self.path)
