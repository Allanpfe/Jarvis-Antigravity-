"""Modular PC, screen, clipboard, and file utilities for J.A.R.V.I.S.

Covers:
  - On-demand screenshot capture + guaranteed post-turn deletion
  - Persistent MEMORY.md append helper
  - Instant 0-token PC, media, bookmark, and Mood DJ controls
  - Smart PDF paper renamer & triage (with undo logging)
  - Undoable file move logger
  - Smart Clipboard History Vault (last 20 Ctrl+C items + write-back)
  - Daily voice journal
  - Zero-dependency Win32 System Vitals (CPU %, RAM %, Disk %)
"""

from __future__ import annotations

import argparse
import ctypes
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
from collections import deque
from pathlib import Path
from typing import Any

APP_DIR = Path(__file__).resolve().parent
MEMORY_PATH = APP_DIR / "MEMORY.md"
JOURNAL_PATH = APP_DIR / "jarvis_journal.md"
UNDO_LOG_PATH = APP_DIR / "last_file_ops.json"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


# ---------------------------------------------------------------------------
# On-demand Screen Vision (always auto-deleted after use!)
# ---------------------------------------------------------------------------
def is_screen_vision_request(transcript: str) -> bool:
    low = transcript.lower()
    cues = (
        "look at my screen", "see my screen", "check my screen", "on my screen right now",
        "what's on my screen", "whats on my screen", "what is on my screen",
        "translate my screen", "translate what's on my screen", "translate whats on my screen",
        "read my screen", "what's this error", "whats this error", "fix this error on my screen",
        "olha minha tela", "olha a tela", "vê minha tela", "ve minha tela",
        "o que tem na tela", "o que tá na tela", "o que ta na tela",
        "traduz a tela", "traduz o que tá na tela", "traduzir a tela",
    )
    return any(c in low for c in cues)


def capture_temp_screenshot() -> Path | None:
    """Capture the primary monitor to a temporary PNG inside APP_DIR."""
    try:
        from PIL import ImageGrab
        img = ImageGrab.grab(all_screens=False)
        if img.width > 1600:
            ratio = 1600 / float(img.width)
            img = img.resize((1600, int(img.height * ratio)))
        out = APP_DIR / f".tmp_screen_{int(time.time() * 1000)}.png"
        img.save(str(out), format="PNG", optimize=True)
        return out
    except Exception:
        return None


def delete_temp_screenshot(path: Path | None) -> None:
    """Guarantee temporary screenshot is removed immediately after the turn."""
    if path is None:
        return
    try:
        if path.exists():
            path.unlink()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Instant 0-Token PC, Media, Bookmarks, Vitals & Mood DJ
# ---------------------------------------------------------------------------
def _send_vk(vk_code: int, times: int = 1) -> None:
    if os.name != "nt":
        return
    KEYEVENTF_KEYUP = 0x0002
    u32 = ctypes.windll.user32
    for _ in range(max(1, times)):
        u32.keybd_event(vk_code, 0, 0, 0)
        u32.keybd_event(vk_code, 0, KEYEVENTF_KEYUP, 0)
        time.sleep(0.03)


def lock_pc() -> None:
    if os.name == "nt":
        ctypes.windll.user32.LockWorkStation()


def handle_instant_pc_command(transcript: str, lang: str) -> str | None:
    """Handle instant 0-token PC, media, app, vitals, bookmark, and Mood DJ voice commands."""
    low = transcript.lower().strip(" .!?")
    is_pt = (lang or "").startswith("pt")

    # System vitals query
    if any(p in low for p in (
        "system vitals", "pc vitals", "cpu usage", "ram usage", "memory usage",
        "disk space", "check system", "how is my pc", "uso de cpu", "uso de memória",
        "uso de memoria", "espaço em disco", "espaco em disco", "status do pc",
    )):
        v = get_system_vitals()
        if is_pt:
            return f"CPU em {v['cpu']} por cento, memória RAM em {v['ram']} por cento e disco em {v['disk']} por cento."
        return f"CPU is at {v['cpu']} percent, memory at {v['ram']} percent, and system disk usage at {v['disk']} percent."

    # Media controls
    if any(p in low for p in (
        "pause music", "pause media", "play music", "resume music",
        "pausar música", "pausar musica", "tocar música", "continuar música",
    )):
        _send_vk(0xB3)
        return "Feito." if is_pt else "Done."
    if any(p in low for p in ("next track", "skip track", "next song", "próxima música", "proxima musica", "pula a música", "pular música")):
        _send_vk(0xB0)
        return "Próxima faixa." if is_pt else "Skipped to the next track."
    if any(p in low for p in ("previous track", "previous song", "last song", "música anterior", "musica anterior", "volta a música")):
        _send_vk(0xB1)
        return "Voltando faixa." if is_pt else "Previous track."
    if any(p in low for p in ("volume up", "louder", "turn it up", "aumenta o volume", "aumentar volume", "sobe o volume")):
        _send_vk(0xAF, times=5)
        return "Volume aumentado." if is_pt else "Volume up."
    if any(p in low for p in ("volume down", "quieter", "turn it down", "abaixa o volume", "diminuir volume", "baixa o volume")):
        _send_vk(0xAE, times=5)
        return "Volume reduzido." if is_pt else "Volume down."
    if low in ("mute pc", "mute audio", "mute sound", "unmute pc", "unmute audio", "mutar pc", "mutar som"):
        _send_vk(0xAD)
        return "Áudio alternado." if is_pt else "Toggled system mute."

    # Lock PC
    if any(p in low for p in ("lock my pc", "lock the pc", "lock computer", "lock screen", "bloquear pc", "trancar pc", "bloquear tela")):
        lock_pc()
        return "PC bloqueado." if is_pt else "Locking your PC."

    # Mood DJ
    if any(p in low for p in ("chill music", "writing music", "study music", "lofi", "lo-fi", "música calma", "musica calma", "música para estudar")):
        os.startfile("https://www.youtube.com/results?search_query=lofi+hip+hop+beats+to+study+relax+live")
        return "Colocando música calma para foco." if is_pt else "Putting on chill study music."
    if any(p in low for p in ("coding music", "synthwave", "hype music", "música para programar", "musica para programar")):
        os.startfile("https://www.youtube.com/results?search_query=synthwave+coding+playlist")
        return "Colocando playlist de programação." if is_pt else "Putting on coding music."

    # Web bookmarks & Scholar searches
    m_scholar = re.search(r"(?:search scholar for|google scholar for|pesquisa(?:r)? no scholar(?: por)?)\s+(.+)", low)
    if m_scholar:
        q = urllib.parse.quote_plus(m_scholar.group(1).strip())
        os.startfile(f"https://scholar.google.com/scholar?q={q}")
        return "Abrindo a busca no Google Scholar." if is_pt else "Opening Google Scholar with your search."

    bookmarks = {
        "google scholar": "https://scholar.google.com",
        "scholar": "https://scholar.google.com",
        "gmail": "https://mail.google.com",
        "google drive": "https://drive.google.com",
        "github": "https://github.com",
        "youtube": "https://www.youtube.com",
        "spotify": "https://open.spotify.com",
    }
    if any(v in low for v in ("open ", "abrir ", "abre ", "launch ")):
        for key, url in bookmarks.items():
            if re.search(rf"\b(?:open|abrir|abre|launch)\s+(?:my\s+|o\s+|a\s+)?{re.escape(key)}\b", low):
                os.startfile(url)
                return f"Abrindo {key}." if is_pt else f"Opening {key}."

        app_map = {
            "vs code": "code",
            "vscode": "code",
            "word": "winword",
            "microsoft word": "winword",
            "excel": "excel",
            "chrome": "chrome",
            "calculator": "calc",
            "calculadora": "calc",
            "task manager": "taskmgr",
            "gerenciador de tarefas": "taskmgr",
            "notepad": "notepad",
            "steam": "steam://open/main",
        }
        for app_name, target in app_map.items():
            if re.search(rf"\b(?:open|abrir|abre|launch)\s+(?:o\s+|a\s+)?{re.escape(app_name)}\b", low):
                try:
                    os.startfile(target)
                except Exception:
                    subprocess.Popen(target, shell=True, creationflags=CREATE_NO_WINDOW)
                return f"Abrindo {app_name}." if is_pt else f"Opening {app_name}."

    return None


# ---------------------------------------------------------------------------
# Smart Clipboard History Vault (last 20 Ctrl+C items + write-back)
# ---------------------------------------------------------------------------
def write_clipboard_text(text: str) -> bool:
    """Write Unicode text to Windows Ctrl+C clipboard."""
    if os.name != "nt" or not text:
        return False
    CF_UNICODETEXT = 13
    GMEM_MOVEABLE = 0x0002
    u32 = ctypes.windll.user32
    k32 = ctypes.windll.kernel32
    u32.OpenClipboard.argtypes = [ctypes.c_void_p]
    u32.OpenClipboard.restype = ctypes.c_bool
    u32.EmptyClipboard.restype = ctypes.c_bool
    u32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
    u32.SetClipboardData.restype = ctypes.c_void_p
    u32.CloseClipboard.restype = ctypes.c_bool
    k32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
    k32.GlobalAlloc.restype = ctypes.c_void_p
    k32.GlobalLock.argtypes = [ctypes.c_void_p]
    k32.GlobalLock.restype = ctypes.c_void_p
    k32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    k32.GlobalUnlock.restype = ctypes.c_bool

    encoded = (text + "\0").encode("utf-16-le")
    if not u32.OpenClipboard(None):
        return False
    try:
        u32.EmptyClipboard()
        hmem = k32.GlobalAlloc(GMEM_MOVEABLE, len(encoded))
        if not hmem:
            return False
        ptr = k32.GlobalLock(hmem)
        if not ptr:
            return False
        ctypes.memmove(ptr, encoded, len(encoded))
        k32.GlobalUnlock(hmem)
        u32.SetClipboardData(CF_UNICODETEXT, hmem)
        return True
    except Exception:
        return False
    finally:
        u32.CloseClipboard()


class ClipboardVault:
    """Silently records the last 20 unique Ctrl+C items so you can recall/restore them by voice."""

    def __init__(self, read_fn: Any, stop_event: threading.Event, maxlen: int = 20) -> None:
        self._read_fn = read_fn
        self._stop = stop_event
        self._lock = threading.Lock()
        self._items: deque[tuple[str, str, str]] = deque(maxlen=maxlen)
        self.latest_preview: str = ""

    def start(self) -> None:
        threading.Thread(target=self._watch, daemon=True).start()

    def _watch(self) -> None:
        last_val = ""
        while not self._stop.is_set():
            try:
                kind, content = self._read_fn()
                if content and content != last_val:
                    last_val = content
                    ts = datetime.datetime.now().strftime("%H:%M")
                    with self._lock:
                        self._items.appendleft((ts, kind, content))
                    first = content.splitlines()[0].strip()
                    if kind in ("files", "path"):
                        self.latest_preview = Path(first).name or first[:32]
                    else:
                        self.latest_preview = first[:32]
            except Exception:
                pass
            time.sleep(2.5)

    def get_history(self, limit: int = 10) -> list[tuple[str, str, str]]:
        with self._lock:
            return list(self._items)[:limit]

    def restore_index(self, one_based_idx: int) -> str | None:
        with self._lock:
            idx = max(0, one_based_idx - 1)
            if idx >= len(self._items):
                return None
            _, _, content = self._items[idx]
        if write_clipboard_text(content):
            return content
        return None


# ---------------------------------------------------------------------------
# Zero-dependency Win32 System Vitals (CPU %, RAM %, Disk %)
# ---------------------------------------------------------------------------
class _FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", ctypes.c_uint32), ("dwHighDateTime", ctypes.c_uint32)]


class _MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", ctypes.c_uint32),
        ("dwMemoryLoad", ctypes.c_uint32),
        ("ullTotalPhys", ctypes.c_uint64),
        ("ullAvailPhys", ctypes.c_uint64),
        ("ullTotalPageFile", ctypes.c_uint64),
        ("ullAvailPageFile", ctypes.c_uint64),
        ("ullTotalVirtual", ctypes.c_uint64),
        ("ullAvailVirtual", ctypes.c_uint64),
        ("ullAvailExtendedVirtual", ctypes.c_uint64),
    ]


_PREV_CPU: tuple[int, int, int] | None = None
_VITALS_CACHE: tuple[float, dict[str, int]] = (0.0, {"cpu": 0, "ram": 0, "disk": 0})


def get_system_vitals() -> dict[str, int]:
    """Return {'cpu': 0..100, 'ram': 0..100, 'disk': 0..100} cached for 4s."""
    global _PREV_CPU, _VITALS_CACHE
    now = time.monotonic()
    if (now - _VITALS_CACHE[0]) < 4.0:
        return dict(_VITALS_CACHE[1])
    cpu_pct = 0
    ram_pct = 0
    disk_pct = 0
    try:
        du = shutil.disk_usage(Path.home().anchor or str(APP_DIR))
        if du.total > 0:
            disk_pct = max(0, min(100, int(round(100.0 * du.used / du.total))))
    except Exception:
        pass
    if os.name == "nt":
        try:
            ms = _MEMORYSTATUSEX()
            ms.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms)):
                ram_pct = int(ms.dwMemoryLoad)
        except Exception:
            pass
        try:
            idle, kern, user = _FILETIME(), _FILETIME(), _FILETIME()
            if ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kern), ctypes.byref(user)):
                i_v = (idle.dwHighDateTime << 32) | idle.dwLowDateTime
                k_v = (kern.dwHighDateTime << 32) | kern.dwLowDateTime
                u_v = (user.dwHighDateTime << 32) | user.dwLowDateTime
                if _PREV_CPU is not None:
                    di = i_v - _PREV_CPU[0]
                    dt = (k_v - _PREV_CPU[1]) + (u_v - _PREV_CPU[2])
                    if dt > 0:
                        cpu_pct = max(0, min(100, int(round(100.0 * (dt - di) / dt))))
                _PREV_CPU = (i_v, k_v, u_v)
        except Exception:
            pass
    res = {"cpu": cpu_pct, "ram": ram_pct, "disk": disk_pct}
    _VITALS_CACHE = (now, res)
    return dict(res)


# ---------------------------------------------------------------------------
# Undoable File Moves, PDF Triage, Memory & Journal CLI
# ---------------------------------------------------------------------------
def record_file_moves(moves: list[dict[str, str]]) -> None:
    UNDO_LOG_PATH.write_text(
        json.dumps({"ts": datetime.datetime.now().isoformat(), "moves": moves}, indent=2),
        encoding="utf-8",
    )


def undo_last_file_ops() -> str:
    if not UNDO_LOG_PATH.exists():
        return "NO_UNDO_LOG"
    data = json.loads(UNDO_LOG_PATH.read_text(encoding="utf-8"))
    moves = list(reversed(data.get("moves") or []))
    restored = 0
    for m in moves:
        src, dst = Path(m["src"]), Path(m["dst"])
        if dst.exists():
            src.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(dst), str(src))
            restored += 1
    UNDO_LOG_PATH.unlink(missing_ok=True)
    return f"RESTORED {restored} files"


def triage_download_papers(downloads_dir: Path | None = None) -> str:
    """Find PDFs in Downloads, rename cleanly using metadata, and log undo."""
    dl = downloads_dir or (Path.home() / "Downloads")
    if not dl.exists():
        return "Downloads folder not found."
    dest = dl / "Documents" / "Papers"
    dest.mkdir(parents=True, exist_ok=True)
    moves: list[dict[str, str]] = []
    for pdf in dl.glob("*.pdf"):
        raw = pdf.read_bytes()[:65536].decode("latin-1", errors="ignore")
        m_title = re.search(r"/Title\s*\(([^()]{6,90})\)", raw)
        m_auth = re.search(r"/Author\s*\(([^()]{3,40})\)", raw)
        m_year = re.search(r"(20[0-2]\d|19[89]\d)", pdf.stem + " " + raw[:4000])
        title = re.sub(r"[^A-Za-z0-9]+", "_", (m_title.group(1) if m_title else pdf.stem)).strip("_")[:48]
        author = re.sub(r"[^A-Za-z]+", "", (m_auth.group(1).split()[-1] if m_auth else "Paper"))[:18]
        year = m_year.group(1) if m_year else str(datetime.datetime.now().year)
        new_name = f"{author}_{year}_{title}.pdf"
        dst = dest / new_name
        if dst.exists():
            dst = dest / f"{author}_{year}_{title}_{int(time.time()) % 1000}.pdf"
        shutil.move(str(pdf), str(dst))
        moves.append({"src": str(pdf), "dst": str(dst)})
    if moves:
        record_file_moves(moves)
    return f"Filed and renamed {len(moves)} PDFs into Downloads/Documents/Papers."


def append_markdown(path: Path, text: str) -> None:
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    with path.open("a", encoding="utf-8") as f:
        f.write(f"\n- **[{ts}]** {text.strip()}\n")


def main() -> int:
    parser = argparse.ArgumentParser(description="J.A.R.V.I.S. helper CLI")
    sub = parser.add_subparsers(dest="cmd")
    sub.add_parser("undo")
    sub.add_parser("triage-papers")
    p_rem = sub.add_parser("remember")
    p_rem.add_argument("text")
    p_log = sub.add_parser("journal")
    p_log.add_argument("text")
    p_cb = sub.add_parser("copy")
    p_cb.add_argument("text")
    p_mv = sub.add_parser("move")
    p_mv.add_argument("src")
    p_mv.add_argument("dst")

    args = parser.parse_args()
    if args.cmd == "undo":
        print(undo_last_file_ops())
    elif args.cmd == "triage-papers":
        print(triage_download_papers())
    elif args.cmd == "remember":
        append_markdown(MEMORY_PATH, args.text)
        print("REMEMBERED")
    elif args.cmd == "journal":
        append_markdown(JOURNAL_PATH, args.text)
        print("LOGGED")
    elif args.cmd == "copy":
        ok = write_clipboard_text(args.text)
        print("COPIED" if ok else "COPY_FAILED")
    elif args.cmd == "move":
        src, dst = Path(args.src), Path(args.dst)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))
        record_file_moves([{"src": str(src), "dst": str(dst)}])
        print(f"MOVED: {dst}")
    else:
        parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
