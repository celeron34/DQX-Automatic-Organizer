"""Allow unittest discovery from a source checkout without an editable install."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))


def message_text(call):
    """Visible text from either plain or embedded Discord messages."""
    if call.kwargs.get('embeds'):
        return ''.join(embed.description or '' for embed in call.kwargs['embeds'])
    return call.kwargs.get('content') or (call.args[0] if call.args else '')
