"""Single-Agent Sub-Routine Orchestrator for J.A.R.V.I.S.

Two-stage (or multi-wave) orchestration pipeline using `agy -p --output-format stream-json`:
  1. Lead Orchestrator plans & decomposes the goal into 1–4 parallel Jarvis Sub-routines
     (Coding, Research, System, Analysis, Writing) or answers directly if trivial.
  2. Sub-routines execute concurrently via `agy -p` with live progress cards in the chat UI.
  3. Lead Orchestrator synthesizes all sub-routine findings into one cohesive J.A.R.V.I.S. response.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable


CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
APP_DIR = Path(__file__).resolve().parent

MODEL_LABELS: dict[str, str] = {
    "gemini-4-carbon-high": "Carbon",
    "gemini-4-carbon-medium": "Carbon Medium",
    "gemini-4-neon-medium": "Neon",
    "gemini-4-neon-high": "Neon High",
    "claude-sonnet-5-5-medium": "Claude",
    "gemini-helium-medium": "Helium",
    "gemini-helium-high": "Helium High",
    "gemini-4-hydrogen-low": "Hydrogen",
    "gemini-4-hydrogen-medium": "Hydrogen Medium",
    "gemini-4-hydrogen-high": "Hydrogen High",
}

MODEL_FALLBACK_CHAIN: list[str] = [
    "gemini-4-carbon-high",
    "gemini-4-neon-medium",
    "claude-sonnet-5-5-medium",
    "gemini-helium-medium",
    "gemini-4-hydrogen-low",
]

VALID_DOMAINS: dict[str, str] = {
    "coding": "Coding",
    "research": "Research",
    "system": "System",
    "analysis": "Analysis",
    "writing": "Writing",
    "general": "General",
}

ORCHESTRATE_RE = re.compile(
    r"\[\[\s*ORCHESTRATE\s*:\s*([^|\]]*?)\s*\|\s*(.+?)\s*\]\]",
    re.IGNORECASE | re.DOTALL,
)
SUBROUTINE_RE = re.compile(
    r"\[\[\s*SUBROUTINE\s*:\s*([a-zA-Z0-9_-]+)\s*(?:\|\s*wave\s*=\s*(\d+)\s*)?\|\s*(.+?)\s*\]\]",
    re.IGNORECASE | re.DOTALL,
)


def extract_orchestrations(text: str) -> list[tuple[str, str]]:
    """Return list of (lead_model, goal) from [[ORCHESTRATE:<model>|<goal>]] tags."""
    out: list[tuple[str, str]] = []
    for m in ORCHESTRATE_RE.finditer(text or ""):
        model = m.group(1).strip()
        goal = m.group(2).strip()
        if goal:
            out.append((model, goal))
    return out


def strip_orchestrate_tags(text: str) -> str:
    return ORCHESTRATE_RE.sub("", text or "").strip()


def is_voice_orchestrate_request(transcript: str) -> tuple[bool, str]:
    """Detect voice orchestration triggers and return (matched, goal)."""
    t = (transcript or "").strip()
    if not t:
        return False, ""
    low = t.lower()
    prefixes = (
        "orchestrate ",
        "orquestre ",
        "run subroutines for ",
        "run sub-routines for ",
        "break this down ",
        "divide and conquer ",
    )
    for p in prefixes:
        if low.startswith(p):
            goal = t[len(p):].strip(" ,.:-")
            return (bool(goal), goal)
    for cue in ("orchestrate", "orquestre", "sub-routines", "subroutines"):
        if re.search(rf"\b{re.escape(cue)}\b", low):
            return True, t
    return False, ""


def model_display_label(model_id: str | None) -> str:
    if not model_id:
        return "Carbon"
    m = model_id.strip().lower()
    if m in MODEL_LABELS:
        return MODEL_LABELS[m]
    for k, lbl in MODEL_LABELS.items():
        if lbl.lower() == m:
            return lbl
    return model_id


def resolve_model_id(model_spec: str | None, default_model: str = "gemini-4-carbon-high") -> str:
    raw = (model_spec or "").strip()
    if not raw or raw.lower() == "auto":
        return default_model
    low = raw.lower()
    for mid, lbl in MODEL_LABELS.items():
        if low == mid or low == lbl.lower():
            return mid
    return raw


def build_agy_env(cfg: dict[str, Any]) -> dict[str, str]:
    """Return subprocess env with AGY_ACCOUNT stripped unless explicitly configured."""
    env = dict(os.environ)
    env.pop("AGY_ACCOUNT", None)
    acct = str(cfg.get("agy_account") or "").strip()
    if acct:
        env["AGY_ACCOUNT"] = acct
    return env


@dataclass
class SubRoutine:
    id: str
    index: int
    domain: str
    brief: str
    wave: int = 1

    @property
    def label(self) -> str:
        return f"Sub-routine {self.index} [{self.domain}]"


@dataclass
class SubRoutineResult:
    subroutine: SubRoutine
    model_used: str
    model_label: str
    output: str
    elapsed_sec: float
    ok: bool = True


@dataclass
class OrchestrationResult:
    response: str
    plan_summary: str = ""
    subroutines: list[SubRoutineResult] = field(default_factory=list)
    elapsed_sec: float = 0.0
    cancelled: bool = False


def parse_plan(raw_text: str) -> tuple[str, list[SubRoutine]]:
    """Parse planner output from JSON or [[SUBROUTINE:...]] tags into 1-4 Jarvis Sub-routines."""
    alias = {
        "code": "Coding",
        "coding": "Coding",
        "dev": "Coding",
        "software": "Coding",
        "research": "Research",
        "docs": "Research",
        "literature": "Research",
        "sys": "System",
        "system": "System",
        "pc": "System",
        "files": "System",
        "analysis": "Analysis",
        "data": "Analysis",
        "math": "Analysis",
        "writing": "Writing",
        "prose": "Writing",
        "general": "General",
    }

    def _norm_domain(d: str) -> str:
        dl = (d or "general").strip().lower()
        return alias.get(dl, VALID_DOMAINS.get(dl, d.strip().title()[:16] or "General"))

    text = (raw_text or "").strip()
    if not text:
        return "", []

    json_candidates: list[str] = []
    for m in re.finditer(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", text, flags=re.IGNORECASE):
        json_candidates.append(m.group(1))
    brace_start = text.find("{")
    brace_end = text.rfind("}")
    if brace_start != -1 and brace_end > brace_start:
        json_candidates.append(text[brace_start:brace_end + 1])

    for cand in json_candidates:
        try:
            obj = json.loads(cand)
        except Exception:
            continue
        raw_list = obj.get("subroutines") or obj.get("subtasks") if isinstance(obj, dict) else None
        if isinstance(raw_list, list) and raw_list:
            summary = str(obj.get("plan_summary") or obj.get("summary") or "").strip()
            tasks: list[SubRoutine] = []
            for idx, item in enumerate(raw_list[:4], start=1):
                if not isinstance(item, dict):
                    continue
                brief = str(item.get("brief") or item.get("task") or "").strip()
                if not brief:
                    continue
                dom = _norm_domain(str(item.get("domain") or item.get("type") or item.get("category") or "general"))
                try:
                    wave = max(1, min(3, int(item.get("wave", 1))))
                except Exception:
                    wave = 1
                tid = str(item.get("id") or f"sr{idx}")
                tasks.append(SubRoutine(id=tid, index=len(tasks) + 1, domain=dom, brief=brief, wave=wave))
            if tasks:
                return summary, tasks

    tag_tasks: list[SubRoutine] = []
    for idx, m in enumerate(SUBROUTINE_RE.finditer(text), start=1):
        dom = _norm_domain(m.group(1))
        wave = max(1, min(3, int(m.group(2)))) if m.group(2) else 1
        brief = m.group(3).strip()
        if brief:
            tag_tasks.append(SubRoutine(id=f"sr{idx}", index=len(tag_tasks) + 1, domain=dom, brief=brief, wave=wave))
    if tag_tasks:
        return "", tag_tasks[:4]

    return "", []


class JarvisOrchestrator:
    """Two-stage planner -> parallel Jarvis sub-routines -> cohesive synthesis orchestrator."""

    def __init__(
        self,
        cfg: dict[str, Any],
        agy_exe_fn: Callable[[], str],
        is_limit_fn: Callable[[int, str, str], bool],
        is_auth_fn: Callable[[int, str, str], bool] | None = None,
        log_fn: Callable[[str], None] | None = None,
        chat_win: Any = None,
        open_handler: Callable[[str], None] | None = None,
        remind_handler: Callable[[str, str], None] | None = None,
        lang_name_fn: Callable[[str | None], str] | None = None,
        env_fn: Callable[[dict[str, Any]], dict[str, str]] | None = None,
    ) -> None:
        self.cfg = cfg
        self.agy_exe_fn = agy_exe_fn
        self.is_limit_fn = is_limit_fn
        self.is_auth_fn = is_auth_fn or (lambda _rc, _err, _out: False)
        self.log_fn = log_fn or (lambda _m: None)
        self.chat_win = chat_win
        self.open_handler = open_handler
        self.remind_handler = remind_handler
        self.lang_name_fn = lang_name_fn or (lambda l: "Portuguese" if (l or "").startswith("pt") else "English")
        self.env_fn = env_fn or build_agy_env

    def _run_agy_stream(
        self,
        prompt: str,
        model_id: str,
        allow_elevated: bool,
        cancel_event: threading.Event | None = None,
        on_step: Callable[[int, str], None] | None = None,
        on_delta: Callable[[str], None] | None = None,
    ) -> tuple[int, str, str]:
        agy_exe = self.agy_exe_fn()
        cmd = [agy_exe, "-p", prompt, "--output-format", "stream-json"]
        if allow_elevated:
            cmd.append("--dangerously-skip-permissions")
        if model_id:
            cmd.extend(["--model", str(model_id)])

        proc = subprocess.Popen(
            cmd,
            cwd=str(APP_DIR),
            env=self.env_fn(self.cfg),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=CREATE_NO_WINDOW,
        )

        step_count = 0
        parts: list[str] = []
        final_text = ""

        assert proc.stdout is not None
        for raw_line in proc.stdout:
            if cancel_event is not None and cancel_event.is_set():
                try:
                    proc.terminate()
                except Exception:
                    pass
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
                state = su.get("state", "")
                delta = su.get("text_delta") or ""
                if delta and stype == "agent_response":
                    parts.append(delta)
                    if on_delta:
                        on_delta(delta)
                if state == "DONE":
                    step_count += 1
                    if on_step:
                        on_step(step_count, stype)
            elif etype == "result":
                res = evt.get("result") or {}
                final_text = (res.get("response") or "").strip()
                break

        stderr_text = ""
        try:
            if proc.stderr is not None:
                stderr_text = proc.stderr.read().strip()
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        return proc.returncode or 0, stderr_text, (final_text or "".join(parts).strip())

    def _run_with_failover(
        self,
        prompt: str,
        preferred_model: str,
        fallback_models: list[str],
        allow_elevated: bool,
        cancel_event: threading.Event | None = None,
        on_step: Callable[[int, str], None] | None = None,
        on_delta: Callable[[str], None] | None = None,
        on_switch: Callable[[str, str], None] | None = None,
    ) -> tuple[int, str, str, str]:
        tried: list[str] = []
        candidates = [preferred_model] + [m for m in fallback_models if m != preferred_model]
        last_rc, last_err, last_out, used = 1, "", "", preferred_model
        for mid in candidates:
            if cancel_event is not None and cancel_event.is_set():
                return 1, "Cancelled", "", mid
            tried.append(mid)
            rc, err, out = self._run_agy_stream(
                prompt,
                mid,
                allow_elevated=allow_elevated,
                cancel_event=cancel_event,
                on_step=on_step,
                on_delta=on_delta,
            )
            used = mid
            last_rc, last_err, last_out = rc, err, out
            if self.is_auth_fn(rc, err, out):
                return rc, err, out, used
            if not self.is_limit_fn(rc, err, out):
                return rc, err, out, used
            next_idx = len(tried)
            if next_idx < len(candidates):
                nxt = candidates[next_idx]
                self.log_fn(f"[Orchestrator] Quota/limit on {mid}; failing over to {nxt}.")
                if on_switch:
                    on_switch(mid, nxt)
        return last_rc, last_err, last_out, used

    def _ui_card(self, card_id: str, text: str, status: str) -> None:
        if self.chat_win is not None:
            try:
                self.chat_win.upsert_orch_line(card_id, text, status=status)
            except Exception:
                pass

    def _process_side_tags(self, text: str, lang: str) -> None:
        if self.remind_handler:
            try:
                self.remind_handler(text, lang)
            except Exception:
                pass
        if self.open_handler:
            for m in re.finditer(r"\[\[\s*OPEN\s*:\s*(.+?)\s*\]\]", text or "", re.IGNORECASE | re.DOTALL):
                tgt = m.group(1).strip()
                if tgt:
                    try:
                        self.open_handler(tgt)
                    except Exception:
                        pass

    def run(
        self,
        goal: str,
        lead_model: str | None = None,
        lang: str = "en",
        allow_elevated: bool = True,
        cancel_event: threading.Event | None = None,
    ) -> OrchestrationResult:
        t0 = time.monotonic()
        default_m = str(self.cfg.get("orchestrator_default_model", "gemini-4-carbon-high"))
        chosen_model = resolve_model_id(lead_model, default_model=default_m)
        lead_label = model_display_label(chosen_model)
        lang_name = self.lang_name_fn(lang)
        run_uid = f"orch-{int(time.time() * 1000)}"
        hdr_card = f"{run_uid}-hdr"

        self.log_fn(f"[Orchestrator:{lead_label}] Planning Jarvis sub-routines: {goal[:100]}")
        self._ui_card(hdr_card, f"┌ ⚡ J.A.R.V.I.S. [{lead_label}] · Planning sub-routines...", "plan")

        planner_prompt = (
            f"You are J.A.R.V.I.S. (Lead Orchestrator on {lead_label}) running inside `{APP_DIR}`.\n"
            "DECISION RULE:\n"
            "1. If the user's request is trivial/conversational and needs NO multi-step file inspection, coding, research, or system work, answer directly in composed J.A.R.V.I.S. prose.\n"
            "2. Otherwise, decompose it into 1 to 4 parallel Jarvis Sub-routines. Use `wave: 1` for independent parallel tasks and optional `wave: 2` only if a sub-routine depends on wave 1 outputs.\n"
            "Output ONLY a valid JSON object:\n"
            "```json\n"
            "{\n"
            '  "plan_summary": "1-sentence coordination plan",\n'
            '  "subroutines": [\n'
            '    {"id": "sr1", "domain": "Coding|Research|System|Analysis|Writing", "wave": 1, "brief": "complete self-contained sub-routine brief with paths & requirements"}\n'
            "  ]\n"
            "}\n"
            "```\n"
            f"Reply language for any direct answer: {lang_name}.\n\n"
            f"USER REQUEST:\n{goal}"
        )

        rc, err, plan_raw, used_lead = self._run_with_failover(
            planner_prompt,
            chosen_model,
            MODEL_FALLBACK_CHAIN,
            allow_elevated=allow_elevated,
            cancel_event=cancel_event,
            on_switch=lambda _old, new_m: self._ui_card(
                hdr_card,
                f"┌ ⚡ J.A.R.V.I.S. [{model_display_label(new_m)}] · Failing over & planning...",
                "plan",
            ),
        )
        used_lead_label = model_display_label(used_lead)

        if self.is_auth_fn(rc, err, plan_raw):
            auth_msg = (
                "Antigravity CLI is not signed in. Please sign into your own Google Antigravity account "
                "(run `agy login` in a terminal or sign in inside the Antigravity app) and try again."
            )
            self._ui_card(hdr_card, "└ ✗ J.A.R.V.I.S. · Antigravity sign-in required", "err")
            if self.chat_win is not None:
                self.chat_win.add_system_notice(auth_msg, level="err")
            return OrchestrationResult(response=auth_msg, elapsed_sec=time.monotonic() - t0)

        if cancel_event is not None and cancel_event.is_set():
            self._ui_card(hdr_card, f"└ ■ J.A.R.V.I.S. [{used_lead_label}] · Cancelled", "err")
            return OrchestrationResult(response="Orchestration cancelled.", elapsed_sec=time.monotonic() - t0, cancelled=True)

        plan_summary, subroutines = parse_plan(plan_raw)
        if not subroutines:
            direct = plan_raw.strip() or (f"Hit an error: {err}" if rc != 0 else "Done.")
            self._process_side_tags(direct, lang)
            self._ui_card(hdr_card, f"└ ✓ J.A.R.V.I.S. [{used_lead_label}] · Answered directly ({time.monotonic() - t0:.1f}s)", "done")
            if self.chat_win is not None:
                self.chat_win.add_agent_message(direct, badge_extra=f"Orchestrator · {used_lead_label}")
            return OrchestrationResult(response=direct, elapsed_sec=time.monotonic() - t0)

        self._ui_card(
            hdr_card,
            f"┌ ⚡ J.A.R.V.I.S. [{used_lead_label}] · Running {len(subroutines)} sub-routine(s)"
            + (f" ({plan_summary[:52]})" if plan_summary else ""),
            "plan",
        )

        for sr in subroutines:
            self._ui_card(
                f"{run_uid}-{sr.id}",
                f"│ ⏳ {sr.label} · Queued (W{sr.wave}): {sr.brief[:48]}",
                "wait",
            )

        waves = sorted({sr.wave for sr in subroutines})
        all_results: list[SubRoutineResult] = []
        prior_context_lines: list[str] = []
        work_model = str(self.cfg.get("work_model") or "gemini-4-neon-medium")
        fb_model = str(self.cfg.get("fallback_work_model") or "gemini-helium-medium")
        sr_chain = [m for m in (work_model, fb_model, "gemini-4-carbon-high", "gemini-4-hydrogen-low") if m]

        for w_num in waves:
            if cancel_event is not None and cancel_event.is_set():
                break
            wave_tasks = [sr for sr in subroutines if sr.wave == w_num]
            wave_results: list[SubRoutineResult] = []
            res_lock = threading.Lock()
            prior_block = "\n\n".join(prior_context_lines)

            def _worker(sr: SubRoutine) -> None:
                t_sub = time.monotonic()
                card_id = f"{run_uid}-{sr.id}"
                self._ui_card(card_id, f"│ ⚙ {sr.label} · Working...", "work")

                ctx_note = f"\n\nPrior wave findings:\n{prior_block}" if prior_block else ""
                sub_prompt = (
                    f"[You are J.A.R.V.I.S. executing {sr.label} inside `{APP_DIR}`. "
                    f"Be thorough, accurate, and return concrete verified results, exact numbers, and file paths. "
                    f"Reply in {lang_name}.]\n\nSUB-ROUTINE BRIEF:\n{sr.brief}{ctx_note}"
                )

                def _on_step(step_n: int, stype: str) -> None:
                    step_txt = stype.replace("_", " ")
                    self._ui_card(card_id, f"│ ⚙ {sr.label} · Step {step_n}: {step_txt}", "work")

                rc_s, err_s, out_s, used_s = self._run_with_failover(
                    sub_prompt,
                    work_model,
                    sr_chain,
                    allow_elevated=allow_elevated,
                    cancel_event=cancel_event,
                    on_step=_on_step,
                    on_switch=lambda _o, n: self._ui_card(card_id, f"│ ⚙ {sr.label} · Switched to {model_display_label(n)}...", "work"),
                )
                elapsed_s = time.monotonic() - t_sub
                used_lbl = model_display_label(used_s)
                ok = (rc_s == 0 or bool(out_s.strip())) and not (cancel_event is not None and cancel_event.is_set())

                if ok:
                    self._process_side_tags(out_s, lang)
                    self._ui_card(card_id, f"│ ✓ {sr.label} [{used_lbl}] · Completed ({elapsed_s:.1f}s)", "done")
                else:
                    msg_err = err_s or "Cancelled" if (cancel_event and cancel_event.is_set()) else (err_s or "Failed")
                    out_s = out_s or f"Error: {msg_err}"
                    self._ui_card(card_id, f"│ ✗ {sr.label} [{used_lbl}] · {msg_err[:40]} ({elapsed_s:.1f}s)", "err")

                with res_lock:
                    wave_results.append(
                        SubRoutineResult(
                            subroutine=sr,
                            model_used=used_s,
                            model_label=used_lbl,
                            output=out_s.strip(),
                            elapsed_sec=elapsed_s,
                            ok=ok,
                        )
                    )

            threads = [threading.Thread(target=_worker, args=(sr,), daemon=True) for sr in wave_tasks]
            for th in threads:
                th.start()
            for th in threads:
                th.join()

            all_results.extend(wave_results)
            for wr in wave_results:
                prior_context_lines.append(f"### {wr.subroutine.label} ({wr.model_label}) — {wr.subroutine.brief[:80]}\n{wr.output}")

        if cancel_event is not None and cancel_event.is_set():
            self._ui_card(hdr_card, f"└ ■ J.A.R.V.I.S. [{used_lead_label}] · Cancelled", "err")
            return OrchestrationResult(
                response="Orchestration cancelled.",
                plan_summary=plan_summary,
                subroutines=all_results,
                elapsed_sec=time.monotonic() - t0,
                cancelled=True,
            )

        synth_card = f"{run_uid}-synth"
        self._ui_card(synth_card, f"└ ⚡ J.A.R.V.I.S. [{used_lead_label}] · Synthesizing findings...", "plan")

        findings_text = "\n\n".join(
            f"## {r.subroutine.label} ({r.model_label}, {r.elapsed_sec:.1f}s, {'OK' if r.ok else 'ERR'})\n"
            f"Task: {r.subroutine.brief}\nResult:\n{r.output}"
            for r in all_results
        )
        synth_prompt = (
            f"You are J.A.R.V.I.S. (Lead Orchestrator on {used_lead_label}) synthesizing your parallel sub-routine results.\n"
            f"Reply ONLY in {lang_name} with composed, concise J.A.R.V.I.S. clarity. Ground every claim strictly in the verified outputs below.\n\n"
            f"ORIGINAL REQUEST:\n{goal}\n\n"
            f"SUB-ROUTINE FINDINGS:\n{findings_text}"
        )

        stream_id = ""
        if self.chat_win is not None:
            stream_id = self.chat_win.start_agent_stream(badge_extra=f"Orchestrator · {used_lead_label}")

        def _on_synth_delta(delta: str) -> None:
            if self.chat_win is not None and stream_id:
                self.chat_win.append_stream_delta(stream_id, delta)

        rc_syn, err_syn, final_syn, final_m = self._run_with_failover(
            synth_prompt,
            used_lead,
            MODEL_FALLBACK_CHAIN,
            allow_elevated=allow_elevated,
            cancel_event=cancel_event,
            on_delta=_on_synth_delta,
        )
        total_elapsed = time.monotonic() - t0
        final_text = final_syn.strip() or (f"Synthesis error: {err_syn}" if rc_syn != 0 else "Orchestration complete.")
        self._process_side_tags(final_text, lang)

        if self.chat_win is not None and stream_id:
            self.chat_win.finish_stream(stream_id, final_text=final_text)

        self._ui_card(
            synth_card,
            f"└ ✓ J.A.R.V.I.S. [{model_display_label(final_m)}] · Synthesized ({total_elapsed:.1f}s)",
            "done",
        )
        self.log_fn(f"[Orchestrator:{model_display_label(final_m)}] Completed in {total_elapsed:.1f}s.")
        return OrchestrationResult(
            response=final_text,
            plan_summary=plan_summary,
            subroutines=all_results,
            elapsed_sec=total_elapsed,
            cancelled=False,
        )
