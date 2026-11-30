"""Populate required fields of the template for isolated probe runs."""
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
CONNECTION = {
    "IMAP_HOST": "imap.example.invalid", "IMAP_USERNAME": "offline-mail",
    "IMAP_PASSWORD": "offline-mail-secret", "WP_URL": "https://example.invalid",
    "WP_USERNAME": "offline-wp", "WP_APP_PASSWORD": "offline-wp-secret",
    "VK_ACCESS_TOKEN": "offline-vk-token",
}


def write_config(root):
    source = (ROOT / "config.example.py").read_text(encoding="utf-8-sig")
    for name, value in CONNECTION.items():
        source, count = re.subn(rf'^{name} = ""$', f'{name} = "{value}"', source, flags=re.M)
        assert count == 1, name
    (root / "config.py").write_text(source, encoding="utf-8-sig")
