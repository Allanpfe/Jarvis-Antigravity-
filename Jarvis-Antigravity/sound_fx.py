"""Layered sci-fi UI sound synthesis for J.A.R.V.I.S.

Pure NumPy + sounddevice synthesis (0 external audio files, 0 extra RAM).
Includes Arc-Reactor wake shimmer, comm-link confirmation motif,
background task pulse, boot triad, and power-down sweep.
"""

from __future__ import annotations

import numpy as np
import sounddevice as sd

SR = 24000

JARVIS_MOTIF: list[tuple[float, float]] = [(587.33, 0.065), (880.00, 0.095)]  # D5 -> A5 shimmer
TASK_MOTIF: list[tuple[float, float]] = [(440.00, 0.060), (659.25, 0.095)]    # A4 -> E5 crisp chime


def _harmonic_tone(freq: float, dur: float, vol: float = 0.18, shimmer: bool = True) -> np.ndarray:
    n = max(1, int(SR * dur))
    t = np.linspace(0.0, dur, n, endpoint=False, dtype=np.float32)
    wave = np.sin(2.0 * np.pi * freq * t)
    if shimmer:
        wave = (
            wave * 0.72
            + np.sin(2.0 * np.pi * (freq * 2.0) * t) * 0.20
            + np.sin(2.0 * np.pi * (freq * 3.0) * t) * 0.08
        )
    fade_in = max(1, int(SR * 0.010))
    fade_out = max(1, int(SR * min(0.045, dur * 0.45)))
    env = np.ones(n, dtype=np.float32)
    env[:fade_in] = np.linspace(0.0, 1.0, fade_in, dtype=np.float32)
    env[-fade_out:] = np.linspace(1.0, 0.0, fade_out, dtype=np.float32)
    return wave * env * vol


def _play(audio: np.ndarray, device: int | None = None, blocking: bool = False) -> None:
    try:
        sd.play(audio.astype(np.float32), SR, device=device, blocking=blocking)
    except Exception:
        pass


def play_wake_shimmer(device: int | None = None) -> None:
    segs = [_harmonic_tone(f, d, vol=0.19, shimmer=True) for f, d in JARVIS_MOTIF]
    _play(np.concatenate(segs), device=device, blocking=True)


def play_task_complete_motif(device: int | None = None, blocking: bool = True) -> None:
    """Play subtle comm-link click-in + 2-note confirmation motif before a background report."""
    n_c = int(SR * 0.018)
    tc = np.linspace(0.0, 0.018, n_c, endpoint=False, dtype=np.float32)
    click = np.sin(2.0 * np.pi * 1950.0 * tc) * np.exp(-tc * 160.0) * 0.14
    gap = np.zeros(int(SR * 0.025), dtype=np.float32)
    segs = [click, gap] + [_harmonic_tone(f, d, vol=0.16, shimmer=True) for f, d in TASK_MOTIF]
    _play(np.concatenate(segs), device=device, blocking=blocking)


def play_dispatch_pulse(device: int | None = None) -> None:
    """Subtle low-to-high telemetry pulse when queuing a background task."""
    dur = 0.14
    n = int(SR * dur)
    t = np.linspace(0.0, dur, n, endpoint=False, dtype=np.float32)
    freqs = np.linspace(310.0, 680.0, n, dtype=np.float32)
    phase = 2.0 * np.pi * np.cumsum(freqs) / SR
    env = np.sin(np.pi * t / dur)
    audio = (np.sin(phase) * 0.75 + np.sin(phase * 2.0) * 0.25) * env * 0.14
    _play(audio, device=device, blocking=False)


def play_boot_shimmer(device: int | None = None) -> None:
    """Warm Arc-Reactor harmonic triad on startup."""
    segs = [
        _harmonic_tone(440.0, 0.07, vol=0.15),
        _harmonic_tone(554.37, 0.07, vol=0.16),
        _harmonic_tone(659.25, 0.08, vol=0.17),
        _harmonic_tone(880.0, 0.14, vol=0.18),
    ]
    _play(np.concatenate(segs), device=device, blocking=False)


def play_power_down_sweep(device: int | None = None) -> None:
    """Clean descending power-down sweep."""
    dur = 0.22
    n = int(SR * dur)
    t = np.linspace(0.0, dur, n, endpoint=False, dtype=np.float32)
    freqs = np.linspace(720.0, 220.0, n, dtype=np.float32)
    phase = 2.0 * np.pi * np.cumsum(freqs) / SR
    env = np.linspace(1.0, 0.0, n, dtype=np.float32) ** 1.4
    audio = np.sin(phase) * env * 0.16
    _play(audio, device=device, blocking=False)
