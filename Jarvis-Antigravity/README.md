# J.A.R.V.I.S. for Antigravity

**Voice + Clap-Activated Desktop AI Assistant with a Live ASCII Arc-Reactor HUD & Multi-Subroutine Orchestration**, powered by **your own Google Antigravity (`agy`) account**.  
Hands-free wake-word & double-clap activation, live EN/PT voice commands, screen vision, PC controls, and parallel multi-agent sub-routines — all in a portable Windows package.

```text
             ─  • ─  ─ ◈
         ◈ ─  ╭─·─▽─·─╮  ─ ─ •
      ··    ·╱◦ ╱   ╲ ·╲· ·    ·
    │•   ·· │  ╱  △  ╲  │  ◦    ◈
 [· │    ◦ ⟨ ─┤   ◉   ├─ ⟩  ·    │ ·]
     ◈    · │  ╲  ▽  ╱  │  ··   •│
      ·    · ╲ ◦╲   ╱  ╱ ◦    ··
        • ─ ─ ╰─·─△─·─╯   ─ ◈
           ▁▁▁▁▁▁▁▁▂▂▂▂▁▁▁▁
[ J.A.R.V.I.S. // HYDROGEN ] · SPEAKING · ▄▃▂▁  · CPU 18% RAM 42%
```

> **Account Privacy:** J.A.R.V.I.S. runs strictly on **your own locally signed-in Google Antigravity account**. No personal tokens, memories, or account configs are bundled.

---

## Prerequisites

- **Windows 10 / 11**
- **Google Antigravity** installed and signed into **your own account** with the `agy` CLI enabled (`agy login` or sign in via the Antigravity desktop app)
- **Python 3.11** (64-bit, with *"Add Python to PATH"* enabled — `Install-Jarvis.bat` guides setup automatically)

---

## Quick Start (3 Steps)

1. **Download & Extract:** Click **`Code ▾` → `Download ZIP`** on GitHub and extract the folder anywhere (e.g. `Documents\Jarvis-Antigravity`).
2. **Install:** Double-click **`Install-Jarvis.bat`** — creates `.venv`, installs audio & wake-word packages, verifies your Antigravity login, checks/compiles `JarvisClapSentinel.exe`, optionally downloads the offline Kokoro British voice, and offers Desktop shortcuts.
3. **Launch:** Double-click **`Start-Jarvis-With-Clap.bat`** (starts both the Double-Clap Sentinel and J.A.R.V.I.S. + the Second-Screen ASCII Chat HUD) — or **`Start-Jarvis.bat`** for voice/chat without clap detection.

---

## Controls & Voice Commands

| Feature | How to Trigger (EN / PT / Hotkey) |
|---|---|
| **Wake J.A.R.V.I.S.** | Double-clap 👏👏, say `"Hey Jarvis"` (or your custom name), or press **`Ctrl+Alt+Space`** |
| **Toggle ASCII Chat HUD** | Press **`Ctrl+Alt+C`** or say `"open chat"` / `"close chat"` |
| **Rename via Voice** | `"Change your name to Friday"` / `"Mude seu nome para Sexta-Feira"` |
| **Switch Model via Voice** | `"Change your model to Carbon"` / `"Switch to Neon"` / `"Use Helium"` / `"Use Claude"` / `"Mude seu modelo para Carbon"` |
| **Multi-Subroutine Orchestrator** | Toggle **`⚡ Orchestrate`** in the chat header (pick lead model) or type `/orch <goal>` |
| **Screen Vision & PC Controls** | `"Look at my screen..."`, `"Open <file/app>"`, `"Remind me in 20 minutes to..."`, `"Lock my PC"`, `"Pause music"`, `"Go rest"` / `"Shut yourself down"` |

---

## Key Capabilities

- **Live Model & Name Hot-Swapping:** Switch between `Hydrogen`, `Helium`, `Neon`, `Carbon`, and `Claude` (or rename the assistant live in English or Portuguese) via voice, chat, or dropdown — updates `config.json`, wake phrases, tray tooltip, and HUD immediately.
- **Parallel Sub-Routine Orchestration:** Complex prompts in **`⚡ Orchestrate`** mode decompose into 1–4 parallel sub-routines (`Coding`, `Research`, `System`, `Analysis`, `Writing`) with live progress cards inline.
- **Background Deep-Work Tasks:** Heavy multi-step requests run asynchronously while you keep chatting; J.A.R.V.I.S. announces results on completion.
- **HUD Window Controls:** `[Pin]` keeps the HUD on top, `[🔊/🔇]` toggles spoken replies for typed chat, and `[⇄ Screen]` cycles between monitors.
- **Clipboard & Undoable File Tools:** Copy text or an Explorer file (`Ctrl+C`) and ask *"summarize this"*; file moves via `jarvis_tools.py` support *"Undo that file move"*.

---

## Optional Offline British Voice (Kokoro)

Out of the box, J.A.R.V.I.S. uses Microsoft Edge Neural voices (`en-GB-RyanNeural` / `pt-BR-AntonioNeural`).  
For 100% offline local British synthesis (`bm_george` / `pm_santa`), run:

```powershell
.\download-kokoro.ps1
```

J.A.R.V.I.S. detects `models\kokoro\` automatically on next launch.
