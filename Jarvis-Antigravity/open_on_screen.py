"""Open files, Word docs, PDFs, folders, or URLs directly on the Windows desktop.

Usage:
  python open_on_screen.py "C:\\path\\to\\file.docx"
  python open_on_screen.py --find "notes" --ext .docx,.pdf
  python open_on_screen.py --find "report" --list
"""

from __future__ import annotations

import argparse
import ctypes
import os
import re
import sys
import time
from pathlib import Path

SEARCH_ROOTS = [
    Path.home() / "Desktop",
    Path.home() / "Documents",
    Path.home() / "Downloads",
    Path.home() / "OneDrive",
    Path.home() / "OneDrive" / "Documents",
    Path.home() / "OneDrive" / "Desktop",
    Path(__file__).resolve().parent,
]

SKIP_DIRS = {
    ".git", ".venv", "venv", "node_modules", "__pycache__",
    "AppData", "$RECYCLE.BIN", "System Volume Information",
}


def _normalize(text: str) -> str:
    s = text.lower()
    for src, dst in (
        ("á", "a"), ("à", "a"), ("â", "a"), ("ã", "a"),
        ("é", "e"), ("ê", "e"), ("í", "i"),
        ("ó", "o"), ("ô", "o"), ("õ", "o"), ("ú", "u"), ("ç", "c"),
    ):
        s = s.replace(src, dst)
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def find_files(query: str, exts: set[str] | None = None, max_depth: int = 4) -> list[tuple[float, Path]]:
    q_norm = _normalize(query)
    tokens = [t for t in q_norm.split() if len(t) >= 2]
    if not tokens:
        return []

    seen: set[str] = set()
    matches: list[tuple[float, Path]] = []
    now = time.time()

    for root in SEARCH_ROOTS:
        if not root.exists():
            continue
        root_key = str(root.resolve()).lower()
        if root_key in seen:
            continue
        seen.add(root_key)
        base_depth = len(root.parts)

        for dirpath, dirnames, filenames in os.walk(root):
            cur = Path(dirpath)
            depth = len(cur.parts) - base_depth
            dirnames[:] = [
                d for d in dirnames
                if d not in SKIP_DIRS and not d.startswith(".") and depth < max_depth
            ]
            for fn in filenames:
                if fn.startswith("~$"):
                    continue
                p = cur / fn
                if exts and p.suffix.lower() not in exts:
                    continue
                name_norm = _normalize(p.stem)
                if not all(tok in name_norm for tok in tokens):
                    continue
                try:
                    mtime = p.stat().st_mtime
                except OSError:
                    mtime = 0.0
                score = 100.0 if name_norm == q_norm else (60.0 if q_norm in name_norm else 35.0)
                if p.suffix.lower() in {".docx", ".doc", ".pdf", ".xlsx", ".pptx", ".txt", ".md"}:
                    score += 10.0
                age_days = max(0.0, (now - mtime) / 86400.0)
                score += max(0.0, 20.0 - min(age_days, 20.0))
                matches.append((score, p))

    matches.sort(key=lambda item: item[0], reverse=True)
    return matches


def open_target(target: str) -> str:
    if re.match(r"^https?://", target, flags=re.IGNORECASE):
        os.startfile(target)
        return target
    p = Path(target).expanduser()
    if not p.exists():
        raise FileNotFoundError(f"Path not found: {p}")
    os.startfile(str(p.resolve()))
    try:
        ctypes.windll.user32.AllowSetForegroundWindow(-1)
    except Exception:
        pass
    return str(p.resolve())


def main() -> int:
    parser = argparse.ArgumentParser(description="Open files, docs, PDFs, folders, or URLs on screen.")
    parser.add_argument("target", nargs="?", help="Exact file path, folder path, or URL to open")
    parser.add_argument("--find", type=str, default=None, help="Fuzzy filename search across Desktop/Documents/Downloads/OneDrive")
    parser.add_argument("--ext", type=str, default=None, help="Comma-separated extensions filter, e.g. .docx,.pdf")
    parser.add_argument("--list", action="store_true", help="List top matches without opening")
    args = parser.parse_args()

    exts: set[str] | None = None
    if args.ext:
        exts = {("." + e.strip().lstrip(".")).lower() for e in args.ext.split(",") if e.strip()}

    if args.find:
        found = find_files(args.find, exts=exts)
        if not found:
            print(f"NO_MATCH: {args.find}")
            return 1
        if args.list:
            for _, p in found[:10]:
                print(str(p))
            return 0
        opened = open_target(str(found[0][1]))
        print(f"OPENED: {opened}")
        return 0

    if not args.target:
        parser.print_help()
        return 2

    if not re.match(r"^https?://", args.target, flags=re.IGNORECASE) and not Path(args.target).expanduser().exists():
        found = find_files(args.target, exts=exts)
        if found:
            opened = open_target(str(found[0][1]))
            print(f"OPENED: {opened}")
            return 0

    opened = open_target(args.target)
    print(f"OPENED: {opened}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1)
