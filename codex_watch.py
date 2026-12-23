#!/usr/bin/env python3
"""Codex token watcher.  MIT License, see LICENSE.

Follows the Codex session logs (rollout-*.jsonl in per-day folders) and serves a
small live dashboard at http://127.0.0.1:8765 showing the current task, token use,
context size, the usage limits your plan reports, burn rate and a projected time to the limit.

It meters Codex only. Other coding tools and plain ChatGPT chats are not in these logs.

Standard library only. Usage:

    python codex_watch.py                       # watch %USERPROFILE%\\.codex\\sessions
    python codex_watch.py --dir D:\\other\\sessions
    python codex_watch.py --replay rollout-....jsonl --speed 20   # replay an old log
"""

import argparse
import datetime as dt
import html
import json
import os
import threading
import time
import webbrowser
from collections import Counter, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

POLL_TOOLS = {"wait", "sleep", "write_stdin"}
# Text Codex itself injects as a "user" message (after compaction, environment info, etc.)
INJECTED_MARKERS = ("RETAINED USER INSTRUCTION", "<environment_context>", "<user_instructions>",
                    "<turn_aborted>", "# AGENTS.md instructions")


def is_injected(txt):
    t = (txt or "").lstrip()
    return t.startswith("<") or any(m in t for m in INJECTED_MARKERS)
LOCK = threading.Lock()
REPLAY = False  # in replay mode, old timestamps still count as "working"


def parse_ts(s):
    try:
        return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except Exception:
        return time.time()


def window_label(minutes):
    m = int(minutes or 0)
    if m == 10080:
        return "weekly limit"
    if m and m % 1440 == 0:
        return f"{m // 1440}-day limit"
    if m and m % 60 == 0:
        return f"{m // 60}-hour limit"
    return f"{m}-minute limit" if m else "limit"


def clean_reply(text):
    """Scheduled tasks answer in a <heartbeat> envelope; show just the message and the decision."""
    import re
    t = text or ""
    if "<heartbeat>" in t:
        msg = re.search(r"<message>(.*?)</message>", t, re.S)
        dec = re.search(r"<decision>(.*?)</decision>", t, re.S)
        label = {"DONT_NOTIFY": "scheduled check, no notification",
                 "NOTIFY": "scheduled check, notified you"}.get(dec.group(1).strip() if dec else "", "scheduled check")
        return f"[{label}] " + (msg.group(1).strip() if msg else t)
    return t


def short(text, n=240):
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[: n - 1] + "…"


def text_of(content):
    """Pull plain text out of a Codex content list."""
    if isinstance(content, str):
        return content
    out = []
    for c in content or []:
        if isinstance(c, dict) and c.get("text"):
            out.append(c["text"])
    return html.unescape("\n".join(out))


class Session:
    def __init__(self, path):
        self.path = path
        self.offset = 0
        self.partial = b""
        self.id = os.path.basename(path)
        self.cwd = ""
        self.originator = ""
        self.cli_version = ""
        self.model = ""
        self.service_tier = ""
        self.reviewer = ""
        self.started = None
        self.last_ts = None
        self.working = False
        self.turns = 0
        self.prompt = ""
        self.prompt_ts = None
        self.agent_msg = ""
        self.model_calls = 0
        self.totals = {}
        self.ctx = 0
        self.ctx_window = 0
        self.review_calls = 0
        self.review_input = 0
        self.tools = Counter()
        self.recent_tools = deque(maxlen=25)
        self.recent_actions = deque(maxlen=20)  # names of tool calls, for poll share
        self.pending_names = {}
        self.limits = None
        self.limits_ts = None
        self.history = []  # (ts, five_hour_pct, ctx_tokens, total_tokens)
        self.rec_types = Counter()
        self.source = ""
        self.kind = ""            # "", "auto-review", "sub-agent", ...
        self.scheduled_runs = 0
        # analytics
        self.effort = ""
        self.turn_list = []          # one per task (your message and the work it triggered)
        self.cat = {}                # action category -> {calls, input, cached, output, pct}
        self.pending_cat = None      # category of the action emitted before the next usage record
        self.last_cat = "Other"
        self.prev_pct = None
        self.prev_ctx = 0
        self.poll_open = {}          # call_id -> ts
        self.poll_secs = 0.0
        self.heavy = []              # biggest tool outputs
        self.compactions = []
        self.xr = {}                 # (model, tier, effort) -> {input, cached, output, calls, pct}
        self.xr_pending = {"input": 0, "cached": 0, "output": 0, "calls": 0}

    # ---------- analytics helpers ----------
    def cur_turn(self, ts=None):
        if not self.turn_list:
            self.turn_list.append(self.new_turn(ts))
        return self.turn_list[-1]

    def new_turn(self, ts):
        return {"start": ts, "end": None, "prompts": [], "calls": 0, "input": 0, "cached": 0,
                "output": 0, "pct": 0.0, "tools": Counter(), "review_calls": 0}

    def set_prompt(self, txt, ts):
        txt = (txt or "").strip()
        if not txt or is_injected(txt):
            return
        t = self.cur_turn(ts)
        if not t["prompts"] or t["prompts"][-1] != txt:
            t["prompts"].append(txt)
        self.prompt, self.prompt_ts = txt, ts

    def add_cat(self, name, **kw):
        c = self.cat.setdefault(name, {"calls": 0, "input": 0, "cached": 0, "output": 0, "pct": 0.0})
        for k, v in kw.items():
            c[k] += v

    def add_usage(self, u, review=False):
        inp, cached, out = u.get("input_tokens", 0), u.get("cached_input_tokens", 0), u.get("output_tokens", 0)
        t = self.cur_turn()
        t["calls"] += 1
        t["input"] += inp; t["cached"] += cached; t["output"] += out
        if review:
            t["review_calls"] += 1
            self.add_cat("Auto-review", calls=1, input=inp, cached=cached, output=out)
        else:
            self.last_cat = self.pending_cat or "Other"
            self.pending_cat = None
            self.add_cat(self.last_cat, calls=1, input=inp, cached=cached, output=out)
        x = self.xr_pending
        x["input"] += inp; x["cached"] += cached; x["output"] += out; x["calls"] += 1

    def on_limit_reading(self, pct, ts, window=None, plan=None):
        # A plan change can swap which window is "primary" (Plus: 5-hour; Pro Lite: weekly only).
        # Percentages from different windows can't be subtracted, so start fresh.
        if (window, plan) != getattr(self, "prev_window", (window, plan)):
            self.prev_pct = None
        self.prev_window = (window, plan)
        self.window = window
        if self.prev_pct is None:
            d = 0.0
        elif pct >= self.prev_pct:
            d = pct - self.prev_pct
        else:  # window reset
            d = pct
        self.prev_pct = pct
        if d:
            self.cur_turn(ts)["pct"] += d
            self.add_cat(self.last_cat, pct=d)
        key = (self.model or "?", self.service_tier or "default", self.effort or "default",
               window_label(window), plan or "?")
        b = self.xr.setdefault(key, {"input": 0, "cached": 0, "output": 0, "calls": 0, "pct": 0.0})
        for k, v in self.xr_pending.items():
            b[k] += v
        b["pct"] += d
        self.xr_pending = {"input": 0, "cached": 0, "output": 0, "calls": 0}

    @staticmethod
    def categorize(name, args):
        if name in POLL_TOOLS:
            return "Polling a running job"
        if "web__run" in (args or "") or name.startswith("web"):
            return "Web search"
        return "Running commands"

    # ---------- parsing ----------
    def feed(self, line):
        try:
            r = json.loads(line)
        except Exception:
            return
        ts = parse_ts(r.get("timestamp", "")) if r.get("timestamp") else None
        if ts:
            self.last_ts = ts
            if self.started is None:
                self.started = ts
        t = r.get("type")
        p = r.get("payload") or {}
        if not isinstance(p, dict):
            return
        pt = p.get("type")
        self.rec_types[f"{t}/{pt}" if pt else str(t)] += 1

        if t == "session_meta":
            self.id = p.get("id") or p.get("session_id") or self.id
            self.cwd = p.get("cwd", self.cwd)
            self.originator = p.get("originator", "")
            self.cli_version = p.get("cli_version", "")
            ts_src = p.get("thread_source") or ""
            if ts_src == "guardian_review":
                self.kind = "auto-review"
            elif ts_src and ts_src != "user":
                self.kind = ts_src.replace("_", " ")
            src = p.get("source")
            self.source = src if isinstance(src, str) else json.dumps(src)[:80] if src else ""
            if p.get("timestamp"):
                self.started = parse_ts(p["timestamp"])
        elif t == "turn_context":
            self.cwd = p.get("cwd", self.cwd)
            self.model = p.get("model", self.model) or self.model
            self.effort = p.get("effort") or self.effort
        elif t == "token_usage_record":
            self.model_calls += 1
            self.model = p.get("model", self.model) or self.model
            self.add_usage(p.get("usage") or {})
        elif t == "event_msg":
            if pt == "task_started":
                self.working = True
                self.turns += 1
                self.turn_list.append(self.new_turn(ts))
                trig = (p.get("turn_attribution") or {}).get("turn_trigger") or ""
                if trig.startswith("automation"):
                    self.turn_list[-1]["scheduled"] = True
                    self.scheduled_runs += 1
                if len(self.turn_list) > 200:
                    self.turn_list = self.turn_list[-200:]
                self.ctx_window = p.get("model_context_window") or self.ctx_window
            elif pt == "task_complete":
                self.working = False
                if self.turn_list:
                    self.turn_list[-1]["end"] = ts
                if p.get("last_agent_message"):
                    self.agent_msg = p["last_agent_message"]
            elif pt == "turn_aborted":
                self.working = False
            elif pt == "thread_settings_applied":
                s = p.get("thread_settings") or {}
                self.model = s.get("model", self.model)
                self.service_tier = s.get("service_tier") or ""
                self.reviewer = s.get("approvals_reviewer") or ""
            elif pt == "user_message" and p.get("message"):
                self.set_prompt(p["message"], ts)
            elif pt == "agent_message" and p.get("message"):
                self.agent_msg = p["message"]
            elif pt == "item_completed":
                item = p.get("item") or {}
                if item.get("type") == "UserMessage":
                    self.set_prompt(text_of(item.get("content")), ts)
                elif item.get("type") == "AgentMessage":
                    msg = text_of(item.get("content"))
                    if msg:
                        self.agent_msg = msg
            elif pt == "raw_response_completed":
                if p.get("guardian"):
                    self.review_calls += 1
                    self.review_input += (p.get("token_usage") or {}).get("input_tokens", 0)
                    self.add_usage(p.get("token_usage") or {}, review=True)
            elif pt in ("context_compacted", "compaction"):
                self.compactions.append({"ts": ts, "before": self.ctx, "after": None})
            elif pt == "token_count":
                info = p.get("info") or {}
                if info:
                    self.totals = info.get("total_token_usage") or self.totals
                    last = info.get("last_token_usage") or {}
                    self.ctx = last.get("input_tokens", self.ctx)
                    if self.prev_ctx > 50_000 and self.ctx < self.prev_ctx * 0.5:
                        if self.compactions and self.compactions[-1]["after"] is None:
                            self.compactions[-1]["after"] = self.ctx
                        else:
                            self.compactions.append({"ts": ts, "before": self.prev_ctx, "after": self.ctx})
                    self.prev_ctx = self.ctx
                    self.ctx_window = info.get("model_context_window") or self.ctx_window
                rl = p.get("rate_limits")
                if rl and rl.get("primary"):
                    self.limits, self.limits_ts = rl, ts
                    self.on_limit_reading(rl["primary"].get("used_percent", 0), ts,
                                          rl["primary"].get("window_minutes"), rl.get("plan_type"))
                    self.history.append((ts, rl["primary"].get("used_percent", 0), self.ctx,
                                         self.totals.get("total_tokens", 0),
                                         f'{rl.get("plan_type")}/{rl["primary"].get("window_minutes")}'))
                    if len(self.history) > 3000:
                        self.history = self.history[-3000:]
        elif t == "response_item":
            if pt and pt.endswith("_call") and pt != "message":
                name = p.get("name") or pt.replace("_call", "")
                args = p.get("arguments") or p.get("input") or json.dumps(p.get("action") or "")
                self.tools[name] += 1
                self.recent_actions.append(name)
                if self.pending_cat is None:
                    self.pending_cat = self.categorize(name, args)
                self.cur_turn(ts)["tools"][name] += 1
                if name in POLL_TOOLS and p.get("call_id"):
                    self.poll_open[p["call_id"]] = ts
                entry = {"ts": ts, "name": name, "args": short(args, 160), "out": ""}
                self.recent_tools.append(entry)
                if p.get("call_id"):
                    self.pending_names[p["call_id"]] = entry
            elif pt and pt.endswith("_call_output"):
                entry = self.pending_names.pop(p.get("call_id"), None)
                t0 = self.poll_open.pop(p.get("call_id"), None)
                if t0 and ts:
                    self.poll_secs += max(0.0, ts - t0)
                out = p.get("output")
                out = text_of(out) if isinstance(out, list) else out
                if isinstance(out, dict):
                    out = out.get("content") or json.dumps(out)
                if entry is not None:
                    entry["out"] = short(out, 160)
                    entry["out_chars"] = len(str(out or ""))
                    self.heavy.append({"ts": entry["ts"], "name": entry["name"], "args": entry["args"],
                                       "chars": entry["out_chars"]})
                    self.heavy = sorted(self.heavy, key=lambda h: -h["chars"])[:8]
            elif pt == "message" and p.get("role") == "user":
                txt = text_of(p.get("content"))
                if txt:
                    self.set_prompt(txt, ts)
            elif pt == "agent_message" and p.get("message"):
                self.agent_msg = p["message"] if isinstance(p["message"], str) else text_of(p["message"])
            elif pt == "message" and p.get("role") == "assistant":
                if self.pending_cat is None:
                    self.pending_cat = "Writing replies"
                txt = text_of(p.get("content"))
                if txt:
                    self.agent_msg = txt

    def read_new(self):
        try:
            size = os.path.getsize(self.path)
        except OSError:
            return
        if size < self.offset:  # file replaced
            self.__init__(self.path)
        if size == self.offset:
            return
        with open(self.path, "rb") as f:
            f.seek(self.offset)
            data = f.read()
        self.offset += len(data)
        data = self.partial + data
        lines = data.split(b"\n")
        self.partial = lines.pop()
        for ln in lines:
            if ln.strip():
                self.feed(ln.decode("utf-8", "replace"))

    # ---------- summary ----------
    def burn(self):
        """Percent of the 5-hour limit used per minute over the last 10 minutes of activity."""
        h = self.history
        if len(h) < 2:
            return None
        end = h[-1]
        start = next((x for x in h if x[0] >= end[0] - 600), h[0])
        mins = (end[0] - start[0]) / 60
        if mins < 0.5:
            return None
        return max(0.0, (end[1] - start[1]) / mins)

    def summary(self, full=False):
        tot = self.totals or {}
        inp = tot.get("input_tokens", 0)
        cached = tot.get("cached_input_tokens", 0)
        recent = list(self.recent_actions)
        poll_share = (sum(1 for n in recent if n in POLL_TOOLS) / len(recent)) if recent else 0
        d = {
            "key": self.path,
            "id": self.id,
            "file": os.path.basename(self.path),
            "cwd": self.cwd,
            "project": os.path.basename(self.cwd.replace("\\", "/").rstrip("/")) or "(unknown)",
            "started": self.started,
            "last_ts": self.last_ts,
            "working": self.working and (REPLAY or not self.last_ts or time.time() - self.last_ts < 900),
            "model": self.model,
            "total_tokens": tot.get("total_tokens", 0),
            "model_calls": self.model_calls,
            "kind": self.kind,
            "scheduled_runs": self.scheduled_runs,
        }
        if not full:
            return d
        warnings = []
        if self.ctx_window and self.ctx > 150_000:
            warnings.append(f"Context is {self.ctx/1000:.0f}K tokens. Every call now re-sends all of it; "
                            "a fresh thread with a short summary would be far cheaper.")
        if len(recent) >= 8 and poll_share >= 0.4:
            warnings.append(f"{poll_share:.0%} of the last {len(recent)} tool calls only waited on a running "
                            "command. Each one is a full model call.")
        b = self.burn()
        if b and b >= 1:
            warnings.append(f"Burning {b:.1f}% of the {window_label(getattr(self, 'window', 300))} per minute.")
        if self.reviewer == "auto_review" and self.review_calls:
            warnings.append(f"Auto-review has made {self.review_calls} extra model calls "
                            f"({self.review_input/1e6:.1f}M input tokens).")
        d.update({
            "originator": self.originator,
            "cli_version": self.cli_version,
            "service_tier": self.service_tier,
            "reviewer": self.reviewer,
            "turns": self.turns,
            "prompt": self.prompt,
            "prompt_ts": self.prompt_ts,
            "agent_msg": short(clean_reply(self.agent_msg), 600),
            "input": inp,
            "cached": cached,
            "cached_pct": (cached / inp) if inp else 0,
            "output": tot.get("output_tokens", 0),
            "reasoning": tot.get("reasoning_output_tokens", 0),
            "ctx": self.ctx,
            "ctx_window": self.ctx_window,
            "review_calls": self.review_calls,
            "review_input": self.review_input,
            "tools": dict(self.tools.most_common()),
            "poll_share": poll_share,
            "recent_tools": list(reversed(self.recent_tools)),
            "history": self.history[-600:],
            "warnings": warnings,
            "effort": self.effort,
            "source": self.source,
            "rec_types": dict(self.rec_types.most_common(12)),
            "turn_costs": [{"start": t["start"], "end": t["end"],
                            "prompt": ("[scheduled] " + short(t["prompts"][0], 140) if t.get("scheduled") and t["prompts"] else
                                       short(t["prompts"][0], 140) if t["prompts"] else
                                       "Scheduled task run" if t.get("scheduled") else "(no message logged)"),
                            "more": max(0, len(t["prompts"]) - 1), "calls": t["calls"],
                            "input": t["input"], "output": t["output"], "pct": round(t["pct"], 1),
                            "review_calls": t["review_calls"],
                            "top_tools": ", ".join(f"{k} {v}" for k, v in t["tools"].most_common(3))}
                           for t in reversed(self.turn_list[-30:])],
            "categories": sorted(({"name": k, **v} for k, v in self.cat.items()), key=lambda c: -c["input"]),
            "waste": {
                "poll_calls": self.cat.get("Polling a running job", {}).get("calls", 0),
                "poll_input": self.cat.get("Polling a running job", {}).get("input", 0),
                "poll_pct": round(self.cat.get("Polling a running job", {}).get("pct", 0), 1),
                "poll_secs": round(self.poll_secs),
                "heavy": self.heavy,
                "compactions": self.compactions[-10:],
            },
            "limit_label": window_label(getattr(self, "window", None)),
            "exchange": [{"model": k[0], "tier": k[1], "effort": k[2], "window": k[3], "plan": k[4], **v,
                          "per_pct": (v["input"] + v["output"]) / v["pct"] if v["pct"] else None,
                          "fresh_per_pct": (v["input"] - v["cached"] + v["output"]) / v["pct"] if v["pct"] else None}
                         for k, v in self.xr.items()],
        })
        return d


class Watcher:
    def __init__(self, root, days):
        self.root = root
        self.days = days
        self.want_since = None  # set by the page when a longer range is picked
        self.sessions = {}
        self.filter_by_range = True

    def candidate_files(self):
        """Every rollout log modified inside the watched window, wherever its day folder is.
        (A long-lived thread, such as a scheduled task, keeps writing to the folder of the day it started.)"""
        now = time.time()
        if now - getattr(self, "_walked", 0) > 30 or not hasattr(self, "_all"):
            found = []
            for dirpath, _dirs, names in os.walk(self.root):
                for name in names:
                    if name.endswith(".jsonl"):
                        found.append(os.path.join(dirpath, name))
            self._all, self._walked = found, now
        cutoff = now - self.days * 86400
        if self.want_since:
            cutoff = min(cutoff, self.want_since)
        out = []
        for f in self._all:
            try:
                if os.path.getmtime(f) >= cutoff:
                    out.append(f)
            except OSError:
                pass
        return out

    def scan(self):
        for f in self.candidate_files():
            if f not in self.sessions:
                with LOCK:
                    self.sessions[f] = Session(f)
        for s in list(self.sessions.values()):
            with LOCK:
                s.read_new()

    def run(self, interval=2.0):
        while True:
            try:
                self.scan()
            except Exception as e:  # keep watching whatever happens
                print("scan error:", e)
            time.sleep(interval)


class Replayer:
    """Feeds an old log in at its original pace times --speed, for testing."""

    def __init__(self, path, speed):
        self.session = Session(path)
        self.sessions = {path: self.session}
        self.path, self.speed = path, speed
        self.root = f"replay of {os.path.basename(path)} at {speed}x"
        self.filter_by_range = False

    def run(self):
        prev = None
        with open(self.path, "rb") as f:
            for raw in f:
                try:
                    ts = parse_ts(json.loads(raw).get("timestamp", ""))
                except Exception:
                    ts = prev
                if prev and ts and ts > prev:
                    time.sleep(min((ts - prev) / self.speed, 5))
                prev = ts or prev
                with LOCK:
                    self.session.feed(raw.decode("utf-8", "replace"))


def account_limits(sessions):
    """Limits are account-wide: take the newest reading from any session."""
    best = None
    for s in sessions:
        if s.limits and (best is None or s.limits_ts > best.limits_ts):
            best = s
    if not best:
        return None
    rl = best.limits
    return {
        "primary": rl.get("primary"),
        "secondary": rl.get("secondary"),
        "plan_type": rl.get("plan_type"),
        "reached": rl.get("rate_limit_reached_type"),
        "as_of": best.limits_ts,
        "burn": best.burn(),
    }


def state(src, selected, since=None, until=None):
    if since and hasattr(src, "want_since") and (src.want_since is None or since < src.want_since):
        src.want_since = since
        threading.Thread(target=src.scan, daemon=True).start()
    with LOCK:
        sess = sorted(src.sessions.values(), key=lambda s: s.last_ts or 0, reverse=True)
        sess = [s for s in sess if s.last_ts]
        if src.filter_by_range:
            if since:
                sess = [s for s in sess if s.last_ts >= since]
            if until:
                sess = [s for s in sess if (s.started or s.last_ts) <= until]
        chosen = next((s for s in sess if s.path == selected), sess[0] if sess else None)
        return {
            "root": src.root,
            "now": time.time(),
            "limits": account_limits(sess),
            "sessions": [s.summary() for s in sess[:300]],
            "current": chosen.summary(full=True) if chosen else None,
        }


PAGE = r"""<!doctype html>
<html><head><meta charset="utf-8"><title>Codex token watcher</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{--bg:#f4f5f7;--card:#fff;--fg:#1b1f24;--mut:#667085;--line:#e4e7ec;--acc:#2f6fdb;--accbg:#eaf1fd;--warn:#b54708;--warnbg:#fff4e5;--bad:#c4320a;--good:#2e7d32}
@media(prefers-color-scheme:dark){:root{--bg:#111418;--card:#1a1f25;--fg:#e6e8eb;--mut:#98a2b3;--line:#2b323b;--acc:#6aa1ff;--accbg:#1d2a3f;--warn:#fdb022;--warnbg:#2c2210;--bad:#f97066;--good:#6ccf73}}
*{box-sizing:border-box}
html,body{height:100%;margin:0}
body{font:13px/1.45 system-ui,Segoe UI,sans-serif;background:var(--bg);color:var(--fg);display:grid;grid-template-rows:auto 1fr;overflow:hidden}
header{display:flex;align-items:center;gap:18px;padding:8px 16px;background:var(--card);border-bottom:1px solid var(--line);min-height:56px}
header h1{font-size:15px;margin:0;white-space:nowrap}
.lim{display:flex;flex-direction:column;min-width:210px}
.lim .row{display:flex;gap:8px;align-items:baseline}.lim b{font-size:15px}
.bar{height:6px;background:var(--line);border-radius:3px;overflow:hidden;margin:3px 0}.bar>div{height:100%;background:var(--acc)}
.mut{color:var(--mut)}.small{font-size:11.5px}.grow{flex:1}
.app{display:grid;grid-template-columns:240px minmax(0,1fr);min-height:0}
aside{display:flex;flex-direction:column;min-height:0;background:var(--card);border-right:1px solid var(--line)}
aside .top{padding:10px 12px;border-bottom:1px solid var(--line)}
h2{font-size:11px;text-transform:uppercase;letter-spacing:.05em;color:var(--mut);margin:0 0 8px;display:flex;align-items:center;gap:8px}
select,input[type=date],button{font:inherit;color:var(--fg);background:var(--card);border:1px solid var(--line);border-radius:6px;padding:3px 6px}
button{cursor:pointer}
.custom{display:none;gap:4px;flex-direction:column;margin-top:6px}.custom.on{display:flex}
.sesslist{flex:1;overflow-y:auto;padding:6px}
.sess{padding:7px 9px;border-radius:7px;cursor:pointer;border:1px solid transparent;margin-bottom:2px}
.sess:hover{background:var(--bg)}.sess.sel{border-color:var(--acc);background:var(--accbg)}
.sess .name{font-weight:500;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.badge{display:inline-block;font-size:10px;padding:0 5px;border-radius:4px;background:var(--bg);color:var(--mut);border:1px solid var(--line);margin-left:5px;font-weight:500;vertical-align:1px}
.badge.sch{color:var(--acc);border-color:var(--acc)}
.dot{display:inline-block;width:7px;height:7px;border-radius:4px;margin-right:6px;background:var(--mut)}.dot.on{background:var(--good)}
main{display:flex;flex-direction:column;min-height:0}
.tabs{display:flex;gap:2px;padding:0 14px;background:var(--card);border-bottom:1px solid var(--line)}
.tab{padding:9px 14px;cursor:pointer;border-bottom:2px solid transparent;color:var(--mut);font-weight:500;white-space:nowrap}
.tab.on{color:var(--fg);border-bottom-color:var(--acc)}
.panel{flex:1;overflow:auto;padding:12px 14px;display:none;min-height:0}.panel.on{display:flex;flex-direction:column;gap:12px}
.card{background:var(--card);border:1px solid var(--line);border-radius:9px;padding:11px 13px}
.row2{display:grid;grid-template-columns:minmax(0,1.5fr) minmax(0,1fr);gap:12px}
.fill{flex:1;min-height:220px;display:flex;flex-direction:column}.fill .scroll{flex:1;overflow:auto;min-height:0}
.grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:9px 14px}
.grid4{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px}
.metric .v{font-size:17px;font-weight:600}.metric .k{font-size:11.5px;color:var(--mut)}
.warns{display:flex;flex-wrap:wrap;gap:6px}.warn{background:var(--warnbg);color:var(--warn);border-radius:6px;padding:4px 9px;font-size:12px}
.box{white-space:pre-wrap;overflow:auto;background:var(--bg);border-radius:7px;padding:7px 9px;margin-top:3px}
.box.p{max-height:96px}.box.r{max-height:130px}
.status{font-weight:600}.status.on{color:var(--good)}
.toggle{margin-left:auto;font-size:11.5px;text-transform:none;letter-spacing:0;display:flex;gap:5px;align-items:center;cursor:pointer;color:var(--mut)}
.toggle.on{color:var(--acc);font-weight:600}
.locked .box{outline:1px dashed var(--acc)}
table{width:100%;border-collapse:collapse;font-size:12px}
th{position:sticky;top:0;background:var(--card);z-index:1}
td,th{text-align:left;padding:4px 6px;border-bottom:1px solid var(--line);vertical-align:top}
td.n{white-space:nowrap}td{word-break:break-word}td code{word-break:break-all}
code{font-family:ui-monospace,Consolas,monospace;font-size:11.5px}
.pb{display:inline-block;width:70px;height:6px;background:var(--line);border-radius:3px;overflow:hidden;vertical-align:middle;margin-right:6px}.pb>div{height:100%;background:var(--acc)}
#chart svg{max-height:360px;width:100%}
svg text{fill:var(--mut);font-size:11px}
.empty{padding:20px;color:var(--mut)}
</style></head><body>
<header>
  <div><h1>Codex token watcher</h1><div class="small mut">Meters Codex only</div></div>
  <div id="hdrLimits" style="display:flex;gap:22px"><span class="mut small">No rate-limit reading yet.</span></div>
  <div class="grow"></div>
  <span class="small mut" id="upd"></span>
</header>
<div class="app">
<aside>
  <div class="top">
    <h2>Sessions <span class="mut" id="scount" style="text-transform:none;letter-spacing:0"></span></h2>
    <select id="range" style="width:100%">
      <option value="48h">Last 48 hours</option><option value="7d">Last 7 days</option>
      <option value="30d">Last 30 days</option><option value="custom">Custom range…</option>
    </select>
    <label class="small mut" style="display:flex;gap:5px;align-items:center;margin-top:6px">Sort
      <select id="sort" style="flex:1"><option value="active">Last active first</option><option value="started">Newest started first</option><option value="tokens">Most tokens first</option></select></label>
    <label class="small mut" style="display:flex;gap:5px;align-items:center;margin-top:6px;cursor:pointer"><input type="checkbox" id="showrev"> Show auto-review sessions</label>
    <div class="custom" id="custom">
      <label class="small mut">From <input type="date" id="from"></label>
      <label class="small mut">To <input type="date" id="to"></label>
    </div>
  </div>
  <div class="sesslist" id="sessions"><div class="empty">Waiting for logs…</div></div>
  <div class="small mut" style="padding:8px 12px;border-top:1px solid var(--line)" id="src"></div>
</aside>
<main>
  <nav class="tabs" id="tabs">
    <div class="tab" data-t="overview">Overview</div>
    <div class="tab" data-t="spend">Where tokens went &amp; waste</div>
    <div class="tab" data-t="limits">Limits &amp; chart</div>
    <div class="tab" data-t="tools">Recent tool calls</div>
  </nav>

  <section class="panel" id="p-overview">
    <div class="warns" id="warnings"></div>
    <div class="row2">
      <div class="card" id="taskcard">
        <h2>Current task <span class="toggle" id="lock" title="Stop this panel from updating so you can read it">&#9675; Lock text</span></h2>
        <div id="taskhead"></div>
        <div class="small mut" style="margin-top:7px" id="promptlbl">Your last message</div>
        <div class="box p" id="prompt"></div>
        <div class="small mut" style="margin-top:7px">Latest reply from Codex</div>
        <div class="box r" id="reply"></div>
      </div>
      <div class="card"><h2>Tokens</h2><div class="grid" id="metrics"></div><div class="small mut" style="margin-top:8px" id="toolsum"></div></div>
    </div>
    <div class="card fill"><h2>Cost per message <span class="mut" style="text-transform:none;letter-spacing:0">newest first · % = share of your usage limit (5-hour on Plus, weekly on Pro Lite)</span></h2><div class="scroll" id="turns"></div></div>
  </section>

  <section class="panel" id="p-spend">
    <div class="card"><h2>Where the tokens went</h2><div id="cats"></div></div>
    <div class="card"><h2>Waste signals</h2><div id="waste"></div></div>
  </section>

  <section class="panel" id="p-limits">
    <div class="card"><h2>Limit used and context over time</h2><div id="chart" class="mut">Not enough data yet.</div></div>
    <div class="card"><h2>Limit exchange rate</h2><div class="small" style="margin-bottom:8px;line-height:1.55">
      Each row shows how much work Codex got done for every 1% of your usage limit, split by model, service tier, reasoning effort and limit (1% of a weekly limit is a much bigger slice than 1% of a 5-hour one, so compare rows within the same limit). <b>Higher numbers are better:</b> more work for the same slice of the limit.
      <ul style="margin:6px 0;padding-left:18px">
        <li><b>Tokens per 1%</b> counts everything Codex processed: the whole conversation it re-reads on each call, plus what it writes. 458K means about 458,000 tokens went through for each 1% the meter moved. With a 300K-token conversation, that's only about 1.5 calls per 1%.</li>
        <li><b>New (uncached) tokens per 1%</b> counts only the fresh part: input the model hadn't seen before (your new message, new tool output) plus what it wrote. The rest is <i>cached</i> input, the unchanged part of the conversation that gets re-sent and is discounted. A low number here means each 1% is mostly paying for re-reading old context, not for new work. Starting a fresh thread raises it.</li>
      </ul>
      <span class="mut">Treat these as rough. The meter only reports whole percents, includes auto-review calls, and counts every Codex session on your account, so two sessions running together make both look more expensive.</span></div><div id="xr"></div></div>
  </section>

  <section class="panel" id="p-tools">
    <div class="card fill"><div class="scroll" id="tools"></div></div>
  </section>
</main>
</div>
<script>
const LS = localStorage;
const st = {sel: LS.getItem('codexSel')||'', tab: LS.getItem('codexTab')||'overview', range: LS.getItem('codexRange')||'48h',
            from: LS.getItem('codexFrom')||'', to: LS.getItem('codexTo')||'', lock:false, sort: LS.getItem('codexSort')||'active', showrev: LS.getItem('codexShowRev')==='1'};
const $ = id => document.getElementById(id);
const fmt = n => n==null ? '–' : n >= 1e6 ? (n/1e6).toFixed(1)+'M' : n >= 1e3 ? (n/1e3).toFixed(0)+'K' : String(Math.round(n||0));
const tm = s => s ? new Date(s*1000).toLocaleTimeString([], {hour:'numeric', minute:'2-digit'}) : '';
const dtm = s => s ? new Date(s*1000).toLocaleString([], {weekday:'short', month:'short', day:'numeric', hour:'numeric', minute:'2-digit'}) : '';
const until = (s, now) => { const m=Math.max(0,(s-now)/60); return m<60 ? Math.round(m)+' min' : m<1440 ? Math.floor(m/60)+' h '+Math.round(m%60)+' min' : Math.floor(m/1440)+' d '+Math.round((m%1440)/60)+' h'; };
const winLabel = w => { const m=(w&&w.window_minutes)||0; return m===10080?'Weekly limit':m%1440===0&&m?(m/1440)+'-day limit':m%60===0&&m?(m/60)+'-hour limit':'Limit'; };
const fmtEta = m => m<60 ? Math.round(m)+' min' : m<2880 ? (m/60).toFixed(1)+' h' : (m/1440).toFixed(1)+' days';
const when = s => { if(!s) return ''; const d=new Date(s*1000), n=new Date(); return d.toDateString()===n.toDateString() ? tm(s) : day(s)+' '+tm(s); };
const day = s => s ? new Date(s*1000).toLocaleDateString([], {month:'short', day:'numeric'}) : '';
const dur = s => s==null ? '' : s<90 ? Math.round(s)+' s' : s<5400 ? Math.round(s/60)+' min' : (s/3600).toFixed(1)+' h';
function el(tag, attrs, ...kids){const e=document.createElement(tag);for(const k in attrs||{}){if(k==='class')e.className=attrs[k];else if(k==='onclick')e.onclick=attrs[k];else e.setAttribute(k,attrs[k]);}for(const c of kids){if(c==null)continue;e.append(c.nodeType?c:document.createTextNode(String(c)));}return e;}
function setText(e, t){ t = t==null ? '' : String(t); if(e.textContent!==t) e.textContent=t; }
function swap(id, node){ const box=$(id), top=box.scrollTop; box.replaceChildren(node); box.scrollTop=top; }
function table(head, rows, wrap){
  wrap = wrap || [];
  const tb=el('table',{}, el('thead',{}, el('tr',{}, ...head.map(h=>el('th',{},h)))));
  const body=el('tbody'); for(const r of rows) body.append(el('tr',{}, ...r.map((v,i)=>el('td',{class:wrap.includes(i)?'':'n'}, v))));
  tb.append(body); return tb;
}
const pbar = (pct, max) => { const w=el('span',{class:'pb'}), f=el('div'); f.style.width=Math.min(100,pct/(max||100)*100)+'%'; w.append(f); return el('span',{class:'n'}, w, pct+'%'); };

/* ---------- controls ---------- */
function showTab(t){ st.tab=t; LS.setItem('codexTab',t); history.replaceState(null,'','#'+t);
  document.querySelectorAll('.tab').forEach(x=>x.classList.toggle('on',x.dataset.t===t));
  document.querySelectorAll('.panel').forEach(x=>x.classList.toggle('on',x.id==='p-'+t)); }
document.querySelectorAll('.tab').forEach(x=>x.onclick=()=>showTab(x.dataset.t));
$('range').value=st.range; $('from').value=st.from; $('to').value=st.to;
$('custom').classList.toggle('on', st.range==='custom');
$('sort').value=st.sort; $('sort').onchange=e=>{ st.sort=e.target.value; LS.setItem('codexSort',st.sort); tick(); };
$('showrev').checked=st.showrev; $('showrev').onchange=e=>{ st.showrev=e.target.checked; LS.setItem('codexShowRev',st.showrev?'1':'0'); tick(); };
$('range').onchange=e=>{ st.range=e.target.value; LS.setItem('codexRange',st.range); $('custom').classList.toggle('on',st.range==='custom'); tick(); };
$('from').onchange=e=>{ st.from=e.target.value; LS.setItem('codexFrom',st.from); tick(); };
$('to').onchange=e=>{ st.to=e.target.value; LS.setItem('codexTo',st.to); tick(); };
$('lock').onclick=()=>{ st.lock=!st.lock; $('lock').classList.toggle('on',st.lock); $('taskcard').classList.toggle('locked',st.lock);
  $('lock').textContent=(st.lock?'● Locked':'○ Lock text'); if(!st.lock) tick(); };
function rangeQS(){
  const now=Date.now()/1000;
  if(st.range==='7d') return '&since='+(now-7*86400);
  if(st.range==='30d') return '&since='+(now-30*86400);
  if(st.range==='custom'){
    const f = st.from ? new Date(st.from+'T00:00:00').getTime()/1000 : '';
    const t = st.to ? new Date(st.to+'T23:59:59').getTime()/1000 : '';
    return '&since='+f+'&until='+t;
  }
  return '&since='+(now-48*3600);
}

/* ---------- header limits ---------- */
function limitBlock(name, w, burn, now){
  if(!w) return null;
  if(w.resets_at && w.resets_at < now)
    return el('div',{class:'lim'}, el('div',{class:'row'}, el('span',{class:'mut small'},name), el('b',{},'reset')), el('div',{class:'bar'}), el('div',{class:'small mut'},'reset at '+dtm(w.resets_at)+'; no newer reading'));
  const pct=w.used_percent||0, b=el('div',{class:'bar'}), f=el('div'); f.style.width=Math.min(100,pct)+'%'; if(pct>=90) f.style.background='var(--bad)'; b.append(f);
  let extra='resets '+dtm(w.resets_at)+' (in '+until(w.resets_at, now)+')';
  if(burn!=null){
    const eta = burn>0.01 ? (100-pct)/burn : null, left=(w.resets_at-now)/60;
    extra += ' · '+burn.toFixed(1)+'%/min';
    if(eta) extra += eta >= left ? ' · resets before it fills at this pace' : ' · full in ~'+fmtEta(eta)+' at this pace';
  }
  return el('div',{class:'lim'}, el('div',{class:'row'}, el('span',{class:'mut small'},name), el('b',{},pct.toFixed(0)+'%')), b, el('div',{class:'small mut'},extra));
}
function renderLimits(L, now){
  const h=$('hdrLimits');
  if(!L){ h.replaceChildren(el('span',{class:'mut small'},'No rate-limit reading yet.')); return; }
  h.replaceChildren(...[limitBlock(winLabel(L.primary),L.primary,L.burn,now), limitBlock(winLabel(L.secondary),L.secondary,null,now),
    el('div',{class:'small mut'}, 'Plan: '+(L.plan_type||'?'), el('br'), L.reached?el('b',{style:'color:var(--bad)'},'LIMIT REACHED'):'as of '+tm(L.as_of))].filter(Boolean));
}

/* ---------- sessions ---------- */
function renderSessions(s){
  const key={active:x=>x.last_ts||0, started:x=>x.started||0, tokens:x=>x.total_tokens||0}[st.sort]||(x=>x.last_ts||0);
  const all=[...s.sessions].sort((a,b)=>key(b)-key(a)), list=st.showrev ? all : all.filter(x=>x.kind!=='auto-review' || (s.current && x.key===s.current.key));
  const hidden=all.length-list.length;
  setText($('scount'), list.length?'('+list.length+(hidden?', '+hidden+' auto-review hidden':'')+')':'');
  if(!list.length){ swap('sessions', el('div',{class:'empty'},'No sessions in this range.')); return; }
  const frag=el('div');
  for(const x of list){
    frag.append(el('div',{class:'sess'+(s.current&&x.key===s.current.key?' sel':''),title:x.cwd||'',onclick:()=>{st.sel=x.key;LS.setItem('codexSel',x.key);tick();}},
      el('div',{class:'name'}, el('span',{class:'dot'+(x.working?' on':'')}), x.project),
      el('div',{class:'small mut'}, 'Active '+when(x.last_ts)+' · '+fmt(x.total_tokens)),
      el('div',{class:'small mut'}, 'Started '+day(x.started)+' '+tm(x.started)+' · '+x.model_calls+' calls'),
      (x.kind||x.scheduled_runs)?el('div',{}, x.kind?el('span',{class:'badge',style:'margin-left:13px'},x.kind):null,
        x.scheduled_runs?el('span',{class:'badge sch',style:x.kind?'':'margin-left:13px'},'scheduled task · '+x.scheduled_runs+' runs'):null):null));
  }
  swap('sessions', frag);
}

/* ---------- overview ---------- */
function renderTask(c){
  if(st.lock) return;
  $('taskhead').replaceChildren(el('span',{class:'status'+(c.working?' on':'')}, c.working?'Working':'Idle'),
     el('span',{class:'mut'},' · '+c.project+' · '+(c.model||'?')+(c.effort?' · '+c.effort+' effort':'')+(c.service_tier?' · '+c.service_tier+' tier':'')+' · last activity '+tm(c.last_ts)));
  setText($('promptlbl'), 'Your last message'+(c.prompt_ts?' at '+tm(c.prompt_ts):''));
  setText($('prompt'), c.prompt||'(none yet)');
  setText($('reply'), c.agent_msg||'(none yet)');
}
function renderOverview(c){
  $('warnings').replaceChildren(...c.warnings.map(m=>el('div',{class:'warn'},m)));
  renderTask(c);
  const ctxPct = c.ctx_window ? ' ('+Math.round(c.ctx/c.ctx_window*100)+'% of window)' : '';
  $('metrics').replaceChildren(...[['Model calls',c.model_calls],['Input tokens',fmt(c.input)],['Cached share',Math.round(c.cached_pct*100)+'%'],
    ['Output tokens',fmt(c.output)],['Reasoning tokens',fmt(c.reasoning)],['Context now'+ctxPct,fmt(c.ctx)],
    ['Auto-review calls ('+fmt(c.review_input)+' in)',c.review_calls],['Polling share (last 20 tools)',Math.round(c.poll_share*100)+'%']]
    .map(([k,v])=>el('div',{class:'metric'},el('div',{class:'v'},v),el('div',{class:'k'},k))));
  setText($('toolsum'), 'Tool calls: '+(Object.entries(c.tools).map(([k,v])=>k+' '+v).join(' · ')||'none'));
  const tc=c.turn_costs||[], mx=Math.max(1,...tc.map(t=>t.pct));
  swap('turns', table(['Started','Your message','% of limit','Calls','Input','Took','Main tools'],
    tc.map(t=>[when(t.start), t.prompt+(t.more?'  (+'+t.more+' more)':''), pbar(t.pct,mx), t.calls, fmt(t.input), t.end?dur(t.end-t.start):'running', t.top_tools]), [1,6]));
}

/* ---------- spend & waste ---------- */
function renderSpend(c){
  const cats=c.categories||[], totIn=cats.reduce((a,x)=>a+x.input,0)||1, tot5=cats.reduce((a,x)=>a+x.pct,0)||1;
  swap('cats', table(['Action','Model calls','Input tokens','Share of input','Limit used (% points)'],
    cats.map(x=>[x.name, x.calls, fmt(x.input), Math.round(x.input/totIn*100)+'%', x.name==='Auto-review'?'(counted with other actions)':x.pct.toFixed(0)+'%'])));
  const w=c.waste||{}, cp=w.compactions||[];
  const wrap=el('div');
  wrap.append(el('div',{class:'grid4'},
    el('div',{class:'metric'},el('div',{class:'v'},w.poll_calls||0),el('div',{class:'k'},'Polling calls (just checking on a running job)')),
    el('div',{class:'metric'},el('div',{class:'v'},dur(w.poll_secs||0)),el('div',{class:'k'},'Time spent waiting in those calls')),
    el('div',{class:'metric'},el('div',{class:'v'},fmt(w.poll_input||0)),el('div',{class:'k'},'Input tokens spent polling')),
    el('div',{class:'metric'},el('div',{class:'v'},Math.round((w.poll_pct||0)/tot5*100)+'%'),el('div',{class:'k'},'Share of limit used by polling'))));
  wrap.append(el('div',{class:'small mut',style:'margin:12px 0 4px'},'Biggest tool outputs. Each stays in the conversation and is re-sent on every later call.'));
  wrap.append(table(['Time','Tool','Size','Input'], (w.heavy||[]).map(h=>[tm(h.ts), h.name, fmt(h.chars)+' chars', el('code',{},h.args)]), [3]));
  wrap.append(el('div',{class:'small mut',style:'margin:12px 0 4px'}, cp.length?'Compactions (Codex shrank the conversation)':'No compactions yet.'));
  if(cp.length) wrap.append(table(['Time','Context before','After','Saved per call'], cp.map(k=>[tm(k.ts), fmt(k.before), k.after==null?'?':fmt(k.after), k.after==null?'':fmt(k.before-k.after)])));
  swap('waste', wrap);
}

/* ---------- limits & chart ---------- */
function chart(h){
  if(!h || h.length<2) return el('span',{class:'mut'},'Not enough data yet.');
  const W=760,H=260,L=46,R=46,T=14,B=28, t0=h[0][0], t1=h[h.length-1][0], span=Math.max(60,t1-t0);
  const cmax = Math.max(...h.map(r=>r[2]), 1000);
  const x=t=>L+(t-t0)/span*(W-L-R), yp=p=>T+(1-p/100)*(H-T-B), yc=c=>T+(1-c/cmax)*(H-T-B);
  const ns='http://www.w3.org/2000/svg', svg=document.createElementNS(ns,'svg');
  svg.setAttribute('viewBox',`0 0 ${W} ${H}`); svg.style.width='100%';
  const add=(tag,a,txt)=>{const e=document.createElementNS(ns,tag);for(const k in a)e.setAttribute(k,a[k]);if(txt!=null)e.textContent=txt;svg.append(e);return e;};
  [0,50,100].forEach(v=>{add('line',{x1:L,x2:W-R,y1:yp(v),y2:yp(v),stroke:'var(--line)'});add('text',{x:L-6,y:yp(v)+4,'text-anchor':'end'},v+'%');});
  add('text',{x:W-R+6,y:yc(cmax)+4},fmt(cmax));add('text',{x:W-R+6,y:yc(0)+4},'0');
  const idleLabels=[];
  const GAP=600, brk=(i,f)=>i===0||h[i][0]-h[i-1][0]>GAP||f(i);
  for(let i=1;i<h.length;i++){ if(h[i][0]-h[i-1][0]>GAP){ const a=x(h[i-1][0]),b=x(h[i][0]);
      add('rect',{x:a,y:T,width:Math.max(0,b-a),height:H-T-B,fill:'var(--line)',opacity:.45});
      const gap=h[i][0]-h[i-1][0];
      if(b-a>40) add('text',{x:(a+b)/2,y:T+14,'text-anchor':'middle'},gap>=3600?'idle '+dur(gap):'idle');
      if(gap>=3600) idleLabels.push([a,h[i-1][0],'end'],[b,h[i][0],'start']); } }
  const planChg = i => h[i][4] && h[i-1][4] && h[i][4]!==h[i-1][4];
  for(let i=1;i<h.length;i++){ const pc=planChg(i); if(pc || h[i][1]<h[i-1][1]-5){
      add('line',{x1:x(h[i][0]),x2:x(h[i][0]),y1:T,y2:H-B,stroke:'var(--acc)','stroke-dasharray':'4 3',opacity:.7});
      const hi = h[i-1][1] > 50;
      add('text',{x:x(h[i][0])-4,y:hi?H-B-8:T+12,'text-anchor':'end'}, pc?'plan changed':'limit reset'); } }
  add('path',{d:h.map((r,i)=>(brk(i,j=>h[j][2]<h[j-1][2]*0.5)?'M':'L')+x(r[0]).toFixed(1)+' '+yc(r[2]).toFixed(1)).join(' '),fill:'none',stroke:'var(--mut)','stroke-width':1.5,opacity:.6});
  add('path',{d:h.map((r,i)=>(brk(i,j=>h[j][1]<h[j-1][1]-5||planChg(j))?'M':'L')+x(r[0]).toFixed(1)+' '+yp(r[1]).toFixed(1)).join(' '),fill:'none',stroke:'var(--acc)','stroke-width':2.5});
  add('text',{x:L,y:H-8},tm(t0)); add('text',{x:W-R,y:H-8,'text-anchor':'end'},tm(t1));
  /* times at the edges of idle stretches of an hour or more, drawn inside the shaded area */
  for(let k=0;k<idleLabels.length;k+=2){
    const [a,ta]=idleLabels[k], [b,tb]=idleLabels[k+1];
    if(b-a < 2*56+12) continue;
    add('text',{x:a+5,y:H-B-6},tm(ta)); add('text',{x:b-5,y:H-B-6,'text-anchor':'end'},tm(tb));
  }
  const wrap=el('div'); wrap.append(svg);
  wrap.append(el('div',{class:'small mut'},'Blue: usage limit used (left axis; the 5-hour limit on Plus, the weekly limit on Pro Lite). Grey: context re-sent per call (right axis, tokens). Shaded: no activity for 10+ minutes. A sudden grey drop means Codex compacted or restarted the conversation.'));
  return wrap;
}

function renderLimitsTab(c){
  swap('chart', chart(c.history));
  const xr=(c.exchange||[]).filter(e=>e.pct>0);
  swap('xr', xr.length ? table(['Plan · limit','Model','Tier','Effort','Model calls','Limit used','Tokens per 1%','New (uncached) tokens per 1%'],
    xr.map(e=>[e.plan+' · '+e.window, e.model, e.tier, e.effort, e.calls, e.pct.toFixed(0)+'%', fmt(e.per_pct), fmt(e.fresh_per_pct)])) : el('span',{class:'mut'},'Not enough limit movement yet.'));
}

/* ---------- tools ---------- */
function renderTools(c){
  if(!c.recent_tools.length){
    swap('tools', el('div',{class:'empty'}, 'No tool calls are logged in this session'+(c.source?' (source: '+c.source+')':'')+'. It may be a chat-only session, or one Codex started for a side job such as auto-review. Record types in its log: '+
      Object.entries(c.rec_types||{}).map(([k,v])=>k+' '+v).join(', ')));
    return;
  }
  swap('tools', table(['Time','Tool','Input','Result'],
    c.recent_tools.map(r=>[tm(r.ts), el('code',{},r.name), el('code',{},r.args), (r.out_chars?fmt(r.out_chars)+' chars: ':'')+(r.out||'')]), [2,3]));
}

function render(s){
  setText($('src'), 'Watching '+s.root); setText($('upd'), 'Updated '+new Date().toLocaleTimeString());
  renderLimits(s.limits, s.now); renderSessions(s);
  const c=s.current;
  if(!c){ return; }
  renderOverview(c); renderSpend(c); renderLimitsTab(c); renderTools(c);
}
async function tick(){
  try{ const r = await fetch('/api/state?sel='+encodeURIComponent(st.sel)+rangeQS()); render(await r.json()); }
  catch(e){ setText($('upd'),'Watcher not reachable'); }
}
const h0=location.hash.slice(1); if(['overview','spend','limits','tools'].includes(h0)) st.tab=h0;
showTab(st.tab); tick(); setInterval(tick, 2000);
</script></body></html>
"""


def make_handler(src):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def send(self, code, body, ctype):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            # Refuse other host names, so a website can't reach your logs through DNS rebinding.
            host = (self.headers.get("Host") or "").rsplit(":", 1)[0].lower()
            if host not in ("127.0.0.1", "localhost"):
                self.send(403, b"forbidden", "text/plain")
                return
            from urllib.parse import urlparse, parse_qs
            u = urlparse(self.path)
            if u.path == "/":
                self.send(200, PAGE.encode(), "text/html; charset=utf-8")
            elif u.path == "/api/state":
                q = parse_qs(u.query)
                num = lambda k: float(q[k][0]) if q.get(k) and q[k][0] else None
                sel = (q.get("sel") or [""])[0]
                self.send(200, json.dumps(state(src, sel, num("since"), num("until"))).encode(),
                          "application/json")
            else:
                self.send(404, b"not found", "text/plain")
    return H


def main():
    home = os.environ.get("CODEX_HOME") or os.path.join(os.path.expanduser("~"), ".codex")
    ap = argparse.ArgumentParser(description="Live dashboard for Codex token use (Codex only)")
    ap.add_argument("--dir", default=os.path.join(home, "sessions"), help="Codex sessions folder")
    ap.add_argument("--days", type=int, default=3, help="watch logs written to in the last N days (default 3)")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--replay", help="replay an old rollout .jsonl instead of watching")
    ap.add_argument("--speed", type=float, default=20, help="replay speed multiplier")
    ap.add_argument("--no-browser", action="store_true")
    a = ap.parse_args()

    if a.replay:
        global REPLAY
        REPLAY = True
        src = Replayer(a.replay, a.speed)
    else:
        if not os.path.isdir(a.dir):
            print(f"Note: {a.dir} does not exist yet. Pass --dir if your logs live elsewhere.")
        src = Watcher(a.dir, a.days)
        src.scan()
    threading.Thread(target=src.run, daemon=True).start()

    url = f"http://127.0.0.1:{a.port}/"
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), make_handler(src))
    print(f"Codex token watcher: {url}  (watching {src.root})  Ctrl+C to stop")
    if not a.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
