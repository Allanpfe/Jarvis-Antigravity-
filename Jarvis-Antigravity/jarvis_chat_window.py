"""Antigravity-style compact desktop chat window + live J.A.R.V.I.S. Arc-Reactor ASCII HUD.

Zero external pip dependencies — uses Python stdlib only (`tkinter`, `ctypes`, `threading`,
`queue`, `math`, `re`, `time`). Runs its own Tk `mainloop()` inside a dedicated daemon
thread and communicates strictly via thread-safe queues.
"""

from __future__ import annotations

import ctypes
import math
import queue
import re
import threading
import time
import tkinter as tk
from ctypes import wintypes
from typing import Any, Callable


# ---------------------------------------------------------------------------
# J.A.R.V.I.S. Visual Theme (Iconic Electric Cyan -> Reactor Gold -> Slate)
# ---------------------------------------------------------------------------

CYAN_CORE = "#38bdf8"        # Iconic J.A.R.V.I.S. electric cyan
CYAN_SOFT = "#0c4a6e"
GOLD_ORCH = "#f59e0b"        # Warm reactor gold during orchestration
GOLD_SOFT = "#78350f"
DIMMED_OFFLINE_COLOR = "#475569"

BG_WINDOW = "#0d1117"
BG_CARD = "#141923"
BG_CHAT = "#161b26"
BG_STAGE = "#0a0e14"
BG_INPUT = "#0d1117"
BORDER_SUBTLE = "#1f2937"
FG_PRIMARY = "#e6edf3"
FG_MUTED = "#8b949e"
FG_DIM = "#6e7681"

CHAT_MODELS: list[tuple[str, str]] = [
    ("Hydrogen · Fast", "gemini-4-hydrogen-low"),
    ("Helium · Balanced", "gemini-helium-medium"),
    ("Neon · Deep", "gemini-4-neon-medium"),
    ("Carbon · High", "gemini-4-carbon-high"),
    ("Claude · Sonnet", "claude-sonnet-5-5-medium"),
]

ORCHESTRATOR_MODELS: list[tuple[str, str]] = [
    ("Lead: Carbon (Default)", "gemini-4-carbon-high"),
    ("Lead: Neon", "gemini-4-neon-medium"),
    ("Lead: Claude", "claude-sonnet-5-5-medium"),
    ("Lead: Helium", "gemini-helium-medium"),
    ("Lead: Hydrogen", "gemini-4-hydrogen-low"),
]

MODEL_SHORT_LABELS: dict[str, str] = {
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


def format_brand_name(name: str | None) -> str:
    raw = re.sub(r"\s+", " ", (name or "Jarvis").strip())
    if not raw:
        return "J.A.R.V.I.S."
    if raw.lower() in ("jarvis", "j.a.r.v.i.s.", "j.a.r.v.i.s"):
        return "J.A.R.V.I.S."
    return raw


def short_model_label(model_id: str | None) -> str:
    if not model_id:
        return "Hydrogen"
    low = model_id.strip().lower()
    if low in MODEL_SHORT_LABELS:
        return MODEL_SHORT_LABELS[low]
    for k, lbl in MODEL_SHORT_LABELS.items():
        if lbl.lower() == low:
            return lbl
    return model_id


def get_jarvis_accent_color(state: str = "standby") -> str:
    """Return J.A.R.V.I.S. HUD color.

    Electric cyan (#38bdf8) across active states (never green on listening!),
    shifting subtly to warm reactor gold (#f59e0b) during orchestration,
    and dimmed slate (#475569) when offline or muted.
    """
    st = (state or "standby").strip().lower()
    if st in ("offline", "muted"):
        return DIMMED_OFFLINE_COLOR
    if st == "orchestrating":
        return GOLD_ORCH
    return CYAN_CORE


# ---------------------------------------------------------------------------
# Multi-Monitor Enumeration & Safe Auto-Positioning (Win32 ctypes)
# ---------------------------------------------------------------------------

class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", wintypes.LONG),
        ("top", wintypes.LONG),
        ("right", wintypes.LONG),
        ("bottom", wintypes.LONG),
    ]


class _MONITORINFOEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", _RECT),
        ("rcWork", _RECT),
        ("dwFlags", wintypes.DWORD),
        ("szDevice", wintypes.WCHAR * 32),
    ]


def list_monitors() -> list[dict[str, Any]]:
    """Enumerate all connected Windows monitors and their rcWork areas."""
    monitors: list[dict[str, Any]] = []
    if not hasattr(ctypes, "windll"):
        return monitors
    try:
        user32 = ctypes.windll.user32
        MONITORENUMPROC = ctypes.WINFUNCTYPE(
            wintypes.BOOL,
            wintypes.HMONITOR,
            wintypes.HDC,
            ctypes.POINTER(_RECT),
            wintypes.LPARAM,
        )

        def _cb(hmon: Any, hdc: Any, lprc: Any, dwdata: Any) -> bool:
            mi = _MONITORINFOEXW()
            mi.cbSize = ctypes.sizeof(_MONITORINFOEXW)
            if user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                monitors.append(
                    {
                        "device": mi.szDevice,
                        "primary": bool(mi.dwFlags & 1),
                        "rc_monitor": (
                            int(mi.rcMonitor.left),
                            int(mi.rcMonitor.top),
                            int(mi.rcMonitor.right),
                            int(mi.rcMonitor.bottom),
                        ),
                        "rc_work": (
                            int(mi.rcWork.left),
                            int(mi.rcWork.top),
                            int(mi.rcWork.right),
                            int(mi.rcWork.bottom),
                        ),
                    }
                )
            return True

        user32.EnumDisplayMonitors(None, None, MONITORENUMPROC(_cb), 0)
    except Exception:
        pass
    return monitors


def get_preferred_window_geometry(
    width: int = 430,
    height: int = 740,
    monitor_index: int | None = None,
    padding: int = 24,
) -> tuple[int, int, int, int]:
    """Dock on Monitor 2 if dual-monitor, or neatly on the right edge of Monitor 1."""
    monitors = list_monitors()
    if not monitors:
        return width, height, 80, 60

    if monitor_index is not None and 0 <= monitor_index < len(monitors):
        chosen = monitors[monitor_index]
    else:
        non_primary = [m for m in monitors if not m["primary"]]
        chosen = non_primary[0] if non_primary else monitors[0]

    wl, wt, wr, wb = chosen["rc_work"]
    avail_w = max(320, wr - wl)
    avail_h = max(480, wb - wt)
    w = min(width, max(360, avail_w - padding * 2))
    h = min(height, max(520, avail_h - padding * 2))

    if not chosen["primary"] and wl >= 0:
        x = wl + padding
    else:
        x = wr - w - padding
    y = wt + padding

    x = max(wl + 8, min(x, wr - w - 8))
    y = max(wt + 8, min(y, wb - h - 8))
    return int(w), int(h), int(x), int(y)


def format_tk_geometry(w: int, h: int, x: int, y: int) -> str:
    return f"{w}x{h}+{x}+{y}"


# ---------------------------------------------------------------------------
# J.A.R.V.I.S. Arc-Reactor / Holographic HUD ASCII Visualizer (38x9, ~14 FPS)
# ---------------------------------------------------------------------------

_GRID_W = 38
_GRID_H = 9
_AMP_BARS = " ▁▂▃▄▅▆▇█"


def _make_grid() -> list[list[str]]:
    return [[" " for _ in range(_GRID_W)] for _ in range(_GRID_H)]


def _put(grid: list[list[str]], x: int, y: int, ch: str) -> None:
    if 0 <= x < _GRID_W and 0 <= y < _GRID_H:
        grid[y][x] = ch


def _put_str(grid: list[list[str]], x: int, y: int, text: str) -> None:
    if not (0 <= y < _GRID_H):
        return
    for i, ch in enumerate(text):
        xi = x + i
        if 0 <= xi < _GRID_W:
            grid[y][xi] = ch


def _motion_params(state: str, amp: float, tick: int) -> tuple[float, float]:
    """Return (phase_angle, smooth_amp) with composed, non-aggressive modulation."""
    st = (state or "standby").lower()
    a = max(0.0, min(1.0, float(amp)))
    if st in ("offline", "muted"):
        return tick * 0.015, 0.02
    if st == "speaking":
        wave = 0.20 + 0.48 * a + 0.10 * math.sin(tick * 0.25)
        return tick * 0.11, min(1.0, wave)
    if st == "thinking":
        return tick * 0.19, 0.28 + 0.12 * math.sin(tick * 0.30)
    if st == "orchestrating":
        return tick * 0.16, 0.36 + 0.16 * math.sin(tick * 0.26)
    if st == "listening":
        return tick * 0.09, max(0.18, 0.20 + 0.52 * a)
    return tick * 0.05, 0.08 + 0.04 * math.sin(tick * 0.15)


def render_arc_reactor_frame(
    state: str = "standby",
    amp: float = 0.0,
    tick: int = 0,
    model_label: str = "Hydrogen",
    vitals: dict[str, int] | None = None,
    assistant_name: str = "J.A.R.V.I.S.",
) -> tuple[str, str, str]:
    """Render (art_9_lines, status_line, accent_hex) for J.A.R.V.I.S. Arc-Reactor HUD."""
    st = (state or "standby").strip().lower()
    ph, smooth_a = _motion_params(st, amp, tick)
    grid = _make_grid()
    cx, cy = 18.5, 4.0

    # 1. Outer concentric Arc-Reactor ring (10-coil segments + rotating pulse)
    rx_outer = 13.8 + smooth_a * 0.9
    ry_outer = 3.85
    outer_steps = 36
    for i in range(outer_steps):
        ang = ph * 0.65 + (2.0 * math.pi * i) / outer_steps
        px = int(round(cx + math.cos(ang) * rx_outer))
        py = int(round(cy + math.sin(ang) * ry_outer))
        if st in ("offline", "muted"):
            ch = "·" if i % 2 == 0 else " "
        elif i % 6 == 0:
            ch = "◈" if st == "orchestrating" or smooth_a > 0.32 else "◉"
        elif i % 3 == 0:
            ch = "•"
        else:
            ch = "─" if abs(math.sin(ang)) > 0.72 else ("│" if abs(math.cos(ang)) > 0.88 else "·")
        _put(grid, px, py, ch)

    # 2. Inner counter-rotating containment ring
    rx_inner = 9.2 + smooth_a * 0.45
    ry_inner = 2.65
    inner_steps = 22
    for i in range(inner_steps):
        ang = -ph * 1.15 + (2.0 * math.pi * i) / inner_steps
        px = int(round(cx + math.cos(ang) * rx_inner))
        py = int(round(cy + math.sin(ang) * ry_inner))
        ch = "◦" if (i % 4 == 0) else "·"
        _put(grid, px, py, ch)

    # 3. Triangular Palladium/New-Element Core Lattice inside the containment ring
    _put_str(grid, 14, 1, "╭─·─▽─·─╮")
    _put(grid, 13, 2, "╱"); _put_str(grid, 16, 2, "╱   ╲"); _put(grid, 23, 2, "╲")
    _put(grid, 12, 3, "│"); _put_str(grid, 15, 3, "╱  △  ╲"); _put(grid, 24, 3, "│")

    if st in ("offline", "muted"):
        core_glyph = "◌"
    elif st == "orchestrating":
        core_glyph = "✦" if (tick % 4 < 2) else "◈"
    elif st == "speaking" or smooth_a > 0.34:
        core_glyph = "◉" if (tick % 4 < 2) else "◈"
    elif st == "listening":
        core_glyph = "◎"
    else:
        core_glyph = "◈"
    _put_str(grid, 11, 4, f"⟨ ─┤   {core_glyph}   ├─ ⟩")

    _put(grid, 12, 5, "│"); _put_str(grid, 15, 5, "╲  ▽  ╱"); _put(grid, 24, 5, "│")
    _put(grid, 13, 6, "╲"); _put_str(grid, 16, 6, "╲   ╱"); _put(grid, 23, 6, "╱")
    _put_str(grid, 14, 7, "╰─·─△─·─╯")

    # 4. Left/right subtle HUD telemetry brackets
    pulse_tick = "▸" if (tick // 4) % 2 == 0 else "·"
    _put_str(grid, 1, 4, f"[{pulse_tick}")
    _put_str(grid, 35, 4, f"{pulse_tick}]")

    # 5. Bottom telemetry audio waveform
    wave_chars = "▁▂▃▄▅▆"
    row_str = []
    for x in range(11, 27):
        env = 1.0 - abs((x - 18.5) / 8.5)
        val = max(0.0, min(1.0, (0.12 + smooth_a * 0.88) * env * (0.55 + 0.45 * math.sin(x * 0.72 + tick * 0.42))))
        idx = min(len(wave_chars) - 1, int(val * (len(wave_chars) - 1)))
        row_str.append(wave_chars[idx])
    _put_str(grid, 11, 8, "".join(row_str))

    art = "\n".join("".join(row) for row in grid)

    bars = []
    for b in range(5):
        lvl = max(0.0, min(1.0, smooth_a * 1.25 - b * 0.14))
        idx = min(len(_AMP_BARS) - 1, int(round(lvl * (len(_AMP_BARS) - 1))))
        bars.append(_AMP_BARS[idx])

    lbl_model = (model_label or "Hydrogen").upper()
    brand_upper = format_brand_name(assistant_name).upper()
    vitals_txt = ""
    if vitals:
        vitals_txt = f" · CPU {vitals.get('cpu', 0)}% RAM {vitals.get('ram', 0)}%"
    status_line = f"[ {brand_upper} // {lbl_model} ] · {st.upper()} · {''.join(bars)}{vitals_txt}"
    color = get_jarvis_accent_color(st)
    return art, status_line, color


# Backwards-compatible alias
render_ascii_frame = render_arc_reactor_frame


# ---------------------------------------------------------------------------
# Antigravity-Style Desktop Chat Window (Dedicated Tk Thread)
# ---------------------------------------------------------------------------

class JarvisChatWindow:
    """Compact Antigravity-style desktop chat window with live J.A.R.V.I.S. Arc-Reactor HUD."""

    def __init__(
        self,
        cfg: dict[str, Any],
        on_submit: Callable[[str, bool, str], None] | None = None,
        on_listen_click: Callable[[], None] | None = None,
        on_interrupt: Callable[[], None] | None = None,
        on_speak_toggle: Callable[[bool], None] | None = None,
        on_model_change: Callable[[str], None] | None = None,
        vitals_fn: Callable[[], dict[str, int]] | None = None,
        auto_open: bool = True,
    ) -> None:
        self.cfg = cfg
        self.on_submit = on_submit
        self.on_listen_click = on_listen_click
        self.on_interrupt = on_interrupt
        self.on_speak_toggle = on_speak_toggle
        self.on_model_change = on_model_change
        self.vitals_fn = vitals_fn
        self._auto_open = auto_open

        self._in_q: queue.Queue[tuple[str, dict[str, Any]]] = queue.Queue()
        self._ready_evt = threading.Event()
        self._stop_evt = threading.Event()

        self._state = "standby"
        self._assistant_name = str(cfg.get("assistant_name", "Jarvis")).strip() or "Jarvis"
        self._brand_name = format_brand_name(self._assistant_name)
        self._chat_model = str(cfg.get("chat_model") or cfg.get("agy_model") or "gemini-4-hydrogen-low")
        self._model_label = short_model_label(self._chat_model)
        self._target_amp = 0.0
        self._smooth_amp = 0.0
        self._last_amp_ts = 0.0
        self._tick_count = 0

        self._pinned = False
        self._speak_chat = bool(cfg.get("chat_window_speak", False))
        self._orch_enabled = False
        self._orch_model = str(cfg.get("orchestrator_default_model", "gemini-4-carbon-high"))
        self._busy = False
        self._visible = auto_open
        self._monitor_cursor = 0

        self._stream_counter = 0
        self._stream_marks: dict[str, tuple[str, str]] = {}
        self._orch_marks: dict[str, tuple[str, str]] = {}
        self._placeholder_active = False

        # Tk widget refs (set inside Tk thread)
        self._root: tk.Tk | None = None
        self._chat: tk.Text | None = None
        self._input: tk.Text | None = None
        self._ascii_lbl: tk.Label | None = None
        self._status_lbl: tk.Label | None = None
        self._badge_lbl: tk.Label | None = None
        self._state_pill: tk.Label | None = None
        self._pin_btn: tk.Button | None = None
        self._speak_btn: tk.Button | None = None
        self._orch_btn: tk.Button | None = None
        self._send_btn: tk.Button | None = None
        self._model_var: tk.StringVar | None = None
        self._orch_var: tk.StringVar | None = None

        self._thread = threading.Thread(target=self._ui_thread_main, name="JarvisChatUI", daemon=True)
        self._thread.start()
        self._ready_evt.wait(timeout=4.0)

    # --- Thread-Safe Public API ---

    def show(self) -> None:
        self._in_q.put(("show", {}))

    def hide(self) -> None:
        self._in_q.put(("hide", {}))

    def toggle_visibility(self) -> None:
        self._in_q.put(("toggle_vis", {}))

    def snap_to_screen(self, cycle: bool = False) -> None:
        self._in_q.put(("snap_monitor", {"cycle": cycle}))

    def set_state(self, state: str) -> None:
        self._in_q.put(("set_state", {"state": state}))

    def set_assistant_name(self, new_name: str) -> None:
        clean = re.sub(r"\s+", " ", (new_name or "Jarvis").strip()) or "Jarvis"
        self._assistant_name = clean
        self._brand_name = format_brand_name(clean)
        self._in_q.put(("set_name", {"name": clean}))

    def get_assistant_name(self) -> str:
        return self._assistant_name

    def set_active_model(self, model_id_or_label: str) -> None:
        raw = (model_id_or_label or "gemini-4-hydrogen-low").strip()
        self._chat_model = raw
        self._model_label = short_model_label(raw)
        self._in_q.put(("set_model", {"model": raw}))

    def set_model_label(self, model_id_or_label: str) -> None:
        self.set_active_model(model_id_or_label)

    def set_orchestrator_model(self, model_id: str) -> None:
        raw = (model_id or "gemini-4-carbon-high").strip()
        self._orch_model = raw
        self._in_q.put(("set_orch_model", {"model": raw}))

    def push_amp(self, amp: float) -> None:
        self._target_amp = max(0.0, min(1.0, float(amp)))
        self._last_amp_ts = time.monotonic()

    def set_busy(self, busy: bool) -> None:
        self._in_q.put(("set_busy", {"busy": bool(busy)}))

    def add_user_message(self, text: str, source: str = "text") -> None:
        self._in_q.put(("user_msg", {"text": text, "source": source}))

    def add_system_notice(self, text: str, level: str = "warn") -> None:
        self._in_q.put(("sys_notice", {"text": text, "level": level}))

    def start_agent_stream(self, badge_extra: str = "") -> str:
        self._stream_counter += 1
        sid = f"stream-{self._stream_counter}"
        self._in_q.put(("stream_start", {"id": sid, "badge": badge_extra}))
        return sid

    def append_stream_delta(self, stream_id: str, delta: str) -> None:
        if delta:
            self._in_q.put(("stream_delta", {"id": stream_id, "delta": delta}))

    def finish_stream(self, stream_id: str, final_text: str | None = None) -> None:
        self._in_q.put(("stream_end", {"id": stream_id, "final": final_text}))

    def add_agent_message(self, text: str, badge_extra: str = "") -> None:
        sid = self.start_agent_stream(badge_extra=badge_extra)
        self.append_stream_delta(sid, text)
        self.finish_stream(sid, final_text=text)

    def upsert_orch_line(self, card_id: str, text: str, status: str = "work") -> None:
        self._in_q.put(("orch_line", {"id": card_id, "text": text, "status": status}))

    def set_orchestrate_mode(self, enabled: bool) -> None:
        self._in_q.put(("set_orch", {"enabled": bool(enabled)}))

    def is_speak_enabled(self) -> bool:
        return self._speak_chat

    def is_orchestrate_enabled(self) -> bool:
        return self._orch_enabled

    def get_orchestrator_model(self) -> str:
        return self._orch_model

    def get_chat_model(self) -> str:
        return self._chat_model

    def shutdown(self) -> None:
        self._stop_evt.set()
        self._in_q.put(("shutdown", {}))

    # --- Dedicated Tk Thread ---

    def _ui_thread_main(self) -> None:
        try:
            root = tk.Tk()
            self._root = root
            root.title(self._brand_name)
            root.configure(bg=BG_WINDOW)
            root.minsize(360, 520)

            w_cfg = int(self.cfg.get("chat_window_width", 430))
            h_cfg = int(self.cfg.get("chat_window_height", 740))
            w, h, x, y = get_preferred_window_geometry(width=w_cfg, height=h_cfg)
            root.geometry(format_tk_geometry(w, h, x, y))
            root.protocol("WM_DELETE_WINDOW", self._on_close_request)

            self._build_ui(root)
            if not self._auto_open:
                root.withdraw()
                self._visible = False
            else:
                self._visible = True
            self._refresh_styles()
            self._update_placeholder()
            self._ready_evt.set()

            root.after(70, self._tick)
            root.mainloop()
        except Exception:
            self._ready_evt.set()

    def _build_ui(self, root: tk.Tk) -> None:
        mono_font = ("Cascadia Mono", 9)
        ui_font = ("Segoe UI", 9)
        ui_bold = ("Segoe UI", 9, "bold")

        # 1. Single-Agent J.A.R.V.I.S. Header Bar
        hdr = tk.Frame(root, bg=BG_CARD, highlightbackground=BORDER_SUBTLE, highlightthickness=1)
        hdr.pack(fill="x", padx=8, pady=(8, 4))

        self._badge_lbl = tk.Label(
            hdr,
            text=f"● {self._brand_name}",
            bg=BG_CARD,
            fg=CYAN_CORE,
            font=("Segoe UI", 10, "bold"),
            padx=8,
            pady=5,
        )
        self._badge_lbl.pack(side="left")

        self._state_pill = tk.Label(
            hdr,
            text="STANDBY",
            bg=CYAN_SOFT,
            fg=CYAN_CORE,
            font=("Cascadia Mono", 8, "bold"),
            padx=6,
            pady=2,
        )
        self._state_pill.pack(side="left", padx=(0, 6), pady=5)

        btn_kw = {
            "bg": "#1c2331",
            "fg": FG_PRIMARY,
            "activebackground": "#263043",
            "activeforeground": FG_PRIMARY,
            "relief": "flat",
            "bd": 0,
            "font": ("Segoe UI", 8, "bold"),
            "padx": 7,
            "pady": 3,
            "cursor": "hand2",
        }

        snap_btn = tk.Button(hdr, text="⇄ Screen", command=self._on_snap_btn, **btn_kw)
        snap_btn.pack(side="right", padx=(2, 6), pady=4)

        self._speak_btn = tk.Button(
            hdr,
            text="🔊" if self._speak_chat else "🔇",
            command=self._on_speak_btn,
            **btn_kw,
        )
        self._speak_btn.pack(side="right", padx=2, pady=4)

        self._pin_btn = tk.Button(hdr, text="Pin", command=self._on_pin_btn, **btn_kw)
        self._pin_btn.pack(side="right", padx=2, pady=4)

        # 2. Active Model & Orchestrate Bar
        ctl_bar = tk.Frame(root, bg=BG_CARD, highlightbackground=BORDER_SUBTLE, highlightthickness=1)
        ctl_bar.pack(fill="x", padx=8, pady=(0, 6))

        # Top row: active chat model selector
        row_top = tk.Frame(ctl_bar, bg=BG_CARD)
        row_top.pack(fill="x", padx=4, pady=(4, 2))

        tk.Label(
            row_top,
            text="Model:",
            bg=BG_CARD,
            fg=FG_MUTED,
            font=("Segoe UI", 8, "bold"),
            padx=4,
        ).pack(side="left")

        chat_disp = self._label_for_choice(CHAT_MODELS, self._chat_model)
        self._model_var = tk.StringVar(value=chat_disp)
        m_menu = tk.OptionMenu(
            row_top,
            self._model_var,
            *[lbl for lbl, _ in CHAT_MODELS],
            command=self._on_chat_model_change,
        )
        m_menu.configure(
            bg=BG_INPUT,
            fg=FG_PRIMARY,
            activebackground="#263043",
            activeforeground=FG_PRIMARY,
            highlightthickness=0,
            bd=0,
            font=("Segoe UI", 8),
            anchor="w",
        )
        m_menu["menu"].configure(
            bg=BG_CARD,
            fg=FG_PRIMARY,
            activebackground="#263043",
            activeforeground="#ffffff",
            font=("Segoe UI", 8),
        )
        m_menu.pack(side="left", fill="x", expand=True, padx=(2, 2))

        # Bottom row: Orchestrate toggle + Lead Model picker
        row_orch = tk.Frame(ctl_bar, bg=BG_CARD)
        row_orch.pack(fill="x", padx=4, pady=(2, 4))

        self._orch_btn = tk.Button(
            row_orch,
            text="⚡ Orchestrate: OFF",
            bg="#1c2331",
            fg=FG_MUTED,
            activebackground="#263043",
            activeforeground=FG_PRIMARY,
            relief="flat",
            bd=0,
            font=("Segoe UI", 8, "bold"),
            padx=8,
            pady=4,
            cursor="hand2",
            command=self._on_orch_toggle,
        )
        self._orch_btn.pack(side="left", padx=(0, 4))

        orch_disp = self._label_for_choice(ORCHESTRATOR_MODELS, self._orch_model)
        self._orch_var = tk.StringVar(value=orch_disp)
        om = tk.OptionMenu(
            row_orch,
            self._orch_var,
            *[lbl for lbl, _ in ORCHESTRATOR_MODELS],
            command=self._on_orch_model_change,
        )
        om.configure(
            bg=BG_INPUT,
            fg=FG_PRIMARY,
            activebackground="#263043",
            activeforeground=FG_PRIMARY,
            highlightthickness=0,
            bd=0,
            font=("Segoe UI", 8),
            anchor="w",
        )
        om["menu"].configure(
            bg=BG_CARD,
            fg=FG_PRIMARY,
            activebackground="#263043",
            activeforeground="#ffffff",
            font=("Segoe UI", 8),
        )
        om.pack(side="right", fill="x", expand=True)

        # 3. Live J.A.R.V.I.S. Arc-Reactor ASCII HUD Panel
        vis_card = tk.Frame(root, bg=BG_STAGE, highlightbackground=BORDER_SUBTLE, highlightthickness=1)
        vis_card.pack(fill="x", padx=8, pady=(0, 6))

        art0, st0, col0 = render_arc_reactor_frame(
            "standby",
            0.0,
            0,
            self._model_label,
            assistant_name=self._brand_name,
        )
        self._ascii_lbl = tk.Label(
            vis_card,
            text=art0,
            bg=BG_STAGE,
            fg=col0,
            font=mono_font,
            justify="left",
            anchor="center",
            pady=4,
            cursor="hand2",
        )
        self._ascii_lbl.pack(fill="x")
        self._ascii_lbl.bind("<Button-1>", lambda _e: self._on_mic_btn())

        self._status_lbl = tk.Label(
            vis_card,
            text=st0,
            bg=BG_STAGE,
            fg=FG_MUTED,
            font=("Cascadia Mono", 8),
            pady=2,
        )
        self._status_lbl.pack(fill="x", pady=(0, 3))

        # 4. Antigravity-Style Chat Transcript Area
        chat_wrap = tk.Frame(root, bg=BG_CHAT, highlightbackground=BORDER_SUBTLE, highlightthickness=1)
        chat_wrap.pack(fill="both", expand=True, padx=8, pady=(0, 6))

        scroll = tk.Scrollbar(chat_wrap, bg=BG_CARD, troughcolor=BG_CHAT, width=10, relief="flat", bd=0)
        scroll.pack(side="right", fill="y")

        chat = tk.Text(
            chat_wrap,
            bg=BG_CHAT,
            fg=FG_PRIMARY,
            insertbackground=FG_PRIMARY,
            selectbackground="#264f78",
            wrap="word",
            font=ui_font,
            padx=10,
            pady=8,
            relief="flat",
            bd=0,
            yscrollcommand=scroll.set,
            state="disabled",
            spacing1=2,
            spacing3=3,
        )
        chat.pack(side="left", fill="both", expand=True)
        scroll.config(command=chat.yview)
        self._chat = chat

        chat.tag_configure("user_hdr", foreground="#7dd3fc", font=ui_bold, spacing1=6)
        chat.tag_configure("user_body", foreground=FG_PRIMARY, lmargin1=8, lmargin2=8, spacing3=4)
        chat.tag_configure("agent_hdr", foreground=CYAN_CORE, font=ui_bold, spacing1=6)
        chat.tag_configure("agent_body", foreground=FG_PRIMARY, lmargin1=8, lmargin2=8, spacing3=6)
        chat.tag_configure("sys_warn", foreground="#fbbf24", font=("Segoe UI", 9, "bold"), lmargin1=8, lmargin2=8, spacing1=4, spacing3=4)
        chat.tag_configure("sys_err", foreground="#f87171", font=("Segoe UI", 9, "bold"), lmargin1=8, lmargin2=8, spacing1=4, spacing3=4)
        chat.tag_configure("bold", font=ui_bold, foreground="#ffffff")
        chat.tag_configure("code_inline", font=mono_font, background="#0d1117", foreground="#7dd3fc")
        chat.tag_configure("code_block", font=mono_font, background="#0a0e14", foreground="#c9d1d9", lmargin1=14, lmargin2=14, spacing1=4, spacing3=4)
        chat.tag_configure("orch_plan", foreground=GOLD_ORCH, font=("Cascadia Mono", 8, "bold"), lmargin1=6, lmargin2=6)
        chat.tag_configure("orch_wait", foreground=FG_MUTED, font=("Cascadia Mono", 8), lmargin1=8, lmargin2=8)
        chat.tag_configure("orch_work", foreground=CYAN_CORE, font=("Cascadia Mono", 8), lmargin1=8, lmargin2=8)
        chat.tag_configure("orch_done", foreground="#10b981", font=("Cascadia Mono", 8), lmargin1=8, lmargin2=8)
        chat.tag_configure("orch_err", foreground="#f43f5e", font=("Cascadia Mono", 8), lmargin1=8, lmargin2=8)

        # 5. Bottom Prompt Bar
        inp_wrap = tk.Frame(root, bg=BG_CARD, highlightbackground=BORDER_SUBTLE, highlightthickness=1)
        inp_wrap.pack(fill="x", padx=8, pady=(0, 8))

        inp = tk.Text(
            inp_wrap,
            bg=BG_INPUT,
            fg=FG_PRIMARY,
            insertbackground=CYAN_CORE,
            height=2,
            wrap="word",
            font=ui_font,
            padx=8,
            pady=6,
            relief="flat",
            bd=0,
        )
        inp.pack(side="left", fill="x", expand=True, padx=(4, 4), pady=4)
        inp.bind("<Return>", self._on_return_key)
        inp.bind("<Shift-Return>", self._on_shift_return)
        inp.bind("<FocusIn>", self._on_input_focus_in)
        inp.bind("<FocusOut>", self._on_input_focus_out)
        self._input = inp

        mic_btn = tk.Button(
            inp_wrap,
            text="🎤",
            bg="#1c2331",
            fg=FG_PRIMARY,
            activebackground="#263043",
            relief="flat",
            bd=0,
            font=("Segoe UI", 10),
            width=3,
            pady=6,
            cursor="hand2",
            command=self._on_mic_btn,
        )
        mic_btn.pack(side="left", padx=2, pady=4)

        self._send_btn = tk.Button(
            inp_wrap,
            text="➤",
            bg=CYAN_CORE,
            fg="#061018",
            activebackground="#7dd3fc",
            relief="flat",
            bd=0,
            font=("Segoe UI", 10, "bold"),
            width=3,
            pady=6,
            cursor="hand2",
            command=self._on_send_or_stop,
        )
        self._send_btn.pack(side="left", padx=(2, 4), pady=4)

    # --- UI Helpers & Event Handlers ---

    def _label_for_choice(self, choices: list[tuple[str, str]], model_id: str) -> str:
        for lbl, mid in choices:
            if mid == model_id:
                return lbl
        return short_model_label(model_id)

    def _model_for_choice(self, choices: list[tuple[str, str]], label: str) -> str:
        for lbl, mid in choices:
            if lbl == label:
                return mid
        return choices[0][1]

    def _on_close_request(self) -> None:
        if self._root:
            self._root.withdraw()
            self._visible = False

    def _on_snap_btn(self) -> None:
        self._apply_snap_monitor(cycle=True)

    def _apply_snap_monitor(self, cycle: bool = False) -> None:
        if not self._root:
            return
        mons = list_monitors()
        if cycle and len(mons) > 1:
            self._monitor_cursor = (self._monitor_cursor + 1) % len(mons)
            idx: int | None = self._monitor_cursor
        else:
            idx = None
        w = max(360, self._root.winfo_width() or int(self.cfg.get("chat_window_width", 430)))
        h = max(520, self._root.winfo_height() or int(self.cfg.get("chat_window_height", 740)))
        gw, gh, gx, gy = get_preferred_window_geometry(width=w, height=h, monitor_index=idx)
        self._root.geometry(format_tk_geometry(gw, gh, gx, gy))

    def _on_pin_btn(self) -> None:
        self._pinned = not self._pinned
        if self._root:
            self._root.attributes("-topmost", self._pinned)
        if self._pin_btn:
            self._pin_btn.configure(
                bg=CYAN_SOFT if self._pinned else "#1c2331",
                fg="#ffffff" if self._pinned else FG_PRIMARY,
            )

    def _on_speak_btn(self) -> None:
        self._speak_chat = not self._speak_chat
        if self._speak_btn:
            self._speak_btn.configure(text="🔊" if self._speak_chat else "🔇")
        if self.on_speak_toggle:
            try:
                self.on_speak_toggle(self._speak_chat)
            except Exception:
                pass

    def _on_chat_model_change(self, selected_label: str) -> None:
        mid = self._model_for_choice(CHAT_MODELS, selected_label)
        self._chat_model = mid
        self._model_label = short_model_label(mid)
        self._refresh_styles()
        if self.on_model_change:
            try:
                self.on_model_change(mid)
            except Exception:
                pass

    def _on_orch_toggle(self) -> None:
        self._set_orch_ui(not self._orch_enabled)

    def _set_orch_ui(self, enabled: bool) -> None:
        self._orch_enabled = enabled
        if self._orch_btn:
            if enabled:
                self._orch_btn.configure(text="⚡ Orchestrate: ON", bg=GOLD_SOFT, fg="#fde047")
            else:
                self._orch_btn.configure(text="⚡ Orchestrate: OFF", bg="#1c2331", fg=FG_MUTED)
        self._update_placeholder()

    def _on_orch_model_change(self, selected_label: str) -> None:
        self._orch_model = self._model_for_choice(ORCHESTRATOR_MODELS, selected_label)
        self._update_placeholder()

    def _on_mic_btn(self) -> None:
        if self.on_listen_click:
            try:
                self.on_listen_click()
            except Exception:
                pass

    def _on_return_key(self, event: Any) -> str:
        if event.state & 0x0001:
            return ""
        self._on_send_or_stop()
        return "break"

    def _on_shift_return(self, _event: Any) -> None:
        return None

    def _clear_placeholder(self) -> None:
        if self._input and self._placeholder_active:
            self._input.delete("1.0", "end")
            self._input.configure(fg=FG_PRIMARY)
            self._placeholder_active = False

    def _update_placeholder(self) -> None:
        if not self._input:
            return
        cur = self._input.get("1.0", "end-1c")
        if cur and not self._placeholder_active:
            return
        if self._orch_enabled:
            m_short = short_model_label(self._orch_model)
            ph_txt = f"Orchestrate {self._brand_name} sub-routines via {m_short}..."
        else:
            ph_txt = f"Message {self._brand_name}..."
        self._input.delete("1.0", "end")
        self._input.insert("1.0", ph_txt)
        self._input.configure(fg=FG_DIM)
        self._placeholder_active = True

    def _on_input_focus_in(self, _event: Any) -> None:
        self._clear_placeholder()

    def _on_input_focus_out(self, _event: Any) -> None:
        if self._input and not self._input.get("1.0", "end-1c").strip():
            self._update_placeholder()

    def _on_send_or_stop(self) -> None:
        if self._busy:
            if self.on_interrupt:
                try:
                    self.on_interrupt()
                except Exception:
                    pass
            return
        if not self._input:
            return
        text = "" if self._placeholder_active else self._input.get("1.0", "end-1c").strip()
        if not text:
            return
        self._input.delete("1.0", "end")
        self._placeholder_active = False
        self._input.configure(fg=FG_PRIMARY)
        if self.on_submit:
            try:
                self.on_submit(text, self._orch_enabled, self._orch_model)
            except Exception:
                pass

    def _refresh_styles(self) -> None:
        col = get_jarvis_accent_color(self._state)
        if self._badge_lbl:
            self._badge_lbl.configure(fg=col)
        if self._state_pill:
            pill_bg = GOLD_SOFT if self._state == "orchestrating" else ("#1e293b" if self._state in ("offline", "muted") else CYAN_SOFT)
            self._state_pill.configure(text=self._state.upper(), bg=pill_bg, fg=col)
        if self._send_btn and not self._busy:
            self._send_btn.configure(bg=col, fg="#061018")
        if self._input:
            self._input.configure(insertbackground=col)

    # --- Chat Transcript Rendering & In-Place Streaming ---

    def _is_near_bottom(self) -> bool:
        if not self._chat:
            return True
        try:
            _, hi = self._chat.yview()
            return hi >= 0.94
        except Exception:
            return True

    def _append_formatted_body(self, chat: tk.Text, pos: str, text: str, base_tag: str) -> None:
        parts = re.split(r"(```[\s\S]*?```)", text)
        for part in parts:
            if not part:
                continue
            if part.startswith("```") and part.endswith("```"):
                inner = re.sub(r"^```[^\n]*\n?", "", part[:-3]).strip("\n")
                chat.insert(pos, inner + "\n", "code_block")
            else:
                tokens = re.split(r"(`[^`\n]+`|\*\*[^*\n]+\*\*)", part)
                for tok in tokens:
                    if not tok:
                        continue
                    if tok.startswith("`") and tok.endswith("`") and len(tok) > 2:
                        chat.insert(pos, tok[1:-1], "code_inline")
                    elif tok.startswith("**") and tok.endswith("**") and len(tok) > 4:
                        chat.insert(pos, tok[2:-2], "bold")
                    else:
                        chat.insert(pos, tok, base_tag)

    def _handle_event(self, kind: str, data: dict[str, Any]) -> None:
        if kind == "shutdown":
            if self._root:
                self._root.quit()
                self._root.destroy()
            return
        if kind == "show":
            if self._root:
                self._root.deiconify()
                self._root.lift()
                self._visible = True
            return
        if kind == "hide":
            if self._root:
                self._root.withdraw()
                self._visible = False
            return
        if kind == "toggle_vis":
            if self._visible:
                self._handle_event("hide", {})
            else:
                self._handle_event("show", {})
            return
        if kind == "snap_monitor":
            self._apply_snap_monitor(cycle=bool(data.get("cycle", False)))
            return
        if kind == "set_state":
            self._state = str(data.get("state") or "standby").lower()
            self._refresh_styles()
            return
        if kind == "set_name":
            clean = re.sub(r"\s+", " ", str(data.get("name") or "Jarvis").strip()) or "Jarvis"
            self._assistant_name = clean
            self._brand_name = format_brand_name(clean)
            if self._root:
                self._root.title(self._brand_name)
            if self._badge_lbl:
                self._badge_lbl.configure(text=f"● {self._brand_name}")
            if self._placeholder_active and self._input:
                self._input.delete("1.0", "end")
                self._placeholder_active = False
                self._update_placeholder()
            self._render_hud_now()
            return
        if kind == "set_model":
            raw_m = str(data.get("model") or "gemini-4-hydrogen-low").strip()
            self._chat_model = raw_m
            self._model_label = short_model_label(raw_m)
            if self._model_var is not None:
                self._model_var.set(self._label_for_choice(CHAT_MODELS, raw_m))
            self._refresh_styles()
            self._render_hud_now()
            return
        if kind == "set_orch_model":
            raw_om = str(data.get("model") or "gemini-4-carbon-high").strip()
            self._orch_model = raw_om
            if self._orch_var is not None:
                self._orch_var.set(self._label_for_choice(ORCHESTRATOR_MODELS, raw_om))
            if self._placeholder_active and self._input:
                self._input.delete("1.0", "end")
                self._placeholder_active = False
                self._update_placeholder()
            return
        if kind == "set_orch":
            self._set_orch_ui(bool(data.get("enabled", False)))
            return
        if kind == "set_busy":
            self._busy = bool(data.get("busy", False))
            if self._send_btn:
                if self._busy:
                    self._send_btn.configure(text="■", bg="#ef4444", fg="#ffffff")
                else:
                    col = get_jarvis_accent_color(self._state)
                    self._send_btn.configure(text="➤", bg=col, fg="#061018")
            return

        chat = self._chat
        if not chat:
            return
        at_bottom = self._is_near_bottom()
        chat.configure(state="normal")
        try:
            if kind == "user_msg":
                src = "🎤" if data.get("source") == "voice" else "⌨"
                txt = str(data.get("text") or "").strip()
                if txt:
                    chat.insert("end", f"{src} You\n", "user_hdr")
                    chat.insert("end", txt + "\n", "user_body")

            elif kind == "sys_notice":
                txt = str(data.get("text") or "").strip()
                tag = "sys_err" if data.get("level") == "err" else "sys_warn"
                if txt:
                    chat.insert("end", f"⚠ {txt}\n", tag)

            elif kind == "stream_start":
                sid = str(data["id"])
                badge = f" · {data['badge']}" if data.get("badge") else ""
                chat.insert("end-1c", f"✦ {self._brand_name}{badge}\n\n", "agent_hdr")
                m_start = f"ms_{sid}"
                m_end = f"me_{sid}"
                chat.mark_set(m_start, "end-2c")
                chat.mark_gravity(m_start, "left")
                chat.mark_set(m_end, "end-2c")
                chat.mark_gravity(m_end, "right")
                self._stream_marks[sid] = (m_start, m_end)

            elif kind == "stream_delta":
                sid = str(data["id"])
                delta = str(data.get("delta") or "")
                marks = self._stream_marks.get(sid)
                if marks and delta:
                    _, m_end = marks
                    chat.insert(m_end, delta, "agent_body")

            elif kind == "stream_end":
                sid = str(data["id"])
                marks = self._stream_marks.pop(sid, None)
                if marks:
                    m_start, m_end = marks
                    final = data.get("final")
                    body_txt = (final if final is not None else chat.get(m_start, m_end)).strip()
                    chat.delete(m_start, m_end)
                    if body_txt:
                        self._append_formatted_body(chat, m_start, body_txt, "agent_body")
                    chat.mark_unset(m_start, m_end)

            elif kind == "orch_line":
                cid = str(data["id"])
                txt = str(data.get("text") or "").rstrip()
                st = str(data.get("status") or "work")
                tag = {
                    "plan": "orch_plan",
                    "wait": "orch_wait",
                    "work": "orch_work",
                    "done": "orch_done",
                    "err": "orch_err",
                }.get(st, "orch_work")
                if cid in self._orch_marks:
                    ms, me = self._orch_marks[cid]
                    chat.delete(ms, me)
                    chat.insert(ms, txt, tag)
                else:
                    ms = f"os_{cid}"
                    me = f"oe_{cid}"
                    chat.insert("end-1c", "\n")
                    chat.mark_set(ms, "end-2c")
                    chat.mark_gravity(ms, "left")
                    chat.mark_set(me, "end-2c")
                    chat.mark_gravity(me, "right")
                    chat.insert(ms, txt, tag)
                    self._orch_marks[cid] = (ms, me)
        finally:
            chat.configure(state="disabled")
            if at_bottom:
                chat.see("end")

    def _render_hud_now(self) -> None:
        vitals = getattr(self, "_cached_vitals", None)
        art, st_line, col = render_arc_reactor_frame(
            self._state,
            self._smooth_amp,
            self._tick_count,
            self._model_label,
            vitals=vitals,
            assistant_name=self._brand_name,
        )
        if self._ascii_lbl:
            self._ascii_lbl.configure(text=art, fg=col)
        if self._status_lbl:
            self._status_lbl.configure(text=st_line)

    # --- ~14 FPS Tick Loop ---

    def _tick(self) -> None:
        if self._stop_evt.is_set() or not self._root:
            return
        for _ in range(40):
            try:
                kind, data = self._in_q.get_nowait()
            except queue.Empty:
                break
            self._handle_event(kind, data)
            if self._stop_evt.is_set():
                return

        self._tick_count += 1
        if (time.monotonic() - self._last_amp_ts) > 0.45:
            self._target_amp = 0.0
        self._smooth_amp += (self._target_amp - self._smooth_amp) * 0.25

        vitals = None
        if self.vitals_fn and (self._tick_count % 14 == 1):
            try:
                vitals = self.vitals_fn()
                self._cached_vitals = vitals
            except Exception:
                vitals = getattr(self, "_cached_vitals", None)
        else:
            vitals = getattr(self, "_cached_vitals", None)

        art, st_line, col = render_arc_reactor_frame(
            self._state,
            self._smooth_amp,
            self._tick_count,
            self._model_label,
            vitals=vitals,
            assistant_name=self._brand_name,
        )
        if self._ascii_lbl:
            self._ascii_lbl.configure(text=art, fg=col)
        if self._status_lbl:
            self._status_lbl.configure(text=st_line)

        if not self._stop_evt.is_set():
            self._root.after(70, self._tick)
