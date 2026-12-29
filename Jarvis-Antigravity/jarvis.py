"""
J.A.R.V.I.S. — Standalone Portable Voice & Desktop Assistant for Google Antigravity (agy CLI).

Supports both console mode and silent Windows System Tray mode (`--tray` with `pythonw.exe`).
Listens locally for "Hey Jarvis" (openWakeWord `hey_jarvis_v0.1.onnx` with tiny-Whisper fallback),
transcribes on-demand with faster-whisper, runs a fast persistent `agy` session + background
deep-work tasks + parallel sub-routine orchestration, and speaks with Kokoro (if downloaded)
or Microsoft Edge Neural voices (`en-GB-RyanNeural` / `pt-BR-AntonioNeural`).
"""

from __future__ import annotations

import argparse
import asyncio
from collections import deque
import ctypes
import datetime
import gc
import io
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Any, Callable

# Cap BLAS/OpenMP/CTranslate2 thread pools BEFORE importing numpy/faster_whisper
os.environ.setdefault("OMP_NUM_THREADS", "2")
os.environ.setdefault("MKL_NUM_THREADS", "2")
os.environ.setdefault("OPENBLAS_NUM_THREADS", "2")
os.environ.setdefault("CT2_USE_EXPERIMENTAL_PACKED_GEMM", "0")

# pythonw.exe sets sys.stdout/sys.stderr to None
_HAS_CONSOLE = sys.stdout is not None
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")

import av
import edge_tts
import numpy as np
import sounddevice as sd
from faster_whisper import WhisperModel

import jarvis_chat_window
import jarvis_tools
import orchestrator
import sound_fx

APP_DIR = Path(__file__).resolve().parent
CONFIG_PATH = APP_DIR / "config.json"
LOG_PATH = APP_DIR / "jarvis.log"

SAMPLE_RATE = 16000
CHUNK_SAMPLES = 1280  # 80 ms at 16 kHz (required by openWakeWord)
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
MUTEX_NAME = "Local\\JarvisStandaloneVoiceMutex"
CLAP_WAKE_EVENT_NAME = "Local\\JarvisClapWakeEvent"

DEFAULT_CONFIG: dict[str, Any] = {
    "assistant_name": "Jarvis",
    "startup_greeting": "At your service. Jarvis is online.",
    "wake_engine": "auto",
    "wake_word": "hey_jarvis",
    "wake_whisper_model": "tiny",
    "wake_phrases": [
        "hey jarvis",
        "hi jarvis",
        "hello jarvis",
        "yo jarvis",
        "wake up jarvis",
        "jarvis are you there",
        "good morning jarvis",
        "oi jarvis",
        "ei jarvis",
        "fala jarvis",
        "olá jarvis",
        "acorda jarvis",
        "bom dia jarvis",
    ],
    "wake_threshold": 0.4,
    "on_demand_command_whisper": True,
    "whisper_model": "small",
    "language": None,
    "tts_engine": "kokoro",
    "kokoro_model": "models/kokoro/kokoro-v1.0.int8.onnx",
    "kokoro_voices": "models/kokoro/voices-v1.0.bin",
    "kokoro_voice_en": "bm_george",
    "kokoro_lang_en": "en-gb",
    "kokoro_voice_pt": "pm_santa",
    "kokoro_speed": 1.05,
    "voice_en": "en-GB-RyanNeural",
    "voice_pt": "pt-BR-AntonioNeural",
    "tts_rate": "+0%",
    "barge_in_enabled": True,
    "chat_model": "gemini-4-hydrogen-low",
    "agy_model": "gemini-4-hydrogen-low",
    "work_model": "gemini-4-neon-medium",
    "fallback_work_model": "gemini-helium-medium",
    "agy_account": None,
    "agy_effort": None,
    "agy_mode": None,
    "auto_task_permissions": True,
    "voice_permission_approval": True,
    "continue_conversation": True,
    "continuous_listening": True,
    "followup_timeout_seconds": 10.0,
    "silence_seconds": 0.7,
    "max_record_seconds": 45.0,
    "min_speech_seconds": 0.3,
    "speak_responses": True,
    "presence_audio_routing": False,
    "audio_output_override": "auto",
    "away_idle_seconds": 120,
    "headphones_device_match": "Headphones",
    "speakers_device_match": "Speakers",
    "input_device": None,
    "input_device_match": None,
    "chat_window_enabled": True,
    "chat_window_auto_open": True,
    "chat_window_width": 430,
    "chat_window_height": 740,
    "chat_window_speak": False,
    "orchestrator_default_model": "gemini-4-carbon-high",
}

_LANG_NAMES: dict[str, str] = {
    "en": "English",
    "pt": "Portuguese",
    "es": "Spanish",
    "fr": "French",
    "de": "German",
    "it": "Italian",
}


def language_display_name(lang: str | None) -> str:
    code = (lang or "en").strip().lower().split("-")[0]
    return _LANG_NAMES.get(code, code or "English")


def build_voice_hint(name: str, lang: str = "en") -> str:
    lang_name = language_display_name(lang)
    clean_name = (name or "Jarvis").strip() or "Jarvis"
    identity = "J.A.R.V.I.S. (Jarvis)" if clean_name.lower() == "jarvis" else clean_name
    return (
        f"[Voice mode as {identity}: respond concisely in natural plain spoken prose "
        "with dry British composure and zero markdown, bullet lists, or raw URLs unless explicitly requested. "
        f"LANGUAGE RULE: The user spoke to you in {lang_name}. Always reply ONLY in {lang_name}, "
        f"even if documents, emails, or code you inspect are in another language—summarize or translate into {lang_name}.]"
    )


_LOG_LOCK = threading.Lock()


def log(msg: str) -> None:
    """Write timestamped output to jarvis.log and to stdout if a console is attached."""
    ts = datetime.datetime.now().strftime("%H:%M:%S")
    line = f"[{ts}] {msg}"
    with _LOG_LOCK:
        try:
            with LOG_PATH.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass
        if _HAS_CONSOLE and sys.stdout is not None:
            try:
                print(msg, flush=True)
            except Exception:
                pass


def acquire_single_instance_mutex(name: str = MUTEX_NAME) -> int | None:
    """Prevent duplicate Jarvis instances on Windows."""
    if os.name != "nt":
        return 1
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.CreateMutexW(None, False, name)
    if not handle:
        return None
    if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        kernel32.CloseHandle(handle)
        return None
    return handle


_CFG_LOCK = threading.Lock()


def load_config() -> dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        with CONFIG_PATH.open("r", encoding="utf-8") as f:
            cfg.update(json.load(f))
    return cfg


def save_config(cfg: dict[str, Any], path: Path | None = None) -> None:
    """Atomically write configuration to config.json while preserving clean formatting."""
    target = path or CONFIG_PATH
    with _CFG_LOCK:
        payload = json.dumps(cfg, indent=2, ensure_ascii=False) + "\n"
        tmp = target.with_name(f"{target.name}.tmp")
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, target)


def _strip_accents(text: str) -> str:
    """1-to-1 lowercase + accent folding (preserves string length and indices)."""
    s = (text or "").lower()
    for src, dst in (
        ("á", "a"), ("à", "a"), ("â", "a"), ("ã", "a"), ("ä", "a"),
        ("é", "e"), ("è", "e"), ("ê", "e"), ("ë", "e"),
        ("í", "i"), ("ì", "i"), ("î", "i"), ("ï", "i"),
        ("ó", "o"), ("ò", "o"), ("ô", "o"), ("õ", "o"), ("ö", "o"),
        ("ú", "u"), ("ù", "u"), ("û", "u"), ("ü", "u"),
        ("ç", "c"), ("ñ", "n"),
    ):
        s = s.replace(src, dst)
    return s


def build_wake_phrases(name: str) -> list[str]:
    n = re.sub(r"\s+", " ", (name or "Jarvis").strip()).lower() or "jarvis"
    return [
        f"hey {n}",
        f"hi {n}",
        f"hello {n}",
        f"yo {n}",
        f"wake up {n}",
        f"{n} are you there",
        f"good morning {n}",
        f"oi {n}",
        f"ei {n}",
        f"fala {n}",
        f"olá {n}",
        f"ola {n}",
        f"acorda {n}",
        f"bom dia {n}",
    ]


MODEL_ALIASES: dict[str, tuple[str, str]] = {
    "hydrogen": ("gemini-4-hydrogen-low", "Hydrogen"),
    "hydrogen low": ("gemini-4-hydrogen-low", "Hydrogen"),
    "hidrogenio": ("gemini-4-hydrogen-low", "Hydrogen"),
    "hidrogenio low": ("gemini-4-hydrogen-low", "Hydrogen"),
    "hydrogen medium": ("gemini-4-hydrogen-medium", "Hydrogen Medium"),
    "hidrogenio medium": ("gemini-4-hydrogen-medium", "Hydrogen Medium"),
    "hydrogen high": ("gemini-4-hydrogen-high", "Hydrogen High"),
    "hidrogenio high": ("gemini-4-hydrogen-high", "Hydrogen High"),
    "helium": ("gemini-helium-medium", "Helium"),
    "helium medium": ("gemini-helium-medium", "Helium"),
    "helio": ("gemini-helium-medium", "Helium"),
    "helio medium": ("gemini-helium-medium", "Helium"),
    "helium high": ("gemini-helium-high", "Helium High"),
    "helio high": ("gemini-helium-high", "Helium High"),
    "neon": ("gemini-4-neon-medium", "Neon"),
    "neon medium": ("gemini-4-neon-medium", "Neon"),
    "neon high": ("gemini-4-neon-high", "Neon High"),
    "carbon": ("gemini-4-carbon-high", "Carbon"),
    "carbon high": ("gemini-4-carbon-high", "Carbon"),
    "carbono": ("gemini-4-carbon-high", "Carbon"),
    "carbono high": ("gemini-4-carbon-high", "Carbon"),
    "carbon medium": ("gemini-4-carbon-medium", "Carbon Medium"),
    "carbono medium": ("gemini-4-carbon-medium", "Carbon Medium"),
    "claude": ("claude-sonnet-5-5-medium", "Claude"),
    "sonnet": ("claude-sonnet-5-5-medium", "Claude"),
    "claude sonnet": ("claude-sonnet-5-5-medium", "Claude"),
}

MODEL_ID_LABELS: dict[str, str] = {
    "gemini-4-hydrogen-low": "Hydrogen",
    "gemini-4-hydrogen-medium": "Hydrogen Medium",
    "gemini-4-hydrogen-high": "Hydrogen High",
    "gemini-helium-medium": "Helium",
    "gemini-helium-high": "Helium High",
    "gemini-4-neon-medium": "Neon",
    "gemini-4-neon-high": "Neon High",
    "gemini-4-carbon-high": "Carbon",
    "gemini-4-carbon-medium": "Carbon Medium",
    "claude-sonnet-5-5-medium": "Claude",
}


def resolve_model_alias(spec: str | None) -> tuple[str, str] | None:
    """Resolve spoken EN/PT model name or full model ID to (model_id, display_label)."""
    raw = (spec or "").strip()
    if not raw:
        return None
    cleaned = raw.strip(" .,!?;:'\"`")
    cleaned = re.sub(r"^(?:the|a|o|um|modelo)\s+", "", cleaned, flags=re.IGNORECASE).strip()
    cleaned = re.sub(r"\s+(?:model|modelo)(?:\s+(?:please|por favor))?$", "", cleaned, flags=re.IGNORECASE).strip()
    cleaned = re.sub(r",?\s+(?:please|por favor)$", "", cleaned, flags=re.IGNORECASE).strip(" .,!?;:'\"`")
    if not cleaned:
        return None

    low_id = cleaned.lower()
    if low_id in MODEL_ID_LABELS:
        return low_id, MODEL_ID_LABELS[low_id]

    key = re.sub(r"[-_\s]+", " ", _strip_accents(cleaned)).strip()
    if key in MODEL_ALIASES:
        return MODEL_ALIASES[key]

    if re.fullmatch(r"(?:gemini|claude|gpt|o\d)[a-z0-9._-]+", low_id):
        return low_id, jarvis_chat_window.short_model_label(low_id)
    return None


def _strip_leading_assistant_prefix(text: str, assistant_name: str = "Jarvis") -> str:
    t = (text or "").strip()
    names = [re.escape(assistant_name.strip())] if assistant_name and assistant_name.strip() else []
    if "jarvis" not in {assistant_name.strip().lower()}:
        names.append("jarvis")
    if names:
        pat = r"^(?:hey\s+|hi\s+|oi\s+|ei\s+)?(?:" + "|".join(names) + r")[\s,.:!?-]+"
        t = re.sub(pat, "", t, count=1, flags=re.IGNORECASE).strip()
    return t


_NAME_EN_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^(?:please\s+)?(?:change|set)\s+your\s+name\s+to\s+(?P<name>.+)$"),
    re.compile(r"^(?:please\s+)?rename\s+yourself\s+(?:to\s+)?(?P<name>.+)$"),
    re.compile(r"^(?:please\s+)?call\s+yourself\s+(?P<name>.+)$"),
    re.compile(r"^(?:from\s+now\s+on[,\s]+)?your\s+(?:new\s+)?name\s+is\s+(?:now\s+)?(?P<name>.+)$"),
    re.compile(r"^from\s+now\s+on[,\s]+i(?:'ll|\s+will|ll)?\s+call\s+you\s+(?P<name>.+)$"),
)

_NAME_PT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^(?:por\s+favor\s+)?(?:mude|muda|troque|troca)\s+(?:o\s+)?seu\s+nome\s+(?:para|pra)\s+(?P<name>.+)$"),
    re.compile(r"^(?:a\s+partir\s+de\s+agora[,\s]+)?(?:o\s+)?seu\s+(?:novo\s+)?nome\s+(?:agora\s+)?e\s+(?P<name>.+)$"),
    re.compile(r"^(?:a\s+partir\s+de\s+agora[,\s]+)?(?:eu\s+)?vou\s+te\s+chamar\s+de\s+(?P<name>.+)$"),
)


def _clean_extracted_name(raw_name: str) -> str:
    n = (raw_name or "").strip().strip(" .,!?;:'\"`«»“”")
    n = re.sub(r",?\s+(?:please|por favor|now|agora|from now on|a partir de agora)$", "", n, flags=re.IGNORECASE).strip()
    n = n.strip(" .,!?;:'\"`«»“”")
    n = re.sub(r"\s+", " ", n)
    if not n or len(n) > 40 or len(n.split()) > 4:
        return ""
    if "[[" in n or "]]" in n or "http" in n.lower():
        return ""
    return n.title() if n.islower() else n


def parse_name_change_command(text: str, assistant_name: str = "Jarvis") -> tuple[str, str] | None:
    """Detect EN/PT instant rename commands and return (new_name, lang_hint) or None."""
    stripped = _strip_leading_assistant_prefix(text, assistant_name)
    folded = _strip_accents(stripped)
    for lang_hint, patterns in (("en", _NAME_EN_PATTERNS), ("pt", _NAME_PT_PATTERNS)):
        for pat in patterns:
            m = pat.match(folded)
            if m:
                raw_slice = stripped[m.start("name"):m.end("name")]
                clean = _clean_extracted_name(raw_slice)
                if clean:
                    return clean, lang_hint
    return None


def _normalize_model_scope(scope_raw: str | None) -> str:
    s = _strip_accents(scope_raw or "").strip()
    if not s:
        return "chat"
    if any(k in s for k in ("orchestrator", "orquestrador")):
        return "orchestrator"
    if any(k in s for k in ("work", "background", "trabalho", "fundo", "segundo plano")):
        return "work"
    if any(k in s for k in ("all", "todos")):
        return "all"
    return "chat"


_MODEL_EN_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"^(?:please\s+)?(?:change|set)\s+(?:your\s+)?(?P<scope>(?:chat|work|background|deep\s+work|orchestrator|all)\s+)?models?\s+to\s+(?P<model>.+)$"
    ),
    re.compile(
        r"^(?:please\s+)?switch\s+(?:to\s+|(?:your\s+)?(?P<scope>(?:chat|work|background|deep\s+work|orchestrator|all)\s+)?models?\s+to\s+)(?P<model>.+)$"
    ),
    re.compile(
        r"^(?:please\s+)?use\s+(?:the\s+)?(?P<model>.+?)(?:\s+model)?(?:\s+for\s+(?P<scope>chat|work|background|deep\s+work|orchestrator|all))?$"
    ),
)

_MODEL_PT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"^(?:por\s+favor\s+)?(?:mude|muda|troque|troca)\s+todos\s+os\s+modelos\s+(?:para|pra)\s+(?P<model>.+)$"
    ),
    re.compile(
        r"^(?:por\s+favor\s+)?(?:mude|muda|troque|troca)\s+(?:os?\s+)?(?:seus?\s+)?modelos?\s+(?:(?P<scope>de\s+chat|de\s+trabalho|de\s+fundo|em\s+segundo\s+plano|do\s+orquestrador|do\s+orchestrator)\s+)?(?:para|pra)\s+(?P<model>.+)$"
    ),
    re.compile(
        r"^(?:por\s+favor\s+)?(?:mude|muda|troque|troca)\s+(?:para|pra)\s+(?:o\s+)?modelo\s+(?P<model>.+)$"
    ),
    re.compile(
        r"^(?:por\s+favor\s+)?(?:use|usa|usar)\s+(?:o\s+)?modelo\s+(?P<model>.+?)(?:\s+(?:para|pro|no)\s+(?P<scope>chat|trabalho|fundo|segundo\s+plano|orquestrador|orchestrator))?$"
    ),
)


def parse_model_change_command(
    text: str,
    assistant_name: str = "Jarvis",
) -> tuple[str, str, str, str] | None:
    """Detect EN/PT instant model-switch commands and return (scope, model_id, label, lang_hint)."""
    stripped = _strip_leading_assistant_prefix(text, assistant_name)
    folded = _strip_accents(stripped).strip(" .,!?;:")
    if not folded:
        return None

    for idx, pat in enumerate(_MODEL_EN_PATTERNS):
        m = pat.match(folded)
        if m:
            model_raw = m.group("model")
            resolved = resolve_model_alias(model_raw)
            if resolved:
                scope_raw = m.groupdict().get("scope")
                return _normalize_model_scope(scope_raw), resolved[0], resolved[1], "en"

    for idx, pat in enumerate(_MODEL_PT_PATTERNS):
        m = pat.match(folded)
        if m:
            model_raw = m.group("model")
            resolved = resolve_model_alias(model_raw)
            if resolved:
                scope = "all" if idx == 0 else _normalize_model_scope(m.groupdict().get("scope"))
                return scope, resolved[0], resolved[1], "pt"

    return None


# ---------------------------------------------------------------------------
# Antigravity CLI Discovery, Clean Env & Auth Preflight
# ---------------------------------------------------------------------------

def build_agy_env(cfg: dict[str, Any] | None = None) -> dict[str, str]:
    """Return subprocess env with AGY_ACCOUNT stripped unless explicitly configured in config.json."""
    return orchestrator.build_agy_env(cfg or {})


def find_agy_executable() -> str:
    """Dynamically locate `agy` on the user's machine (PATH + standard Antigravity install paths)."""
    found = shutil.which("agy")
    if found:
        return found
    local_app = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    prog_files = Path(os.environ.get("PROGRAMFILES") or "C:/Program Files")
    candidates = [
        local_app / "Programs" / "Antigravity" / "bin" / "agy.cmd",
        local_app / "Programs" / "Antigravity" / "bin" / "agy.exe",
        local_app / "Programs" / "Antigravity" / "agy.exe",
        local_app / "agy" / "bin" / "agy.exe",
        local_app / "agy" / "bin" / "agy.cmd",
        prog_files / "Antigravity" / "bin" / "agy.cmd",
        prog_files / "Antigravity" / "agy.exe",
    ]
    for cand in candidates:
        if cand.exists():
            return str(cand)
    raise FileNotFoundError(
        "Google Antigravity CLI (`agy`) was not found on PATH or in AppData. "
        "Please install Google Antigravity and sign into your own account."
    )


def is_auth_error(returncode: int, stderr_text: str, output_text: str = "") -> bool:
    """Detect Antigravity authentication / sign-in errors."""
    combined = f"{stderr_text}\n{output_text}".lower()
    auth_cues = (
        "not logged in",
        "not authenticated",
        "unauthenticated",
        "login required",
        "please sign in",
        "sign in to",
        "run `agy login`",
        "agy login",
        "no active account",
        "no credentials",
        "invalid credentials",
        "authentication required",
        "auth required",
        "unauthorized",
        "401",
    )
    if returncode != 0 and any(c in combined for c in auth_cues):
        return True
    if not output_text.strip() and any(c in stderr_text.lower() for c in auth_cues):
        return True
    return False


def check_antigravity_setup(cfg: dict[str, Any] | None = None, verify_auth: bool = True) -> tuple[bool, str, str]:
    """Verify `agy` exists and (optionally) that the user is signed into Antigravity.

    Returns (ok, status_code, message_or_exe_path) where status_code is 'ok' | 'missing' | 'auth'.
    """
    try:
        agy_exe = find_agy_executable()
    except FileNotFoundError as exc:
        return False, "missing", (
            "Google Antigravity (`agy`) was not found on this PC. "
            "Please install Google Antigravity from https://antigravity.google, sign into your own account, "
            "and restart J.A.R.V.I.S."
        )

    if not verify_auth:
        return True, "ok", agy_exe

    try:
        res = subprocess.run(
            [agy_exe, "models"],
            cwd=str(APP_DIR),
            env=build_agy_env(cfg),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=12,
            check=False,
            creationflags=CREATE_NO_WINDOW,
        )
        out = (res.stdout or "").strip()
        err = (res.stderr or "").strip()
        if is_auth_error(res.returncode, err, out):
            return False, "auth", (
                "You are not signed into Google Antigravity yet. "
                "Please sign into your own Antigravity account (open Antigravity or run `agy login` in a terminal), "
                "then try again."
            )
    except subprocess.TimeoutExpired:
        log("[Preflight] `agy models` timed out; continuing startup.")
    except Exception as exc:
        log(f"[Preflight] `agy models` check skipped ({exc}).")

    return True, "ok", agy_exe


# ---------------------------------------------------------------------------
# Clipboard & Idle / Audio Routing
# ---------------------------------------------------------------------------

class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]


def read_clipboard_context(max_chars: int = 1500) -> tuple[str, str]:
    """Read Windows Ctrl+C clipboard: returns (kind, content)."""
    if os.name != "nt":
        return "", ""
    CF_UNICODETEXT = 13
    CF_HDROP = 15
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    shell32 = ctypes.windll.shell32

    user32.OpenClipboard.argtypes = [ctypes.c_void_p]
    user32.OpenClipboard.restype = ctypes.c_bool
    user32.IsClipboardFormatAvailable.argtypes = [ctypes.c_uint]
    user32.IsClipboardFormatAvailable.restype = ctypes.c_bool
    user32.GetClipboardData.argtypes = [ctypes.c_uint]
    user32.GetClipboardData.restype = ctypes.c_void_p
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = ctypes.c_bool
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.restype = ctypes.c_bool
    shell32.DragQueryFileW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_wchar_p, ctypes.c_uint]
    shell32.DragQueryFileW.restype = ctypes.c_uint

    if not user32.OpenClipboard(None):
        return "", ""
    try:
        if user32.IsClipboardFormatAvailable(CF_HDROP):
            hdrop = user32.GetClipboardData(CF_HDROP)
            if hdrop:
                count = shell32.DragQueryFileW(hdrop, 0xFFFFFFFF, None, 0)
                paths: list[str] = []
                for i in range(min(count, 10)):
                    nchars = shell32.DragQueryFileW(hdrop, i, None, 0)
                    buf = ctypes.create_unicode_buffer(nchars + 1)
                    shell32.DragQueryFileW(hdrop, i, buf, nchars + 1)
                    if buf.value:
                        paths.append(buf.value)
                if paths:
                    return "files", "\n".join(paths)

        if user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
            hmem = user32.GetClipboardData(CF_UNICODETEXT)
            if hmem:
                ptr = kernel32.GlobalLock(hmem)
                if ptr:
                    try:
                        text = ctypes.wstring_at(ptr).strip()
                    finally:
                        kernel32.GlobalUnlock(hmem)
                    if text:
                        unquoted = text.strip('"').strip("'")
                        if re.match(r"^[a-zA-Z]:[\\/]", unquoted) or unquoted.startswith("\\\\"):
                            return "path", unquoted[:max_chars]
                        if re.match(r"^https?://\S+$", unquoted, flags=re.IGNORECASE):
                            return "url", unquoted[:max_chars]
                        if len(text) > max_chars:
                            text = text[:max_chars].rstrip() + " ... [truncated]"
                        return "text", text
    except Exception:
        pass
    finally:
        user32.CloseClipboard()
    return "", ""


def enrich_with_clipboard(transcript: str) -> str:
    """Attach Ctrl+C clipboard context when it holds a file/path/URL or when referenced."""
    kind, content = read_clipboard_context()
    if not kind or not content:
        return transcript
    low = transcript.lower()
    ref_cues = (
        "clipboard", "copied", "ctrl c", "control c", "paste",
        "this", "that", "here", "file", "path", "link", "doc", "folder", "error", "code",
        "copiei", "colar", "isso", "esse", "essa", "este", "esta", "aqui", "arquivo", "caminho", "pasta", "texto",
        "área de transferência", "area de transferencia",
    )
    should_attach = kind in ("files", "path", "url") or any(
        re.search(rf"\b{re.escape(c)}\b", low) for c in ref_cues
    )
    if not should_attach:
        return transcript
    preview = content.replace("\n", " | ")
    if len(preview) > 90:
        preview = preview[:87] + "..."
    log(f"[Clipboard:{kind}] Attached: {preview}")
    label = {
        "files": "User's Ctrl+C Clipboard (copied Explorer file/folder path(s))",
        "path": "User's Ctrl+C Clipboard (copied file/folder path)",
        "url": "User's Ctrl+C Clipboard (copied URL)",
        "text": "User's Ctrl+C Clipboard (copied text)",
    }[kind]
    return f"{transcript}\n\n[{label}:\n{content}]"


def get_idle_seconds() -> float:
    if os.name != "nt":
        return 0.0
    try:
        lii = _LASTINPUTINFO()
        lii.cbSize = ctypes.sizeof(_LASTINPUTINFO)
        if ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii)):
            tick = ctypes.windll.kernel32.GetTickCount()
            elapsed_ms = (tick - lii.dwTime) & 0xFFFFFFFF
            return elapsed_ms / 1000.0
    except Exception:
        pass
    return 0.0


_DEVICE_CACHE: dict[str, int | None] = {}
_PRESENCE_CACHE: tuple[float, tuple[int | None, str, bool]] = (0.0, (None, "default", True))
_AUDIO_OVERRIDE: str = "auto"  # 'auto' | 'headphones' | 'speakers'
_GLOBAL_INTERRUPT_EVENT = threading.Event()
_KOKORO_LOCK = threading.Lock()
_KOKORO_INSTANCE: Any = None
_KOKORO_UNAVAILABLE_LOGGED = False


def set_audio_output_override(mode: str) -> str:
    global _AUDIO_OVERRIDE, _PRESENCE_CACHE
    m = mode.strip().lower()
    if m not in ("auto", "headphones", "speakers"):
        m = "auto"
    _AUDIO_OVERRIDE = m
    _PRESENCE_CACHE = (0.0, (None, "default", True))
    return m


def get_audio_output_override() -> str:
    return _AUDIO_OVERRIDE


def has_local_kokoro(cfg: dict[str, Any]) -> bool:
    model_p = Path(cfg.get("kokoro_model", "models/kokoro/kokoro-v1.0.int8.onnx"))
    voices_p = Path(cfg.get("kokoro_voices", "models/kokoro/voices-v1.0.bin"))
    if not model_p.is_absolute():
        model_p = APP_DIR / model_p
    if not voices_p.is_absolute():
        voices_p = APP_DIR / voices_p
    return model_p.exists() and voices_p.exists()


def get_kokoro(cfg: dict[str, Any]) -> Any:
    """Lazy-load Kokoro-82M ONNX once if weights exist locally."""
    global _KOKORO_INSTANCE
    with _KOKORO_LOCK:
        if _KOKORO_INSTANCE is not None:
            return _KOKORO_INSTANCE
        model_p = Path(cfg.get("kokoro_model", "models/kokoro/kokoro-v1.0.int8.onnx"))
        voices_p = Path(cfg.get("kokoro_voices", "models/kokoro/voices-v1.0.bin"))
        if not model_p.is_absolute():
            model_p = APP_DIR / model_p
        if not voices_p.is_absolute():
            voices_p = APP_DIR / voices_p
        if not model_p.exists() or not voices_p.exists():
            raise FileNotFoundError("Local Kokoro weights not downloaded")
        from kokoro_onnx import Kokoro
        log(f"[TTS] Loading local Kokoro-82M ({model_p.name})...")
        _KOKORO_INSTANCE = Kokoro(str(model_p), str(voices_p))
        return _KOKORO_INSTANCE


def _resolve_kokoro_voice(lang: str, cfg: dict[str, Any]) -> tuple[str, str]:
    is_pt = (lang or "").startswith("pt")
    if is_pt:
        return str(cfg.get("kokoro_voice_pt", "pm_santa")), "pt-br"
    return str(cfg.get("kokoro_voice_en", "bm_george")), str(cfg.get("kokoro_lang_en", "en-gb"))


_TTS_CACHE_LOCK = threading.Lock()
_TTS_CACHE: dict[tuple[str, str, str, str], tuple[np.ndarray, int]] = {}
_TTS_CACHE_MAX = 48


class _EdgeAsyncBridge:
    """Persistent background asyncio loop + warm aiohttp TCPConnector for low-latency Edge TTS."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._connector: Any = None

    def _ensure_started(self) -> tuple[asyncio.AbstractEventLoop, Any]:
        with self._lock:
            if self._loop is not None and self._loop.is_running() and self._connector is not None:
                return self._loop, self._connector
            ready = threading.Event()
            holder: dict[str, Any] = {}

            def _runner() -> None:
                import socket
                import aiohttp
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)

                async def _make_conn() -> Any:
                    return aiohttp.TCPConnector(
                        family=socket.AF_INET,
                        limit=6,
                        ttl_dns_cache=600,
                        keepalive_timeout=60,
                        enable_cleanup_closed=True,
                    )

                conn = loop.run_until_complete(_make_conn())
                holder["loop"] = loop
                holder["conn"] = conn
                ready.set()
                loop.run_forever()

            t = threading.Thread(target=_runner, daemon=True)
            t.start()
            ready.wait(timeout=5.0)
            self._loop = holder["loop"]
            self._connector = holder["conn"]
            return self._loop, self._connector

    def stream_mp3_chunks(
        self,
        text: str,
        voice: str,
        rate: str,
        cancel_event: threading.Event | None = None,
    ) -> queue.Queue[bytes | Exception | None]:
        loop, conn = self._ensure_started()
        out_q: queue.Queue[bytes | Exception | None] = queue.Queue()

        async def _producer() -> None:
            try:
                comm = edge_tts.Communicate(
                    text=text,
                    voice=voice,
                    rate=rate,
                    connector=conn,
                    connect_timeout=8,
                    max_retries=1,
                    retry_delay=0.25,
                )
                async for chunk in comm.stream():
                    if cancel_event is not None and cancel_event.is_set():
                        break
                    if chunk["type"] == "audio":
                        out_q.put(chunk["data"])
            except Exception as exc:
                out_q.put(exc)
            finally:
                out_q.put(None)

        asyncio.run_coroutine_threadsafe(_producer(), loop)
        return out_q


_EDGE_BRIDGE = _EdgeAsyncBridge()


def _tts_cache_get(key: tuple[str, str, str, str]) -> tuple[np.ndarray, int] | None:
    with _TTS_CACHE_LOCK:
        return _TTS_CACHE.get(key)


def _tts_cache_put(key: tuple[str, str, str, str], val: tuple[np.ndarray, int]) -> None:
    with _TTS_CACHE_LOCK:
        if len(_TTS_CACHE) >= _TTS_CACHE_MAX:
            _TTS_CACHE.pop(next(iter(_TTS_CACHE)))
        _TTS_CACHE[key] = val


def stream_edge_tts_pcm(
    text: str,
    voice: str,
    rate: str = "+0%",
    cancel_event: threading.Event | None = None,
) -> Any:
    """Yield (float32_mono_pcm, 24000) chunks incrementally as Microsoft streams MP3 frames."""
    cache_key = ("edge", voice, rate, text)
    cached = _tts_cache_get(cache_key)
    if cached is not None:
        yield cached
        return

    last_exc: Exception | None = None
    fallback_voice = "pt-BR-FranciscaNeural" if voice.lower().startswith("pt") else "en-US-GuyNeural"
    for attempt in range(2):
        use_voice = voice if attempt == 0 else fallback_voice
        if cancel_event is not None and cancel_event.is_set():
            return
        chunk_q = _EDGE_BRIDGE.stream_mp3_chunks(text, use_voice, rate, cancel_event=cancel_event)
        codec = av.CodecContext.create("mp3", "r")
        resampler = av.audio.resampler.AudioResampler(format="flt", layout="mono", rate=24000)
        yielded_any = False
        trimmed_head = False
        collected: list[np.ndarray] = []
        keep_for_cache = len(text) <= 120
        failed = False

        try:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    return
                try:
                    item = chunk_q.get(timeout=10.0)
                except queue.Empty:
                    last_exc = TimeoutError("Edge TTS stream timed out")
                    failed = True
                    break
                if item is None:
                    break
                if isinstance(item, Exception):
                    last_exc = item
                    failed = True
                    break

                pcm_parts: list[np.ndarray] = []
                for pkt in codec.parse(item):
                    for frame in codec.decode(pkt):
                        for rf in resampler.resample(frame):
                            arr = rf.to_ndarray()
                            if arr.ndim == 2:
                                arr = arr[0]
                            pcm_parts.append(np.asarray(arr, dtype=np.float32))
                if pcm_parts:
                    seg = np.concatenate(pcm_parts)
                    if not trimmed_head:
                        active = np.flatnonzero(np.abs(seg) > 0.004)
                        if active.size == 0:
                            continue
                        seg = seg[max(0, int(active[0]) - int(24000 * 0.02)):]
                        trimmed_head = True
                    if seg.size > 0:
                        yielded_any = True
                        if keep_for_cache:
                            collected.append(seg)
                        yield seg, 24000

            if not failed and (cancel_event is None or not cancel_event.is_set()):
                pcm_parts = []
                for pkt in codec.parse(b""):
                    for frame in codec.decode(pkt):
                        for rf in resampler.resample(frame):
                            arr = rf.to_ndarray()
                            if arr.ndim == 2:
                                arr = arr[0]
                            pcm_parts.append(np.asarray(arr, dtype=np.float32))
                for frame in codec.decode(None):
                    for rf in resampler.resample(frame):
                        arr = rf.to_ndarray()
                        if arr.ndim == 2:
                            arr = arr[0]
                        pcm_parts.append(np.asarray(arr, dtype=np.float32))
                if pcm_parts:
                    seg = np.concatenate(pcm_parts)
                    active = np.flatnonzero(np.abs(seg) > 0.004)
                    if active.size > 0:
                        seg = seg[:min(len(seg), int(active[-1]) + int(24000 * 0.03))]
                    if seg.size > 0:
                        yielded_any = True
                        if keep_for_cache:
                            collected.append(seg)
                        yield seg, 24000

            if not failed and yielded_any:
                if keep_for_cache and collected:
                    _tts_cache_put(cache_key, (np.concatenate(collected), 24000))
                return
        except Exception as exc:
            last_exc = exc
            failed = True

        if yielded_any:
            return
        if attempt == 0:
            time.sleep(0.2)

    if last_exc is not None:
        log(f"[TTS] Neural voice unavailable ({last_exc}); using Windows voice.")


def synthesize_tts_pcm(
    text: str,
    lang: str,
    cfg: dict[str, Any],
    voice_override: str | None = None,
    rate_override: str | None = None,
) -> tuple[np.ndarray, int] | None:
    """Synthesize speech using local Kokoro (when downloaded) or Edge TTS (`en-GB-RyanNeural`)."""
    global _KOKORO_UNAVAILABLE_LOGGED
    engine = str(cfg.get("tts_engine", "kokoro")).lower()
    if engine == "kokoro":
        if has_local_kokoro(cfg):
            try:
                kokoro = get_kokoro(cfg)
                k_voice, k_lang = _resolve_kokoro_voice(lang, cfg)
                cache_key = ("kokoro", k_voice, str(cfg.get("kokoro_speed", 1.0)), text)
                cached = _tts_cache_get(cache_key)
                if cached is not None:
                    return cached
                speed = float(cfg.get("kokoro_speed", 1.0))
                samples, sr = kokoro.create(text, voice=k_voice, speed=speed, lang=k_lang)
                pcm = np.asarray(samples, dtype=np.float32)
                if pcm.size > 0:
                    mag = np.abs(pcm)
                    active = np.flatnonzero(mag > 0.004)
                    if active.size > 0:
                        pad = int(sr * 0.03)
                        pcm = pcm[max(0, int(active[0]) - pad):min(len(mag), int(active[-1]) + pad)]
                    res = (pcm, int(sr))
                    if len(text) <= 120:
                        _tts_cache_put(cache_key, res)
                    return res
            except Exception as exc:
                if not _KOKORO_UNAVAILABLE_LOGGED:
                    _KOKORO_UNAVAILABLE_LOGGED = True
                    log(f"[TTS] Kokoro unavailable ({exc}); using Edge Neural voice.")
        elif not _KOKORO_UNAVAILABLE_LOGGED:
            _KOKORO_UNAVAILABLE_LOGGED = True
            log("[TTS] Local Kokoro voice pack not found; using Edge Neural voice (run download-kokoro.ps1 anytime for offline Kokoro).")

    voice = voice_override or (cfg.get("voice_pt", "pt-BR-AntonioNeural") if (lang or "").startswith("pt") else cfg.get("voice_en", "en-GB-RyanNeural"))
    rate = rate_override or str(cfg.get("tts_rate", "+0%"))
    parts: list[np.ndarray] = []
    sr_out = 24000
    for seg, sr in stream_edge_tts_pcm(text, voice, rate=rate):
        parts.append(seg)
        sr_out = sr
    if parts:
        return np.concatenate(parts), sr_out
    return None


def lower_process_priority() -> None:
    if os.name != "nt":
        return
    try:
        BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
        handle = ctypes.windll.kernel32.GetCurrentProcess()
        ctypes.windll.kernel32.SetPriorityClass(handle, BELOW_NORMAL_PRIORITY_CLASS)
    except Exception:
        pass


def trim_log_if_large(max_bytes: int = 262_144) -> None:
    try:
        if LOG_PATH.exists() and LOG_PATH.stat().st_size > max_bytes:
            lines = LOG_PATH.read_text(encoding="utf-8", errors="replace").splitlines()[-300:]
            LOG_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except Exception:
        pass


def is_user_at_pc(cfg: dict[str, Any]) -> bool:
    threshold = float(cfg.get("away_idle_seconds", 120))
    return get_idle_seconds() < threshold


def find_input_device_by_name(substr: str) -> int | None:
    if not substr:
        return None
    low = substr.lower()
    try:
        devs = sd.query_devices()
        for idx, d in enumerate(devs):
            if d["max_input_channels"] > 0 and low in d["name"].lower():
                api = sd.query_hostapis(d["hostapi"])["name"]
                if "MME" in api:
                    return idx
        for idx, d in enumerate(devs):
            if d["max_input_channels"] > 0 and low in d["name"].lower():
                return idx
    except Exception:
        pass
    return None


def find_output_device_by_name(substr: str) -> int | None:
    if not substr:
        return None
    if substr in _DEVICE_CACHE:
        return _DEVICE_CACHE[substr]
    low = substr.lower()
    found: int | None = None
    try:
        devs = sd.query_devices()
        for idx, d in enumerate(devs):
            if d["max_output_channels"] > 0 and low in d["name"].lower():
                api = sd.query_hostapis(d["hostapi"])["name"]
                if "MME" in api:
                    found = idx
                    break
        if found is None:
            for idx, d in enumerate(devs):
                if d["max_output_channels"] > 0 and low in d["name"].lower():
                    found = idx
                    break
    except Exception:
        pass
    _DEVICE_CACHE[substr] = found
    return found


def resolve_output_device(cfg: dict[str, Any]) -> tuple[int | None, str, bool]:
    """Return (sounddevice_index_or_None, 'default'|'headphones'|'speakers', at_pc)."""
    global _PRESENCE_CACHE
    override = _AUDIO_OVERRIDE or str(cfg.get("audio_output_override", "auto")).lower()
    if override == "headphones":
        idx = find_output_device_by_name(str(cfg.get("headphones_device_match", "Headphones")))
        return idx, "headphones", True
    if override == "speakers":
        idx = find_output_device_by_name(str(cfg.get("speakers_device_match", "Speakers")))
        return idx, "speakers", False

    if not cfg.get("presence_audio_routing", False):
        return None, "default", True

    now = time.monotonic()
    if (now - _PRESENCE_CACHE[0]) < 4.0:
        return _PRESENCE_CACHE[1]
    at_pc = is_user_at_pc(cfg)
    if at_pc:
        idx = find_output_device_by_name(str(cfg.get("headphones_device_match", "Headphones")))
        res = (idx, "headphones", True)
    else:
        idx = find_output_device_by_name(str(cfg.get("speakers_device_match", "Speakers")))
        res = (idx, "speakers", False)
    _PRESENCE_CACHE = (now, res)
    return res


def play_tone(
    freqs: list[tuple[float, float]],
    volume: float = 0.22,
    device: int | None = None,
    blocking: bool = True,
) -> None:
    sr = 24000
    segments: list[np.ndarray] = []
    for freq, dur in freqs:
        t = np.linspace(0, dur, int(sr * dur), endpoint=False, dtype=np.float32)
        wave = np.sin(2.0 * np.pi * freq * t)
        fade = max(1, int(sr * 0.012))
        env = np.ones_like(wave)
        env[:fade] = np.linspace(0.0, 1.0, fade, dtype=np.float32)
        env[-fade:] = np.linspace(1.0, 0.0, fade, dtype=np.float32)
        segments.append(wave * env * volume)
    audio = np.concatenate(segments)
    sd.play(audio, sr, device=device, blocking=blocking)


def play_wake_chime(device: int | None = None) -> None:
    sound_fx.play_wake_shimmer(device=device)


def play_followup_chime(device: int | None = None) -> None:
    play_tone([(659.25, 0.055)], volume=0.14, device=device, blocking=True)


def play_done_chime(device: int | None = None) -> None:
    play_tone([(740.0, 0.038), (587.33, 0.045)], volume=0.12, device=device, blocking=False)


# ---------------------------------------------------------------------------
# Action Tags ([[TASK:...]], [[DISPATCH:...]], [[OPEN:...]], [[REMIND:...]])
# ---------------------------------------------------------------------------

TASK_RE = re.compile(
    r"\[\[\s*TASK\s*:\s*(?:elevated\s*=\s*(true|false)\s*\|\s*)?(.+?)\s*\]\]",
    re.IGNORECASE | re.DOTALL,
)
DISPATCH_RE = re.compile(
    r"\[\[\s*DISPATCH\s*:\s*([a-zA-Z0-9_-]+)\s*(?:\|\s*elevated\s*=\s*(true|false)\s*)?\|\s*(.+?)\s*\]\]",
    re.IGNORECASE | re.DOTALL,
)
OPEN_RE = re.compile(
    r"\[\[\s*OPEN\s*:\s*(.+?)\s*\]\]",
    re.IGNORECASE | re.DOTALL,
)
REMIND_RE = re.compile(
    r"\[\[\s*REMIND\s*:\s*([^|\]]+?)\s*\|\s*(.+?)\s*\]\]",
    re.IGNORECASE | re.DOTALL,
)
SET_NAME_RE = re.compile(
    r"\[\[\s*SET_NAME\s*:\s*([^\]]+?)\s*\]\]",
    re.IGNORECASE,
)
SET_MODEL_RE = re.compile(
    r"\[\[\s*SET_MODEL\s*:\s*(?:(chat|work|orchestrator|all)\s*\|\s*)?([^\]]+?)\s*\]\]",
    re.IGNORECASE,
)

_ACTIVE_REMINDERS: Any = None


def extract_set_names(text: str) -> list[str]:
    out: list[str] = []
    for m in SET_NAME_RE.finditer(text or ""):
        clean = _clean_extracted_name(m.group(1))
        if clean:
            out.append(clean)
    return out


def extract_set_models(text: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for m in SET_MODEL_RE.finditer(text or ""):
        scope = _normalize_model_scope(m.group(1) or "chat")
        spec = (m.group(2) or "").strip()
        if spec:
            out.append((scope, spec))
    return out


def extract_opens(text: str) -> list[str]:
    return [m.group(1).strip() for m in OPEN_RE.finditer(text or "") if m.group(1).strip()]


def extract_reminds(text: str) -> list[tuple[str, str]]:
    return [(m.group(1).strip(), m.group(2).strip()) for m in REMIND_RE.finditer(text or "") if m.group(2).strip()]


def execute_reminds(text: str, lang: str = "en") -> None:
    if _ACTIVE_REMINDERS is None:
        return
    for r_when, r_msg in extract_reminds(text):
        _ACTIVE_REMINDERS.schedule_from_tag(r_when, r_msg, lang)


def execute_open_on_screen(target: str) -> None:
    def _worker() -> None:
        try:
            script = APP_DIR / "open_on_screen.py"
            res = subprocess.run(
                [sys.executable, str(script), target],
                cwd=str(APP_DIR),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                check=False,
                creationflags=CREATE_NO_WINDOW,
            )
            out = (res.stdout or res.stderr or "").strip()
            log(f"[OpenOnScreen] {target} -> {out}")
        except Exception as exc:
            log(f"[OpenOnScreen] Failed to open '{target}': {exc}")

    threading.Thread(target=_worker, daemon=True).start()


def extract_tasks(text: str) -> list[tuple[bool, str]]:
    """Return list of (elevated, task_brief) from [[TASK:...]] and [[DISPATCH:...]] tags."""
    out: list[tuple[bool, str]] = []
    for m in TASK_RE.finditer(text or ""):
        elev = (m.group(1) or "true").strip().lower() == "true"
        brief = m.group(2).strip()
        if brief:
            out.append((elev, brief))
    for m in DISPATCH_RE.finditer(text or ""):
        elev = (m.group(2) or "true").strip().lower() == "true"
        brief = m.group(3).strip()
        if brief:
            out.append((elev, brief))
    return out


_CHAT_AMP_CALLBACK: Callable[[float], None] | None = None


def push_live_amp(amp: float) -> None:
    clamped = max(0.0, min(1.0, float(amp)))
    if _CHAT_AMP_CALLBACK is not None:
        try:
            _CHAT_AMP_CALLBACK(clamped)
        except Exception:
            pass


def clean_for_speech(text: str) -> str:
    """Strip action tags, markdown, code blocks, and raw Windows paths so TTS reads naturally."""
    text = TASK_RE.sub("", text)
    text = DISPATCH_RE.sub("", text)
    text = OPEN_RE.sub("", text)
    text = REMIND_RE.sub("", text)
    text = SET_NAME_RE.sub("", text)
    text = SET_MODEL_RE.sub("", text)
    text = orchestrator.ORCHESTRATE_RE.sub("", text)
    text = re.sub(r"\[\[(?:TASK|DISPATCH|OPEN|REMIND|ORCHESTRATE|SET_NAME|SET_MODEL)[^\]]*$", "", text, flags=re.IGNORECASE)
    text = re.sub(r"```[\s\S]*?```", " I've placed the code in the chat window. ", text)
    text = re.sub(r"`([^`]+)`", r"\1", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"https?://\S+", "", text)
    text = re.sub(r"\b[A-Za-z]:\\(?:[^\s,;()\"'<>|]+\\)+([^\s,;()\"'<>|]+)", r"\1", text)
    text = re.sub(r"^\s{0,3}#{1,6}\s+", "", text, flags=re.MULTILINE)
    text = re.sub(r"[*_~]+", "", text)
    text = re.sub(r"^\s*[-•]\s+", "", text, flags=re.MULTILINE)
    text = re.sub(r",\s+(boss|sir)\b", r" \1", text, flags=re.IGNORECASE)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _speak_windows_fallback(text: str) -> None:
    safe_text = text.replace("'", "''")
    ps_cmd = (
        "Add-Type -AssemblyName System.Speech; "
        "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
        f"$s.Speak('{safe_text}')"
    )
    subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps_cmd],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=CREATE_NO_WINDOW,
    )


def speak(
    text: str,
    lang: str,
    cfg: dict[str, Any],
    voice_override: str | None = None,
    rate_override: str | None = None,
) -> None:
    spoken = clean_for_speech(text)
    if not spoken:
        return
    if len(spoken) > 1200:
        spoken = spoken[:1200].rsplit(".", 1)[0] + ". Check the chat window for the full details."

    out_dev, _, _ = resolve_output_device(cfg)
    res = synthesize_tts_pcm(spoken, lang, cfg, voice_override=voice_override, rate_override=rate_override)
    if res is not None:
        pcm, sr = res
        tail_shape = (int(sr * 0.09),) if pcm.ndim == 1 else (int(sr * 0.09), pcm.shape[1])
        pcm_padded = np.concatenate([pcm, np.zeros(tail_shape, dtype=np.float32)], axis=0)
        sd.play(pcm_padded, sr, device=out_dev, blocking=True)
        return
    _speak_windows_fallback(spoken)


class StreamingSpeaker:
    """Two-stage prefetching TTS pipeline with real-time barge-in interruption."""

    def __init__(
        self,
        lang: str,
        cfg: dict[str, Any],
        on_speaking: Callable[[], None] | None = None,
        voice_override: str | None = None,
        rate_override: str | None = None,
        audio_q: queue.Queue[np.ndarray] | None = None,
        noise_floor: float = 0.008,
    ) -> None:
        self.lang = lang
        self.cfg = cfg
        self.on_speaking = on_speaking
        self.voice_override = voice_override
        self.rate_override = rate_override
        self._audio_q = audio_q
        self._noise_floor = noise_floor
        self._text_q: queue.Queue[str | None] = queue.Queue()
        self._pcm_q: queue.Queue[tuple[np.ndarray, int, bool] | None] = queue.Queue(maxsize=48)
        self._spoken_chars = 0
        self._max_chars = 1600
        self._truncated_announced = False
        self.interrupted = False
        self.barge_in_chunks: list[np.ndarray] = []
        self._cancel_event = threading.Event()
        self._synth_thread = threading.Thread(target=self._synth_worker, daemon=True)
        self._play_thread = threading.Thread(target=self._play_worker, daemon=True)
        self._synth_thread.start()
        self._play_thread.start()

    def enqueue(self, text: str) -> None:
        if self._cancel_event.is_set():
            return
        cleaned = clean_for_speech(text)
        if not cleaned:
            return
        if self._spoken_chars >= self._max_chars:
            if not self._truncated_announced:
                self._truncated_announced = True
                note = "Verifique a janela de chat para o restante." if (self.lang or "").startswith("pt") else "Check the chat window for the rest."
                self._text_q.put(note)
            return
        self._spoken_chars += len(cleaned)
        self._text_q.put(cleaned)

    def _stream_sentence_to_pcm_q(self, text: str) -> None:
        engine = str(self.cfg.get("tts_engine", "kokoro")).lower()
        use_kokoro = (engine == "kokoro" and has_local_kokoro(self.cfg))
        if not use_kokoro:
            voice = self.voice_override or (
                self.cfg.get("voice_pt", "pt-BR-AntonioNeural")
                if (self.lang or "").startswith("pt")
                else self.cfg.get("voice_en", "en-GB-RyanNeural")
            )
            rate = self.rate_override or str(self.cfg.get("tts_rate", "+0%"))
            got_any = False
            for seg, sr in stream_edge_tts_pcm(text, voice, rate=rate, cancel_event=self._cancel_event):
                if self._cancel_event.is_set():
                    return
                got_any = True
                self._pcm_q.put((seg, sr, False))
            if got_any and not self._cancel_event.is_set():
                self._pcm_q.put((np.zeros((int(24000 * 0.04),), dtype=np.float32), 24000, True))
                return
            if not self._cancel_event.is_set():
                _speak_windows_fallback(text)
            return

        res = synthesize_tts_pcm(text, self.lang, self.cfg, voice_override=self.voice_override, rate_override=self.rate_override)
        if res is not None and not self._cancel_event.is_set():
            self._pcm_q.put((res[0], res[1], True))

    def _synth_worker(self) -> None:
        try:
            while not self._cancel_event.is_set():
                item = self._text_q.get()
                if item is None:
                    self._text_q.task_done()
                    break
                if self._cancel_event.is_set():
                    self._text_q.task_done()
                    break
                batch = [item]
                saw_sentinel = False
                while True:
                    try:
                        nxt = self._text_q.get_nowait()
                    except queue.Empty:
                        break
                    if nxt is None:
                        saw_sentinel = True
                        self._text_q.task_done()
                        break
                    batch.append(nxt)
                    self._text_q.task_done()
                    if sum(len(x) for x in batch) >= 260:
                        break
                combined = " ".join(batch)
                self._stream_sentence_to_pcm_q(combined)
                self._text_q.task_done()
                if saw_sentinel:
                    break
        finally:
            self._pcm_q.put(None)

    def _check_barge_in(
        self,
        allow_barge: bool,
        is_speakers: bool,
        out_rms: float,
        consec: list[int],
        buf: list[np.ndarray],
    ) -> bool:
        if _GLOBAL_INTERRUPT_EVENT.is_set():
            _GLOBAL_INTERRUPT_EVENT.clear()
            self.interrupted = True
            self.barge_in_chunks = []
            self._cancel_event.set()
            return True
        if not allow_barge or self._audio_q is None:
            return False
        if is_speakers:
            thresh = max(0.032, min(0.16, out_rms * 0.45 + self._noise_floor * 2.5 + 0.012))
            needed = 4
        else:
            thresh = max(0.018, min(0.06, self._noise_floor * 2.8 + 0.009))
            needed = 3
        while True:
            try:
                chunk = self._audio_q.get_nowait()
            except queue.Empty:
                break
            fchunk = chunk.astype(np.float32) / 32768.0
            rms = float(np.sqrt(np.mean(fchunk ** 2)))
            if rms >= thresh:
                consec[0] += 1
                buf.append(chunk)
                if consec[0] >= needed:
                    self.interrupted = True
                    self.barge_in_chunks = list(buf)
                    self._cancel_event.set()
                    return True
            else:
                consec[0] = 0
                buf.clear()
        return False

    def _play_worker(self) -> None:
        out_dev, out_label, _ = resolve_output_device(self.cfg)
        is_speakers = (out_label == "speakers")
        allow_barge = bool(self.cfg.get("barge_in_enabled", True)) and self._audio_q is not None
        if allow_barge and self._audio_q is not None:
            while not self._audio_q.empty():
                try:
                    self._audio_q.get_nowait()
                except queue.Empty:
                    break
        consec = [0]
        barge_buf: list[np.ndarray] = []

        stream: sd.OutputStream | None = None
        stream_sr = 0
        stream_ch = 0
        spoke_cb_fired = False
        try:
            while True:
                item = self._pcm_q.get()
                if item is None:
                    self._pcm_q.task_done()
                    break
                if self._cancel_event.is_set():
                    self._pcm_q.task_done()
                    continue
                pcm, sr, end_of_sentence = item
                ch = 1 if pcm.ndim == 1 else pcm.shape[1]
                if pcm.ndim == 1:
                    pcm = pcm.reshape(-1, 1)
                if stream is None or sr != stream_sr or ch != stream_ch:
                    if stream is not None:
                        stream.write(np.zeros((int(stream_sr * 0.06), stream_ch), dtype=np.float32))
                        stream.stop()
                        stream.close()
                    stream = sd.OutputStream(samplerate=sr, channels=ch, dtype="float32", device=out_dev)
                    stream.start()
                    stream_sr, stream_ch = sr, ch
                if self.on_speaking and not spoke_cb_fired:
                    spoke_cb_fired = True
                    self.on_speaking()

                frame_len = max(256, int(sr * 0.08))
                pcm_c = np.ascontiguousarray(pcm, dtype=np.float32)
                for pos in range(0, len(pcm_c), frame_len):
                    frame = pcm_c[pos:pos + frame_len]
                    frame_rms = float(np.sqrt(np.mean(frame ** 2)))
                    push_live_amp(frame_rms * 5.8)
                    out_rms = frame_rms if is_speakers else 0.0
                    if self._check_barge_in(allow_barge, is_speakers, out_rms, consec, barge_buf):
                        log(f"[Barge-in] User interrupted speech ({out_label})—listening immediately.")
                        break
                    stream.write(frame)
                if end_of_sentence and not self._cancel_event.is_set():
                    stream.write(np.zeros((int(sr * 0.04), ch), dtype=np.float32))
                self._pcm_q.task_done()
        except Exception as exc:
            log(f"[TTS] Gapless play error: {exc}")
        finally:
            push_live_amp(0.0)
            if stream is not None:
                try:
                    if not self._cancel_event.is_set():
                        stream.write(np.zeros((int(stream_sr * 0.11), stream_ch), dtype=np.float32))
                    stream.stop()
                    stream.close()
                except Exception:
                    pass

    def finish(self) -> None:
        self._text_q.put(None)
        self._synth_thread.join()
        self._play_thread.join()


def _pop_complete_sentences(buf: str, min_chars: int = 75) -> tuple[list[str], str]:
    if buf.count("```") % 2 == 1:
        return [], buf
    open_tag = buf.rfind("[[")
    if open_tag != -1 and "]]" not in buf[open_tag:]:
        prefix = buf[:open_tag]
        tail = buf[open_tag:]
        if not prefix.strip():
            return [], buf
        parts, rem = _pop_complete_sentences(prefix, min_chars=min_chars)
        return parts, rem + tail
    parts: list[str] = []
    pattern = re.compile(r"(?:[.!?]+(?:\s+|$)|\n\n+)")
    last_end = 0
    for m in pattern.finditer(buf):
        end = m.end()
        token = m.group(0)
        if end == len(buf) and not token.endswith((" ", "\n", "\t")):
            break
        chunk = buf[last_end:end].strip()
        if len(chunk) < min_chars:
            continue
        if chunk:
            parts.append(chunk)
        last_end = end
    return parts, buf[last_end:]


def reply_requests_permission(reply: str) -> bool:
    low = reply.lower()
    cues = (
        "permission", "approve", "allow me", "should i go ahead",
        "would you like me to", "want me to go ahead", "want me to run",
        "denied", "permissão", "permissao", "autoriza", "posso prosseguir",
        "posso fazer", "quer que eu",
    )
    return any(c in low for c in cues)


def is_voice_approval(transcript: str) -> bool:
    t = transcript.lower().strip()
    for src, dst in (("á", "a"), ("à", "a"), ("â", "a"), ("ã", "a"), ("é", "e"), ("ê", "e"), ("í", "i"), ("ó", "o"), ("ô", "o"), ("õ", "o"), ("ú", "u"), ("ç", "c")):
        t = t.replace(src, dst)
    norm = re.sub(r"[^a-z0-9\s]", " ", t)
    norm = re.sub(r"\s+", " ", norm).strip()
    if not norm:
        return False
    deny_starts = ("no ", "no$", "nope", "nah", "cancel", "deny", "don t", "dont", "stop", "nao", "cancela", "negado")
    for d in deny_starts:
        if d.endswith("$"):
            if norm == d[:-1]:
                return False
        elif norm == d or norm.startswith(d + " "):
            return False
    approve_cues = (
        "yes", "yeah", "yep", "sure", "ok", "okay", "alright", "all right",
        "go ahead", "allow", "approve", "approved", "granted", "do it",
        "give permission", "have permission", "you can", "please do",
        "sim", "pode", "autorizo", "autorizado", "permito", "vai la", "manda ver",
    )
    return any(
        norm == c or norm.startswith(c + " ") or (" " + c + " ") in (" " + norm + " ")
        for c in approve_cues
    )


# ---------------------------------------------------------------------------
# Focus Timer, Reminders & Background Deep-Work Tasks
# ---------------------------------------------------------------------------

class FocusTimerManager:
    """Voice-controlled Focus / Pomodoro timer."""

    def __init__(self, cfg: dict[str, Any], announcements: queue.Queue[Any]) -> None:
        self.cfg = cfg
        self.announcements = announcements
        self._lock = threading.Lock()
        self._state = "idle"
        self._label = "Focus"
        self._total_sec = 25 * 60
        self._remaining_sec = 25 * 60
        self._end_epoch = 0.0
        self._timer: threading.Timer | None = None

    def _schedule_finish(self, seconds: float, lang: str) -> None:
        if self._timer is not None:
            self._timer.cancel()
        self._timer = threading.Timer(max(1.0, seconds), self._on_finish, args=(lang,))
        self._timer.daemon = True
        self._timer.start()

    def _on_finish(self, lang: str) -> None:
        with self._lock:
            if self._state != "running":
                return
            self._state = "done"
            self._remaining_sec = 0
            self._end_epoch = 0.0
            lbl = self._label
        msg = (
            f"Tempo esgotado. Sua sessão de {lbl} terminou."
            if (lang or "").startswith("pt")
            else f"Time's up. Your {lbl.lower()} timer is complete."
        )
        self.announcements.put((msg, lang, False))

    def handle_voice(self, transcript: str, lang: str) -> str | None:
        low = transcript.lower()
        timer_words = ("timer", "pomodoro", "focus", "break", "cronômetro", "cronometro", "foco", "pausa", "descanso")
        if not any(w in low for w in timer_words) and "how much time" not in low and "quanto tempo" not in low:
            return None

        if any(p in low for p in ("how much time", "time left", "quanto tempo", "falta quanto")):
            with self._lock:
                if self._state == "running":
                    rem = max(0, int(round(self._end_epoch - time.time())))
                elif self._state == "paused":
                    rem = int(self._remaining_sec)
                else:
                    return "Não há nenhum timer ativo." if lang.startswith("pt") else "There's no focus timer running right now."
            mins, secs = divmod(rem, 60)
            if lang.startswith("pt"):
                return f"Faltam {mins} minutos e {secs} segundos no timer."
            return f"You have {mins} minutes and {secs} seconds left on your {self._label.lower()} timer."

        if any(p in low for p in ("pause", "pausa", "pausar")) and "break" not in low:
            with self._lock:
                if self._state != "running":
                    return "The timer isn't running."
                self._remaining_sec = max(0.0, self._end_epoch - time.time())
                self._state = "paused"
                self._end_epoch = 0.0
                if self._timer:
                    self._timer.cancel()
            return "Timer pausado." if lang.startswith("pt") else "Focus timer paused."

        if any(p in low for p in ("resume", "continue", "retomar", "continuar")):
            with self._lock:
                if self._state != "paused" or self._remaining_sec <= 0:
                    return "There's no paused timer to resume."
                self._state = "running"
                self._end_epoch = time.time() + self._remaining_sec
                self._schedule_finish(self._remaining_sec, lang)
            return "Timer retomado." if lang.startswith("pt") else "Focus timer resumed."

        if any(p in low for p in ("stop", "cancel", "reset", "clear", "parar", "cancelar", "zerar")):
            with self._lock:
                if self._timer:
                    self._timer.cancel()
                self._state = "idle"
                self._remaining_sec = self._total_sec
                self._end_epoch = 0.0
            return "Timer cancelado." if lang.startswith("pt") else "Focus timer cleared."

        if any(p in low for p in ("start", "set", "begin", "inicia", "começa", "comeca", "coloca", "bota", "timer")):
            m = re.search(r"(\d+)\s*(minute|min|m\b|second|sec|s\b|hora|hour|h\b)", low)
            is_break = any(w in low for w in ("break", "descanso", "intervalo"))
            if m:
                val = int(m.group(1))
                unit = m.group(2)
                if unit.startswith("h"):
                    secs = val * 3600
                elif unit.startswith("s"):
                    secs = val
                else:
                    secs = val * 60
            else:
                secs = (5 * 60) if is_break else (25 * 60)
            secs = max(5, min(secs, 4 * 3600))
            lbl = "Break" if is_break else "Focus"
            with self._lock:
                self._label = lbl
                self._total_sec = secs
                self._remaining_sec = float(secs)
                self._state = "running"
                self._end_epoch = time.time() + secs
                self._schedule_finish(secs, lang)
            mins = secs // 60
            rem_s = secs % 60
            dur_txt = f"{mins} minute" if rem_s == 0 else f"{mins} minute {rem_s} second"
            if lang.startswith("pt"):
                return f"Timer de {lbl.lower()} iniciado por {mins} minutos."
            return f"Started a {dur_txt} {lbl.lower()} timer."

        return None


class ReminderManager:
    """Persistent spoken reminders (relative time, clock time, list, cancel, and [[REMIND:...]])."""

    def __init__(self, cfg: dict[str, Any], announcements: queue.Queue[Any]) -> None:
        self.cfg = cfg
        self.announcements = announcements
        self.path = APP_DIR / "reminders.json"
        self._lock = threading.Lock()
        self._items: dict[str, dict[str, Any]] = {}
        self._timers: dict[str, threading.Timer] = {}
        self._load_and_arm()

    def _save(self) -> None:
        try:
            self.path.write_text(json.dumps(list(self._items.values()), ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    def _arm_item(self, item: dict[str, Any]) -> None:
        rid = item["id"]
        delay = max(2.0, float(item["due_epoch"]) - time.time())
        t = threading.Timer(delay, self._fire, args=(rid,))
        t.daemon = True
        self._timers[rid] = t
        t.start()

    def _load_and_arm(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, list):
                return
            now = time.time()
            with self._lock:
                for it in raw:
                    if not isinstance(it, dict) or "id" not in it:
                        continue
                    if float(it.get("due_epoch", 0)) < now - 12 * 3600:
                        continue
                    self._items[it["id"]] = it
                    self._arm_item(it)
        except Exception:
            pass

    def _fire(self, rid: str) -> None:
        with self._lock:
            item = self._items.pop(rid, None)
            self._timers.pop(rid, None)
            self._save()
        if not item:
            return
        lang = str(item.get("lang") or "en")
        what = str(item.get("text") or "").strip()
        msg = (
            f"Lembrete: {what or 'horário marcado'}."
            if lang.startswith("pt")
            else f"Reminder: {what or 'your scheduled reminder is due'}."
        )
        self.announcements.put((msg, lang, False))

    def schedule(self, due_epoch: float, text: str, lang: str = "en") -> dict[str, Any]:
        rid = f"rem-{int(time.time() * 1000)}-{len(self._items)}"
        item = {
            "id": rid,
            "due_epoch": float(due_epoch),
            "due_str": datetime.datetime.fromtimestamp(due_epoch).strftime("%H:%M"),
            "text": text.strip() or ("Lembrete" if lang.startswith("pt") else "Reminder"),
            "lang": lang,
        }
        with self._lock:
            self._items[rid] = item
            self._arm_item(item)
            self._save()
        log(f"[Reminder] Scheduled for {item['due_str']}: {item['text']}")
        return item

    def schedule_from_tag(self, when_spec: str, text: str, lang: str = "en") -> dict[str, Any] | None:
        ws = when_spec.strip().lower()
        now_dt = datetime.datetime.now()
        m_clk = re.match(r"^(\d{1,2}):(\d{2})(?:\s*(am|pm))?$", ws)
        if m_clk:
            hh, mm = int(m_clk.group(1)), int(m_clk.group(2))
            ampm = m_clk.group(3)
            if ampm == "pm" and hh < 12:
                hh += 12
            elif ampm == "am" and hh == 12:
                hh = 0
            target = now_dt.replace(hour=hh % 24, minute=mm % 60, second=0, microsecond=0)
            if target <= now_dt:
                target += datetime.timedelta(days=1)
            return self.schedule(target.timestamp(), text, lang)
        m_rel = re.match(r"^(\d+(?:\.\d+)?)\s*(s|sec|m|min|h|hr|hour)?", ws)
        if m_rel:
            val = float(m_rel.group(1))
            unit = m_rel.group(2) or "m"
            secs = val * 3600 if unit.startswith("h") else (val if unit.startswith("s") else val * 60)
            return self.schedule(time.time() + max(5.0, secs), text, lang)
        return None

    def handle_voice(self, transcript: str, lang: str) -> str | None:
        low = transcript.lower().strip()
        is_pt = (lang or "").startswith("pt")

        if any(p in low for p in ("what are my reminders", "list reminders", "my reminders", "quais são meus lembretes", "meus lembretes", "listar lembretes")):
            with self._lock:
                items = sorted(self._items.values(), key=lambda x: x["due_epoch"])
            if not items:
                return "Você não tem nenhum lembrete ativo." if is_pt else "You have no active reminders right now."
            parts = [f"{it['text']} at {it['due_str']}" if not is_pt else f"{it['text']} às {it['due_str']}" for it in items[:5]]
            return ("Seus lembretes: " if is_pt else "Your reminders: ") + "; ".join(parts) + "."

        if any(p in low for p in ("clear reminders", "cancel reminders", "cancel my reminders", "delete reminders", "cancelar lembretes", "apagar lembretes", "limpar lembretes")):
            with self._lock:
                for t in self._timers.values():
                    t.cancel()
                self._timers.clear()
                self._items.clear()
                self._save()
            return "Todos os lembretes foram cancelados." if is_pt else "All reminders cleared."

        m_rel = re.search(
            r"(?:remind me in|set a reminder (?:in|for)|me lembra(?:r)? em|avisa(?:r)? em)\s+(\d+)\s*(minute|min|second|sec|hour|hora|m\b|s\b|h\b)(?:s)?\s*(?:to|about|de|para)?\s*(.*)",
            low,
        )
        if m_rel:
            val = int(m_rel.group(1))
            unit = m_rel.group(2)
            what = (m_rel.group(3) or "").strip(" .!?")
            secs = val * 3600 if unit.startswith("h") else (val if unit.startswith("s") else val * 60)
            secs = max(5, min(secs, 48 * 3600))
            it = self.schedule(time.time() + secs, what, lang)
            if is_pt:
                return f"Combinado, lembrete marcado para as {it['due_str']}."
            return f"Consider it done. Reminder set for {it['due_str']}."

        m_clk = re.search(
            r"(?:remind me at|set a reminder (?:at|for)|me lembra(?:r)? (?:às|as)|avisa(?:r)? (?:às|as))\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm|a\.m\.|p\.m\.|horas|h)?\s*(?:to|about|de|para)?\s*(.*)",
            low,
        )
        if m_clk:
            hh = int(m_clk.group(1))
            mm = int(m_clk.group(2) or 0)
            mer = (m_clk.group(3) or "").replace(".", "")
            what = (m_clk.group(4) or "").strip(" .!?")
            if mer == "pm" and hh < 12:
                hh += 12
            elif mer == "am" and hh == 12:
                hh = 0
            now_dt = datetime.datetime.now()
            target = now_dt.replace(hour=hh % 24, minute=mm % 60, second=0, microsecond=0)
            if target <= now_dt:
                target += datetime.timedelta(days=1)
            it = self.schedule(target.timestamp(), what, lang)
            if is_pt:
                return f"Lembrete salvo para as {it['due_str']}."
            return f"Reminder set for {it['due_str']}."

        return None


def is_background_request(transcript: str) -> bool:
    low = transcript.lower()
    cues = (
        "in the background", "background task", "run this in the background",
        "do this in the background", "while we talk", "while i talk",
        "em segundo plano", "tarefa em segundo plano", "enquanto a gente conversa",
    )
    return any(c in low for c in cues)


def is_screen_open_request(transcript: str) -> bool:
    low = transcript.lower()
    cues = (
        "on my screen", "on screen", "put on screen", "pull up", "open ",
        "open the ", "show me the file", "show me the doc", "word doc",
        "word document", "na tela", "na minha tela", "coloca na tela",
        "mostra na tela", "abre o ", "abre a ", "abrir o ", "abrir a ",
    )
    return any(c in low for c in cues)


def is_task_status_query(transcript: str) -> bool:
    low = transcript.lower()
    cues = (
        "background task", "background tasks", "task status", "running tasks",
        "what are you working on", "status da tarefa", "tarefas em segundo plano",
    )
    return any(c in low for c in cues) and not is_background_request(transcript)


def is_model_limit_error(returncode: int, stderr_text: str, summary: str) -> bool:
    combined = f"{stderr_text}\n{summary}".lower()
    cues = (
        "quota", "rate limit", "rate_limit", "429", "resource_exhausted",
        "capacity", "overloaded", "exhausted", "limit reached", "too many requests",
        "out of credits", "no credits", "model unavailable", "usage limit",
    )
    if returncode != 0 and any(c in combined for c in cues):
        return True
    if not summary.strip() and any(c in stderr_text.lower() for c in cues):
        return True
    if len(summary) < 400 and any(c in combined for c in ("quota", "rate limit", "rate_limit", "429", "resource_exhausted", "limit reached", "usage limit")):
        return True
    return False


class BackgroundTaskManager:
    """Runs non-blocking Jarvis Deep-Work tasks in the background on `work_model`."""

    def __init__(self, cfg: dict[str, Any]) -> None:
        self.cfg = cfg
        self.chat_win: jarvis_chat_window.JarvisChatWindow | None = None
        # (text, lang, is_task_completion)
        self.announcements: queue.Queue[tuple[str, str, bool]] = queue.Queue()
        self._counter = 0
        self._lock = threading.Lock()
        self._active: dict[str, dict[str, Any]] = {}

    def launch(self, transcript: str, lang: str, allow_elevated: bool = True) -> str:
        with self._lock:
            self._counter += 1
            idx = self._counter
            task_id = f"bg-jarvis-{idx}-{int(time.time())}"
            short_task = transcript.strip()
            if len(short_task) > 72:
                short_task = short_task[:69].rstrip() + "..."
            work_model = str(self.cfg.get("work_model") or "gemini-4-neon-medium")
            model_lbl = orchestrator.model_display_label(work_model)
            self._active[task_id] = {
                "id": task_id,
                "task": short_task,
                "status": "working",
                "progress": 10,
                "model": model_lbl,
            }

        if self.chat_win is not None:
            self.chat_win.upsert_orch_line(task_id, f"│ ⚙ Jarvis Deep Work [{model_lbl}] · {short_task}", status="work")

        t = threading.Thread(
            target=self._run_worker,
            args=(task_id, short_task, transcript, lang, allow_elevated),
            daemon=True,
        )
        t.start()
        return task_id

    def _run_worker(
        self,
        task_id: str,
        short_task: str,
        transcript: str,
        lang: str,
        allow_elevated: bool,
    ) -> None:
        try:
            agy_exe = find_agy_executable()
            work_model = str(self.cfg.get("work_model") or "gemini-4-neon-medium")
            fb_model = str(self.cfg.get("fallback_work_model") or "gemini-helium-medium")
            lang_name = language_display_name(lang)

            def _execute_with_model(model_id: str, model_label: str) -> tuple[int, str, str]:
                prompt = (
                    f"[You are J.A.R.V.I.S. running a background deep-work task (engine {model_label}). "
                    f"LANGUAGE RULE: The user spoke in {lang_name}. Always write your final summary ONLY in {lang_name}, "
                    f"even if files or code you inspect are in another language. "
                    f"SPEECH CONCISENESS RULE: Complete the task thoroughly, then end with 1-2 crisp, natural J.A.R.V.I.S. sentences "
                    f"(under 40 words) summarizing the outcome without reading out full Windows paths or bullet lists.]\n\n{transcript}"
                )
                cmd = [agy_exe, "-p", prompt, "--output-format", "stream-json"]
                if allow_elevated:
                    cmd.append("--dangerously-skip-permissions")
                if model_id:
                    cmd.extend(["--model", str(model_id)])

                log(f"[Jarvis DeepWork:{model_label}] Started: {short_task}")
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(APP_DIR),
                    env=build_agy_env(self.cfg),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    creationflags=CREATE_NO_WINDOW,
                )

                step_count = 0
                final_text = ""
                parts: list[str] = []

                assert proc.stdout is not None
                for raw_line in proc.stdout:
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        evt = json.loads(line)
                    except json.JSONDecodeError:
                        continue

                    etype = evt.get("event")
                    if etype == "step_update":
                        su = evt.get("step_update") or {}
                        stype = su.get("step_type", "")
                        state = su.get("state", "")
                        delta = su.get("text_delta") or ""

                        if delta and stype == "agent_response":
                            parts.append(delta)

                        if state == "DONE":
                            step_count += 1
                            progress = min(92, 15 + step_count * 12)
                            step_label = (
                                "Writing summary..."
                                if stype == "agent_response"
                                else f"Step {step_count} · {stype.replace('_', ' ')}"
                            )
                            with self._lock:
                                if task_id in self._active:
                                    self._active[task_id]["progress"] = progress
                            if self.chat_win is not None:
                                self.chat_win.upsert_orch_line(
                                    task_id,
                                    f"│ ⚙ Jarvis Deep Work [{model_label}] · {step_label}",
                                    status="work",
                                )
                    elif etype == "result":
                        res = evt.get("result") or {}
                        final_text = (res.get("response") or "").strip()

                stderr_text = proc.stderr.read().strip() if proc.stderr else ""
                proc.wait()
                return proc.returncode or 0, stderr_text, (final_text or "".join(parts).strip())

            lbl_main = orchestrator.model_display_label(work_model)
            rc, stderr_text, summary = _execute_with_model(work_model, lbl_main)

            if is_auth_error(rc, stderr_text, summary):
                auth_msg = (
                    "Antigravity sign-in required. Please sign into your own Antigravity account "
                    "(or run `agy login`) and try again."
                )
                with self._lock:
                    if task_id in self._active:
                        self._active[task_id]["status"] = "error"
                if self.chat_win is not None:
                    self.chat_win.upsert_orch_line(task_id, "│ ✗ Jarvis Deep Work · Sign-in required", status="err")
                    self.chat_win.add_system_notice(auth_msg, level="err")
                self.announcements.put((auth_msg, lang, True))
                return

            if fb_model and fb_model != work_model and is_model_limit_error(rc, stderr_text, summary):
                fb_lbl = orchestrator.model_display_label(fb_model)
                log(f"[Jarvis DeepWork] Limit/quota on {work_model}; failing over to {fb_model}.")
                if self.chat_win is not None:
                    self.chat_win.upsert_orch_line(task_id, f"│ ⚙ Jarvis Deep Work [{fb_lbl}] · Failing over...", status="work")
                rc, stderr_text, summary = _execute_with_model(fb_model, fb_lbl)
                lbl_main = fb_lbl

            opens = extract_opens(summary)
            execute_reminds(summary, lang)
            for open_target in opens:
                execute_open_on_screen(open_target)

            if rc != 0 and not summary:
                summary = f"Hit an error: {stderr_text or 'unknown error'}"
                with self._lock:
                    if task_id in self._active:
                        self._active[task_id]["status"] = "error"
                if self.chat_win is not None:
                    self.chat_win.upsert_orch_line(task_id, f"│ ✗ Jarvis Deep Work [{lbl_main}] · Failed", status="err")
            else:
                summary = summary or "Task complete."
                with self._lock:
                    if task_id in self._active:
                        self._active[task_id]["status"] = "done"
                        self._active[task_id]["progress"] = 100
                if self.chat_win is not None:
                    self.chat_win.upsert_orch_line(task_id, f"│ ✓ Jarvis Deep Work [{lbl_main}] · Completed", status="done")
                    self.chat_win.add_agent_message(summary, badge_extra=f"Deep Work · {lbl_main}")

            log(f"[Jarvis DeepWork:{lbl_main}] Completed: {summary}")
            self.announcements.put((summary, lang, True))
        except Exception as exc:
            log(f"[Jarvis DeepWork] Crash: {exc}")
            with self._lock:
                if task_id in self._active:
                    self._active[task_id]["status"] = "error"
            self.announcements.put((f"I ran into a snag on that background task: {exc}", lang, True))

    def format_status_speech(self, lang: str) -> str:
        with self._lock:
            working = [t for t in self._active.values() if t["status"] == "working"]
        if not working:
            return (
                "Não há nenhuma tarefa em segundo plano no momento."
                if (lang or "").startswith("pt")
                else "There are no background tasks running right now."
            )
        bits = [f"{t['task']} at {t['progress']} percent" for t in working]
        return "Currently running: " + "; ".join(bits) + "."


class PersistentAgySession:
    """Keeps a single warm `agy --input-format stream-json` process alive across turns."""

    def __init__(self, cfg: dict[str, Any]) -> None:
        self.cfg = cfg
        self._proc: subprocess.Popen[str] | None = None
        self._elevated: bool = False
        self._model: str = str(cfg.get("chat_model") or cfg.get("agy_model") or "gemini-4-hydrogen-low")
        self._lock = threading.Lock()
        self.last_raw_reply: str = ""
        self._pending_identity_note: str = ""

    def notify_rename(self, new_name: str) -> None:
        with self._lock:
            self._pending_identity_note = (
                f"[System update: The user has renamed you to {new_name}. "
                f"Refer to yourself as {new_name} from now on.]"
            )

    def set_model(self, model_id: str) -> None:
        if model_id and model_id != self._model:
            self._model = model_id
            self.cfg["chat_model"] = model_id
            self.cfg["agy_model"] = model_id
            self.reset()

    def ensure_started(self, allow_elevated: bool = False) -> subprocess.Popen[str]:
        with self._lock:
            cur_model = str(self.cfg.get("chat_model") or self.cfg.get("agy_model") or self._model)
            if self._proc is not None and self._proc.poll() is None and self._elevated == allow_elevated and self._model == cur_model:
                return self._proc
            if self._proc is not None:
                try:
                    self._proc.terminate()
                except Exception:
                    pass
                self._proc = None
            agy_exe = find_agy_executable()
            self._model = cur_model
            cmd = [
                agy_exe,
                "--input-format", "stream-json",
                "--output-format", "stream-json",
            ]
            if allow_elevated:
                cmd.append("--dangerously-skip-permissions")
            if cur_model:
                cmd.extend(["--model", cur_model])
            if self.cfg.get("agy_effort"):
                cmd.extend(["--effort", str(self.cfg["agy_effort"])])
            if self.cfg.get("agy_mode"):
                cmd.extend(["--mode", str(self.cfg["agy_mode"])])

            proc = subprocess.Popen(
                cmd,
                cwd=str(APP_DIR),
                env=build_agy_env(self.cfg),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=CREATE_NO_WINDOW,
            )
            if proc.stdout is not None:
                proc.stdout.readline()
            self._proc = proc
            self._elevated = allow_elevated
            return proc

    def reset(self) -> None:
        with self._lock:
            if self._proc is not None:
                try:
                    self._proc.terminate()
                except Exception:
                    pass
                self._proc = None

    def send_turn_streaming(
        self,
        transcript: str,
        lang: str,
        allow_elevated: bool = False,
        on_speaking: Callable[[], None] | None = None,
        audio_q: queue.Queue[np.ndarray] | None = None,
        noise_floor: float = 0.008,
        chat_win: jarvis_chat_window.JarvisChatWindow | None = None,
        speak_override: bool | None = None,
    ) -> tuple[str, list[tuple[bool, str]], list[np.ndarray]]:
        proc = self.ensure_started(allow_elevated=allow_elevated)
        name = str(self.cfg.get("assistant_name", "Jarvis"))
        with self._lock:
            identity_note = self._pending_identity_note
            self._pending_identity_note = ""
        mode_note = " [Autopilot ON: execute routine edits and reads directly without asking for permission.]" if allow_elevated else ""
        note_prefix = f"{identity_note} " if identity_note else ""
        prompt = f"{build_voice_hint(name, lang)}{mode_note} {note_prefix}\n\n{transcript}"

        should_speak = bool(self.cfg.get("speak_responses")) if speak_override is None else bool(speak_override)
        speaker = (
            StreamingSpeaker(
                lang,
                self.cfg,
                on_speaking=on_speaking,
                audio_q=audio_q,
                noise_floor=noise_floor,
            )
            if should_speak
            else None
        )

        assert proc.stdin is not None and proc.stdout is not None
        msg_line = json.dumps({"event": "user", "message": {"role": "user", "content": prompt}})
        try:
            proc.stdin.write(msg_line + "\n")
            proc.stdin.flush()
        except Exception:
            self.reset()
            proc = self.ensure_started(allow_elevated=allow_elevated)
            assert proc.stdin is not None and proc.stdout is not None
            proc.stdin.write(msg_line + "\n")
            proc.stdin.flush()

        step_buffers: dict[int, str] = {}
        all_parts: list[str] = []
        raw_full_chunks: list[str] = []
        final_result_text = ""
        spoke_any_part = False
        chat_stream_id = chat_win.start_agent_stream() if chat_win is not None else ""

        for raw_line in proc.stdout:
            if _GLOBAL_INTERRUPT_EVENT.is_set() and not should_speak:
                _GLOBAL_INTERRUPT_EVENT.clear()
                self.reset()
                break
            line = raw_line.strip()
            if not line:
                continue
            try:
                evt = json.loads(line)
            except json.JSONDecodeError:
                continue

            etype = evt.get("event")
            if etype == "step_update":
                su = evt.get("step_update") or {}
                stype = su.get("step_type", "")
                sidx = int(su.get("step_index", -1))
                state = su.get("state", "")
                delta = su.get("text_delta") or ""

                if stype == "agent_response":
                    if delta:
                        raw_full_chunks.append(delta)
                        if chat_win is not None and chat_stream_id:
                            chat_win.append_stream_delta(chat_stream_id, delta)
                        buf = step_buffers.get(sidx, "") + delta
                        min_ch = 18 if not spoke_any_part else 65
                        ready, rem = _pop_complete_sentences(buf, min_chars=min_ch)
                        step_buffers[sidx] = rem
                        for s in ready:
                            clean_s = clean_for_speech(s)
                            if clean_s:
                                all_parts.append(clean_s)
                                spoke_any_part = True
                                log(f"[{name}]: {clean_s}")
                                if speaker:
                                    speaker.enqueue(clean_s)

                    if state == "DONE":
                        rem = step_buffers.pop(sidx, "").strip()
                        clean_rem = clean_for_speech(rem)
                        if clean_rem:
                            all_parts.append(clean_rem)
                            spoke_any_part = True
                            log(f"[{name}]: {clean_rem}")
                            if speaker:
                                speaker.enqueue(clean_rem)

            elif etype == "result":
                res = evt.get("result") or {}
                final_result_text = (res.get("response") or "").strip()
                break

        # Check if process exited unexpectedly with an auth error
        stderr_tail = ""
        if proc.poll() is not None and proc.returncode != 0:
            try:
                if proc.stderr is not None:
                    stderr_tail = proc.stderr.read().strip()
            except Exception:
                pass
            if is_auth_error(proc.returncode or 1, stderr_tail, final_result_text):
                auth_msg = (
                    "Antigravity sign-in required. Please sign into your own Google Antigravity account "
                    "(or run `agy login` in a terminal) and try again."
                )
                if chat_win is not None and chat_stream_id:
                    chat_win.finish_stream(chat_stream_id, final_text=auth_msg)
                    chat_win.add_system_notice(auth_msg, level="err")
                if speaker:
                    speaker.enqueue("Please sign into your own Antigravity account first.")
                    speaker.finish()
                self.reset()
                return auth_msg, [], []

        for rem in step_buffers.values():
            clean_rem = clean_for_speech(rem)
            if clean_rem:
                all_parts.append(clean_rem)
                spoke_any_part = True
                log(f"[{name}]: {clean_rem}")
                if speaker:
                    speaker.enqueue(clean_rem)

        raw_combined = "".join(raw_full_chunks) or final_result_text
        self.last_raw_reply = raw_combined
        tasks = extract_tasks(raw_combined)
        execute_reminds(raw_combined, lang)
        for open_target in extract_opens(raw_combined):
            execute_open_on_screen(open_target)

        full_reply = "\n".join(all_parts).strip() or clean_for_speech(final_result_text)
        clean_display = orchestrator.strip_orchestrate_tags(
            SET_NAME_RE.sub(
                "",
                SET_MODEL_RE.sub(
                    "",
                    TASK_RE.sub("", DISPATCH_RE.sub("", OPEN_RE.sub("", REMIND_RE.sub("", raw_combined)))),
                ),
            )
        ).strip() or full_reply
        if chat_win is not None and chat_stream_id:
            chat_win.finish_stream(chat_stream_id, final_text=clean_display or "Done.")

        if not spoke_any_part and full_reply:
            log(f"[{name}]: {full_reply}")
            if speaker:
                speaker.enqueue(full_reply)
        elif not full_reply and not tasks:
            full_reply = "Done."
            if speaker:
                speaker.enqueue(full_reply)

        barge_chunks: list[np.ndarray] = []
        if speaker:
            speaker.finish()
            barge_chunks = speaker.barge_in_chunks

        return full_reply, tasks, barge_chunks


# ---------------------------------------------------------------------------
# Audio Recording, Wake Word & Whisper STT
# ---------------------------------------------------------------------------

def record_command(
    audio_q: queue.Queue[np.ndarray],
    cfg: dict[str, Any],
    noise_floor: float | None = None,
    wait_for_speech_timeout: float = 5.0,
    seed_chunks: list[np.ndarray] | None = None,
) -> np.ndarray:
    if not seed_chunks:
        while not audio_q.empty():
            try:
                audio_q.get_nowait()
            except queue.Empty:
                break

    silence_limit = float(cfg["silence_seconds"])
    max_duration = float(cfg["max_record_seconds"])
    min_speech = float(cfg["min_speech_seconds"])
    chunk_sec = CHUNK_SAMPLES / SAMPLE_RATE

    if seed_chunks:
        noise_rms = noise_floor if noise_floor is not None else 0.008
        calib_chunks = list(seed_chunks)
    elif noise_floor is not None:
        noise_rms = noise_floor
        calib_chunks = []
    else:
        calib_chunks = []
        for _ in range(2):
            try:
                calib_chunks.append(audio_q.get(timeout=0.5))
            except queue.Empty:
                break
        if calib_chunks:
            calib_float = np.concatenate(calib_chunks).astype(np.float32) / 32768.0
            noise_rms = float(np.sqrt(np.mean(calib_float ** 2)))
        else:
            noise_rms = 0.005

    speech_threshold = max(0.012, min(0.055, noise_rms * 2.4 + 0.006))
    continue_threshold = max(0.008, speech_threshold * 0.65)

    recorded: list[np.ndarray] = list(calib_chunks)
    speech_started = bool(seed_chunks)
    speech_time = len(seed_chunks) * chunk_sec if seed_chunks else 0.0
    silence_time = 0.0
    elapsed = len(calib_chunks) * chunk_sec

    while elapsed < max_duration:
        try:
            chunk = audio_q.get(timeout=1.0)
        except queue.Empty:
            continue

        recorded.append(chunk)
        elapsed += chunk_sec

        fchunk = chunk.astype(np.float32) / 32768.0
        rms = float(np.sqrt(np.mean(fchunk ** 2)))
        push_live_amp(rms * 8.0)

        active_threshold = continue_threshold if speech_started else speech_threshold
        if rms >= active_threshold:
            speech_started = True
            speech_time += chunk_sec
            silence_time = 0.0
        else:
            if speech_started:
                silence_time += chunk_sec
                if silence_time >= silence_limit and speech_time >= min_speech:
                    break
            elif elapsed >= wait_for_speech_timeout:
                break

    if not speech_started or speech_time < min_speech:
        push_live_amp(0.0)
        return np.array([], dtype=np.float32)

    push_live_amp(0.0)
    pcm_int16 = np.concatenate(recorded)
    return pcm_int16.astype(np.float32) / 32768.0


def resolve_wake_engine(cfg: dict[str, Any]) -> tuple[str, str, str, str]:
    """Return (engine, model_arg, pred_key, display_phrase)."""
    engine_pref = str(cfg.get("wake_engine", "auto")).lower()
    raw = str(cfg.get("wake_word", "hey_jarvis")).strip()
    assistant_name = str(cfg.get("assistant_name", "Jarvis")).strip() or "Jarvis"
    display_phrase = f"Hey {assistant_name}"

    if assistant_name.lower() != "jarvis" and engine_pref == "auto":
        whisper_wake = str(cfg.get("wake_whisper_model", "tiny"))
        return "whisper", whisper_wake, "", display_phrase

    if engine_pref in ("auto", "onnx"):
        # 1. Resolve openWakeWord's built-in hey_jarvis_v0.1.onnx automatically
        if raw.lower() in ("hey_jarvis", "hey_jarvis_v0.1", "hey_jarvis_v0.1.onnx"):
            try:
                import openwakeword
                builtin = Path(openwakeword.__file__).parent / "resources" / "models" / "hey_jarvis_v0.1.onnx"
                if builtin.exists():
                    return "onnx", str(builtin), builtin.stem, "Hey Jarvis"
            except Exception:
                pass
            if engine_pref == "onnx":
                return "onnx", "hey_jarvis", "hey_jarvis_v0.1", "Hey Jarvis"

        # 2. Custom local .onnx path if specified
        if raw.lower().endswith(".onnx"):
            candidate = Path(raw)
            if not candidate.is_absolute():
                candidate = APP_DIR / candidate
            if candidate.exists():
                key = candidate.stem
                return "onnx", str(candidate), key, "Hey Jarvis"

        # 3. Try openWakeWord named model if explicitly requested
        if engine_pref == "onnx":
            return "onnx", raw, raw, raw.replace("_", " ").title()

    whisper_wake = str(cfg.get("wake_whisper_model", "tiny"))
    return "whisper", whisper_wake, "", display_phrase


class OnDemandWhisper:
    """Loads command Whisper only when needed and unloads after idle_unload_sec."""

    def __init__(self, model_name: str, cpu_threads: int = 4, idle_unload_sec: float = 180.0) -> None:
        self.model_name = model_name
        self.cpu_threads = cpu_threads
        self.idle_unload_sec = idle_unload_sec
        self._model: WhisperModel | None = None
        self._last_used = 0.0
        self._lock = threading.Lock()

    def _ensure_loaded(self) -> WhisperModel:
        if self._model is None:
            log(f"[STT] Loading command Whisper '{self.model_name}' (CPU int8, {self.cpu_threads} threads)...")
            self._model = WhisperModel(
                self.model_name,
                device="cpu",
                compute_type="int8",
                cpu_threads=self.cpu_threads,
                num_workers=1,
            )
        self._last_used = time.monotonic()
        return self._model

    def preload_async(self) -> None:
        if self._model is not None:
            self._last_used = time.monotonic()
            return

        def _bg() -> None:
            with self._lock:
                try:
                    self._ensure_loaded()
                except Exception as exc:
                    log(f"[STT] Preload error: {exc}")

        threading.Thread(target=_bg, daemon=True).start()

    def transcribe(self, *args: Any, **kwargs: Any) -> tuple[Any, Any]:
        with self._lock:
            mdl = self._ensure_loaded()
            segs, info = mdl.transcribe(*args, **kwargs)
            return list(segs), info

    def maybe_unload(self) -> None:
        with self._lock:
            if self._model is not None and (time.monotonic() - self._last_used) >= self.idle_unload_sec:
                log(f"[STT] Unloading idle command Whisper '{self.model_name}' to free RAM.")
                self._model = None
                gc.collect()


def ensure_models(cfg: dict[str, Any]) -> tuple[str, Any, Any, str, str]:
    engine, model_arg, pred_key, display_phrase = resolve_wake_engine(cfg)
    whisper_name = str(cfg.get("whisper_model", "small"))
    wake_name = str(cfg.get("wake_whisper_model", "tiny"))
    on_demand = bool(cfg.get("on_demand_command_whisper", True))

    if engine == "onnx":
        try:
            import openwakeword
            from openwakeword.model import Model as WakeWordModel

            log(f"[Setup] Loading ONNX wake-word model '{Path(model_arg).name}'...")
            if not model_arg.lower().endswith(".onnx"):
                openwakeword.utils.download_models([model_arg])
            wake_detector: Any = WakeWordModel(
                wakeword_models=[model_arg],
                inference_framework="onnx",
            )
            keys = list(getattr(wake_detector, "models", {}).keys())
            if keys:
                pred_key = keys[0]
            whisper: Any = OnDemandWhisper(whisper_name, cpu_threads=3) if on_demand else WhisperModel(
                whisper_name, device="cpu", compute_type="int8", cpu_threads=3, num_workers=1
            )
            gc.collect()
            return engine, wake_detector, whisper, pred_key, display_phrase
        except Exception as exc:
            log(f"[Setup] ONNX wake model unavailable ({exc}); falling back to tiny-Whisper wake detection.")
            engine = "whisper"

    if on_demand and wake_name != whisper_name:
        log(f"[Setup] Loading lightweight wake Whisper '{wake_name}' for '{display_phrase}'...")
        wake_detector = WhisperModel(
            wake_name,
            device="cpu",
            compute_type="int8",
            cpu_threads=1,
            num_workers=1,
        )
        whisper = OnDemandWhisper(whisper_name, cpu_threads=4, idle_unload_sec=180.0)
    else:
        log(f"[Setup] Loading shared Whisper model '{whisper_name}'...")
        whisper = WhisperModel(
            whisper_name,
            device="cpu",
            compute_type="int8",
            cpu_threads=2,
            num_workers=1,
        )
        wake_detector = whisper

    gc.collect()
    return engine, wake_detector, whisper, pred_key, display_phrase


DISMISSAL_PHRASES = {
    "goodbye", "good bye", "bye", "bye bye", "see you", "see ya",
    "thank you", "thanks", "thank you so much", "thanks a lot", "many thanks",
    "thats good", "that is good", "that s good", "all good", "im good", "i m good",
    "were good", "we re good", "thats all", "that is all", "that s all",
    "thats it", "that is it", "that s it", "thatll be all", "that will be all",
    "youre good", "you re good", "never mind", "nevermind", "cancel",
    "stop listening", "stand by", "standby", "sleep", "go to sleep", "dismissed",
    "done", "im done", "i m done", "were done", "we re done", "nothing else",
    "no thanks", "no thank you", "nope", "nah", "all set",
    "obrigado", "obrigada", "muito obrigado", "muito obrigada", "valeu",
    "ta bom", "esta bom", "tudo bem", "tudo certo", "beleza", "fechou",
    "e so isso", "so isso", "por enquanto e so", "pode parar", "tchau",
    "ate mais", "ate logo", "nada nao", "deixa pra la", "nao precisa",
}

SHUTDOWN_PHRASES = (
    "go rest", "go to rest", "get some rest", "take a rest", "go sleep", "go to sleep",
    "ill call you later", "i ll call you later", "call you later", "talk to you later",
    "see you later", "see ya later", "catch you later",
    "shut yourself down", "shut down", "shutdown",
    "turn yourself off", "turn off", "power down", "power off",
    "go offline", "offline mode", "gaming mode", "quit jarvis", "exit jarvis",
    "vai descansar", "pode descansar", "descansa", "descansar",
    "te chamo depois", "depois te chamo", "chamo voce depois",
    "ate mais tarde", "ate depois", "se desliga", "pode desligar",
    "desliga ai", "desligar jarvis", "modo offline", "modo jogo",
)


def is_shutdown_command(transcript: str, assistant_name: str = "Jarvis") -> bool:
    t = transcript.lower()
    for src, dst in (("á", "a"), ("à", "a"), ("â", "a"), ("ã", "a"), ("é", "e"), ("ê", "e"), ("í", "i"), ("ó", "o"), ("ô", "o"), ("õ", "o"), ("ú", "u"), ("ç", "c")):
        t = t.replace(src, dst)
    norm = re.sub(r"[^a-z0-9\s]", " ", t)
    norm = re.sub(r"\s+", " ", norm).strip()
    if not norm or len(norm.split()) > 10:
        return False
    name_low = assistant_name.lower()
    if norm in {f"shut down {name_low}", f"quit {name_low}", f"exit {name_low}", f"desligar {name_low}"}:
        return True
    return any(
        norm == p or norm.startswith(p + " ") or norm.endswith(" " + p) or (" " + p + " ") in (" " + norm + " ")
        for p in SHUTDOWN_PHRASES
    )


def is_dismissal(transcript: str, assistant_name: str = "Jarvis") -> bool:
    t = transcript.lower()
    for src, dst in (("á", "a"), ("à", "a"), ("â", "a"), ("ã", "a"), ("é", "e"), ("ê", "e"), ("í", "i"), ("ó", "o"), ("ô", "o"), ("õ", "o"), ("ú", "u"), ("ç", "c")):
        t = t.replace(src, dst)
    norm = re.sub(r"[^a-z0-9\s]", " ", t)
    norm = re.sub(r"\s+", " ", norm).strip()
    if not norm:
        return False
    words = norm.split()
    name_low = assistant_name.lower()
    if len(words) > 6:
        return False
    stripped = [w for w in words if w not in {"ok", "okay", "alright", "all", "right", "yeah", "yes", "sim", "certo", name_low, "jarvis"}]
    joined_full = norm
    joined_stripped = " ".join(stripped)
    if joined_full in DISMISSAL_PHRASES or joined_stripped in DISMISSAL_PHRASES:
        return True
    for phrase in DISMISSAL_PHRASES:
        if joined_full.startswith(phrase + " ") or joined_full.endswith(" " + phrase):
            return True
        if joined_stripped and (joined_stripped.startswith(phrase + " ") or joined_stripped.endswith(" " + phrase)):
            return True
    return False


def strip_wake_phrase(text: str, phrases: list[str]) -> str:
    t = text.strip()
    t_folded = _strip_accents(t)
    for phrase in sorted(phrases, key=len, reverse=True):
        p_folded = _strip_accents(phrase)
        pattern = r"^\s*" + r"[\s,.:!?-]+".join(re.escape(w) for w in p_folded.split()) + r"[\s,.:!?-]*"
        m = re.match(pattern, t_folded)
        if m:
            return t[m.end():].strip()
    return t


def matches_wake_phrase(text: str, phrases: list[str]) -> bool:
    cleaned = re.sub(r"[^a-z0-9\s]", " ", _strip_accents(text))
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned:
        return False
    for phrase in phrases:
        p = re.sub(r"[^a-z0-9\s]", " ", _strip_accents(phrase))
        p = re.sub(r"\s+", " ", p).strip()
        if p and p in cleaned:
            return True
    return False


def list_microphones() -> None:
    devices = sd.query_devices()
    default_in = sd.default.device[0]
    print("Available input devices:")
    for idx, dev in enumerate(devices):
        if dev["max_input_channels"] > 0:
            marker = " (default)" if idx == default_in else ""
            print(f"  [{idx}] {dev['name']}{marker}")


def create_tray_icon_image(color: str) -> Any:
    """Draw a crisp J.A.R.V.I.S. Arc-Reactor tray icon."""
    from PIL import Image, ImageDraw

    size = 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.ellipse((2, 2, size - 3, size - 3), fill=(13, 17, 23, 255), outline=color, width=5)
    draw.ellipse((19, 19, size - 20, size - 20), fill=color)
    return img


# ---------------------------------------------------------------------------
# Main Controller
# ---------------------------------------------------------------------------

class JarvisController:
    def __init__(self, cfg: dict[str, Any], fresh: bool = False) -> None:
        self.cfg = cfg
        self.config_path = CONFIG_PATH
        self.fresh = fresh
        self.assistant_name: str = str(cfg.get("assistant_name", "Jarvis")).strip() or "Jarvis"
        self.wake_phrases: list[str] = list(cfg.get("wake_phrases") or build_wake_phrases(self.assistant_name))
        self._wake_lock = threading.Lock()
        self._wake_engine: str = "onnx" if self.assistant_name.lower() == "jarvis" else "whisper"
        self._wake_detector: Any = None
        self._wake_pred_key: str = ""
        self._wake_display_phrase: str = f"Hey {self.assistant_name}"
        self._onnx_wake_cache: tuple[Any, str] | None = None
        self._whisper_wake_cache: Any = None
        self.stop_event = threading.Event()
        self.manual_trigger = threading.Event()
        self.paused_event = threading.Event()
        self.reset_convo_event = threading.Event()
        self.autopilot_event = threading.Event()
        if bool(cfg.get("auto_task_permissions", True)):
            self.autopilot_event.set()
        self.on_state_change: Callable[[str, str], None] | None = None

        self.bg_tasks = BackgroundTaskManager(cfg)
        self.focus_timer = FocusTimerManager(cfg, self.bg_tasks.announcements)
        self.reminders = ReminderManager(cfg, self.bg_tasks.announcements)
        global _ACTIVE_REMINDERS
        _ACTIVE_REMINDERS = self.reminders

        self.clipboard_vault = jarvis_tools.ClipboardVault(read_clipboard_context, self.stop_event)
        self.warm_session = PersistentAgySession(cfg)
        self._turn_lock = threading.Lock()
        self._chat_q: queue.Queue[dict[str, Any]] = queue.Queue()
        self._orch_cancel = threading.Event()
        self.chat_win: jarvis_chat_window.JarvisChatWindow | None = None

        if cfg.get("chat_window_enabled", True):
            try:
                self.chat_win = jarvis_chat_window.JarvisChatWindow(
                    cfg,
                    on_submit=self._on_chat_submit,
                    on_listen_click=self.trigger_manual_listen,
                    on_interrupt=self.interrupt_active,
                    on_speak_toggle=self._on_chat_speak_toggle,
                    on_model_change=self._on_chat_model_change,
                    vitals_fn=jarvis_tools.get_system_vitals,
                    auto_open=bool(cfg.get("chat_window_auto_open", True)),
                )
                self.bg_tasks.chat_win = self.chat_win
                global _CHAT_AMP_CALLBACK
                _CHAT_AMP_CALLBACK = self.chat_win.push_amp
            except Exception as exc:
                log(f"[ChatWindow] Disabled (Tk init failed): {exc}")
                self.chat_win = None

        self.orchestrator = orchestrator.JarvisOrchestrator(
            cfg=cfg,
            agy_exe_fn=find_agy_executable,
            is_limit_fn=is_model_limit_error,
            is_auth_fn=is_auth_error,
            log_fn=log,
            chat_win=self.chat_win,
            open_handler=execute_open_on_screen,
            remind_handler=execute_reminds,
            lang_name_fn=language_display_name,
            env_fn=build_agy_env,
        )

    def _on_chat_speak_toggle(self, enabled: bool) -> None:
        self.cfg["chat_window_speak"] = bool(enabled)

    def _on_chat_model_change(self, model_id: str) -> None:
        self.warm_session.set_model(model_id)
        try:
            save_config(self.cfg, self.config_path)
        except Exception as exc:
            log(f"[{self.assistant_name}] Failed to save config: {exc}")
        log(f"[{self.assistant_name}] Foreground model switched to {model_id}")

    def _adapt_wake_engine(self, new_name: str) -> None:
        """Switch between hey_jarvis ONNX (for Jarvis) and tiny-Whisper wake matching (for custom names)."""
        is_jarvis = new_name.strip().lower() == "jarvis"
        with self._wake_lock:
            if self._wake_detector is None:
                self._wake_engine = "onnx" if is_jarvis else "whisper"
                self._wake_display_phrase = "Hey Jarvis" if is_jarvis else f"Hey {new_name}"
                return

            if is_jarvis:
                if self._onnx_wake_cache is None:
                    try:
                        import openwakeword
                        from openwakeword.model import Model as WakeWordModel

                        builtin = Path(openwakeword.__file__).parent / "resources" / "models" / "hey_jarvis_v0.1.onnx"
                        if builtin.exists():
                            det = WakeWordModel(wakeword_models=[str(builtin)], inference_framework="onnx")
                            keys = list(getattr(det, "models", {}).keys())
                            self._onnx_wake_cache = (det, keys[0] if keys else builtin.stem)
                    except Exception as exc:
                        log(f"[{new_name}] Could not restore ONNX wake model ({exc}); staying on Whisper wake.")
                if self._onnx_wake_cache is not None:
                    det, pkey = self._onnx_wake_cache
                    self._wake_engine = "onnx"
                    self._wake_detector = det
                    self._wake_pred_key = pkey
                    self._wake_display_phrase = "Hey Jarvis"
                    log(f"[{new_name}] Wake engine restored to ONNX ('Hey Jarvis').")
                    return
                self._wake_engine = "whisper"
                self._wake_display_phrase = "Hey Jarvis"
                return

            if self._whisper_wake_cache is None:
                wake_name = str(self.cfg.get("wake_whisper_model", "tiny"))
                log(f"[{new_name}] Switching wake engine to tiny Whisper ('{wake_name}') for 'Hey {new_name}'...")
                self._whisper_wake_cache = WhisperModel(
                    wake_name,
                    device="cpu",
                    compute_type="int8",
                    cpu_threads=1,
                    num_workers=1,
                )
            self._wake_engine = "whisper"
            self._wake_detector = self._whisper_wake_cache
            self._wake_pred_key = ""
            self._wake_display_phrase = f"Hey {new_name}"
            log(f"[{new_name}] Wake engine active: Whisper ('Hey {new_name}').")

    def apply_assistant_name(self, new_name: str) -> str:
        clean = _clean_extracted_name(new_name) or re.sub(r"\s+", " ", (new_name or "Jarvis").strip()) or "Jarvis"
        phrases = build_wake_phrases(clean)
        with self._wake_lock:
            self.assistant_name = clean
            self.wake_phrases = phrases
            self.cfg["assistant_name"] = clean
            self.cfg["startup_greeting"] = f"At your service. {clean} is online."
            self.cfg["wake_phrases"] = list(phrases)
        save_config(self.cfg, self.config_path)
        self._adapt_wake_engine(clean)
        self.warm_session.notify_rename(clean)
        if self.chat_win is not None:
            self.chat_win.set_assistant_name(clean)
        self._restore_idle_state()
        log(f"[{clean}] Assistant renamed to '{clean}' (wake phrases & config persisted).")
        return clean

    def apply_model_change(self, scope: str, model_spec: str) -> tuple[str, str, str] | None:
        resolved = resolve_model_alias(model_spec)
        if not resolved:
            return None
        model_id, label = resolved
        sc = _normalize_model_scope(scope)
        if sc in ("chat", "all"):
            self.cfg["chat_model"] = model_id
            self.cfg["agy_model"] = model_id
            self.warm_session.set_model(model_id)
            if self.chat_win is not None:
                self.chat_win.set_active_model(model_id)
        if sc in ("work", "all"):
            self.cfg["work_model"] = model_id
        if sc in ("orchestrator", "all"):
            self.cfg["orchestrator_default_model"] = model_id
            if self.chat_win is not None:
                self.chat_win.set_orchestrator_model(model_id)
        save_config(self.cfg, self.config_path)
        log(f"[{self.assistant_name}] Model updated (scope={sc}) -> {model_id} ({label})")
        return sc, model_id, label

    def _format_name_confirmation(self, new_name: str, lang: str) -> str:
        if (lang or "en").lower().startswith("pt"):
            return f"Entendido. Atendendo por {new_name} a partir de agora."
        return f"Understood. I'll answer to {new_name} from now on."

    def _format_model_confirmation(self, scope: str, label: str, lang: str) -> str:
        is_pt = (lang or "en").lower().startswith("pt")
        if scope == "orchestrator":
            return f"Modelo do orquestrador alterado para {label}." if is_pt else f"Switched orchestrator model to {label}."
        if scope == "work":
            return f"Modelo de trabalho alterado para {label}." if is_pt else f"Switched work model to {label}."
        if scope == "all":
            return f"Todos os modelos alterados para {label}." if is_pt else f"Switched all models to {label}."
        return f"Modelo alterado para {label}." if is_pt else f"Switched active model to {label}."

    def handle_live_control_command(self, text: str, lang: str = "en") -> tuple[bool, str]:
        """Handle instant EN/PT voice/chat name and model changes with zero LLM latency."""
        name_match = parse_name_change_command(text, self.assistant_name)
        if name_match:
            new_name, cmd_lang = name_match
            reply_lang = lang if (lang or "").lower().startswith("pt") else cmd_lang
            applied_name = self.apply_assistant_name(new_name)
            return True, self._format_name_confirmation(applied_name, reply_lang)

        model_match = parse_model_change_command(text, self.assistant_name)
        if model_match:
            scope, model_id, label, cmd_lang = model_match
            reply_lang = lang if (lang or "").lower().startswith("pt") else cmd_lang
            self.apply_model_change(scope, model_id)
            return True, self._format_model_confirmation(scope, label, reply_lang)

        return False, ""

    def process_llm_control_tags(self, raw_text: str) -> None:
        """Apply [[SET_NAME:...]] and [[SET_MODEL:...]] fallback tags emitted by the LLM."""
        for new_name in extract_set_names(raw_text):
            self.apply_assistant_name(new_name)
        for scope, spec in extract_set_models(raw_text):
            self.apply_model_change(scope, spec)

    def trigger_manual_listen(self) -> None:
        if self.paused_event.is_set():
            self.toggle_pause()
        self.manual_trigger.set()

    def interrupt_active(self) -> None:
        self._orch_cancel.set()
        _GLOBAL_INTERRUPT_EVENT.set()

    def _on_chat_submit(self, text: str, orch_enabled: bool, orch_model: str) -> None:
        clean = (text or "").strip()
        if not clean:
            return
        if self.chat_win is not None:
            self.chat_win.add_user_message(clean, source="text")
        self._chat_q.put({
            "text": clean,
            "orch_enabled": bool(orch_enabled),
            "orch_model": orch_model,
        })

    def _run_orchestration(
        self,
        goal: str,
        lead_model: str | None,
        lang: str,
        speak_reply: bool,
    ) -> None:
        allow_elevated = self.autopilot_event.is_set() or bool(self.cfg.get("auto_task_permissions", True))
        self._orch_cancel.clear()
        if self.chat_win is not None:
            self.chat_win.set_busy(True)
            self.chat_win.set_state("orchestrating")
        self.set_state("busy", "Jarvis — Orchestrating...")
        try:
            res = self.orchestrator.run(
                goal=goal,
                lead_model=lead_model,
                lang=lang,
                allow_elevated=allow_elevated,
                cancel_event=self._orch_cancel,
            )
            if speak_reply and not res.cancelled and res.response:
                spoken = clean_for_speech(res.response)
                if len(spoken) > 420:
                    spoken = spoken[:420].rsplit(".", 1)[0] + "."
                if self.chat_win is not None:
                    self.chat_win.set_state("speaking")
                speak(spoken, lang, self.cfg)
        finally:
            if self.chat_win is not None:
                self.chat_win.set_busy(False)
            self._restore_idle_state()

    def _start_chat_worker(self) -> None:
        def _chat_loop() -> None:
            while not self.stop_event.is_set():
                try:
                    item = self._chat_q.get(timeout=0.3)
                except queue.Empty:
                    continue
                try:
                    txt = str(item.get("text") or "").strip()
                    if not txt:
                        continue
                    low = txt.lower()
                    orch_on = bool(item.get("orch_enabled", False))
                    orch_model = str(item.get("orch_model") or self.cfg.get("orchestrator_default_model", "gemini-4-carbon-high"))
                    speak_chat = bool(self.chat_win.is_speak_enabled()) if self.chat_win is not None else False
                    lang = str(self.cfg.get("language") or "en")

                    if low in ("/new", "/reset"):
                        with self._turn_lock:
                            self.warm_session.reset()
                        if self.chat_win is not None:
                            self.chat_win.add_agent_message("Started a fresh session.")
                        continue

                    orch_goal = ""
                    if low.startswith("/orch "):
                        orch_goal = txt[6:].strip()
                    elif low.startswith("/orchestrate "):
                        orch_goal = txt[13:].strip()
                    elif orch_on:
                        orch_goal = txt

                    with self._turn_lock:
                        if orch_goal:
                            self._run_orchestration(orch_goal, orch_model, lang, speak_reply=speak_chat)
                            continue

                        eff_lang = str(self.cfg.get("language") or "en")
                        handled_ctrl, ctrl_msg = self.handle_live_control_command(txt, eff_lang)
                        if handled_ctrl:
                            if self.chat_win is not None:
                                self.chat_win.add_agent_message(ctrl_msg)
                            if speak_chat:
                                speak_lang = "pt" if ("Atendendo por" in ctrl_msg or "alterado para" in ctrl_msg or "alterados para" in ctrl_msg) else eff_lang
                                speak(ctrl_msg, speak_lang, self.cfg)
                            continue

                        allow_elevated = self.autopilot_event.is_set() or bool(self.cfg.get("auto_task_permissions", True))
                        cur_name = self.assistant_name
                        if self.chat_win is not None:
                            self.chat_win.set_busy(True)
                            self.chat_win.set_state("thinking")
                        self.set_state("busy", f"{cur_name} — Thinking...")
                        try:
                            reply, tasks, _ = self.warm_session.send_turn_streaming(
                                enrich_with_clipboard(txt),
                                lang,
                                allow_elevated=allow_elevated,
                                on_speaking=(lambda: (
                                    self.set_state("busy", f"{self.assistant_name} — Speaking..."),
                                    self.chat_win.set_state("speaking") if self.chat_win else None,
                                )),
                                chat_win=self.chat_win,
                                speak_override=speak_chat,
                            )
                            self.process_llm_control_tags(self.warm_session.last_raw_reply)
                            for r_when, r_msg in extract_reminds(reply):
                                self.reminders.schedule_from_tag(r_when, r_msg, lang)
                            for d_elev, d_brief in tasks:
                                self.bg_tasks.launch(d_brief, lang, allow_elevated=(d_elev or allow_elevated))
                            for o_model, o_goal in orchestrator.extract_orchestrations(self.warm_session.last_raw_reply):
                                self._run_orchestration(o_goal, o_model or orch_model, lang, speak_reply=speak_chat)
                        finally:
                            if self.chat_win is not None:
                                self.chat_win.set_busy(False)
                            self._restore_idle_state()
                except Exception as exc:
                    log(f"[ChatWorker] Error: {exc}")
                finally:
                    self._chat_q.task_done()

        threading.Thread(target=_chat_loop, name="ChatTurnWorker", daemon=True).start()

    def toggle_autopilot(self) -> bool:
        if self.autopilot_event.is_set():
            self.autopilot_event.clear()
            self.warm_session.reset()
            log("[Jarvis] Autopilot OFF (safe mode).")
            return False
        self.autopilot_event.set()
        self.warm_session.reset()
        log("[Jarvis] Autopilot ON (full task permissions).")
        return True

    def set_state(self, state: str, tooltip: str) -> None:
        if self.on_state_change:
            try:
                self.on_state_change(state, tooltip)
            except Exception:
                pass

    def toggle_pause(self) -> bool:
        if self.paused_event.is_set():
            self.paused_event.clear()
            log("[Jarvis] Wake word resumed.")
            self.set_state("standby", "Jarvis — Standing by")
            if self.chat_win is not None:
                self.chat_win.set_state("standby")
            return False
        self.paused_event.set()
        log("[Jarvis] Wake word muted.")
        self.set_state("muted", "Jarvis — Muted")
        if self.chat_win is not None:
            self.chat_win.set_state("muted")
        return True

    def _start_clap_event_watcher(self) -> None:
        """Listen for Local\\JarvisClapWakeEvent signaled by JarvisClapSentinel.exe."""
        if os.name != "nt":
            return

        def _clap_worker() -> None:
            try:
                k32 = ctypes.windll.kernel32
                SYNCHRONIZE = 0x00100000
                EVENT_MODIFY_STATE = 0x0002
                WAIT_OBJECT_0 = 0x00000000
                h_evt = k32.CreateEventW(None, False, False, CLAP_WAKE_EVENT_NAME)
                if not h_evt:
                    h_evt = k32.OpenEventW(SYNCHRONIZE | EVENT_MODIFY_STATE, False, CLAP_WAKE_EVENT_NAME)
                if not h_evt:
                    return
                try:
                    while not self.stop_event.is_set():
                        rc = k32.WaitForSingleObject(h_evt, 350)
                        if rc == WAIT_OBJECT_0 and not self.stop_event.is_set():
                            log("[ClapSentinel] Double-clap wake event received.")
                            self.trigger_manual_listen()
                finally:
                    k32.CloseHandle(h_evt)
            except Exception:
                pass

        threading.Thread(target=_clap_worker, name="ClapWakeWatcher", daemon=True).start()

    def _start_hotkey_watcher(self) -> None:
        """Listen for Ctrl+Alt+Space (listen/interrupt) and Ctrl+Alt+C (toggle chat window)."""
        if os.name != "nt":
            return

        def _hotkey_worker() -> None:
            try:
                from ctypes import wintypes
                user32 = ctypes.windll.user32
                MOD_ALT, MOD_CONTROL, VK_SPACE, VK_C = 0x0001, 0x0002, 0x20, 0x43
                hk1 = user32.RegisterHotKey(None, 1, MOD_CONTROL | MOD_ALT, VK_SPACE)
                hk2 = user32.RegisterHotKey(None, 2, MOD_CONTROL | MOD_ALT, VK_C)
                if not hk1 and not hk2:
                    return
                msg = wintypes.MSG()
                while not self.stop_event.is_set():
                    if user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                        if msg.message == 0x0312:
                            if msg.wParam == 2 and self.chat_win is not None:
                                self.chat_win.toggle_visibility()
                            else:
                                _GLOBAL_INTERRUPT_EVENT.set()
                                self.manual_trigger.set()
                    else:
                        time.sleep(0.05)
                if hk1:
                    user32.UnregisterHotKey(None, 1)
                if hk2:
                    user32.UnregisterHotKey(None, 2)
            except Exception:
                pass

        threading.Thread(target=_hotkey_worker, name="HotkeyWatcher", daemon=True).start()

    def run_loop(self) -> None:
        set_audio_output_override(str(self.cfg.get("audio_output_override", "auto")))
        self._start_hotkey_watcher()
        self._start_clap_event_watcher()
        self._start_chat_worker()
        self.clipboard_vault.start()
        name = str(self.cfg.get("assistant_name", "Jarvis"))

        ok_agy, status_agy, info_agy = check_antigravity_setup(self.cfg, verify_auth=True)
        if not ok_agy:
            log(f"[{name}] Antigravity preflight ({status_agy}): {info_agy}")
            if self.chat_win is not None:
                self.chat_win.set_state("offline")
                self.chat_win.add_system_notice(info_agy, level="err")
            if self.cfg.get("speak_responses"):
                short_spoken = (
                    "Google Antigravity was not found on this machine. Please install it first."
                    if status_agy == "missing"
                    else "Please sign into your own Google Antigravity account before using Jarvis."
                )
                try:
                    speak(short_spoken, "en", self.cfg)
                except Exception:
                    pass
            if status_agy == "missing":
                self.stop_event.set()
                return

        try:
            self.set_state("busy", f"{name} — Loading models...")
            engine, wake_detector, whisper, pred_key, display_phrase = ensure_models(self.cfg)
            with self._wake_lock:
                self._wake_engine = engine
                self._wake_detector = wake_detector
                self._wake_pred_key = pred_key
                self._wake_display_phrase = display_phrase
                if engine == "onnx":
                    self._onnx_wake_cache = (wake_detector, pred_key)
                else:
                    self._whisper_wake_cache = wake_detector
            if ok_agy:
                self.warm_session.ensure_started(allow_elevated=bool(self.cfg.get("auto_task_permissions", True)))
                log(f"[{name}] Connected to Antigravity CLI: {info_agy}")
        except Exception as exc:
            log(f"[{name}] Startup failed: {exc}")
            if self.chat_win is not None:
                self.chat_win.add_system_notice(f"Startup failed: {exc}", level="err")
            self.stop_event.set()
            return

        audio_q: queue.Queue[np.ndarray] = queue.Queue()

        def audio_callback(indata: np.ndarray, frames: int, time_info: Any, status: Any) -> None:
            audio_q.put(indata[:, 0].copy())

        threshold = float(self.cfg["wake_threshold"])
        wake_phrases = list(self.cfg.get("wake_phrases", ["hey jarvis"]))
        has_started_session = not self.fresh and bool(self.cfg["continue_conversation"])
        awaiting_permission = False

        chunk_sec = CHUNK_SAMPLES / SAMPLE_RATE
        pre_roll: deque[np.ndarray] = deque(maxlen=4)
        wake_chunks: list[np.ndarray] = []
        wake_in_speech = False
        wake_speech_sec = 0.0
        wake_silence_sec = 0.0
        noise_floor = 0.008

        log(f'{name.upper()} IS ONLINE ({engine} wake) — Say "{display_phrase}"')
        self.set_state("standby", f'{name} — Standing by ("{display_phrase}")')
        if self.chat_win is not None and ok_agy:
            self.chat_win.set_state("standby")

        if self.cfg["speak_responses"] and ok_agy:
            sound_fx.play_boot_shimmer(device=resolve_output_device(self.cfg)[0])
            greeting = self.cfg.get("startup_greeting") or f"At your service. {name} is online."
            speak(greeting, "en", self.cfg)

        in_match = str(self.cfg.get("input_device_match") or "").strip()
        in_dev = find_input_device_by_name(in_match) if in_match else None
        if in_dev is None:
            in_dev = self.cfg.get("input_device")
        try:
            dev_info = sd.query_devices(in_dev) if in_dev is not None else sd.query_devices(kind="input")
            log(f"[{name}] Microphone [{in_dev}]: {dev_info['name']}")
        except Exception:
            pass

        with sd.InputStream(
            samplerate=SAMPLE_RATE,
            channels=1,
            dtype="int16",
            blocksize=CHUNK_SAMPLES,
            device=in_dev,
            callback=audio_callback,
        ):
            while not self.stop_event.is_set():
                with self._wake_lock:
                    name = self.assistant_name
                    wake_phrases = list(self.wake_phrases)
                    engine = self._wake_engine
                    wake_detector = self._wake_detector
                    pred_key = self._wake_pred_key
                    display_phrase = self._wake_display_phrase

                if self.reset_convo_event.is_set():
                    self.reset_convo_event.clear()
                    self.warm_session.reset()
                    log(f"[{name}] Conversation context reset.")

                triggered = False
                inline_audio: np.ndarray | None = None
                report_followup = False
                pending_barge_chunks: list[np.ndarray] = []

                if not self.bg_tasks.announcements.empty():
                    try:
                        ann_text, ann_lang, is_task_done = self.bg_tasks.announcements.get_nowait()
                    except queue.Empty:
                        ann_text, ann_lang, is_task_done = "", "en", False
                    if ann_text:
                        log(f"[{name}] Update: {ann_text}")
                        if self.cfg["speak_responses"]:
                            self.set_state("busy", f"{name} — Reporting...")
                            if self.chat_win is not None:
                                self.chat_win.set_state("speaking")
                            chime_dev = resolve_output_device(self.cfg)[0]
                            if is_task_done:
                                sound_fx.play_task_complete_motif(device=chime_dev, blocking=True)
                            rep_speaker = StreamingSpeaker(
                                ann_lang,
                                self.cfg,
                                audio_q=audio_q,
                                noise_floor=noise_floor,
                            )
                            rep_speaker.enqueue(ann_text)
                            rep_speaker.finish()
                            pending_barge_chunks = rep_speaker.barge_in_chunks
                        if not pending_barge_chunks:
                            while not audio_q.empty():
                                try:
                                    audio_q.get_nowait()
                                except queue.Empty:
                                    break
                        pre_roll.clear()
                        if bool(self.cfg.get("continuous_listening", True)) and not self.paused_event.is_set():
                            triggered = True
                            report_followup = True
                        else:
                            self._restore_idle_state()
                            continue

                if not triggered and self.manual_trigger.is_set():
                    self.manual_trigger.clear()
                    triggered = True
                elif not triggered:
                    if hasattr(whisper, "maybe_unload"):
                        whisper.maybe_unload()
                    try:
                        chunk = audio_q.get(timeout=0.1)
                    except queue.Empty:
                        continue
                    if self.paused_event.is_set():
                        wake_chunks.clear()
                        wake_in_speech = False
                        continue

                    if engine == "onnx":
                        preds = wake_detector.predict(chunk)
                        score = float(preds.get(pred_key, 0.0))
                        if score >= threshold:
                            triggered = True
                    else:
                        fchunk = chunk.astype(np.float32) / 32768.0
                        rms = float(np.sqrt(np.mean(fchunk ** 2)))
                        vad_thresh = max(0.012, min(0.05, noise_floor * 2.4 + 0.006))

                        if not wake_in_speech:
                            pre_roll.append(chunk)
                            if rms >= vad_thresh:
                                wake_in_speech = True
                                wake_chunks = list(pre_roll)
                                wake_speech_sec = chunk_sec
                                wake_silence_sec = 0.0
                            else:
                                noise_floor = 0.95 * noise_floor + 0.05 * rms
                        else:
                            wake_chunks.append(chunk)
                            if rms >= vad_thresh:
                                wake_speech_sec += chunk_sec
                                wake_silence_sec = 0.0
                            else:
                                wake_silence_sec += chunk_sec

                            utterance_sec = len(wake_chunks) * chunk_sec
                            should_check = (
                                (wake_speech_sec >= 0.24 and wake_silence_sec >= 0.32)
                                or utterance_sec >= 2.2
                            )
                            if should_check:
                                candidate_audio = np.concatenate(wake_chunks).astype(np.float32) / 32768.0
                                wake_chunks.clear()
                                wake_in_speech = False
                                wake_speech_sec = 0.0
                                wake_silence_sec = 0.0
                                try:
                                    segs, _ = wake_detector.transcribe(
                                        candidate_audio,
                                        beam_size=1,
                                        vad_filter=False,
                                        initial_prompt=display_phrase,
                                    )
                                    heard = " ".join(s.text.strip() for s in segs).strip()
                                    if matches_wake_phrase(heard, wake_phrases):
                                        log(f"[{name}] Wake phrase detected: '{heard}'")
                                        remainder = strip_wake_phrase(heard, wake_phrases)
                                        if len(remainder.split()) >= 2:
                                            inline_audio = candidate_audio
                                        triggered = True
                                except Exception as exc:
                                    log(f"[{name}] Wake transcribe error: {exc}")

                if not triggered:
                    continue

                if hasattr(whisper, "preload_async"):
                    whisper.preload_async()

                wake_chunks.clear()
                wake_in_speech = False
                continuous = bool(self.cfg.get("continuous_listening", True))
                followup_timeout = float(self.cfg.get("followup_timeout_seconds", 10.0))
                first_turn = not report_followup

                while not self.stop_event.is_set():
                    if self.paused_event.is_set():
                        break

                    chime_dev = resolve_output_device(self.cfg)[0]
                    if first_turn and inline_audio is not None:
                        audio = inline_audio
                        inline_audio = None
                        if self.chat_win is not None:
                            self.chat_win.set_state("thinking")
                        play_done_chime(device=chime_dev)
                    else:
                        if pending_barge_chunks:
                            log(f"[{name}] Listening (interrupted)...")
                            if self.chat_win is not None:
                                self.chat_win.set_state("listening")
                            self.set_state("listening", f"{name} — Listening...")
                            wait_timeout = followup_timeout
                        elif first_turn:
                            log(f"[{name}] Listening...")
                            if self.chat_win is not None:
                                self.chat_win.set_state("listening")
                            self.set_state("listening", f"{name} — Listening...")
                            play_wake_chime(device=chime_dev)
                            wait_timeout = 5.0
                        else:
                            log(f"[{name}] Listening for follow-up...")
                            if self.chat_win is not None:
                                self.chat_win.set_state("listening")
                            self.set_state("listening", f"{name} — Listening (follow-up)...")
                            play_followup_chime(device=chime_dev)
                            wait_timeout = followup_timeout

                        audio = record_command(
                            audio_q,
                            self.cfg,
                            noise_floor=noise_floor,
                            wait_for_speech_timeout=wait_timeout,
                            seed_chunks=pending_barge_chunks if pending_barge_chunks else None,
                        )
                        pending_barge_chunks = []
                        if engine == "onnx":
                            wake_detector.reset()

                        if audio.size == 0:
                            log(f"[{name}] Back to standby.")
                            break

                        play_done_chime(device=chime_dev)

                    log(f"[{name}] Transcribing...")
                    self.set_state("busy", f"{name} — Transcribing...")
                    if self.chat_win is not None:
                        self.chat_win.set_state("thinking")
                    cmd_beam = 1 if "turbo" in str(self.cfg.get("whisper_model", "")).lower() or "large" in str(self.cfg.get("whisper_model", "")).lower() else 2
                    segments, info = whisper.transcribe(
                        audio,
                        language=self.cfg["language"],
                        beam_size=cmd_beam,
                        vad_filter=True,
                        condition_on_previous_text=False,
                        initial_prompt=f"{name}, Antigravity, Python, PowerShell, VS Code.",
                    )
                    transcript = " ".join(seg.text.strip() for seg in segments).strip()
                    if first_turn:
                        transcript = strip_wake_phrase(transcript, wake_phrases)
                    lang = info.language or "en"

                    if not transcript:
                        log(f"[{name}] Couldn't catch that. Back to standby.")
                        break

                    log(f"[You ({lang})]: {transcript}")
                    if self.chat_win is not None:
                        self.chat_win.add_user_message(transcript, source="voice")
                    lower = transcript.lower().strip(" .!?")

                    # Chat window visibility voice commands
                    if self.chat_win is not None and any(
                        p in lower for p in ("open chat", "show chat", "open window", "abre o chat", "abrir chat", "mostrar chat")
                    ):
                        self.chat_win.show()
                        ack = "Janela de chat aberta." if lang.startswith("pt") else "Chat window is open."
                        self.chat_win.add_agent_message(ack)
                        if self.cfg["speak_responses"]:
                            speak(ack, lang, self.cfg)
                        first_turn = False
                        if not continuous:
                            break
                        continue
                    if self.chat_win is not None and any(
                        p in lower for p in ("close chat", "hide chat", "fecha o chat", "fechar chat", "esconder chat")
                    ):
                        self.chat_win.hide()
                        ack = "Janela ocultada." if lang.startswith("pt") else "Chat window hidden."
                        if self.cfg["speak_responses"]:
                            speak(ack, lang, self.cfg)
                        first_turn = False
                        if not continuous:
                            break
                        continue

                    # Full shutdown voice commands
                    if is_shutdown_command(transcript, name):
                        log(f"[{name}] Shutting down via voice command ('{transcript}').")
                        if self.chat_win is not None:
                            self.chat_win.set_state("offline")
                        if self.cfg["speak_responses"]:
                            bye_msg = (
                                "Indo descansar. É só bater palmas duas vezes quando precisar."
                                if lang.startswith("pt")
                                else "Powering down. Double-clap whenever you need me."
                            )
                            speak(bye_msg, lang, self.cfg)
                            sound_fx.play_power_down_sweep(device=chime_dev)
                        self.warm_session.reset()
                        time.sleep(0.25)
                        self.stop_event.set()
                        break

                    # Dismissal phrases return to standby
                    if is_dismissal(transcript, name):
                        ack = "Às ordens. É só chamar." if lang.startswith("pt") else "At your service. Just call if you need anything."
                        log(f"[{name}] Standby ({ack})")
                        if self.cfg["speak_responses"]:
                            if self.chat_win is not None:
                                self.chat_win.set_state("speaking")
                            self.set_state("busy", f"{name} — Speaking...")
                            speak(ack, lang, self.cfg)
                        break

                    if lower in {"new conversation", "reset conversation", "start over", "nova conversa"}:
                        self.warm_session.reset()
                        msg = "Starting a fresh conversation." if not lang.startswith("pt") else "Iniciando uma nova conversa."
                        if self.chat_win is not None:
                            self.chat_win.add_agent_message(msg)
                        if self.cfg["speak_responses"]:
                            speak(msg, lang, self.cfg)
                        first_turn = False
                        if not continuous:
                            break
                        continue

                    # Instant EN/PT assistant rename & model-switch commands (live + persisted)
                    handled_ctrl, ctrl_msg = self.handle_live_control_command(transcript, lang)
                    if handled_ctrl:
                        with self._wake_lock:
                            name = self.assistant_name
                            wake_phrases = list(self.wake_phrases)
                            engine = self._wake_engine
                            wake_detector = self._wake_detector
                            pred_key = self._wake_pred_key
                            display_phrase = self._wake_display_phrase
                        if self.chat_win is not None:
                            self.chat_win.add_agent_message(ctrl_msg)
                        if self.cfg["speak_responses"]:
                            self.set_state("busy", f"{name} — Speaking...")
                            if self.chat_win is not None:
                                self.chat_win.set_state("speaking")
                            speak(ctrl_msg, lang, self.cfg)
                        first_turn = False
                        if not continuous:
                            break
                        continue

                    if is_task_status_query(transcript):
                        status_msg = self.bg_tasks.format_status_speech(lang)
                        if self.chat_win is not None:
                            self.chat_win.add_agent_message(status_msg)
                        if self.cfg["speak_responses"]:
                            self.set_state("busy", f"{name} — Speaking...")
                            speak(status_msg, lang, self.cfg)
                        first_turn = False
                        if not continuous:
                            break
                        continue

                    # Voice audio output routing
                    hp_cues = (
                        "use headphones", "use the headphones", "switch to headphones", "play through headphones",
                        "usa o fone", "usar o fone", "fala no fone", "muda pro fone",
                    )
                    sp_cues = (
                        "use speakers", "use the speakers", "switch to speakers", "play through speakers",
                        "usa o alto falante", "usar alto falante", "fala no alto falante", "muda pro alto falante",
                    )
                    auto_audio_cues = ("auto audio", "automatic audio", "default audio routing", "áudio automático", "audio automatico")
                    if any(c in lower for c in hp_cues):
                        set_audio_output_override("headphones")
                        msg = "Áudio trocado para o fone de ouvido." if lang.startswith("pt") else "Audio routed to your headphones."
                        if self.cfg["speak_responses"]:
                            speak(msg, lang, self.cfg)
                        first_turn = False
                        if not continuous:
                            break
                        continue
                    if any(c in lower for c in sp_cues):
                        set_audio_output_override("speakers")
                        msg = "Áudio trocado para os alto-falantes." if lang.startswith("pt") else "Audio routed to your speakers."
                        if self.cfg["speak_responses"]:
                            speak(msg, lang, self.cfg)
                        first_turn = False
                        if not continuous:
                            break
                        continue
                    if any(c in lower for c in auto_audio_cues):
                        set_audio_output_override("auto")
                        msg = "Áudio automático reativado." if lang.startswith("pt") else "Automatic audio routing restored."
                        if self.cfg["speak_responses"]:
                            speak(msg, lang, self.cfg)
                        first_turn = False
                        if not continuous:
                            break
                        continue

                    # Instant Focus Timer
                    timer_reply = self.focus_timer.handle_voice(transcript, lang)
                    if timer_reply is not None:
                        if self.chat_win is not None:
                            self.chat_win.add_agent_message(timer_reply)
                        if self.cfg["speak_responses"]:
                            self.set_state("busy", f"{name} — Speaking...")
                            speak(timer_reply, lang, self.cfg)
                        first_turn = False
                        if not continuous:
                            break
                        continue

                    # Instant Reminders
                    rem_reply = self.reminders.handle_voice(transcript, lang)
                    if rem_reply is not None:
                        if self.chat_win is not None:
                            self.chat_win.add_agent_message(rem_reply)
                        if self.cfg["speak_responses"]:
                            speak(rem_reply, lang, self.cfg)
                        first_turn = False
                        if not continuous:
                            break
                        continue

                    # Instant 0-token PC, media, vitals & bookmark commands
                    pc_reply = jarvis_tools.handle_instant_pc_command(transcript, lang)
                    if pc_reply is not None:
                        if self.chat_win is not None:
                            self.chat_win.add_agent_message(pc_reply)
                        if self.cfg["speak_responses"]:
                            speak(pc_reply, lang, self.cfg)
                        first_turn = False
                        if not continuous:
                            break
                        continue

                    # Smart Clipboard History recall
                    m_cb = re.search(r"(?:clipboard|copied|copiei).+?(\d+)", lower)
                    if m_cb and any(w in lower for w in ("restore", "put back", "back", "volta", "recupera", "coloca")):
                        n_idx = int(m_cb.group(1))
                        restored = self.clipboard_vault.restore_index(n_idx)
                        msg = (
                            (f"Item {n_idx} restaurado na área de transferência." if restored else "Não encontrei esse item no histórico.")
                            if lang.startswith("pt")
                            else (f"Restored clipboard item {n_idx}." if restored else "Clipboard history does not go back that far yet.")
                        )
                        if self.cfg["speak_responses"]:
                            speak(msg, lang, self.cfg)
                        first_turn = False
                        if not continuous:
                            break
                        continue

                    # Instant 1-command file undo
                    if any(p in lower for p in ("undo file move", "undo that move", "desfaz a movimentação", "desfazer movimentação")):
                        res_u = jarvis_tools.undo_last_file_ops()
                        msg = ("Movimentação desfeita." if "RESTORED" in res_u else "Não há movimentações recentes para desfazer.") if lang.startswith("pt") else (f"Done—{res_u.lower()}." if "RESTORED" in res_u else "There is no recent file move to undo.")
                        if self.cfg["speak_responses"]:
                            speak(msg, lang, self.cfg)
                        first_turn = False
                        continue

                    # Voice Autopilot ("take the wheel" / "safe mode")
                    take_wheel_cues = (
                        "take the wheel", "you take the wheel", "take over",
                        "assume o controle", "pode assumir", "piloto automatico", "piloto automático",
                    )
                    drop_wheel_cues = (
                        "give me the wheel", "hand back the wheel", "release the wheel",
                        "safe mode", "disable autopilot", "turn off autopilot",
                        "modo seguro", "devolve o controle", "desligar piloto",
                    )
                    if any(c in lower for c in take_wheel_cues):
                        self.autopilot_event.set()
                        rem_cmd = transcript
                        for c in take_wheel_cues:
                            rem_cmd = re.sub(re.escape(c), "", rem_cmd, flags=re.IGNORECASE)
                        rem_cmd = re.sub(r"^\s*(?:jarvis|and|please|now|e|por favor|[,.!?-])+\s*", "", rem_cmd, flags=re.IGNORECASE).strip()
                        if len(rem_cmd.split()) < 3:
                            ack = (
                                "Controle assumido. Acesso total ativado até você pedir modo seguro."
                                if lang.startswith("pt")
                                else "Autopilot engaged. Full task permissions are active until you request safe mode."
                            )
                            if self.cfg["speak_responses"]:
                                speak(ack, lang, self.cfg)
                            first_turn = False
                            if not continuous:
                                break
                            continue
                        transcript = rem_cmd
                        lower = transcript.lower().strip(" .!?")
                    elif any(c in lower for c in drop_wheel_cues):
                        self.autopilot_event.clear()
                        self.cfg["auto_task_permissions"] = False
                        self.warm_session.reset()
                        ack = (
                            "Voltando para o modo seguro."
                            if lang.startswith("pt")
                            else "Returning to safe mode. I'll confirm before making system changes."
                        )
                        if self.cfg["speak_responses"]:
                            speak(ack, lang, self.cfg)
                        first_turn = False
                        if not continuous:
                            break
                        continue

                    allow_elevated = self.autopilot_event.is_set() or bool(self.cfg.get("auto_task_permissions", True))
                    if not allow_elevated and is_screen_open_request(transcript):
                        allow_elevated = True
                    if not allow_elevated and self.cfg.get("voice_permission_approval", True):
                        explicit_grant = any(
                            p in lower
                            for p in ("give permission", "have permission", "i allow", "autorizo", "dou permissão", "dou permissao")
                        )
                        if (awaiting_permission and is_voice_approval(transcript)) or explicit_grant:
                            allow_elevated = True

                    llm_transcript = enrich_with_clipboard(transcript)

                    # On-demand Screen Vision (temp screenshot auto-deleted immediately after turn)
                    tmp_screenshot: Path | None = None
                    if jarvis_tools.is_screen_vision_request(transcript):
                        tmp_screenshot = jarvis_tools.capture_temp_screenshot()
                        if tmp_screenshot is not None:
                            log(f"[ScreenVision] Captured temporary screenshot: {tmp_screenshot.name}")
                            llm_transcript += (
                                f"\n\n[Temporary screenshot of the user's active screen: {tmp_screenshot} — "
                                "inspect it with read_file to answer, translate, or diagnose what is visible. "
                                "It will be automatically deleted right after this turn.]"
                            )

                    if is_background_request(transcript):
                        self.bg_tasks.launch(llm_transcript, lang, allow_elevated=allow_elevated)
                        ack = (
                            "Certo, vou executar isso em segundo plano. Pode continuar falando comigo."
                            if lang.startswith("pt")
                            else "Right away. I've queued that in the background—you can keep speaking with me."
                        )
                        if self.chat_win is not None:
                            self.chat_win.add_agent_message(ack)
                        if self.cfg["speak_responses"]:
                            self.set_state("busy", f"{name} — Speaking...")
                            speak(ack, lang, self.cfg)
                        if tmp_screenshot is not None:
                            jarvis_tools.delete_temp_screenshot(tmp_screenshot)
                        first_turn = False
                        if not continuous:
                            break
                        continue

                    # Single-Agent Sub-routine Orchestration (voice trigger or chat Orchestrate toggle ON)
                    is_v_orch, v_orch_goal = orchestrator.is_voice_orchestrate_request(transcript)
                    chat_orch_on = self.chat_win is not None and self.chat_win.is_orchestrate_enabled()
                    if is_v_orch or chat_orch_on:
                        goal_txt = v_orch_goal if is_v_orch else transcript
                        orch_model = (
                            self.chat_win.get_orchestrator_model()
                            if self.chat_win is not None
                            else str(self.cfg.get("orchestrator_default_model", "gemini-4-carbon-high"))
                        )
                        try:
                            with self._turn_lock:
                                self._run_orchestration(
                                    goal=goal_txt,
                                    lead_model=orch_model,
                                    lang=lang,
                                    speak_reply=bool(self.cfg.get("speak_responses")),
                                )
                        finally:
                            if tmp_screenshot is not None:
                                jarvis_tools.delete_temp_screenshot(tmp_screenshot)
                        first_turn = False
                        if not continuous:
                            break
                        continue

                    log(f"[{name}] Thinking...")
                    self.set_state("busy", f"{name} — Thinking...")
                    if self.chat_win is not None:
                        self.chat_win.set_busy(True)
                        self.chat_win.set_state("thinking")
                    try:
                        with self._turn_lock:
                            reply, tasks, pending_barge_chunks = self.warm_session.send_turn_streaming(
                                llm_transcript,
                                lang,
                                allow_elevated=allow_elevated,
                                on_speaking=(lambda: (
                                    self.set_state("busy", f"{name} — Speaking..."),
                                    self.chat_win.set_state("speaking") if self.chat_win else None,
                                )),
                                audio_q=audio_q,
                                noise_floor=noise_floor,
                                chat_win=self.chat_win,
                            )
                    finally:
                        if self.chat_win is not None:
                            self.chat_win.set_busy(False)
                        if tmp_screenshot is not None:
                            jarvis_tools.delete_temp_screenshot(tmp_screenshot)
                            log(f"[ScreenVision] Auto-deleted temporary screenshot: {tmp_screenshot.name}")

                    awaiting_permission = reply_requests_permission(reply) and not allow_elevated
                    if has_started_session:
                        _ = True

                    self.process_llm_control_tags(self.warm_session.last_raw_reply)
                    with self._wake_lock:
                        name = self.assistant_name
                        wake_phrases = list(self.wake_phrases)
                        engine = self._wake_engine
                        wake_detector = self._wake_detector
                        pred_key = self._wake_pred_key
                        display_phrase = self._wake_display_phrase

                    for r_when, r_msg in extract_reminds(reply):
                        self.reminders.schedule_from_tag(r_when, r_msg, lang)

                    for o_model, o_goal in orchestrator.extract_orchestrations(self.warm_session.last_raw_reply):
                        threading.Thread(
                            target=lambda m=o_model, g=o_goal, l=lang: self._run_orchestration(
                                g, m, l, speak_reply=bool(self.cfg.get("speak_responses"))
                            ),
                            daemon=True,
                        ).start()

                    for d_elev, d_brief in tasks:
                        sound_fx.play_dispatch_pulse(device=chime_dev)
                        self.bg_tasks.launch(d_brief, lang, allow_elevated=(d_elev or allow_elevated))

                    if not pending_barge_chunks:
                        while not audio_q.empty():
                            try:
                                audio_q.get_nowait()
                            except queue.Empty:
                                break

                    first_turn = False
                    if not continuous and not pending_barge_chunks:
                        break

                while not audio_q.empty():
                    try:
                        audio_q.get_nowait()
                    except queue.Empty:
                        break
                if engine == "onnx":
                    wake_detector.reset()
                pre_roll.clear()
                self._restore_idle_state()
                if not self.stop_event.is_set():
                    log(f'[{name}] Standing by — say "{display_phrase}".')

        if self.chat_win is not None:
            try:
                self.chat_win.shutdown()
            except Exception:
                pass

    def _restore_idle_state(self) -> None:
        if self.stop_event.is_set():
            return
        name = self.assistant_name
        if self.paused_event.is_set():
            self.set_state("muted", f"{name} — Muted")
            if self.chat_win is not None:
                self.chat_win.set_state("muted")
        else:
            self.set_state("standby", f"{name} — Standing by")
            if self.chat_win is not None:
                self.chat_win.set_state("standby")


def run_tray_mode(controller: JarvisController) -> None:
    import pystray

    state_colors = {
        "standby": "#38BDF8",   # Electric Cyan
        "listening": "#38BDF8", # Electric Cyan
        "busy": "#F59E0B",      # Reactor Gold
        "muted": "#64748B",     # Slate
    }
    icons = {name: create_tray_icon_image(hex_col) for name, hex_col in state_colors.items()}

    def on_listen(icon: pystray.Icon, item: pystray.MenuItem) -> None:
        controller.trigger_manual_listen()

    def on_toggle_mute(icon: pystray.Icon, item: pystray.MenuItem) -> None:
        controller.toggle_pause()
        icon.update_menu()

    def on_toggle_autopilot(icon: pystray.Icon, item: pystray.MenuItem) -> None:
        controller.toggle_autopilot()
        icon.update_menu()

    def on_new_convo(icon: pystray.Icon, item: pystray.MenuItem) -> None:
        controller.reset_convo_event.set()

    def on_toggle_chat(icon: pystray.Icon, item: pystray.MenuItem) -> None:
        if controller.chat_win is not None:
            controller.chat_win.toggle_visibility()

    def on_open_log(icon: pystray.Icon, item: pystray.MenuItem) -> None:
        if not LOG_PATH.exists():
            LOG_PATH.write_text("", encoding="utf-8")
        os.startfile(str(LOG_PATH))

    def on_open_config(icon: pystray.Icon, item: pystray.MenuItem) -> None:
        os.startfile(str(CONFIG_PATH))

    def on_quit(icon: pystray.Icon, item: pystray.MenuItem) -> None:
        controller.stop_event.set()
        icon.stop()

    name = str(controller.cfg.get("assistant_name", "Jarvis"))
    menu = pystray.Menu(
        pystray.MenuItem("Listen Now", on_listen, default=True),
        pystray.MenuItem(
            lambda item: "Resume Wake Word" if controller.paused_event.is_set() else "Mute Wake Word",
            on_toggle_mute,
        ),
        pystray.MenuItem(
            lambda item: "Autopilot: ON" if controller.autopilot_event.is_set() else "Autopilot: OFF (Safe Mode)",
            on_toggle_autopilot,
        ),
        pystray.MenuItem("New Conversation", on_new_convo),
        pystray.MenuItem("Toggle Desktop Chat", on_toggle_chat),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Open Log", on_open_log),
        pystray.MenuItem("Open Config", on_open_config),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem(lambda item: f"Quit {controller.assistant_name}", on_quit),
    )

    tray_icon = pystray.Icon("jarvis_standalone", icons["busy"], f"{name} — Starting...", menu)

    def update_tray(state: str, tooltip: str) -> None:
        tray_icon.icon = icons.get(state, icons["standby"])
        tray_icon.title = tooltip

    controller.on_state_change = update_tray

    def worker() -> None:
        controller.run_loop()
        tray_icon.stop()

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    tray_icon.run()


def run_console_mode(controller: JarvisController) -> None:
    def keyboard_listener() -> None:
        if sys.stdin is None:
            return
        while not controller.stop_event.is_set():
            try:
                line = sys.stdin.readline()
                if not line:
                    break
                controller.trigger_manual_listen()
            except Exception:
                break

    threading.Thread(target=keyboard_listener, daemon=True).start()
    try:
        controller.run_loop()
    except KeyboardInterrupt:
        log("[Jarvis] Standing down.")
        controller.stop_event.set()


def main() -> None:
    parser = argparse.ArgumentParser(description="J.A.R.V.I.S. standalone launcher for Google Antigravity")
    parser.add_argument("--tray", action="store_true", help="Run silently in the Windows system tray")
    parser.add_argument("--list-mics", action="store_true", help="List available microphones")
    parser.add_argument("--device", type=int, default=None, help="Input microphone device index")
    parser.add_argument("--setup", action="store_true", help="Verify Antigravity, preload models, and exit")
    parser.add_argument("--check-agy", action="store_true", help="Run Antigravity preflight check and exit")
    parser.add_argument("--test-tts", type=str, default=None, help="Speak test phrase and exit")
    parser.add_argument("--no-tts", action="store_true", help="Disable spoken responses")
    parser.add_argument("--model", type=str, default=None, help="Override agy model ID")
    parser.add_argument("--fresh", action="store_true", help="Do not continue previous agy conversation")
    args = parser.parse_args()

    cfg = load_config()
    if args.device is not None:
        cfg["input_device"] = args.device
    if args.no_tts:
        cfg["speak_responses"] = False
    if args.model:
        cfg["chat_model"] = args.model
        cfg["agy_model"] = args.model

    if args.list_mics:
        list_microphones()
        return

    if args.check_agy:
        ok, code, info = check_antigravity_setup(cfg, verify_auth=True)
        print(f"AGY_CHECK: ok={ok} status={code} detail={info}")
        raise SystemExit(0 if ok else 1)

    if args.test_tts:
        speak(args.test_tts, "en", cfg)
        return

    if args.setup:
        ensure_models(cfg)
        log("[Setup] Wake & Whisper models are ready.")
        return

    lower_process_priority()
    trim_log_if_large()

    mutex = acquire_single_instance_mutex()
    if not mutex:
        log("[Jarvis] Another J.A.R.V.I.S. instance is already running. Exiting.")
        return

    controller = JarvisController(cfg, fresh=args.fresh)
    if args.tray:
        run_tray_mode(controller)
    else:
        run_console_mode(controller)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log("[Jarvis] Fatal error:\n" + traceback.format_exc())
        raise
