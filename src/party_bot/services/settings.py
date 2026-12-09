"""Local settings, separate from credentials and event runtime state."""
import json
from pathlib import Path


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
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def force_label(force_id, names=None):
    key = 0 if force_id is None else force_id
    return (names or {}).get(key, "全兵団" if key == 0 else f"兵団ID {key}")
