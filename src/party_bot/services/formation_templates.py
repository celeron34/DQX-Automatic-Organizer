"""Guild-scoped, atomically saved formation templates."""
from dataclasses import dataclass
import json
from pathlib import Path


@dataclass
class FormationTemplate:
    name: str
    formation: dict[int, int]
    light_party_limit: int = 4


class FormationTemplateStore:
    def __init__(self, path):
        self.path = Path(path)
        self._records = None

    def _load(self):
        if self._records is None:
            self._records = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {}
        return self._records

    def names(self, guild_id):
        return sorted(self._load().get(str(guild_id), {}))

    def get(self, guild_id, name):
        name = name.strip()
        record = self._load().get(str(guild_id), {}).get(name)
        if record is None:
            raise ValueError("テンプレートが見つかりません。/f-template list で確認してください")
        return FormationTemplate(name, {int(role): count for role, count in record["formation"].items()},
                                 record["light_party_limit"])

    def _write(self, records):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        temporary.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(self.path)
        self._records = records

    def save(self, guild_id, template):
        name = template.name.strip()
        if not name or len(name) > 60:
            raise ValueError("テンプレート名は1〜60文字で入力してください")
        if not template.formation or any(type(role) is not int or role <= 0 or type(count) is not int
                                         or not 1 <= count <= 99 for role, count in template.formation.items()):
            raise ValueError("編成にはロールと1〜99人の人数を設定してください")
        if type(template.light_party_limit) is not int or not 1 <= template.light_party_limit <= 99:
            raise ValueError("小規模パーティの定員は1〜99人で指定してください")
        records = dict(self._load())
        guild_records = dict(records.get(str(guild_id), {}))
        guild_records[name] = {"formation": {str(role): count for role, count in template.formation.items()},
                               "light_party_limit": template.light_party_limit}
        records[str(guild_id)] = guild_records
        self._write(records)

    def delete(self, guild_id, name):
        name = name.strip()
        self.get(guild_id, name)
        records = dict(self._load())
        guild_records = dict(records[str(guild_id)])
        del guild_records[name]
        records[str(guild_id)] = guild_records
        self._write(records)
