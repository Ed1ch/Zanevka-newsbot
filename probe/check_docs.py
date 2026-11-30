"""Check repository-local Markdown link targets without external requests."""
from pathlib import Path
import re
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
LINK = re.compile(r"!?\[[^\]\n]*\]\(\s*(<[^>\n]+>|[^\s)]+)(?:\s+[^)\n]*)?\)")
REFERENCE = re.compile(r"^\s*\[[^\]\n]+\]:\s*(<[^>\n]+>|[^\s]+)", re.M)
FENCE = re.compile(r"^\s*(?:\x60{3,}|~{3,}).*$", re.M)


def check():
    failures = []
    for path in sorted([*ROOT.glob("*.md"), *ROOT.glob("docs/**/*.md")]):
        # Ignore fenced code examples, which are not documentation links.
        chunks = FENCE.split(path.read_text(encoding="utf-8-sig"))
        prose = "\n".join(chunks[::2])
        for match in [*LINK.finditer(prose), *REFERENCE.finditer(prose)]:
            link = match.group(1).strip("<>")
            url = urlsplit(link)
            if url.scheme or url.netloc or not url.path:
                continue
            target = (path.parent / unquote(url.path)).resolve()
            if not target.is_relative_to(ROOT) or not target.exists():
                failures.append(f"{path.relative_to(ROOT)}: {link}")
    if failures:
        raise SystemExit("Broken local Markdown links:\n" + "\n".join(failures))
    print("Local Markdown link targets OK")


if __name__ == "__main__":
    check()
