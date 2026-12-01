"""Nothing of the old host travels with this repo: no file names it (Kushal, 1 Dec 2026)."""
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
WORDS = re.compile("|".join(["l" + "ua", "altr" + "native", "alter" + "nativ"]), re.I)
bad = []
for p in ROOT.rglob("*"):
    if not p.is_file() or ".git" in p.parts or ".venv" in p.parts or "__pycache__" in p.parts or "_media" in p.parts:
        continue
    if WORDS.search(str(p.relative_to(ROOT))):
        bad.append(f"{p.relative_to(ROOT)} (file name)")
    try:
        text = p.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        continue
    for n, line in enumerate(text.splitlines(), 1):
        if WORDS.search(line):
            bad.append(f"{p.relative_to(ROOT)}:{n}: {line.strip()[:80]}")
print("\n".join(bad) if bad else "no old names: ok")
sys.exit(1 if bad else 0)
