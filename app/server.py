"""Local dashboard for AutoSwarm: quotas, API spend and delegation history.

Read-only: it never writes to agent data, only to its own data/ directory.
"""
import argparse
import copy
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

try:  # AutoSwarm is optional: without it the delegation history is simply empty.
    from autoswarm import engine as swarm_engine
    from autoswarm.records import Records
except ImportError:
    swarm_engine = Records = None

HOME = Path.home()
ROOT = Path(__file__).resolve().parent
DATA = ROOT.parent / "data"
CONFIG_FILE = ROOT.parent / "config.json"
LOCAL = Path(os.environ.get("LOCALAPPDATA", HOME / "AppData/Local"))
# Claude Desktop is an MSIX app: part of what its child processes write under
# AppData is redirected into the package's LocalCache, so read both views.
CLAUDE_PACKAGE = next(iter(sorted((LOCAL / "Packages").glob("Claude_*"))), None) if (LOCAL / "Packages").exists() else None
AUTOSWARM_HOMES = [Path(os.environ.get("AUTOSWARM_HOME", LOCAL / "autoswarm"))]
if CLAUDE_PACKAGE:
    AUTOSWARM_HOMES.append(CLAUDE_PACKAGE / "LocalCache" / "Local" / "autoswarm")
CODEX_SESSIONS = HOME / ".codex" / "sessions"
CLAUDE_PROJECTS = HOME / ".claude" / "projects"
CLAUDE_ACCOUNT = HOME / ".claude.json"
APPDATA = Path(os.environ.get("APPDATA", HOME / "AppData/Roaming"))


_wide = {"files": [], "at": 0.0, "running": False}
_SKIP_DIRS = {"node_modules", ".git", "Cache", "Code Cache", "GPUCache", "DawnCache", "Crashpad", "Service Worker", "IndexedDB", "blob_storage"}


def wide_search(limit=25.0, depth=6):
    """Slow fallback: walk AppData looking for the file by name. Bounded in time and depth."""
    roots = [LOCAL, APPDATA] + ([CLAUDE_PACKAGE] if CLAUDE_PACKAGE else [])
    deadline, found = time.time() + limit, []
    for root in roots:
        if not root.is_dir():
            continue
        base = len(root.parts)
        for dirpath, dirs, files in os.walk(root):
            if time.time() > deadline:
                return found
            if len(Path(dirpath).parts) - base >= depth:
                dirs[:] = []
            dirs[:] = [d for d in dirs if d not in _SKIP_DIRS]
            if "plan-usage-history.json" in files:
                found.append(Path(dirpath) / "plan-usage-history.json")
    return found


def _wide_worker():
    try:
        _wide["files"] = wide_search()
    finally:
        _wide["at"], _wide["running"] = time.time(), False


def desktop_history_files():
    """Every plan-usage-history.json Claude Desktop might have written, on any install flavour.

    Store/MSIX installs redirect AppData into the package's LocalCache, other installs write to
    Local/Roaming directly, and the folder layout has changed between app versions, so look in all
    of them (a few levels deep) instead of one hard-coded path. config.json "claude_desktop_data"
    adds extra folders.
    """
    roots = [LOCAL / "Claude-Data", APPDATA / "Claude", LOCAL / "Claude"]
    if CLAUDE_PACKAGE:
        for sub in ("Local/Claude-Data", "Roaming/Claude", "Local/Claude"):
            roots.append(CLAUDE_PACKAGE / "LocalCache" / sub)
    for extra in (read_json(CONFIG_FILE) or {}).get("claude_desktop_data") or []:
        roots.append(Path(os.path.expanduser(extra)))
    found = []
    for root in roots:
        try:
            if root.is_dir():
                found += [f for pattern in ("plan-usage-history.json", "*/plan-usage-history.json", "*/*/plan-usage-history.json")
                          for f in root.glob(pattern)]
        except OSError:
            pass
    if not found:   # nothing at the usual places: search AppData in the background, retried every 10 minutes
        if not _wide["running"] and time.time() - _wide["at"] > 600:
            _wide["running"] = True
            threading.Thread(target=_wide_worker, daemon=True).start()
        found = list(_wide["files"])
    return roots, list(dict.fromkeys(found))


def desktop_samples():
    """(samples, file) from the Desktop history file with the newest sample; ([], None) when there is none."""
    best, best_file = [], None
    for f in desktop_history_files()[1]:
        samples = (read_json(f) or {}).get("samples") or []
        if samples and (not best or max(x.get("t", 0) for x in samples) > max(x.get("t", 0) for x in best)):
            best, best_file = samples, f
    return best, best_file


CLAUDE_STATUS = DATA / "claude-status.json"
CLAUDE_WINDOW_DAYS = 7


def opencode_dbs():
    """OpenCode databases to read API spend from: config.json "opencode_dbs" or the default location."""
    config = read_json(CONFIG_FILE) or {}
    entries = config.get("opencode_dbs") or [{"label": "OpenCode", "path": str(HOME / ".local/share/opencode/opencode.db")}]
    return [(e.get("label") or "OpenCode", Path(os.path.expanduser(e["path"]))) for e in entries if e.get("path")]


def opencode_flavor(con):
    """OpenCode v2 keeps messages in session_message, v1 in message."""
    tables = {row[0] for row in con.execute("select name from sqlite_master where type='table'")}
    return "v2" if "session_message" in tables else "v1" if "message" in tables else None


def local_day(ts):
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d")


def iso_to_ts(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def read_json(path):
    try:
        return json.loads(path.read_text("utf-8"))
    except Exception:
        return None


# ── Codex ────────────────────────────────────────────────────────────────

_codex_cache = {}


def gain(events, start, end, idx=1):
    """How much a cumulative counter grew between start and end (unix seconds).

    events: [(ts, cumulative_a, cumulative_b, ...)] sorted by ts; idx picks which counter. None when unknown."""
    if not events:
        return None
    base = last = 0
    for ev in events:
        if ev[0] <= start:
            base = ev[idx]
        if ev[0] <= end + 3:       # a few seconds of slack: the log is flushed just after the call returns
            last = ev[idx]
        else:
            break
    return max(0, last - base)


def counter_days(events, idx=1):
    """Per local day increase of a cumulative counter."""
    out, prev = {}, 0
    for ev in events or []:
        cur = ev[idx]
        step = cur - prev if cur >= prev else cur      # a drop means the counter restarted
        prev = cur
        if step > 0:
            day = local_day(ev[0])
            out[day] = out.get(day, 0) + step
    return out


def parse_codex_file(path, info=None, offset=0):
    """Read a Codex session file from `offset` on, adding to `info` (a fresh one when None). Returns (info, new offset).
    Session files grow to hundreds of MB, so a growing file is only read from where the last read stopped."""
    if info is None:
        info = {"id": None, "cwd": None, "originator": None, "tokens": None, "rate": None, "rate_ts": 0, "events": [], "model": None, "effort": None}
        offset = 0
    with open(path, "rb") as fh:
        fh.seek(offset)
        while True:
            raw = fh.readline()
            if not raw or not raw.endswith(b"\n"):      # end of file, or a line still being written: pick it up next time
                break
            offset += len(raw)
            if b'"turn_context"' in raw:
                try:
                    p = json.loads(raw).get("payload") or {}
                    cm = ((p.get("collaboration_mode") or {}).get("settings") or {}) if isinstance(p.get("collaboration_mode"), dict) else {}
                    info["model"] = p.get("model") or cm.get("model") or info["model"]
                    info["effort"] = p.get("effort") or p.get("reasoning_effort") or cm.get("reasoning_effort") or info["effort"]
                except Exception:
                    pass
                continue
            if b'"session_meta"' in raw and info["id"] is None:
                try:
                    p = json.loads(raw)["payload"]
                    info.update(id=p.get("id"), cwd=p.get("cwd"), originator=p.get("originator"))
                except Exception:
                    pass
            elif b'"token_count"' in raw:
                try:
                    row = json.loads(raw)
                    p = row["payload"]
                except Exception:
                    continue
                usage = (p.get("info") or {}).get("total_token_usage")
                if usage:
                    info["tokens"] = usage
                    ts, total = iso_to_ts(row.get("timestamp")), usage.get("total_tokens")
                    if ts and isinstance(total, (int, float)) and (not info["events"] or info["events"][-1][1] != total):
                        info["events"].append((ts, int(total)))
                rl = p.get("rate_limits")
                # Codex also logs other limit families (e.g. "premium") with empty windows; keep the real ones.
                if rl and (rl.get("primary") or rl.get("secondary")):
                    info["rate"] = rl
                    info["rate_ts"] = iso_to_ts(row.get("timestamp")) or 0
    return info, offset


def codex_snapshot():
    sessions, latest, live = {}, None, set()
    if CODEX_SESSIONS.exists():
        cutoff = time.time() - 30 * 86400
        for path in CODEX_SESSIONS.rglob("*.jsonl"):
            try:
                st = path.stat()
            except OSError:
                continue
            if st.st_mtime < cutoff:
                continue
            live.add(path)
            key = (st.st_mtime, st.st_size)
            cached = _codex_cache.get(path)
            if not cached or cached[0] != key:
                prev = cached[1] if cached and st.st_size >= cached[2] else None     # grew: continue; shrank or new: start over
                info, off = parse_codex_file(path, prev, cached[2] if prev else 0)
                cached = (key, info, off)
                _codex_cache[path] = cached
            info = cached[1]
            if info["id"]:
                sessions[info["id"]] = {**info, "path": path}
            if info["rate"] and (latest is None or info["rate_ts"] > latest["rate_ts"]):
                latest = info
    for gone in [k for k in _codex_cache if k not in live]:      # files that aged out of the window must not stay in memory
        _codex_cache.pop(gone, None)
    limits = None
    if latest:
        rl = latest["rate"]
        limits = {
            "plan": rl.get("plan_type"),
            "captured_at": latest["rate_ts"],
            "windows": [
                {"key": key, "used": w.get("used_percent", w.get("used_percentage")), "window_minutes": w.get("window_minutes"), "resets_at": w.get("resets_at")}
                for key in ("primary", "secondary") if (w := rl.get(key))
            ],
            "reached": rl.get("rate_limit_reached_type"),
        }
    return sessions, limits


# ── Codex live quota, asked from Codex itself ────────────────────────────
# Session files only change while Codex runs, so the numbers go stale. `codex app-server` is Codex's own
# JSON-RPC-over-stdio interface; it handles its own login and answers account/rateLimits/read.

CODEX_LIVE_EVERY = 120       # seconds between background reads of Codex's own quota (starts a codex process); 15 when a window has just reset
_codex_live = {"at": 0.0, "busy": False, "info": None, "error": None, "ok_at": None}
_codex_live_lock = threading.Lock()


def codex_exe():
    config = read_json(CONFIG_FILE) or {}
    for cand in (config.get("codex_exe"), shutil.which("codex"), LOCAL / "Programs/OpenAI/Codex/bin/codex.exe",
                 HOME / ".codex/bin/codex.exe", HOME / ".codex/bin/codex"):
        if cand and Path(cand).exists():
            return str(cand)
    return None


def _num(*values):
    for v in values:
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return float(v)
    return None


def _ts(v):
    if isinstance(v, (int, float)):
        return float(v) / 1000 if v > 1e12 else float(v)
    return iso_to_ts(v) if isinstance(v, str) else None


def _codex_windows(snap):
    windows = []
    for key in ("primary", "secondary"):
        w = snap.get(key)
        if not isinstance(w, dict):
            continue
        used = _num(w.get("usedPercent"), w.get("used_percent"), w.get("usedPercentage"), w.get("used_percentage"))
        if used is None:     # e.g. a family with empty windows
            continue
        minutes = _num(w.get("windowDurationMins"), w.get("window_minutes"), w.get("windowMinutes"))
        if minutes is None and _num(w.get("limit_window_seconds"), w.get("windowSeconds")):
            minutes = _num(w.get("limit_window_seconds"), w.get("windowSeconds")) / 60
        windows.append({"key": key, "used": used, "window_minutes": int(minutes) if minutes else None,
                        "resets_at": _ts(w.get("resetsAt") if w.get("resetsAt") is not None else w.get("resets_at"))})
    return windows


def parse_codex_rate_limits(result):
    """Normalise an account/rateLimits/read result. Field spellings differ across Codex versions and plans
    (some plans have no 5-hour window at all), so every candidate snapshot is tried and the first with a
    real window wins."""
    if not isinstance(result, dict):
        return None
    by_id = result.get("rateLimitsByLimitId") or result.get("rate_limits_by_limit_id")
    cands = []
    if isinstance(by_id, dict) and isinstance(by_id.get("codex"), dict):
        cands.append(by_id["codex"])
    cands += [result[k] for k in ("rateLimits", "rate_limits") if isinstance(result.get(k), dict)]
    if isinstance(by_id, dict):
        cands += [v for k, v in by_id.items() if k != "codex" and isinstance(v, dict)]
    cands.append(result)
    plan = next((c.get(k) for c in cands for k in ("planType", "plan_type") if isinstance(c.get(k), str)), None)
    for snap in cands:
        windows = _codex_windows(snap)
        if windows:
            return {"plan": plan, "windows": windows,
                    "reached": snap.get("rateLimitReachedType") or snap.get("rate_limit_reached_type")}
    return None


def _shape(v, depth=0):
    """The structure of a response with every string replaced (ids, emails), numbers and flags kept."""
    if isinstance(v, dict):
        return {k: _shape(x, depth + 1) for k, x in list(v.items())[:24]} if depth < 5 else "{...}"
    if isinstance(v, list):
        return [_shape(x, depth + 1) for x in v[:3]]
    if isinstance(v, str):
        return v if (len(v) <= 12 and v.replace("_", "").replace("-", "").isalnum()) else "<str>"
    return v


def _codex_fetch(debug=None):
    exe = codex_exe()
    if not exe:
        return None, "codex_missing"
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.Popen([exe, "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            cwd=str(HOME), creationflags=flags)
    timer = threading.Timer(25, proc.kill)
    timer.start()
    try:
        send = [{"method": "initialize", "id": 1, "params": {"clientInfo": {"name": "agent-island", "title": "Agent Island", "version": "1.0"}}},
                {"method": "initialized"},
                {"method": "account/rateLimits/read", "id": 2}]
        proc.stdin.write(("\n".join(json.dumps(m) for m in send) + "\n").encode())
        proc.stdin.flush()
        for raw in proc.stdout:
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            if msg.get("id") != 2:
                continue
            if debug is not None:
                debug["raw_keys"] = sorted((msg.get("result") or {}).keys()) if isinstance(msg.get("result"), dict) else None
                debug["shape"] = _shape(msg.get("result"))
            if msg.get("error"):
                return None, "codex_rpc: " + str((msg["error"] or {}).get("message") if isinstance(msg["error"], dict) else msg["error"])[:80]
            info = parse_codex_rate_limits(msg.get("result"))
            return (info, None) if info else (None, "codex_no_windows")
        return None, "codex_no_answer"
    finally:
        timer.cancel()
        try:
            proc.stdin.close()
        except OSError:
            pass
        proc.kill()
        try:
            proc.wait(timeout=3)          # reap it, otherwise every read leaves a dead process handle behind
        except Exception:
            pass


def _codex_live_refresh():
    detail = {}
    try:
        info, error = _codex_fetch(detail)
    except Exception as exc:
        info, error = None, "codex_failed: " + str(exc)[:60]
    with _codex_live_lock:
        _codex_live.update(busy=False, error=error, detail=detail.get("shape") if error else None)
        if info:
            _codex_live.update(info=info, ok_at=time.time())


def codex_with_live(limits, fresh=False):
    """Merge Codex's own live reading (refreshed in the background, never blocks) over the session-file one."""
    with _codex_live_lock:
        now = time.time()
        shown = (_codex_live["info"] or limits or {}).get("windows") or []
        reset_passed = any(w.get("resets_at") and w["resets_at"] < now for w in shown)    # a window rolled over (or a reset card was used): the number on screen is old
        every = 15 if (fresh or reset_passed) else CODEX_LIVE_EVERY
        if not _codex_live["busy"] and now - _codex_live["at"] > every:
            _codex_live.update(at=time.time(), busy=True)
            threading.Thread(target=_codex_live_refresh, daemon=True).start()
        live, ok_at, error = _codex_live["info"], _codex_live["ok_at"], _codex_live["error"]
        detail = _codex_live.get("detail")
    out = dict(limits) if limits else {"plan": None, "captured_at": None, "windows": [], "reached": None}
    if live and ok_at and time.time() - ok_at < 3600 and ok_at >= (out.get("captured_at") or 0):
        out.update(plan=live.get("plan") or out.get("plan"), captured_at=ok_at, windows=live["windows"],
                   reached=live.get("reached"), source="live")
        error = None
    else:
        out["source"] = "sessions"
    out["live_error"] = error
    out["live_error_detail"] = json.dumps(detail, ensure_ascii=False)[:600] if error and detail else None
    return out


# ── Claude Code (main agent) ─────────────────────────────────────────────

def _trim_memory():
    """Give freed memory back to Windows (Python's allocator keeps it otherwise, so the process only ever looks bigger)."""
    try:
        import gc
        gc.collect()
        if sys.platform == "win32":
            import ctypes
            ctypes.cdll.msvcrt._heapmin()
    except Exception:
        pass


def process_memory_mb():
    """This process's own memory in MB (private bytes on Windows), or None."""
    try:
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes

            class PMC(ctypes.Structure):
                _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [(n, ctypes.c_size_t) for n in (
                    "PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage", "QuotaPagedPoolUsage",
                    "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage", "PagefileUsage", "PeakPagefileUsage", "PrivateUsage")]
            pmc = PMC()
            pmc.cb = ctypes.sizeof(pmc)
            k32 = ctypes.windll.kernel32
            k32.GetCurrentProcess.restype = wintypes.HANDLE
            ctypes.windll.psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(PMC), wintypes.DWORD]
            if ctypes.windll.psapi.GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb):
                return round(pmc.PrivateUsage / 1048576)
        else:
            for line in open("/proc/self/status"):
                if line.startswith("VmRSS:"):
                    return round(int(line.split()[1]) / 1024)
    except Exception:
        pass
    return None


def memory_report():
    """How big each cache is, to see what grows when the process gets large (open /api/mem)."""
    with _ttl_lock:
        ttl = len(_ttl_cache)
    return {"process_mb": process_memory_mb(),
            "claude_seen_ids": len(_claude_seen), "claude_files": len(_claude_state["files"]),
            "codex_files": len(_codex_cache), "codex_events": sum(len(v[1]["events"]) for v in list(_codex_cache.values())),
            "dsh_sessions": len(_dsh_cache), "dsh_msgs": sum(len(v[1]["msgs"]) for v in list(_dsh_cache.values())),
            "subagent_files": len(_csub_cache), "parent_sessions": len(_roles_cache), "title_files": len(_title_cache),
            "frozen_calls": len(_call_frozen), "ttl_entries": ttl}


_claude_lock = threading.Lock()
_claude_state = {"files": {}, "ready": False, "scanning": False}
_claude_seen = {}   # message id -> its timestamp. Resumed sessions copy history into new files; each message is counted once. Pruned after 35 days.
CLAUDE_CACHE = DATA / "claude-cache.json"


def _claude_load_cache():
    cached = read_json(CLAUDE_CACHE)
    if cached and isinstance(cached.get("files"), dict):
        _claude_state["files"] = cached["files"]
        for x in cached.get("seen", []):
            if isinstance(x, str):
                _claude_seen[x] = time.time()
            elif isinstance(x, list) and len(x) == 2:
                _claude_seen[x[0]] = x[1]


def _claude_save_cache():
    """Write the cache straight to disk piece by piece (one giant json string of everything used to balloon the process)."""
    DATA.mkdir(parents=True, exist_ok=True)
    tmp = CLAUDE_CACHE.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write('{"files": ')
        json.dump(_claude_state["files"], fh)
        fh.write(', "seen": [')
        for i, (k, v) in enumerate(_claude_seen.items()):
            fh.write(("," if i else "") + json.dumps([k, v]))
        fh.write("]}")
    tmp.replace(CLAUDE_CACHE)
    _claude_state["saved_at"] = time.time()


def _claude_scan_file(path, entry):
    size = path.stat().st_size
    if size < entry.get("offset", 0):
        entry.clear()
    entry.setdefault("offset", 0)
    entry.setdefault("tot", {"in": 0, "out": 0, "cr": 0, "cw": 0, "n": 0})
    entry.setdefault("days", {})
    if size == entry["offset"]:
        return False
    with open(path, "rb") as fh:
        fh.seek(entry["offset"])
        for raw in fh:
            if not raw.endswith(b"\n"):
                break
            entry["offset"] += len(raw)
            _claude_line(raw, entry)
    return True


def _claude_line(raw, entry):
    is_usage = b'"usage"' in raw and b'"assistant"' in raw
    wants_title = "title" not in entry and b'"type":"user"' in raw
    if not (is_usage or wants_title or b'-title"' in raw):
        return
    try:
        row = json.loads(raw)
    except Exception:
        return
    kind = row.get("type")
    if kind in ("custom-title", "ai-title"):
        text = row.get("customTitle") or row.get("aiTitle")
        if isinstance(text, str) and text.strip() and (kind == "custom-title" or entry.get("named") != "custom"):
            entry["title"] = text.strip()[:80]
            entry["named"] = "custom" if kind == "custom-title" else "ai"
        return
    if row.get("cwd"):
        entry["cwd"] = row["cwd"]
    if row.get("sessionId"):
        entry["session"] = row["sessionId"]
    if kind == "user" and "title" not in entry and not row.get("isSidechain"):
        content = (row.get("message") or {}).get("content")
        if isinstance(content, list):
            content = next((c.get("text") for c in content if isinstance(c, dict) and c.get("type") == "text"), None)
        if (isinstance(content, str) and content.strip() and not content.lstrip().startswith("<")
                and not content.startswith("Another Claude session")):
            entry["title"] = " ".join(content.split())[:80]
        return
    if kind != "assistant":
        return
    msg = row.get("message") or {}
    usage = msg.get("usage")
    mid = msg.get("id")
    if not usage or (mid and mid in _claude_seen):
        return
    ts = iso_to_ts(row.get("timestamp")) or time.time()
    if mid:
        _claude_seen[mid] = ts
    values = {
        "in": usage.get("input_tokens") or 0,
        "out": usage.get("output_tokens") or 0,
        "cr": usage.get("cache_read_input_tokens") or 0,
        "cw": usage.get("cache_creation_input_tokens") or 0,
    }
    for k, v in values.items():
        entry["tot"][k] += v
    entry["tot"]["n"] += 1
    day = local_day(ts)
    entry["days"][day] = entry["days"].get(day, 0) + sum(values.values())
    entry["last_ts"] = max(entry.get("last_ts", 0), ts)
    if msg.get("model"):
        entry["model"] = msg["model"]


def claude_scan():
    if not CLAUDE_PROJECTS.exists():
        _claude_state["ready"] = True
        return
    with _claude_lock:
        if _claude_state["scanning"]:
            return
        _claude_state["scanning"] = True
    try:
        cutoff = time.time() - CLAUDE_WINDOW_DAYS * 86400
        changed = False
        files = _claude_state["files"]
        for path in CLAUDE_PROJECTS.rglob("*.jsonl"):
            try:
                if path.stat().st_mtime < cutoff:
                    continue
                # Scan a private copy, then publish it, so readers never see a half-updated entry.
                entry = copy.deepcopy(files.get(str(path), {}))
                if _claude_scan_file(path, entry):
                    with _claude_lock:
                        files[str(path)] = entry
                    changed = True
            except OSError:
                continue
        horizon = local_day(time.time() - 35 * 86400)
        with _claude_lock:
            for key in [k for k, v in files.items() if v.get("last_ts", 0) and local_day(v["last_ts"]) < horizon]:
                files.pop(key, None)
                changed = True
        old = time.time() - 35 * 86400
        for mid in [k for k, v in _claude_seen.items() if v < old]:
            del _claude_seen[mid]
        # a changing file would otherwise be rewritten (tens of MB) every minute: save at most every 10 minutes
        if changed and time.time() - _claude_state.get("saved_at", 0) > 600:
            _claude_save_cache()
    finally:
        _trim_memory()
        _claude_state["ready"] = True
        _claude_state["scanning"] = False


CLAUDE_CREDENTIALS = HOME / ".claude" / ".credentials.json"


def _oauth_usage():
    """Live usage from the endpoint behind Claude Code's /usage, using the terminal login's token (read-only)."""
    creds = (read_json(CLAUDE_CREDENTIALS) or {}).get("claudeAiOauth") or {}
    token = creds.get("accessToken")
    if not token:
        return {"error": "no_login"}
    expires = creds.get("expiresAt")
    if isinstance(expires, (int, float)) and expires / (1000 if expires > 1e12 else 1) < time.time() + 30:
        # Only a running terminal Claude Code renews this token; refreshing it here could log the terminal out.
        return {"error": "token_expired"}
    req = urllib.request.Request("https://api.anthropic.com/api/oauth/usage", headers={
        "Authorization": "Bearer " + token, "anthropic-beta": "oauth-2025-04-20",
        "Content-Type": "application/json", "User-Agent": "agent-island"})
    try:
        with urllib.request.urlopen(req, timeout=8) as response:
            data = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return {"error": {401: "token_expired", 429: "rate_limited"}.get(exc.code, f"http_{exc.code}")}
    except Exception as exc:
        return {"error": "network: " + str(exc)[:80]}
    windows = []
    for key in ("five_hour", "seven_day"):
        w = data.get(key)
        if isinstance(w, dict) and w.get("utilization") is not None:
            windows.append({"key": key, "used": float(w["utilization"]), "resets_at": iso_to_ts(w.get("resets_at"))})
    return {"captured_at": time.time(), "windows": windows, "source": "oauth"}


OAUTH_CACHE = DATA / "claude-oauth.json"
_oauth_lock = threading.Lock()
_oauth_next = [0.0]  # earliest time for the next request


_oauth_error = {"error": None, "at": 0.0}

# ── Renewing the terminal login through Claude Code itself ───────────────
# The usage endpoint needs the OAuth token in ~/.claude/.credentials.json, which only a running
# Claude Code renews. When it is about to expire we start a short-lived headless Claude Code
# process (no prompt is sent, so it costs no quota); it refreshes the token with its own
# cross-process lock, so the terminal's login is never fought over. We only watch the file's
# expiry to see whether it worked, and remember which method did.

RENEW_FILE = DATA / "claude-renew.json"
RENEW_AHEAD = 20 * 60          # renew when the token has less than this left
RENEW_RETRY = 10 * 60          # ...at most this often
_renew_lock = threading.Lock()
_renew_state = {"at": 0.0, "ok": None, "method": None, "error": None}


def claude_exe():
    config = read_json(CONFIG_FILE) or {}
    for cand in (config.get("claude_exe"), shutil.which("claude"), HOME / ".local/bin/claude.exe", HOME / ".local/bin/claude"):
        if cand and Path(cand).exists():
            return str(cand)
    return None


def token_expiry():
    exp = ((read_json(CLAUDE_CREDENTIALS) or {}).get("claudeAiOauth") or {}).get("expiresAt")
    if not isinstance(exp, (int, float)):
        return None
    return exp / 1000 if exp > 1e12 else float(exp)


def _clean_env():
    # Claude Code refuses some modes when it thinks it runs inside another Claude Code session.
    return {k: v for k, v in os.environ.items() if k not in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SSE_PORT")}


def _wait_expiry_moves(before, timeout, proc=None):
    end = time.time() + timeout
    while time.time() < end:
        exp = token_expiry()
        if exp and (before is None or exp > before + 60):
            return exp
        if proc is not None and proc.poll() is not None:
            exp = token_expiry()
            return exp if exp and (before is None or exp > before + 60) else None
        time.sleep(0.5)
    return None


def renew_claude_token(verbose=False):
    """Ask Claude Code to renew the login token. Returns {"ok", "method", "before", "after", "tried": [...]}."""
    if not _renew_lock.acquire(blocking=False):
        return {"ok": None, "error": "already running"}
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    tried, result = [], None
    try:
        exe = claude_exe()
        before = token_expiry()
        if not exe:
            result = {"ok": False, "error": "no_claude_cli", "before": before, "tried": tried}
            return result
        methods = ["status", "headless"]
        remembered = (read_json(RENEW_FILE) or {}).get("method")
        if remembered in methods:
            methods.remove(remembered)
            methods.insert(0, remembered)
        for method in methods:
            started = time.time()
            try:
                if method == "status":
                    subprocess.run([exe, "auth", "status"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, cwd=str(HOME), env=_clean_env(), timeout=25, creationflags=flags)
                    after = _wait_expiry_moves(before, 3)
                else:
                    proc = subprocess.Popen([exe, "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose"],
                                            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                            cwd=str(HOME), env=_clean_env(), creationflags=flags)
                    try:
                        proc.stdin.write((json.dumps({"type": "control_request", "request_id": "island-init",
                                                      "request": {"subtype": "initialize"}}) + "\n").encode())
                        proc.stdin.flush()
                        after = _wait_expiry_moves(before, 30, proc)
                    finally:
                        try:
                            proc.stdin.close()
                        except OSError:
                            pass
                        proc.kill()
                tried.append({"method": method, "moved": bool(after), "seconds": round(time.time() - started, 1)})
            except Exception as exc:
                tried.append({"method": method, "moved": False, "error": str(exc)[:80]})
                after = None
            if after:
                DATA.mkdir(parents=True, exist_ok=True)
                RENEW_FILE.write_text(json.dumps({"method": method, "at": time.time()}), encoding="utf-8")
                result = {"ok": True, "method": method, "before": before, "after": after, "tried": tried}
                return result
            if before is not None and before > time.time() + 60:   # token was fine all along; nothing to renew
                result = {"ok": True, "method": None, "before": before, "after": before, "tried": tried, "note": "token still valid"}
                return result
        result = {"ok": False, "error": "not_renewed", "before": before, "tried": tried}
        return result
    finally:
        if result is not None:
            # "token still valid" = Claude Code decided it is not due yet: look again soon, not after the full retry gap.
            soon = result.get("note") == "token still valid"
            _renew_state.update(at=time.time() - (RENEW_RETRY - 180 if soon else 0),
                                ok=result.get("ok"), method=result.get("method"), error=result.get("error"))
        _renew_lock.release()


def maybe_renew():
    exp = token_expiry()
    if exp is None and not CLAUDE_CREDENTIALS.exists():
        return
    if exp is not None and exp - time.time() > RENEW_AHEAD:
        return
    if time.time() - _renew_state["at"] < RENEW_RETRY:
        return
    _renew_state["at"] = time.time()   # claim the slot
    renew_claude_token()


def _refresh_oauth():
    try:
        maybe_renew()
    except Exception:
        pass
    result = _oauth_usage()
    with _oauth_lock:
        if result and result.get("windows"):
            DATA.mkdir(parents=True, exist_ok=True)
            OAUTH_CACHE.write_text(json.dumps(result), encoding="utf-8")
            _oauth_next[0] = time.time() + 120
            _oauth_error.update(error=None, at=time.time())
        else:
            err = (result or {}).get("error") or "empty"
            _oauth_error.update(error=err, at=time.time())
            _oauth_next[0] = time.time() + (600 if err == "rate_limited" else 300 if err == "no_login" else 120)


def claude_live():
    """Live usage, polled politely in the background: every 2 min, 10 min back-off after a 429.
    Always returns the last good value immediately (kept on disk across restarts)."""
    with _oauth_lock:
        last = read_json(OAUTH_CACHE)
        now = time.time()
        if not _oauth_next[0] and last:  # fresh start: don't re-poll a value that is still recent
            _oauth_next[0] = (last.get("captured_at") or 0) + 120
        try:
            relogin = _oauth_error["error"] and CLAUDE_CREDENTIALS.stat().st_mtime > _oauth_error["at"]
        except OSError:
            relogin = False
        if now >= _oauth_next[0] or relogin:
            _oauth_error["at"] = now   # consume the "login changed" signal
            _oauth_next[0] = now + 30  # in flight; the worker sets the real next time
            threading.Thread(target=_refresh_oauth, daemon=True).start()
    return last


def claude_quota():
    """Best Claude subscription usage: live API (terminal login) > Desktop samples / statusLine snapshot."""
    live = claude_live()
    candidates = []
    if live and live.get("windows") and time.time() - (live.get("captured_at") or 0) < 86400:
        candidates.append(live)
    samples, _ = desktop_samples()
    if samples:
        last = max(samples, key=lambda s: s.get("t", 0))
        u = last.get("u") or {}
        windows = [{"key": key, "used": u.get(short), "resets_at": None}
                   for key, short in (("five_hour", "fh"), ("seven_day", "sd")) if u.get(short) is not None]
        candidates.append({"captured_at": last.get("t", 0) / 1000, "windows": windows, "source": "desktop"})
    status = read_json(CLAUDE_STATUS)
    if status:
        windows = [{"key": key, "used": w.get("used_percentage"), "resets_at": w.get("resets_at")}
                   for key in ("five_hour", "seven_day") if (w := (status.get("rate_limits") or {}).get(key))]
        candidates.append({"captured_at": status.get("captured_at") or 0, "windows": windows, "source": "statusline"})
    candidates = [c for c in candidates if c["windows"]]
    best = max(candidates, key=lambda c: c["captured_at"] or 0) if candidates else {"captured_at": None, "windows": [], "source": None}
    best = dict(best)
    # Tell the UI why the live reading is not being used (expired login, rate limit, ...).
    best["live_error"] = _oauth_error["error"] if best.get("source") != "oauth" or _oauth_error["error"] else None
    if not samples:
        exe = Path(sys.executable)
        exe = exe.with_name("python.exe") if exe.name.lower() == "pythonw.exe" and exe.with_name("python.exe").exists() else exe
        best["desktop_missing"] = True
        best["find_cmd"] = f'& "{exe}" "{Path(__file__).resolve()}" --find-desktop'
    best["renew"] = {"ok": _renew_state["ok"], "error": _renew_state["error"], "at": _renew_state["at"] or None}
    return best


def claude_plan():
    account = (read_json(CLAUDE_ACCOUNT) or {}).get("oauthAccount") or {}
    tier = account.get("organizationRateLimitTier") or ""
    org = account.get("organizationType") or ""
    if "max" in org or "max" in tier:
        multiple = next((part for part in tier.split("_") if part.endswith("x") and part[:-1].isdigit()), None)
        return "max" + (" " + multiple if multiple else "")
    return org.replace("claude_", "") or None


def claude_snapshot():
    with _claude_lock:
        files = list(_claude_state["files"].values())
    today = local_day(time.time())
    week = [local_day(time.time() - i * 86400) for i in range(7)]
    sessions = {}
    for f in files:
        sid = f.get("session")
        if not sid or not f.get("tot", {}).get("n"):
            continue
        s = sessions.setdefault(sid, {"session": sid, "title": None, "cwd": f.get("cwd"), "model": None, "last_ts": 0,
                                      "tokens": 0, "today": 0, "messages": 0})
        if f.get("named") or not s["title"]:
            s["title"] = f.get("title") or s["title"]
        s["model"] = f.get("model") or s["model"]
        s["last_ts"] = max(s["last_ts"], f.get("last_ts", 0))
        t = f["tot"]
        s["tokens"] += t["in"] + t["out"] + t["cr"] + t["cw"]
        s["today"] += f["days"].get(today, 0)
        s["messages"] += t["n"]
    quota = claude_quota()
    return {
        "plan": claude_plan(),
        "captured_at": quota["captured_at"],
        "quota_source": quota["source"],
        "live_error": quota.get("live_error"),
        "renew": quota.get("renew"),
        "windows": quota["windows"],
        "tokens_today": sum(f.get("days", {}).get(today, 0) for f in files),
        "tokens_week": sum(f.get("days", {}).get(d, 0) for f in files for d in week),
        "ready": _claude_state["ready"],
        "sessions": sorted(sessions.values(), key=lambda s: s["last_ts"], reverse=True)[:12],
    }


def quota_debug():
    """Print every source of the Claude 5h / weekly numbers side by side. Never prints tokens."""
    now = time.time()
    iso = lambda ts: datetime.fromtimestamp(ts, timezone.utc).astimezone().strftime("%m-%d %H:%M:%S") if ts else None
    creds_raw = read_json(CLAUDE_CREDENTIALS) or {}
    oauth = creds_raw.get("claudeAiOauth") or {}
    exp = oauth.get("expiresAt")
    exp = exp / 1000 if isinstance(exp, (int, float)) and exp > 1e12 else exp
    out = {"now": iso(now),
           "login_file": {"path": str(CLAUDE_CREDENTIALS), "exists": CLAUDE_CREDENTIALS.exists(),
                          "has_token": bool(oauth.get("accessToken")), "token_expires": iso(exp),
                          "token_expired": bool(exp and exp < now), "plan": oauth.get("subscriptionType")}}
    live = _oauth_usage()
    if live and live.get("windows"):
        out["live_api"] = {w["key"]: {"used_pct": w["used"], "resets_at": iso(w["resets_at"])} for w in live["windows"]}
        out["live_api_keys"] = live.get("keys")
    else:
        out["live_api"] = live
    cache = read_json(OAUTH_CACHE) or {}
    out["cache_file"] = {"captured": iso(cache.get("captured_at")), "windows": {w["key"]: {"used_pct": w["used"], "resets_at": iso(w["resets_at"])} for w in cache.get("windows") or []}}
    roots, files = desktop_history_files()
    samples, used_file = desktop_samples()
    last = sorted(samples, key=lambda s: s.get("t", 0))[-3:]
    out["desktop_history"] = {"searched": [str(r) for r in roots], "files_found": [str(f) for f in files], "using": str(used_file) if used_file else None}
    out["desktop_samples_latest3"] = ([{"at": iso(s.get("t", 0) / 1000), "five_hour": (s.get("u") or {}).get("fh"), "seven_day": (s.get("u") or {}).get("sd")} for s in last]
                                      or "no plan-usage-history.json found: Claude Desktop has not recorded usage on this PC (or it lives elsewhere: add its folder to config.json \"claude_desktop_data\")")
    status = read_json(CLAUDE_STATUS)
    out["statusline"] = ({"captured": iso(status.get("captured_at")), "rate_limits": status.get("rate_limits")} if status else None)
    cdebug = {}
    info, err = _codex_fetch(cdebug) if codex_exe() else (None, "codex_missing")
    out["codex_live"] = {"exe": codex_exe(), "error": err, "response_keys": cdebug.get("raw_keys"), "response_shape": cdebug.get("shape"),
                         "windows": {w["key"]: {"used_pct": w["used"], "minutes": w["window_minutes"], "resets_at": iso(w["resets_at"])} for w in (info or {}).get("windows", [])},
                         "plan": (info or {}).get("plan")}
    sess = codex_snapshot()[1]
    out["codex_session_files"] = ({"captured": iso(sess["captured_at"]), "windows": {w["key"]: {"used_pct": w["used"], "resets_at": iso(w["resets_at"])} for w in sess["windows"]}} if sess else None)
    picked = claude_quota()
    out["island_uses"] = {"source": picked.get("source"), "captured": iso(picked.get("captured_at")),
                          "windows": {w["key"]: {"used_pct": w["used"], "resets_at": iso(w["resets_at"])} for w in picked["windows"]}}
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


# ── Claude API spend (OpenCode) ──────────────────────────────────────────

def utc_day(ts):
    """Anthropic bills by UTC day/month, so API spend is bucketed in UTC to match the Console."""
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")


PROVIDER_NAMES = {"anthropic": "Claude", "openai": "OpenAI / Codex", "google": "Gemini", "opencode": "OpenCode Zen",
                  "openrouter": "OpenRouter", "github-copilot": "Copilot", "xai": "xAI", "deepseek": "DeepSeek",
                  "mistral": "Mistral", "groq": "Groq", "azure": "Azure OpenAI", "amazon-bedrock": "Bedrock"}


def provider_name(pid):
    return PROVIDER_NAMES.get(pid) or str(pid).replace("-", " ").title()


def api_snapshot(events_only=False):
    """Local API spend per provider (from OpenCode's records). The top-level numbers are Claude's (anthropic).

    events_only: True -> anthropic's [(ts, cost), ...]; a provider id -> that provider's; no billing is computed."""
    now = time.time()
    today = utc_day(now)
    week = {utc_day(now - i * 86400) for i in range(7)}
    d30 = {utc_day(now - i * 86400) for i in range(30)}
    month = today[:7]
    daily = {utc_day(now - i * 86400): 0.0 for i in range(14)}
    sources, sessions, events = [], {}, []
    oc_events = {}   # session id -> [(ts, cumulative tokens, cumulative cost)]
    pstats = {}      # provider id -> {"stat": totals, "daily": {...}, "events": [(ts, cost)]}

    def per_provider(pid, ts, cost):
        b = pstats.setdefault(pid, {"stat": {"today": 0.0, "week": 0.0, "d30": 0.0, "month": 0.0, "total": 0.0},
                                    "daily": {utc_day(now - i * 86400): 0.0 for i in range(14)}, "events": []})
        _add_cost(b["stat"], b["daily"], cost, ts, today, week, d30, month)
        b["events"].append((ts, cost))

    def note(sid, ts, o):
        if not sid:
            return
        t = o.get("tokens") or o.get("usage") or {}
        if not isinstance(t, dict):
            return
        cache = t.get("cache") if isinstance(t.get("cache"), dict) else {}
        tok = sum(int(x or 0) for x in (t.get("input"), t.get("output"), cache.get("read", t.get("cacheRead")),
                                        cache.get("write", t.get("cacheWrite"))) if isinstance(x, (int, float)))
        cost = float(o.get("cost") or 0)
        if tok or cost:
            lst = oc_events.setdefault(sid, [])
            lst.append((ts, (lst[-1][1] if lst else 0) + tok, (lst[-1][2] if lst else 0.0) + cost))

    for label, db in opencode_dbs():
        if not db.exists():
            continue
        src = {"label": label, "today": 0.0, "week": 0.0, "d30": 0.0, "month": 0.0, "total": 0.0}
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
            flavor = opencode_flavor(con)
            if flavor == "v1":
                try:
                    rows = con.execute("select time_created, data, session_id from message where data like '%\"cost\"%' order by time_created").fetchall()
                except sqlite3.OperationalError:      # no session_id column: per-call numbers are unavailable
                    rows = [(c, d, None) for c, d in con.execute("select time_created, data from message where data like '%\"cost\"%'")]
                for created, data, msg_sid in rows:
                    o = json.loads(data)
                    if o.get("role") == "assistant":
                        note(msg_sid, created / 1000, o)
                        if o.get("providerID"):
                            per_provider(o["providerID"], created / 1000, o.get("cost") or 0)
                    if o.get("role") != "assistant" or o.get("providerID") != "anthropic":
                        continue
                    _add_cost(src, daily, o.get("cost") or 0, created / 1000, today, week, d30, month)
                    events.append((created / 1000, o.get("cost") or 0))
                for sid, title, cost, ti, to, tr, tcr, tcw in con.execute(
                        "select id, title, cost, tokens_input, tokens_output, tokens_reasoning, tokens_cache_read, tokens_cache_write from session"):
                    sessions[sid] = {"title": title, "cost": float(cost or 0),
                                     "tokens": sum(int(x or 0) for x in (ti, to, tcr, tcw))}
            elif flavor == "v2":
                try:
                    rows = con.execute("select time_created, data, session_id from session_message where type='assistant' and data like '%\"cost\"%' order by time_created").fetchall()
                except sqlite3.OperationalError:
                    rows = [(c, d, None) for c, d in con.execute("select time_created, data from session_message where type='assistant' and data like '%\"cost\"%'")]
                for created, data, msg_sid in rows:
                    o = json.loads(data)
                    note(msg_sid, created / 1000, o)
                    if (o.get("model") or {}).get("providerID"):
                        per_provider(o["model"]["providerID"], created / 1000, o.get("cost") or 0)
                    if (o.get("model") or {}).get("providerID") != "anthropic":
                        continue
                    _add_cost(src, daily, o.get("cost") or 0, created / 1000, today, week, d30, month)
                    events.append((created / 1000, o.get("cost") or 0))
                for sid, title, cost, ti, to, tcr, tcw in con.execute(
                        "select id, title, cost, tokens_input, tokens_output, tokens_cache_read, tokens_cache_write from session_v2"):
                    sessions[sid] = {"title": title, "cost": float(cost or 0),
                                     "tokens": sum(int(x or 0) for x in (ti, to, tcr, tcw))}
            con.close()
        except Exception as exc:
            src["error"] = str(exc)
        sources.append(src)
    for sid, evs in oc_events.items():
        if sid in sessions:
            sessions[sid]["events"] = evs
    if events_only:
        pid = "anthropic" if events_only is True else events_only
        return pstats.get(pid, {"events": []})["events"]
    total = {k: sum(s[k] for s in sources) for k in ("today", "week", "d30", "month", "total")}
    result = {"sources": sources, **total, "estimated": True,
              "daily": [{"day": d, "cost": round(v, 4)} for d, v in sorted(daily.items())]}
    billing = billing_snapshot(events)
    if billing.get("source") == "admin":
        # Exact figures from Anthropic replace the local estimate.
        result.update({k: billing[k] for k in ("today", "week", "d30", "month")}, estimated=False,
                      daily=billing["daily"])
    result["billing"] = billing
    # One entry per provider seen in OpenCode's records (Claude always first), each with its own balance estimate.
    config = read_json(CONFIG_FILE) or {}
    configured = set((config.get("provider_credit") or {}).keys())
    providers = [{"id": "anthropic", "name": provider_name("anthropic"), "today": result["today"], "week": result["week"],
                  "d30": result["d30"], "month": result["month"], "total": result["total"], "daily": result["daily"],
                  "billing": billing}]
    others = [(pid, b) for pid, b in pstats.items() if pid != "anthropic" and (b["stat"]["total"] > 0 or pid in configured)]
    others += [(pid, None) for pid in configured if pid != "anthropic" and pid not in pstats]
    for pid, b in sorted(others, key=lambda x: -(x[1]["stat"]["month"] if x[1] else 0)):
        st = b["stat"] if b else {"today": 0.0, "week": 0.0, "d30": 0.0, "month": 0.0, "total": 0.0}
        providers.append({"id": pid, "name": provider_name(pid), **{k: st[k] for k in ("today", "week", "d30", "month", "total")},
                          "daily": [{"day": d, "cost": round(v, 4)} for d, v in sorted((b["daily"] if b else {}).items())],
                          "billing": billing_snapshot(b["events"] if b else [], pid)})
    result["providers"] = providers
    return result, sessions


# ── Claude API balance: exact via the Admin Cost API, else a calibrated estimate ──

_cost_cache = {"at": 0.0, "days": None, "error": None}


def admin_daily_costs(key, since):
    """Daily USD cost per UTC day from GET /v1/organizations/cost_report (amounts are cents as decimal strings)."""
    if time.time() - _cost_cache["at"] < 300 and _cost_cache["days"] is not None:
        return _cost_cache["days"]
    days, page = {}, None
    end = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%dT00:00:00Z")
    try:
        for _ in range(40):
            query = f"starting_at={since}T00:00:00Z&ending_at={end}&bucket_width=1d&limit=31" + (f"&page={page}" if page else "")
            req = urllib.request.Request("https://api.anthropic.com/v1/organizations/cost_report?" + query, headers={
                "x-api-key": key, "anthropic-version": "2023-06-01", "User-Agent": "agent-island"})
            with urllib.request.urlopen(req, timeout=15) as response:
                data = json.loads(response.read())
            for bucket in data.get("data", []):
                day = (bucket.get("starting_at") or "")[:10]
                cents = sum(float(r.get("amount") or 0) for r in bucket.get("results", []))
                days[day] = days.get(day, 0.0) + cents / 100
            if not data.get("has_more"):
                break
            page = data.get("next_page")
        _cost_cache.update(at=time.time(), days=days, error=None)
    except Exception as exc:
        _cost_cache.update(at=time.time(), error=str(exc))
    return _cost_cache["days"]


def credit_cfg(config, pid):
    """(credit dict, monthly limit) for a provider. Claude keeps the original top-level keys."""
    if pid == "anthropic":
        return config.get("api_credit") or {}, config.get("api_monthly_limit")
    credit = (config.get("provider_credit") or {}).get(pid) or {}
    return credit, credit.get("monthly_limit")


def billing_snapshot(events, pid="anthropic"):
    config = read_json(CONFIG_FILE) or {}
    credit, limit = credit_cfg(config, pid)
    total = credit.get("total")
    now = time.time()
    month = utc_day(now)[:7]
    out = {"total": total, "recharge": credit.get("recharge"), "monthly_limit": limit, "source": None}
    key = config.get("anthropic_admin_key") if pid == "anthropic" else None
    if key:
        days = admin_daily_costs(key, credit.get("since") or "2026-01-01")
        if days is not None:
            spent = sum(days.values())
            out.update(source="admin", spent=spent, as_of=_cost_cache["at"],
                       remaining=(total - spent) if total is not None else None,
                       today=days.get(utc_day(now), 0.0),
                       week=sum(days.get(utc_day(now - i * 86400), 0.0) for i in range(7)),
                       d30=sum(days.get(utc_day(now - i * 86400), 0.0) for i in range(30)),
                       month=sum(v for d, v in days.items() if d.startswith(month)),
                       daily=[{"day": utc_day(now - i * 86400), "cost": round(days.get(utc_day(now - i * 86400), 0.0), 4)}
                              for i in range(13, -1, -1)])
        else:
            out["error"] = _cost_cache["error"]
    snap = credit.get("snapshot")  # what the Console showed at a known moment
    if out["source"] is None and snap and snap.get("at"):
        at = iso_to_ts(snap["at"]) or 0
        # Local costs undercount real billing; scale by the factor learned between calibrations.
        factor = float(credit.get("factor") or 1.0)
        local = sum(cost for ts, cost in events if ts > at)
        since = local * factor
        same_month = utc_day(at)[:7] == month
        remaining = snap["balance"] - since if snap.get("balance") is not None else None
        age = now - at
        out.update(source="estimate", as_of=at, factor=factor, local_since=round(local, 4),
                   est_since=round(since, 4),
                   remaining=max(0.0, remaining) if remaining is not None else None,
                   month=(snap.get("month_spend", 0) + since) if same_month else
                         sum(cost for ts, cost in events if utc_day(ts)[:7] == month) * factor)
        # The estimate drifts: flag it once it is old or most of the estimate is extrapolation.
        if age > STALE_AFTER or (snap.get("balance") and since > 0.3 * snap["balance"]):
            out["stale"] = True
    denom = credit.get("recharge") or total          # the ring's full circle: one top-up if known, else everything credited
    if out.get("remaining") is not None and denom:
        out["remaining_pct"] = max(0.0, min(100.0, out["remaining"] / denom * 100))
    return out


STALE_AFTER = 6 * 3600            # an estimate older than this is shown as "please recalibrate"
FACTOR_RANGE = (1.0, 30.0)        # guard against nonsense factors from tiny samples
FACTOR_MIN_LOCAL = 0.5            # need at least this much locally recorded spend to learn a factor


def local_cost_events(pid="anthropic"):
    return api_snapshot(events_only=pid)


def calibrate(balance, month_spend=None, total=None, provider="anthropic", recharge=None):
    """Record what the Console shows right now and learn how much local costs undercount real billing.

    factor = (previous balance − new balance) ÷ local spend recorded in between, blended with the
    previous factor so one noisy interval does not swing the estimate. Returns a summary dict.
    """
    balance = float(balance)
    if balance < 0:
        raise ValueError("balance must be >= 0")
    with _calibrate_lock:
        config = read_json(CONFIG_FILE) or {}
        credit = dict(credit_cfg(config, provider)[0])
        old = credit.get("snapshot") or {}
        old_factor = float(credit.get("factor") or 1.0)
        now = time.time()
        summary = {"provider": provider, "balance": balance, "factor": old_factor, "learned": None}
        at = iso_to_ts(old.get("at"))
        real = None
        if at and old.get("balance") is not None:
            local = sum(cost for ts, cost in local_cost_events(provider) if ts > at)
            real = float(old["balance"]) - balance
            summary.update(local=round(local, 4), real=round(real, 4))
            if real < -0.01:
                summary["note"] = "balance went up (top-up?) — factor kept"
                if total is None and credit.get("total") is not None:
                    credit["total"] = round(float(credit["total"]) - real, 2)  # count the top-up
            elif local >= FACTOR_MIN_LOCAL:
                learned = min(max(real / local, FACTOR_RANGE[0]), FACTOR_RANGE[1])
                factor = learned if "factor" not in credit else 0.7 * learned + 0.3 * old_factor
                summary.update(learned=round(learned, 2), factor=round(factor, 2))
                credit["factor"] = round(factor, 2)
            else:
                summary["note"] = f"local spend ${local:.2f} too small to learn a factor — kept"
        if month_spend is None:
            same_month = at and utc_day(at)[:7] == utc_day(now)[:7]
            if same_month and old.get("month_spend") is not None and real is not None and real > 0:
                month_spend = float(old["month_spend"]) + real
            elif not same_month:
                month_spend = None
            else:
                month_spend = old.get("month_spend")
        if total is not None:
            credit["total"] = float(total)
        if recharge is not None:
            if float(recharge) > 0:
                credit["recharge"] = float(recharge)
            else:
                credit.pop("recharge", None)
        snap = {"balance": round(balance, 2), "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
        if month_spend is not None:
            snap["month_spend"] = round(float(month_spend), 2)
        credit["snapshot"] = snap
        history = list(credit.get("history") or [])
        history.append({**snap, "factor": credit.get("factor", 1.0)})
        credit["history"] = history[-20:]
        if provider == "anthropic":
            config["api_credit"] = credit
        else:
            config.setdefault("provider_credit", {})[provider] = credit
        tmp = CONFIG_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(config, ensure_ascii=False, indent=2), "utf-8")
        os.replace(tmp, CONFIG_FILE)
    with _ttl_lock:
        _ttl_cache.pop("api", None)
    summary["month_spend"] = snap.get("month_spend")
    return summary


_calibrate_lock = threading.Lock()


def _add_cost(src, daily, cost, ts, today, week, d30, month):
    day = utc_day(ts)
    src["total"] += cost
    if day == today:
        src["today"] += cost
    if day in week:
        src["week"] += cost
    if day in d30:
        src["d30"] += cost
    if day.startswith(month):
        src["month"] += cost
    if day in daily:
        daily[day] += cost


# ── What a running child is doing right now ──────────────────────────────

def _short(text, limit=90):
    return " ".join(str(text).split())[:limit] if text else ""


def codex_route(task):
    """Reserved hook for Codex run through an API key instead of the desktop login.
    A call counts as "api" when the task says so (task["route"] == "api"), or when its agent name is listed in
    config.json -> "codex_api_agents" (exact names, or prefixes ending in "*"). Everything else is the desktop app."""
    if str(task.get("route") or (task.get("native_options") or {}).get("route") or "").lower() == "api":
        return "api"
    name = (task.get("communication") or {}).get("name") or ""
    for rule in (read_json(CONFIG_FILE) or {}).get("codex_api_agents") or []:
        rule = str(rule)
        if name == rule or (rule.endswith("*") and name.startswith(rule[:-1])):
            return "api"
    return "account"


def codex_activity(path):
    """Latest step in a Codex session file: command, file edit, search, reasoning or reply."""
    try:
        with open(path, "rb") as fh:
            fh.seek(max(0, os.path.getsize(path) - 256 * 1024))
            lines = fh.read().decode("utf-8", "ignore").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        if '"item_started"' not in line and '"item_completed"' not in line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        p = row.get("payload") or {}
        item, started = p.get("item") or {}, p.get("type") == "item_started"
        kind, at = item.get("type"), iso_to_ts(row.get("timestamp"))
        if kind == "CommandExecution":
            parsed = item.get("parsed_cmd") or []
            cmd = parsed[0].get("cmd") if parsed and isinstance(parsed[0], dict) else (item.get("command") or [""])[-1]
            text = ("正在运行 " if started else "运行了 ") + _short(cmd)
        elif kind == "FileChange":
            names = [os.path.basename(k) for k in (item.get("changes") or {})]
            text = ("正在修改 " if started else "修改了 ") + ", ".join(names[:3]) + (" 等" if len(names) > 3 else "")
        elif kind == "Extension":
            text = "查网页 " + _short(item.get("query"), 70)
        elif kind == "Reasoning":
            text = "思考中"
        elif kind == "AgentMessage":
            content = item.get("content") or []
            text = "回复：" + _short(next((c.get("text") for c in content if isinstance(c, dict) and c.get("text")), ""), 80)
        elif kind == "ContextCompaction":
            text = "压缩上下文"
        elif kind == "UserMessage":
            text = "收到新指令"
        else:
            continue
        return {"text": text, "at": at}
    return None


def opencode_activity(session_id):
    """Latest part (tool call, reasoning, text) of an OpenCode session, from whichever database has it."""
    for _, db in opencode_dbs():
        if not db.exists():
            continue
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=1)
            tables = {r[0] for r in con.execute("select name from sqlite_master where type='table'")}
            table = "part" if "part" in tables else "session_part" if "session_part" in tables else None
            row = table and con.execute(f"select time_updated, data from {table} where session_id=? "
                                        f"order by time_updated desc limit 1", (session_id,)).fetchone()
            con.close()
        except sqlite3.Error:
            continue
        if not row:
            continue
        part, at = json.loads(row[1]), row[0] / 1000
        kind = part.get("type")
        if kind == "tool":
            state = part.get("state") or {}
            inp = state.get("input") or {}
            target = next((inp[k] for k in ("command", "filePath", "pattern", "url", "query", "description") if inp.get(k)), "")
            verb = "正在" if state.get("status") in ("running", "pending") else "完成"
            return {"text": f"{verb} {part.get('tool')} {_short(target, 80)}".strip(), "at": at}
        if kind == "text" and part.get("text"):
            return {"text": "回复：" + _short(part["text"], 80), "at": at}
        return {"text": "思考中", "at": at}
    return None


# ── AutoSwarm calls ──────────────────────────────────────────────────────

def _approval_summary(native):
    """Best-effort one-liner for a native approval request (shapes differ per provider)."""
    if not isinstance(native, dict):
        return None
    for key in ("command", "title", "permission", "tool_name", "reason", "message"):
        value = native.get(key)
        if isinstance(value, list):
            value = " ".join(map(str, value))
        if isinstance(value, str) and value.strip():
            return " ".join(value.split())[:120]
    params = native.get("params") if isinstance(native.get("params"), dict) else None
    return _approval_summary(params) if params else None


def _swarm_read_json(path):
    try:
        from autoswarm.records import read_json as rj
        return rj(path)
    except ImportError:
        return read_json(path)


def _inspect_all(frozen=None):
    """(task, inspection) for every call. A call listed in `frozen` is not inspected again: its inspection comes back as None."""
    if Records is None:
        return
    seen = set()
    for home in AUTOSWARM_HOMES:
        if not (home / "calls").exists():
            continue
        records = Records(home)
        for path in sorted((home / "calls").glob("call_*")):
            cid = path.name
            if cid in seen:
                continue
            seen.add(cid)
            if frozen is not None and cid in frozen:      # finished long ago: nothing on disk is read for it
                yield {"call_id": cid}, None
                continue
            try:
                task = _swarm_read_json(path / "task.json")
            except OSError:
                continue
            if not task or not task.get("call_id"):
                continue
            try:
                yield task, swarm_engine.inspect_call(records, task["call_id"])
            except Exception as exc:
                yield task, {"state": "unknown", "error": str(exc)}


# ── DeepSeek Harness (dsh) ───────────────────────────────────────────────
# DSH keeps one zstd-compressed JSONL per session under ~/.dsh/sessions/<workspace>/<session-id>/. It records
# tokens per model message but no money, so amounts are exact only where a provider has a balance API
# (DeepSeek) and otherwise an estimate from the tokens and a price the user entered once.
DSH_HOME = Path(os.environ.get("DSH_HOME") or HOME / ".dsh")
DSH_SESSION_FILE = "session.v4.jsonl.zstd"
DEEPSEEK_BALANCE_URL = "https://api.deepseek.com/user/balance"
_dsh_cache = {}
_dsh_lock = threading.Lock()
DSH_LABELS = {"deepseek": "DeepSeek", "anthropic": "Claude", "openai": "OpenAI / Codex"}
DSH_ORDER = ["deepseek", "anthropic", "openai"]


def _zstd_decompress(data):
    """Bytes of a zstd stream, or None when no decoder is installed (pip install zstandard)."""
    try:
        import zstandard
        return zstandard.ZstdDecompressor().stream_reader(io.BytesIO(data)).read()
    except ImportError:
        pass
    try:
        from compression import zstd   # Python 3.14+
        return zstd.decompress(data)
    except ImportError:
        return None


def _zstd_text(path):
    """An open text stream over a zstd file, decompressed as it is read (never the whole file in memory), or None
    when no decoder is installed. The caller closes it."""
    try:
        import zstandard
        fh = open(path, "rb")
        try:
            return io.TextIOWrapper(io.BufferedReader(zstandard.ZstdDecompressor().stream_reader(fh)), encoding="utf-8", errors="replace")
        except Exception:
            fh.close()
            raise
    except ImportError:
        pass
    try:
        from compression import zstd   # Python 3.14+
        return io.TextIOWrapper(zstd.ZstdFile(path), encoding="utf-8", errors="replace")
    except ImportError:
        return None


def _zstd_probe():
    try:
        import zstandard  # noqa: F401
        return True
    except ImportError:
        pass
    try:
        from compression import zstd  # noqa: F401
        return True
    except ImportError:
        return False


def _safe_lines(stream):
    """Lines of a stream; a file cut off mid-write ends the loop instead of raising. Closes the stream."""
    try:
        for line in stream:
            yield line
    except Exception:
        return
    finally:
        try:
            stream.close()
        except Exception:
            pass


def _dsh_time(t, created_ms):
    """A record time as unix seconds: epoch ms, epoch s, or an offset in ms from the session start."""
    if not isinstance(t, (int, float)):
        return None
    if t > 1e12:
        return t / 1000
    if t > 1e9:
        return float(t)
    return (created_ms + t) / 1000 if created_ms else None


def parse_dsh_session(path):
    """{id, cwd, provider, model, effort, tokens, events:[(ts, cumulative total)], msgs:[(ts, provider, model, in, out, cache_r, cache_w)]}."""
    try:
        st = path.stat()
    except OSError:
        return None
    stamp = (st.st_mtime_ns, st.st_size)
    with _dsh_lock:
        hit = _dsh_cache.get(str(path))
        if hit and hit[0] == stamp:
            return hit[1]
    try:
        stream = _zstd_text(path)
    except OSError:
        return None
    if stream is None:
        return None
    info = {"id": path.parent.name, "cwd": None, "provider": None, "model": None, "effort": None, "tokens": 0, "events": [], "msgs": [], "headers": []}
    created_ms, cum = None, 0
    for line in _safe_lines(stream):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        typ, data = rec.get("type"), rec.get("data") if isinstance(rec.get("data"), dict) else {}
        if typ == "session":
            c = rec.get("createdAt")
            created_ms = (c if c > 1e12 else c * 1000) if isinstance(c, (int, float)) else None
            info["cwd"] = rec.get("cwd")
        elif typ == "request/header":
            cfg = (data.get("header") or {}).get("config") or {}
            info["provider"], info["model"] = cfg.get("provider") or info["provider"], cfg.get("model") or info["model"]
            info["effort"] = cfg.get("reasoningEffort") or info["effort"]
            info["headers"].append((_dsh_time(rec.get("time"), created_ms), cfg.get("provider"), cfg.get("model"), cfg.get("reasoningEffort")))
        elif typ == "assistant/message":
            u = data.get("usage") or {}
            n = lambda k: int(u.get(k) or 0) if isinstance(u.get(k), (int, float)) else 0
            inp, out, cr, cw = n("inputTokens"), n("outputTokens"), n("cacheReadTokens"), n("cacheWriteTokens")
            total = n("totalTokens") or inp + out + cr + cw
            src = (data.get("message") or {}).get("source") or {}
            prov, model = src.get("provider") or info["provider"], src.get("model") or info["model"]
            ts = _dsh_time(rec.get("time"), created_ms)
            cum += total
            if ts:
                info["events"].append((ts, cum))
            info["msgs"].append((ts, prov, model, inp, out, cr, cw))
    info["tokens"] = cum
    info["events"].sort()
    with _dsh_lock:
        _dsh_cache[str(path)] = (stamp, info)
    return info


def dsh_files():
    files = {p.parent.name: p for p in DSH_HOME.glob(f"sessions/*/*/{DSH_SESSION_FILE}")} if DSH_HOME.is_dir() else {}
    live = {str(p) for p in files.values()}
    with _dsh_lock:
        for gone in [k for k in _dsh_cache if k not in live]:
            _dsh_cache.pop(gone, None)
    return files


def dsh_session(session_id):
    files = dsh_files()
    path = files.get(session_id) or files.get("session-" + str(session_id)) or files.get(str(session_id).replace("session-", "", 1))
    return parse_dsh_session(path) if path else None


def dsh_route(provider):
    """How DSH signs in to the model: the DeepSeek account login or an API key. Billing is per token either way."""
    if not provider:
        return None
    return "account" if str(provider).startswith("deepseek-account") else "api"


def dsh_call_config(sess, start, end):
    """(provider, model, effort) DSH actually ran for one call: the messages and request headers inside its time window,
    else the last header before it. The session-wide values are only a fallback, since a session spans many calls."""
    if not sess or not start:
        return None, None, None
    lo, hi = start - 5, (end or time.time()) + 3
    seen = {}
    for ts, prov, model, *_ in sess.get("msgs", []):
        if ts and lo <= ts <= hi and model:
            seen[(prov, model)] = seen.get((prov, model), 0) + 1
    prov, model = max(seen, key=seen.get) if seen else (None, None)
    heads = [h for h in sess.get("headers", []) if h[0]]
    inside = [h for h in heads if lo <= h[0] <= hi]
    before = [h for h in heads if h[0] < lo]
    h = (inside or before or [None])[-1]
    if h:
        prov, model = prov or h[1], model or h[2]
    return prov, model, (h[3] if h else None)


def dsh_model(raw, session=None):
    """(provider, model name, effort) for a call: AutoSwarm's record first, the session's own config as the fallback."""
    prov, name = None, raw
    if raw and "/" in raw:
        prov, name = raw.split("/", 1)
    s = session or {}
    return prov or s.get("provider"), name or s.get("model"), s.get("effort")


def _dsh_price(pid):
    return ((read_json(CONFIG_FILE) or {}).get("dsh_prices") or {}).get(pid)


def _cost(split, price):
    """Estimated money for a token split at per-million prices. Cache prices default to the input price (an upper bound)."""
    if not price or price.get("input") is None:
        return None
    rate = {k: float(price.get(k) if price.get(k) is not None else price["input"]) for k in ("input", "output", "cache_read", "cache_write")}
    return sum(split.get(k, 0) * rate[k] for k in rate) / 1e6


def dsh_configured_providers():
    """Vendors DSH is routed to, read from its profile config: providers → <vendor>, plus the default model's provider."""
    found = set()
    for f in sorted(DSH_HOME.glob("profiles/*/*.yml")) if DSH_HOME.is_dir() else []:
        try:
            lines = f.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            continue
        for i, line in enumerate(lines):
            m = re.match(r"^\s*provider:\s*['\"]?([A-Za-z0-9_-]+)", line)
            if m:
                found.add(m.group(1))
            m = re.match(r"^(\s*)providers:\s*$", line)
            if not m:
                continue
            base, child = len(m.group(1)), None
            for nxt in lines[i + 1:]:
                if not nxt.strip() or nxt.lstrip().startswith("#"):
                    continue
                ind = len(nxt) - len(nxt.lstrip())
                if ind <= base:
                    break
                child = child if child is not None else ind
                k = re.match(r"^\s*([A-Za-z0-9_-]+):\s*$", nxt)
                if k and ind == child:
                    found.add(k.group(1))
    return {"deepseek" if p.startswith("deepseek") else p for p in found}


def _dsh_api_env_name():
    """The environment variable DSH is told to read the DeepSeek key from (providers → deepseek → apiKeyEnv)."""
    for f in sorted(DSH_HOME.glob("profiles/*/*.yml")) if DSH_HOME.is_dir() else []:
        try:
            lines = f.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            continue
        for i, line in enumerate(lines):
            m = re.match(r"^(\s*)deepseek:\s*$", line)
            if not m:
                continue
            indent = len(m.group(1))
            for nxt in lines[i + 1:]:
                if nxt.strip() and len(nxt) - len(nxt.lstrip()) <= indent:
                    break
                k = re.match(r"^\s*apiKeyEnv:\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)", nxt)
                if k:
                    return k.group(1)
    return None


def deepseek_key():
    """(api key, where it came from). The key itself never leaves this process except to api.deepseek.com."""
    key = (read_json(CONFIG_FILE) or {}).get("deepseek_api_key")
    if key:
        return key, "config.json"
    for name in filter(None, (_dsh_api_env_name(), "DEEPSEEK_API_KEY")):
        if os.environ.get(name):
            return os.environ[name], "环境变量 " + name
    return None, None


BALANCE_FILE = DATA / "deepseek-balance.json"


def bump_deepseek_total(cur, value):
    config = read_json(CONFIG_FILE) or {}
    config.setdefault("deepseek_total", {})[cur] = value
    config.setdefault("dsh_credit", {})["deepseek"] = value
    try:
        tmp = CONFIG_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, CONFIG_FILE)
    except OSError:
        pass


def deepseek_balance(key):
    """DeepSeek's own balance, per currency, plus the money spent since the island first saw the account."""
    req = urllib.request.Request(DEEPSEEK_BALANCE_URL, headers={"Authorization": "Bearer " + key, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as response:
            data = json.loads(response.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        return {"ok": False, "error": {401: "invalid_key", 402: "insufficient", 429: "rate_limited"}.get(exc.code, f"http_{exc.code}")}
    except Exception as exc:
        return {"ok": False, "error": "network", "detail": type(exc).__name__}
    cfg = read_json(CONFIG_FILE) or {}
    totals, recharge = cfg.get("deepseek_total") or {}, (cfg.get("dsh_recharge") or {}).get("deepseek")
    track = read_json(BALANCE_FILE) or {}
    rows = []
    for b in data.get("balance_infos") or []:
        cur = b.get("currency") or "CNY"
        try:
            total, granted, topped = float(b.get("total_balance")), float(b.get("granted_balance") or 0), float(b.get("topped_up_balance") or 0)
        except (TypeError, ValueError):
            continue
        t = track.setdefault(cur, {"first_total": total, "first_at": time.time(), "last_total": total, "spent": 0.0})
        if total < t["last_total"]:
            t["spent"] += t["last_total"] - total        # a drop is spending
        elif total - t["last_total"] > 0.005 and totals.get(cur):
            # a rise is a top-up: add it to the cumulative credited total so "used" and the ring stay right
            totals[cur] = round(float(totals[cur]) + total - t["last_total"], 2)
            bump_deepseek_total(cur, totals[cur])
        t["last_total"] = total
        total_in = totals.get(cur)
        used = max(0.0, total_in - total) if total_in else t["spent"]
        ring_total = recharge or (total_in if total_in else total + t["spent"])     # one top-up if the user filled it in; else everything seen so far
        rows.append({"currency": cur, "total": total, "granted": granted, "topped_up": topped, "used": used,
                     "used_source": "total" if total_in else "tracked", "since": None if total_in else t["first_at"],
                     "credit_total": total_in, "recharge": recharge, "ring_total": ring_total,
                     "remaining_pct": round(max(0.0, min(100.0, total / ring_total * 100))) if ring_total > 0 else None})
    try:
        DATA.mkdir(parents=True, exist_ok=True)
        tmp = BALANCE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(track), encoding="utf-8")
        os.replace(tmp, BALANCE_FILE)
    except OSError:
        pass
    return {"ok": True, "available": data.get("is_available"), "rows": rows, "fetched_at": time.time()}


def self_cmd():
    """The command that runs this script, spelled with this machine's real paths (for hints shown to the user)."""
    exe = Path(sys.executable)
    exe = exe.with_name("python.exe") if exe.name.lower() == "pythonw.exe" and exe.with_name("python.exe").exists() else exe
    return f'& "{exe}" "{Path(__file__).resolve()}"'


# Reference list prices per million tokens, used until the user enters their own. Claude prices are Anthropic's
# first-party rates; DeepSeek's come from third-party summaries of its list price (USD, promotions not applied),
# so treat every number derived from them as an estimate. Cache reads default to 0.1x input and cache writes to 1.25x.
DEFAULT_PRICES = [
    (r"claude-(fable|mythos)", {"input": 10, "output": 50, "cache_read": 0.25, "cache_write": 12.5}),
    (r"claude-opus-5-5", {"input": 4, "output": 20, "cache_read": 0.2, "cache_write": 5}),
    (r"claude-opus", {"input": 5, "output": 25, "cache_read": 0.5, "cache_write": 6.25}),
    (r"claude-sonnet-5", {"input": 2, "output": 10, "cache_read": 0.2, "cache_write": 2.5}),
    (r"claude-sonnet", {"input": 3, "output": 15, "cache_read": 0.3, "cache_write": 3.75}),
    (r"claude-haiku-5", {"input": 0.1, "output": 0.5, "cache_read": 0.01, "cache_write": 0.125}),
    (r"claude-haiku", {"input": 1, "output": 5, "cache_read": 0.1, "cache_write": 1.25}),
    # OpenAI list prices from third-party price trackers (the official page could not be read), USD per 1M tokens
    (r"gpt-6(\.\d+)?-astra", {"input": 10, "output": 50, "cache_read": 1}),
    (r"gpt-6(\.\d+)?-sol", {"input": 2, "output": 10, "cache_read": 0.1}),
    (r"gpt-6(\.\d+)?-terra", {"input": 1, "output": 5, "cache_read": 0.05}),
    (r"gpt-5(\.\d+)?-terra", {"input": 2, "output": 12, "cache_read": 0.2}),
    (r"deepseek.*pro", {"input": 1.74, "output": 3.48, "cache_read": 0.145}),
    (r"deepseek", {"input": 0.14, "output": 0.28, "cache_read": 0.028}),
]


def price_for(model, user):
    """(price dict, 'custom' | 'default' | None). A price the user entered for the vendor wins over the list price."""
    if user and user.get("input") is not None:
        return user, "custom"
    for pattern, price in DEFAULT_PRICES:
        if re.search(pattern, str(model or ""), re.I):
            return {**price, "currency": "USD"}, "default"
    return None, None


def _msg_cost(price, inp, out, cr, cw):
    i = float(price["input"])
    rate = {"input": i, "output": float(price.get("output") if price.get("output") is not None else i),
            "cache_read": float(price.get("cache_read") if price.get("cache_read") is not None else i * 0.1),
            "cache_write": float(price.get("cache_write") if price.get("cache_write") is not None else i * 1.25)}
    return (inp * rate["input"] + out * rate["output"] + cr * rate["cache_read"] + cw * rate["cache_write"]) / 1e6


def dsh_snapshot():
    """Everything the DeepSeek Harness block needs; present=False hides it on machines without DSH."""
    files = dsh_files()
    key, key_from = deepseek_key()
    present = DSH_HOME.is_dir() or bool(key)
    out = {"present": present, "zstd": _zstd_probe(), "sessions": len(files), "providers": [], "key_from": key_from,
           "key_env": _dsh_api_env_name(), "balance": None, "cmd": self_cmd()}
    if not present:
        return out
    config = read_json(CONFIG_FILE) or {}
    now = time.time()
    today, week = local_day(now), {local_day(now - i * 86400) for i in range(7)}
    month = local_day(now)[:7]
    blank = lambda: {"today": 0, "week": 0, "month": 0, "all": 0, "c_month": 0.0, "c_all": 0.0, "priced": 0, "sources": set(), "cur": None, "models": {}}
    acc = {}
    for path in files.values():
        if now - path.stat().st_mtime > 400 * 86400:
            continue
        s = parse_dsh_session(path)
        for ts, prov, model, inp, out_t, cr, cw in (s or {}).get("msgs", []):
            prov = "deepseek" if str(prov).startswith("deepseek") else prov     # account login and API key bill the same account
            a = acc.setdefault(prov or "?", blank())
            tot = inp + out_t + cr + cw
            a["all"] += tot
            price, src = price_for(model, (config.get("dsh_prices") or {}).get(prov))
            cost = _msg_cost(price, inp, out_t, cr, cw) if price else None
            mm = a["models"].setdefault(str(model or "?"), {"tokens": 0, "cost": 0.0, "priced": False, "source": None})
            mm["tokens"] += tot
            if cost is not None:
                mm["cost"] += cost
                mm["priced"], mm["source"] = True, src
            if cost is not None:
                a["priced"] += 1
                a["sources"].add(src)
                a["cur"] = a["cur"] or price.get("currency")
                a["c_all"] += cost
            if ts:
                d = local_day(ts)
                a["today"] += tot if d == today else 0
                a["week"] += tot if d in week else 0
                if d[:7] == month:
                    a["month"] += tot
                    a["c_month"] += cost or 0.0
    for pid in dsh_configured_providers():
        acc.setdefault(pid, blank())
    rank = lambda pid: (DSH_ORDER.index(pid) if pid in DSH_ORDER else len(DSH_ORDER), pid)
    for pid, a in sorted(acc.items(), key=lambda kv: rank(kv[0])):
        user_price = (config.get("dsh_prices") or {}).get(pid)
        sample = {"deepseek": "deepseek", "anthropic": "claude-sonnet-5-5", "openai": "gpt-6.1-sol"}.get(pid)
        known = a["priced"] > 0 or (not a["all"] and (user_price or price_for(sample, None)[0]))   # a configured vendor with no usage yet is "$0", not unknown
        cur = a["cur"] or (user_price or {}).get("currency") or ("USD" if pid in ("deepseek", "anthropic") else "USD")
        card = {"id": pid, "name": DSH_LABELS.get(pid) or provider_name(pid),
                "tokens": {k: a[k] for k in ("today", "week", "month", "all")},
                "price": user_price, "price_source": "custom" if "custom" in a["sources"] or (user_price and not a["sources"]) else ("default" if a["sources"] else ("default" if known else None)),
                "credit_cfg": (config.get("dsh_credit") or {}).get(pid), "recharge_cfg": (config.get("dsh_recharge") or {}).get(pid), "currency": cur,
                "cost_month": a["c_month"] if known else None, "cost_all": a["c_all"] if known else None,
                "models": sorted(({"model": k, "tokens": v["tokens"], "cost": v["cost"] if v["priced"] else None, "source": v["source"]} for k, v in a["models"].items()),
                                 key=lambda m: -(m["cost"] or 0) - m["tokens"] * 1e-12)[:8]}
        credit, recharge = card["credit_cfg"], card["recharge_cfg"]
        anchor = (config.get("dsh_anchor") or {}).get(pid)
        if anchor and card["cost_all"] is not None:
            # calibrated to a real balance: that balance minus what was spent since (scaled by the learned factor)
            spent = max(0.0, card["cost_all"] - float(anchor.get("cost", 0))) * float(anchor.get("factor") or 1.0)
            card["remaining"] = max(0.0, float(anchor["balance"]) - spent)
            card["anchor"] = {"balance": anchor["balance"], "factor": anchor.get("factor") or 1.0}
            card["credit"] = credit
            denom = float(recharge or credit or anchor["balance"])
            card["remaining_pct"] = round(max(0.0, min(100.0, card["remaining"] / denom * 100)))
            out["providers"].append(card)
            continue
        base = credit or recharge          # cumulative top-ups; with only a per-top-up amount, treat that as everything credited
        if base and card["cost_all"] is not None:
            card["credit"] = credit
            card["remaining"] = max(0.0, float(base) - card["cost_all"])
            card["remaining_pct"] = round(max(0.0, min(100.0, card["remaining"] / float(recharge or credit) * 100)))   # the ring's full circle is one top-up
        out["providers"].append(card)
    out["tokens_today"] = sum(a["today"] for a in acc.values())
    out["tokens_week"] = sum(a["week"] for a in acc.values())
    if key:
        out["balance"] = cached("deepseek-balance:" + (key_from or ""), 60, lambda: deepseek_balance(key))
        if not (out["balance"] or {}).get("ok"):
            _ttl_cache.pop("deepseek-balance:" + (key_from or ""), None)     # never keep a failure around
    return out


_call_frozen = {}        # call_id -> its finished call record; a call that ended a while ago never changes


def calls_snapshot(codex_sessions, opencode_sessions):
    calls = []
    for task, info in _inspect_all(_call_frozen):
        if info is None:
            calls.append(_call_frozen[task["call_id"]])
            continue
        result = info.get("result")
        approvals = info.get("approvals") or []
        if info["state"] == "returned":
            state = (result or {}).get("outcome") or "completed"
        elif info["state"] == "running":
            state = "waiting" if approvals else "running"
        elif info["state"] == "interrupted":
            state = "lost"
        else:
            state = info["state"]
        session = info.get("native_session_id")
        created = iso_to_ts(task.get("created_at"))
        finished = iso_to_ts((result or {}).get("finished_at"))
        # Tokens of THIS call only: how much the conversation's counter grew while it ran. The same agent
        # (conversation) is reused for many rounds, so its running total says nothing about one round.
        usage = None
        end = finished or time.time()
        if task["provider"] == "codex" and session in codex_sessions and codex_sessions[session]["tokens"]:
            sess = codex_sessions[session]
            delta = gain(sess.get("events"), created or 0, end) if created else None
            usage = {"tokens": delta, "cost": None, "scope": "call", "session_tokens": sess["tokens"].get("total_tokens")} if delta is not None else \
                    {"tokens": sess["tokens"].get("total_tokens"), "cost": None, "scope": "session"}
        dsh = None
        if task["provider"] == "dsh":
            dsh = dsh_session(session) if session else None
            if dsh:
                delta = gain(dsh["events"], created, end) if created and dsh["events"] else None
                usage = ({"tokens": delta, "cost": None, "scope": "call", "session_tokens": dsh["tokens"]} if delta is not None
                         else {"tokens": dsh["tokens"], "cost": None, "scope": "session"})
        elif task["provider"] == "opencode" and session in opencode_sessions:
            s = opencode_sessions[session]
            if s.get("events") and created:
                usage = {"tokens": gain(s["events"], created, end, 1), "cost": gain(s["events"], created, end, 2), "scope": "call",
                         "session_tokens": s["tokens"]}
            else:
                usage = {"tokens": s["tokens"], "cost": s["cost"], "scope": "session"}
        activity = None
        if state in ("running", "waiting") and session:
            if task["provider"] == "codex" and session in codex_sessions:
                activity = codex_activity(codex_sessions[session]["path"])
            elif task["provider"] == "opencode":
                activity = opencode_activity(session)
        selection = task.get("native_options") or {}
        model_raw, effort_raw, route = task.get("model") or selection.get("model"), task.get("effort") or selection.get("variant"), None
        if task["provider"] == "codex":
            route = codex_route(task)
            sess = codex_sessions.get(session) or {}
            model_raw, effort_raw = model_raw or sess.get("model"), effort_raw or sess.get("effort")   # Codex default model: read from its session file
        if task["provider"] == "dsh":
            wp, wm, we = dsh_call_config(dsh, created, finished)      # what DSH really ran for this call
            prov, model_raw, eff = dsh_model(model_raw, dsh)
            if wm:
                prov, model_raw = wp or prov, wm
            effort_raw, route = we or effort_raw or eff, dsh_route(prov)
            if prov and not str(prov).startswith("deepseek"):
                model_raw = f"{prov}/{model_raw}"        # a non-DeepSeek model run through DSH keeps its vendor visible
        calls.append({
            "call_id": task["call_id"],
            "agent_id": task.get("agent_id") or task["call_id"],
            "provider": task["provider"],
            "name": (task.get("communication") or {}).get("name"),
            "model": model_raw,
            "effort": effort_raw,
            "route": route,
            "workspace": task.get("workspace"),
            "prompt": (task.get("prompt") or "").lstrip("\ufeff"),
            "content": (result or {}).get("content") or "",
            "error": (result or {}).get("error"),
            "state": state,
            "created_at": created,
            "finished_at": finished,
            "session": session,
            "usage": usage,
            "activity": activity,
            "approvals": [{"request_id": a.get("request_id"), "kind": a.get("kind"), "created_at": iso_to_ts(a.get("created_at")),
                           "summary": _approval_summary(a.get("native_request"))} for a in approvals],
            "probe": "AUTOSWARM_CHECK_" in (task.get("prompt") or ""),
        })
        done = calls[-1]
        if done["finished_at"] and done["state"] in ("completed", "failed", "cancelled") and time.time() - done["finished_at"] > 900 and not done["approvals"]:
            _call_frozen[done["call_id"]] = _slim_call(done)      # keep memory small: the long texts are never needed again
    calls.sort(key=lambda c: c["created_at"] or 0)
    rounds = {}
    probes = {c["agent_id"] for c in calls if c["probe"]}
    later = {}  # agent key -> newest call seen so far, walking backwards in time
    for c in calls:
        rounds[c["agent_id"]] = rounds.get(c["agent_id"], 0) + 1
        c["round"] = rounds[c["agent_id"]]
        c["probe"] = c["agent_id"] in probes
    # A failure is superseded once the same agent (same name, or the same conversation) was dispatched again.
    for c in reversed(calls):
        key = c["name"] or c["agent_id"]
        c["superseded"] = c["state"] in BAD_STATES and key in later
        later.setdefault(key, c)
        later.setdefault(c["agent_id"], c)
    calls.reverse()
    return calls


_ttl_cache = {}
_ttl_lock = threading.Lock()


_ttl_refreshing = set()
_ttl_keylocks = {}


def _ttl_refresh(key, fn):
    try:
        value = fn()
        with _ttl_lock:
            _ttl_cache[key] = (time.time(), value)
    except Exception:
        pass
    finally:
        with _ttl_lock:
            _ttl_refreshing.discard(key)


def cached(key, ttl, fn):
    """Fresh value within ttl; after that the old value is returned at once while one background thread refreshes it,
    so a slow scan never makes a page request wait (only the very first call has to)."""
    with _ttl_lock:
        hit = _ttl_cache.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
        if hit:
            if key not in _ttl_refreshing:
                _ttl_refreshing.add(key)
                threading.Thread(target=_ttl_refresh, args=(key, fn), daemon=True).start()
            return hit[1]
    with _ttl_lock:
        klock = _ttl_keylocks.setdefault(key, threading.Lock())
    with klock:                          # several first requests (and the warm-up) wait for one computation, not each run their own
        with _ttl_lock:
            hit = _ttl_cache.get(key)
            if hit and time.time() - hit[0] < ttl:
                return hit[1]
        value = fn()
        with _ttl_lock:
            _ttl_cache[key] = (time.time(), value)
        return value


BAD_STATES = ("failed", "lost", "cancelled", "unknown")

# ── Dismissed anomalies ───────────────────────────────────────────────────
# "Clearing" an anomaly only hides it here (island + dashboard share this list); AutoSwarm's own
# records are never touched, and anything can be restored.
DISMISSED_FILE = DATA / "island-dismissed.json"
DISMISSED_KEEP = 2000
_dismiss_lock = threading.Lock()


def dismissed_ids():
    value = read_json(DISMISSED_FILE)
    return [str(x) for x in value] if isinstance(value, list) else []


def set_dismissed(add=(), remove=(), clear=False):
    with _dismiss_lock:
        ids = [] if clear else dismissed_ids()
        drop = {str(x) for x in remove}
        ids = [x for x in ids if x not in drop]
        for x in map(str, add):
            if x not in ids:
                ids.append(x)
        ids = ids[-DISMISSED_KEEP:]
        DATA.mkdir(parents=True, exist_ok=True)
        tmp = DISMISSED_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(ids), encoding="utf-8")
        os.replace(tmp, DISMISSED_FILE)
    return ids


def unresolved(c):
    """An anomaly still worth a look: failed / lost / cancelled, not retried since, not dismissed."""
    return c["state"] in BAD_STATES and not c.get("superseded") and not c.get("dismissed")


def codex_tokens(codex_sessions):
    """Codex tokens used today / in the last 7 local days, from the per-session counters."""
    now = time.time()
    today = local_day(now)
    week = {local_day(now - i * 86400) for i in range(7)}
    days = {}
    for sess in codex_sessions.values():
        for day, n in counter_days(sess.get("events")).items():
            days[day] = days.get(day, 0) + n
    return {"tokens_today": days.get(today, 0), "tokens_week": sum(n for d, n in days.items() if d in week)}


_META_LINE = re.compile(r"^(model|effort|provider|route|cwd|workspace|role|name|agent|reasoning|variant|temperature|模型|思考|角色)\s*[:=：]", re.I)


def _task_line(text, limit=90):
    """The first line that says what the task is: skips "model: …" style headers and markdown marks."""
    for line in (text or "").lstrip("\ufeff").splitlines():
        line = re.sub(r"^[#>*\-\s]+|\*\*", "", line).strip()
        if line and not _META_LINE.match(line) and not re.fullmatch(r"[-=_`~\s]+", line):
            return line if len(line) <= limit else line[:limit] + "…"
    return _first_line(text, limit)


def _first_line(text, limit=90):
    for line in (text or "").lstrip("\ufeff").splitlines():
        if line.strip():
            line = line.strip()
            return line if len(line) <= limit else line[:limit] + "…"
    return ""


# ---- Claude's own sub-agents (Task / Agent tool): ~/.claude/projects/<project>/<session>/subagents/agent-*.jsonl ----
_csub_cache = {}


_TOOL_VERB = {"Bash": "跑命令", "PowerShell": "跑命令", "Read": "读", "Edit": "改", "MultiEdit": "改", "Write": "写", "NotebookEdit": "改",
              "Grep": "搜", "Glob": "找文件", "WebFetch": "看网页", "WebSearch": "搜网页", "Agent": "派子 agent", "Task": "派子 agent",
              "TodoWrite": "列待办", "TaskCreate": "列待办", "TaskUpdate": "更新待办"}
_TOOL_QUIET = {"SubagentHandback": "整理结果回报", "StructuredOutput": "整理结果回报", "ToolSearch": "加载工具"}


def _tool_brief(name, inp):
    inp = inp if isinstance(inp, dict) else {}
    if name in _TOOL_QUIET:
        return _TOOL_QUIET[name]
    if name in ("Agent", "Task"):
        arg = inp.get("description") or ""
    elif inp.get("file_path"):
        arg = os.path.basename(str(inp["file_path"]).rstrip("/\\"))
    else:
        arg = inp.get("command") or inp.get("pattern") or inp.get("query") or inp.get("url") or \
            os.path.basename(str(inp.get("path") or "").rstrip("/\\")) or inp.get("description") or ""
    return _TOOL_VERB.get(name, name or "工具") + (" " + _short(arg, 60) if arg else "")


_roles_cache = {}


def _csub_parent_roles(session_file):
    """agentId → the Agent/Task tool call that spawned each sub-agent, read from the parent session.
    That file is large and grows all the time, so only the bytes added since the last call are read."""
    key = str(session_file)
    st = _roles_cache.get(key)
    try:
        size = os.path.getsize(session_file)
    except OSError:
        return {}
    if not st or size < st["off"]:
        st = _roles_cache[key] = {"off": 0, "uses": {}, "out": {}}
    if size > st["off"]:
        try:
            with open(session_file, "rb") as fh:
                fh.seek(st["off"])
                data = fh.read(size - st["off"])
        except OSError:
            return st["out"]
        cut = data.rfind(b"\n") + 1            # leave a half-written last line for next time
        st["off"] += cut
        uses, out = st["uses"], st["out"]
        for raw in data[:cut].split(b"\n"):
            if b"agentId" not in raw and b'"Agent"' not in raw and b'"Task"' not in raw:
                continue
            try:
                row = json.loads(raw)
            except ValueError:
                continue
            content = (row.get("message") or {}).get("content")
            for blk in content if isinstance(content, list) else []:
                if not isinstance(blk, dict):
                    continue
                if blk.get("type") == "tool_use" and blk.get("name") in ("Agent", "Task") and isinstance(blk.get("input"), dict):
                    spec = {k: str(blk["input"].get(k) or "")[:200] for k in ("description", "subagent_type")}    # not the whole prompt
                    uses[blk.get("id")] = spec
                    out["prompt:" + str(blk["input"].get("prompt") or "").strip()[:300]] = spec
                elif blk.get("type") == "tool_result":
                    res = row.get("toolUseResult")
                    aid = res.get("agentId") if isinstance(res, dict) else None
                    if aid and blk.get("tool_use_id") in uses:
                        out[aid] = uses[blk["tool_use_id"]]
    return st["out"]


def _csub_scan(path):
    tokens, model, first_ts, last_ts, prompt, last_act, agent_id, n_tool = 0, None, None, None, "", None, None, 0
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                ts = iso_to_ts(row.get("timestamp"))
                if ts:
                    first_ts, last_ts = first_ts or ts, ts
                agent_id = agent_id or row.get("agentId")
                msg = row.get("message") or {}
                content = msg.get("content")
                if row.get("type") == "user" and not prompt:
                    text = content if isinstance(content, str) else next((b.get("text") for b in content or [] if isinstance(b, dict) and b.get("type") == "text"), "")
                    prompt = text or ""
                if row.get("type") == "assistant":
                    u = msg.get("usage") or {}
                    tokens += sum(int(u.get(k) or 0) for k in ("input_tokens", "output_tokens", "cache_creation_input_tokens"))
                    model = msg.get("model") or model
                    for b in content if isinstance(content, list) else []:
                        if b.get("type") == "tool_use":
                            n_tool += 1
                            last_act = {"text": _tool_brief(b.get("name"), b.get("input")), "at": ts}
                        elif b.get("type") == "text" and (b.get("text") or "").strip():
                            last_act = {"text": "回复：" + _short(b["text"].strip(), 80), "at": ts}
                        elif b.get("type") == "thinking":
                            last_act = {"text": "思考中", "at": ts}
    except OSError:
        return None
    return {"tokens": tokens, "model": model, "first_ts": first_ts, "last_ts": last_ts, "prompt": prompt, "activity": last_act, "agent_id": agent_id, "tools": n_tool}


def claude_subagents(window=2 * 86400, limit=40, running_within=120):
    """Recently active Claude sub-agents with role, model, tokens and what they are doing right now. Never raises."""
    try:
        now, found = time.time(), []
        for path in CLAUDE_PROJECTS.glob("*/*/subagents/agent-*.jsonl"):
            try:
                st = path.stat()
            except OSError:
                continue
            if now - st.st_mtime < window:
                found.append((st.st_mtime, path, st))
        found.sort(key=lambda x: x[0], reverse=True)
        roles, out = {}, []
        for mtime, path, st in found[:limit]:
            key = str(path)
            hit = _csub_cache.get(key)
            if not hit or hit[0] != (st.st_mtime, st.st_size):
                info = _csub_scan(path)
                if info is None:
                    continue
                _csub_cache[key] = hit = ((st.st_mtime, st.st_size), info)
            info = hit[1]
            session_dir = path.parent.parent
            session_file = session_dir.with_suffix(".jsonl")
            if str(session_file) not in roles:
                roles[str(session_file)] = _csub_parent_roles(session_file) if session_file.exists() else {}
            aid = info.get("agent_id") or path.stem.replace("agent-", "")
            spec = roles[str(session_file)].get(aid) or {}
            meta = read_json(path.with_suffix(".meta.json")) or {}
            role = spec.get("subagent_type") or meta.get("agentType") or "子 agent"
            if not spec:      # still running: the parent has no tool_result yet, so match the Agent call by its prompt
                spec = roles[str(session_file)].get("prompt:" + (info["prompt"] or "").strip()[:300]) or {}
            desc = spec.get("description") or meta.get("description") or _task_line(info["prompt"], 60)
            idle = now - mtime
            out.append({"id": aid, "role": role, "name": desc, "task": _task_line(info["prompt"], 90), "model": info["model"],
                        "tokens": info["tokens"], "tools": info["tools"], "state": "running" if idle < running_within else "completed",
                        "started_at": info["first_ts"], "last_at": info["last_ts"] or mtime, "activity": info["activity"] if idle < running_within else None,
                        "project": session_dir.parent.name, "session": session_dir.name})
        for key in [k for k in _csub_cache if k not in {str(p) for _, p, _ in found}]:
            _csub_cache.pop(key, None)
        for key in [k for k in _roles_cache if k not in roles]:
            _roles_cache.pop(key, None)
        return out
    except Exception:
        return []


def delegation_summary(calls):
    """Everything dispatched so far, grouped by sub-agent (the name, or the conversation when unnamed)."""
    real = [c for c in calls if not c["probe"]]
    agents, today = {}, local_day(time.time())
    totals = {"calls": 0, "completed": 0, "failed": 0, "failed_total": 0, "running": 0, "tokens": 0, "cost": 0.0,
              "calls_today": 0, "tokens_today": 0, "by_provider": {}, "approx": False, "first_at": None}
    for c in sorted(real, key=lambda c: c["created_at"] or 0):
        key = f'{c["provider"]}|{c["name"] or c["agent_id"]}'
        a = agents.setdefault(key, {"key": key, "name": c["name"], "agent_id": c["agent_id"], "provider": c["provider"],
                                    "model": None, "effort": None, "route": None, "rounds": 0, "completed": 0, "failed": 0, "failed_total": 0, "running": 0,
                                    "tokens": 0, "cost": 0.0, "approx": False, "first_at": c["created_at"], "last_at": None,
                                    "last_state": None, "last_task": ""})
        u = c.get("usage") or {}
        a["rounds"] += 1
        a["model"], a["effort"], a["route"] = c["model"] or a["model"], c["effort"] or a["effort"], c.get("route") or a["route"]
        a["last_at"], a["last_state"], a["last_task"] = c["created_at"], c["state"], _task_line(c["prompt"])
        if c["state"] == "completed":
            a["completed"] += 1
        elif c["state"] in BAD_STATES:
            a["failed_total"] += 1
            if unresolved(c):
                a["failed"] += 1
        elif c["state"] in ("running", "waiting"):
            a["running"] += 1
        if u.get("scope") == "call" and u.get("tokens") is not None:
            a["tokens"] += u["tokens"]
            a["cost"] += u.get("cost") or 0.0
            if c["created_at"] and local_day(c["created_at"]) == today:
                totals["tokens_today"] += u["tokens"]
            bp = totals["by_provider"].setdefault(c["provider"], {"calls": 0, "tokens": 0, "cost": 0.0})
            bp["tokens"] += u["tokens"]
            bp["cost"] += u.get("cost") or 0.0
        elif u:
            a["approx"] = totals["approx"] = True       # only a conversation-wide total was available
            a["session_tokens"] = u.get("tokens")
        totals["by_provider"].setdefault(c["provider"], {"calls": 0, "tokens": 0, "cost": 0.0})["calls"] += 1
        totals["calls"] += 1
        totals["first_at"] = totals["first_at"] or c["created_at"]
        if c["created_at"] and local_day(c["created_at"]) == today:
            totals["calls_today"] += 1
    for a in agents.values():
        totals["completed"] += a["completed"]
        totals["failed"] += a["failed"]
        totals["failed_total"] += a["failed_total"]
        totals["running"] += a["running"]
        totals["tokens"] += a["tokens"]
        totals["cost"] += a["cost"]
    totals["agents"] = len(agents)
    return {"totals": totals, "agents": sorted(agents.values(), key=lambda a: a["last_at"] or 0, reverse=True)}


def setup_items(claude, codex, dsh):
    """What the user can still do to make the readings accurate: [{id, level: ok|warn|info, title, detail, cmd?, link?}]."""
    items = []
    src = (claude or {}).get("source")
    err = (claude or {}).get("live_error")
    if src == "oauth" and not err:
        items.append({"id": "claude", "level": "ok", "title": "Claude 额度：实时读取"})
    elif err in ("token_expired", "no_login"):
        items.append({"id": "claude", "level": "warn", "title": "Claude 终端登录" + ("已过期" if err == "token_expired" else "还没做"),
                      "detail": "在终端登录一次，灵动岛之后会自动续期，额度才是实时的。", "cmd": "claude auth login"})
    elif src == "desktop":
        items.append({"id": "claude", "level": "info", "title": "Claude 额度来自桌面端记录",
                      "detail": "可能不是最新，也没有重置倒计时。在终端登录 Claude Code 后变成实时。", "cmd": "claude auth login"})
    elif (claude or {}).get("desktop_missing"):
        items.append({"id": "claude", "level": "warn", "title": "没找到 Claude 桌面端的用量数据",
                      "detail": "先在 Claude 桌面端打开 设置 → 用量，等一分钟；还没有就运行这条，它会自动找到并记住位置。", "cmd": claude.get("find_cmd")})
    else:
        items.append({"id": "claude", "level": "warn", "title": "读不到 Claude 额度", "detail": "打开 Claude 桌面端，或在终端登录 Claude Code。", "cmd": "claude auth login"})
    cerr = (codex or {}).get("live_error")
    if cerr:
        text = {"codex_missing": "没找到 codex 命令行，额度可能不是最新。"}.get(cerr, "Codex 实时读取失败，暂用上次运行的记录；多半是网络或代理问题，悬停橙色提示看原因。")
        items.append({"id": "codex", "level": "warn", "title": "Codex 额度不是实时的", "detail": text})
    else:
        items.append({"id": "codex", "level": "ok", "title": "Codex 额度：实时读取"})
    if (dsh or {}).get("present"):
        if not dsh.get("zstd"):
            exe = Path(sys.executable)
            exe = exe.with_name("python.exe") if exe.name.lower() == "pythonw.exe" and exe.with_name("python.exe").exists() else exe
            items.append({"id": "zstd", "level": "warn", "title": "读不到 DSH 的用量记录（缺少解压组件）",
                          "detail": "在灵动岛的环境里装一次 zstandard，装完刷新即可。", "cmd": f'uv pip install --python "{exe}" zstandard'})
        bal = dsh.get("balance")
        if bal and bal.get("ok"):
            items.append({"id": "deepseek", "level": "ok", "title": "DeepSeek 余额：官方接口，精确"})
            row = (bal.get("rows") or [{}])[0]
            if row and not row.get("credit_total"):
                cur = row.get("currency") or "CNY"
                items.append({"id": "deepseek_total", "level": "warn", "title": "填一次 DeepSeek 累计充值额，圆环才是真实总额",
                              "detail": "官方接口只告诉我“现在还剩多少”，不告诉我“一共充过多少”，所以现在的圆环和“已使用”只是从灵动岛第一次读到余额起算的。"
                                        "在 DeepSeek 平台的充值/账单页看一下累计充值（含赠送）多少，在仪表盘 DeepSeek 卡片点“填累计充值额”，或运行下面这条（把数字换成你的）。填完后：满圆环 = 这个总额，已使用 = 总额 − 余额，剩余低于 50% 变黄、低于 20% 变红。",
                              "cmd": f"{self_cmd()} --deepseek-total {cur} 累计充值总额", "link": "https://platform.deepseek.com/top_up"})
        elif bal and not bal.get("ok"):
            items.append({"id": "deepseek", "level": "warn", "title": "DeepSeek 余额读取失败",
                          "detail": {"invalid_key": "密钥无效，重新创建一把并更新环境变量。", "network": "连不上 api.deepseek.com，检查网络或代理。"}.get(bal.get("error"), "错误：" + str(bal.get("error")))})
        else:
            items.append({"id": "deepseek", "level": "warn", "title": "接入 DeepSeek API 密钥，才能显示精确的余额",
                          "detail": "DSH 自己管理的那把密钥读不出来，要给灵动岛单独建一把（同一账户，不多收费）：1) 打开 DeepSeek 开放平台的 API keys，点“创建 API key”并立刻复制；2) 在 PowerShell 运行下面这条；3) 退出灵动岛后重开。密钥只发给 api.deepseek.com。",
                          "cmd": 'setx DEEPSEEK_API_KEY "把密钥粘在这里"', "link": "https://platform.deepseek.com/api_keys"})
        if any(p.get("price_source") == "default" for p in dsh.get("providers", [])):
            items.append({"id": "price", "level": "info", "title": "Claude / DeepSeek 的金额按公开标价估算",
                          "detail": "想更准，在仪表盘「API 额度」卡片里填你的实际单价和充值总额。DeepSeek 的参考价是美元标价，账户是人民币的话建议改。"})
    return items


ARCH_ROLE_KEYS = ("main", "advisor")
_title_cache = {}


def _session_titles(path, st):
    """(titles, last main-thread model) of one Claude session file; reads only its head and tail. Cached by mtime/size."""
    hit = _title_cache.get(str(path))
    if hit and hit[0] == (st.st_mtime, st.st_size):
        return hit[1]
    titles, model = [], None
    try:
        with open(path, "rb") as f:
            head = f.read(131072)
            f.seek(max(0, st.st_size - 400_000))
            tail = f.read()
        lines = head.decode("utf-8", "replace").splitlines() + tail.decode("utf-8", "replace").splitlines()
        for line in lines:
            if '"title"' in line or 'Title"' in line or '"summary"' in line:
                try:
                    o = json.loads(line)
                except ValueError:
                    continue
                for k in ("customTitle", "title", "aiTitle", "sessionTitle"):
                    if isinstance(o.get(k), str):
                        titles.append(o[k].strip())
                if o.get("type") == "summary" and isinstance(o.get("summary"), str):
                    titles.append(o["summary"].strip())
        for line in reversed(lines):
            if '"assistant"' not in line or '"isSidechain":true' in line.replace(" ", ""):
                continue
            try:
                m = (json.loads(line).get("message") or {}).get("model")
            except ValueError:
                continue
            if m and not str(m).startswith("<"):
                model = m
                break
    except OSError:
        pass
    out = ([t for t in dict.fromkeys(titles) if t], model)
    _title_cache[str(path)] = ((st.st_mtime, st.st_size), out)
    return out


def _recent_sessions(window=14 * 86400):
    now, rows = time.time(), []
    for path in CLAUDE_PROJECTS.glob("*/*.jsonl"):
        try:
            st = path.stat()
        except OSError:
            continue
        if now - st.st_mtime < window:
            rows.append((st.st_mtime, path, st))
    rows.sort(key=lambda r: r[0], reverse=True)
    return rows[:200]


def arch_sessions(active_within=180):
    """Main agent and advisor as the user named them (config arch_roles), matched to Claude sessions by title. Never raises."""
    cfg = (read_json(CONFIG_FILE) or {}).get("arch_roles") or {}
    out = {}
    try:
        recent = _recent_sessions()
    except Exception:
        recent = []
    for key in ARCH_ROLE_KEYS:
        c = cfg.get(key) or {}
        r = {"name": c.get("name"), "model": c.get("model"), "effort": c.get("effort"), "found": False, "active": False, "last_at": None, "session": None}
        name = str(c.get("name") or "").strip()
        if name:
            for mtime, path, st in recent:
                titles, model = _session_titles(path, st)
                if any(name == t or name in t for t in titles):
                    r.update(found=True, last_at=mtime, active=time.time() - mtime < active_within, session=path.stem)
                    r["seen_model"] = model
                    r["model"] = r["model"] or model
                    break
        out[key] = r
    return out


def arch_sessions_debug():
    cfg = (read_json(CONFIG_FILE) or {}).get("arch_roles") or {}
    print("配置：", json.dumps(cfg, ensure_ascii=False) if cfg else "还没设置（用 --arch-role 设置）")
    print("最近的 Claude 会话（最新在前）：")
    for mtime, path, st in _recent_sessions()[:20]:
        titles, model = _session_titles(path, st)
        when = datetime.fromtimestamp(mtime).strftime("%m-%d %H:%M")
        print(f"  {when}  {path.parent.name[:40]:40}  {path.stem[:8]}  模型={model or '-'}  标题={' | '.join(titles[:3]) or '（没读到标题）'}")
    print("匹配结果：", json.dumps(arch_sessions(), ensure_ascii=False))
    return 0


def set_arch_role(vals):
    key, rest = vals[0], vals[1:]
    if key not in ARCH_ROLE_KEYS or not rest:
        print("用法：--arch-role main|advisor 会话名 [模型 [思考强度]]")
        return 1
    config = read_json(CONFIG_FILE) or {}
    config.setdefault("arch_roles", {})[key] = {"name": rest[0], "model": rest[1] if len(rest) > 1 else None, "effort": rest[2] if len(rest) > 2 else None}
    tmp = CONFIG_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, CONFIG_FILE)
    print("已保存：", json.dumps(config["arch_roles"][key], ensure_ascii=False))
    return 0


def model_price_list(models):
    """Output price per 1M tokens for each distinct model name, cheapest last; models without a known price are left out."""
    seen, rows = set(), []
    for m in models:
        m = str(m or "")
        short = m.split("/", 1)[-1]
        if not short or short in seen:
            continue
        seen.add(short)
        price, _ = price_for(short, None)
        if price:
            rows.append({"model": short, "output": price.get("output", price["input"])})
    return sorted(rows, key=lambda r: -r["output"])


def time_snapshot():
    """Print how long each expensive part takes, cold then warm."""
    parts = [("Codex 会话文件", codex_snapshot), ("Claude API 用量", api_snapshot), ("Claude 会话", claude_snapshot), ("DSH 会话", dsh_snapshot),
             ("Claude 子 agent", claude_subagents), ("主 agent / 顾问会话", arch_sessions)]
    for label, fn in parts:
        t = time.time()
        try:
            fn()
        except Exception as exc:
            label += f"（出错：{exc}）"
        print(f"{label:<20}{time.time() - t:6.2f}s")
    codex_sessions, _ = codex_snapshot()
    api_ev, oc = api_snapshot()
    t = time.time(); calls = calls_snapshot(codex_sessions, oc); print(f"{'派活记录（' + str(len(calls)) + ' 条）':<20}{time.time() - t:6.2f}s")
    for label in ("整份数据（第一次）", "整份数据（第二次）", "整份数据（第三次）"):
        t = time.time(); snapshot(); print(f"{label:<20}{time.time() - t:6.2f}s")
        time.sleep(3)          # past the short caches, so the next one shows what a normal refresh costs


def _slim_call(c, lite=False):
    """What the pages get of a call: full task and result texts can be huge (1000 calls × tens of KB crashed the browser tab).
    The island only shows a title line, so it gets a much shorter version (lite)."""
    out = dict(c)
    for k in ("prompt", "content", "error"):           # some results carry a list or dict here, not text
        v = out.get(k)
        if v is not None and not isinstance(v, str):
            out[k] = json.dumps(v, ensure_ascii=False) if v else ""
    for k, limit in ((("prompt", 300), ("content", 0), ("error", 300)) if lite else (("prompt", 2000), ("content", 4000), ("error", 1500))):
        v = out.get(k) or ""
        if len(v) > limit:
            out[k] = v[:limit] + ("" if lite else f"\n…（已截断，共 {len(v)} 字，完整内容在 AutoSwarm 记录里）")
    return out


def _guard(errors, label, fn, default):
    """One failing part must not blank the whole island: return a default and note the error."""
    try:
        return fn()
    except Exception as exc:
        errors.append(f"{label}: {type(exc).__name__}: {str(exc)[:120]}")
        return default


def _island_calls(calls, dismissed):
    """The island shows what is running, unresolved failures and the last few finished: not the whole history."""
    now, keep, done = time.time(), [], 0
    for c in calls:                                   # newest first
        if c["probe"]:
            continue
        recent = (c.get("finished_at") or c.get("created_at") or 0) > now - 86400
        last_done = c["state"] == "completed" and done < 4      # "最近完成" always has something to show
        done += c["state"] == "completed"
        if c["state"] in ("running", "waiting") or (unresolved(c) and c["call_id"] not in dismissed) or recent or last_done:
            keep.append(c)
    return keep[:60]


# ── Google Antigravity quota ──────────────────────────────────────────────
# Antigravity has no public quota API. Its own local language server answers on a loopback HTTPS port; we find that
# process, take its --csrf_token from the command line, and ask it. Nothing is sent to Google and no login is touched.
# The wire format below comes from community write-ups (not verified on a real install), so every step fails soft.
_ag_state = {}
_AG_SVC = "/exa.language_server_pb.LanguageServerService/"


def _ag_run(cmd, timeout=8):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=timeout,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout or ""
    except Exception:
        return ""


def _ag_processes():
    """[(pid, command line)] of Antigravity's language server processes."""
    if os.name == "nt":
        ps = ("Get-CimInstance Win32_Process | Where-Object { $_.Name -like 'language_server*' } | "
              "ForEach-Object { \"$($_.ProcessId)`t$($_.CommandLine)\" }")
        text = _ag_run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], 15)
    else:
        text = _ag_run(["ps", "-ax", "-o", "pid=,command="])
    found = []
    for line in text.splitlines():
        pid, _, cmd = line.strip().partition("\t" if os.name == "nt" else " ")
        cmd = cmd.strip()
        if not pid.isdigit() or "--csrf_token" not in cmd:
            continue
        exe = re.match(r'\s*"?([^"]*?)"?(\s|$)', cmd).group(1) if cmd.startswith('"') else cmd.split(" ")[0]
        if re.search(r"antigravity", cmd, re.I) and re.match(r"language[_-]server", re.split(r"[\\/]", exe)[-1], re.I):
            found.append((int(pid), cmd))
    return found


def _ag_ports(pid):
    ports = set()
    if os.name == "nt":
        for line in _ag_run(["netstat", "-ano", "-p", "tcp"]).splitlines():
            parts = line.split()
            if len(parts) >= 5 and parts[3] == "LISTENING" and parts[4] == str(pid):
                m = re.search(r":(\d+)$", parts[1])
                if m:
                    ports.add(int(m.group(1)))
    else:
        for m in re.finditer(r":(\d+) \(LISTEN\)", _ag_run(["lsof", "-nP", "-iTCP", "-sTCP:LISTEN", "-a", "-p", str(pid)])):
            ports.add(int(m.group(1)))
    return sorted(ports)


def _ag_call(port, token, method, timeout=6):
    import ssl
    ctx = ssl.create_default_context()
    ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE        # loopback, self-signed
    body = json.dumps({"metadata": {"ideName": "antigravity", "extensionName": "antigravity", "locale": "en", "ideVersion": "unknown"}}).encode()
    req = urllib.request.Request(f"https://127.0.0.1:{port}{_AG_SVC}{method}", data=body, method="POST",
                                 headers={"Content-Type": "application/json", "Connect-Protocol-Version": "1", "X-Codeium-Csrf-Token": token})
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _ag_left(frac):
    try:
        return max(0.0, min(100.0, float(frac) * 100))
    except (TypeError, ValueError):
        return None


def parse_antigravity_quota(data):
    """Quota pools from either answer shape: [{name, left (0-100), resets_at, note}]."""
    pools = []
    for g in (data or {}).get("groups") or []:                       # RetrieveUserQuotaSummary
        for b in g.get("buckets") or []:
            rem = b.get("remaining")
            left = _ag_left(rem.get("remainingFraction") if isinstance(rem, dict) else b.get("remainingFraction"))
            if left is not None:
                pools.append({"name": f"{g.get('displayName') or ''} {b.get('displayName') or ''}".strip(), "left": left,
                              "resets_at": None, "note": b.get("description")})
    if pools:
        return pools
    cfgs = ((((data or {}).get("userStatus") or {}).get("cascadeModelConfigData") or {}).get("clientModelConfigs")
            or (data or {}).get("clientModelConfigs") or [])
    seen = {}
    for c in cfgs:                                                  # GetUserStatus: one row per model; models share pools
        q = c.get("quotaInfo") or {}
        left = _ag_left(q.get("remainingFraction"))
        if left is None:
            continue
        rt = q.get("resetTime")
        ts = iso_to_ts(rt) if isinstance(rt, str) else (float(rt) if isinstance(rt, (int, float)) else None)
        key = (round(left, 1), ts)
        if key not in seen:
            seen[key] = {"name": c.get("label") or c.get("displayName") or "模型", "left": left, "resets_at": ts, "note": None, "n": 1}
        else:
            seen[key]["n"] += 1
    for v in seen.values():
        if v.pop("n") > 1:
            v["name"] += " 等"
        pools.append(v)
    return pools


_AG_TZ = {"PST": -8, "PDT": -7, "MST": -7, "MDT": -6, "EST": -5, "EDT": -4, "UTC": 0, "GMT": 0, "CET": 1, "CEST": 2, "JST": 9, "CST": 8}


def _ag_exe():
    import shutil as _sh
    found = _sh.which("agy")
    if found:
        return found
    local = os.environ.get("LOCALAPPDATA")
    for c in ([Path(local) / "agy" / "bin" / "agy.exe"] if local else []) + [HOME / ".local" / "bin" / "agy"]:
        if c.is_file():
            return str(c)
    return None


def _ag_time(rest):
    """Reset time in agy's wording → epoch seconds, or None (also None for the 1969 'nothing pending' placeholder)."""
    t = re.search(r"(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})(?::\d{2})?(?:\.\d+)?\s*(Z|[+-]\d{2}:?\d{2}|[A-Z]{2,5})?", rest or "")
    if not t or int(t.group(1)) < 1971:
        return None
    naive, tzs = datetime(*[int(x) for x in t.groups()[:5]]), t.group(6)
    if tzs in ("Z", "UTC", "GMT"):
        tz = 0
    elif tzs and re.match(r"[+-]\d", tzs):
        sign = -1 if tzs[0] == "-" else 1
        d = tzs[1:].replace(":", "")
        tz = sign * (int(d[:2]) + int(d[2:] or 0) / 60)
    else:
        tz = _AG_TZ.get(tzs or "")
    return (naive.replace(tzinfo=timezone(timedelta(hours=tz))) if tz is not None else naive.astimezone()).timestamp()


def parse_agy_usage(text):
    """`agy --print "/usage"`: lines like  'Gemini Models  Five Hour Limit Remaining  93%  2026-11-27 06:43 PST'."""
    pools = []
    text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07", "", text or "")      # colour / cursor codes when not on a plain console
    for line in text.replace("\r", "\n").splitlines():
        m = re.match(r"^\W*(.+?)\s+(Weekly|Five Hour|Daily|Monthly)\s+Limit Remaining\s+(\d+(?:\.\d+)?)\s*%\s*(.*)$", line, re.I)
        if not m:
            continue
        group, win, left, rest = m.group(1).strip(), m.group(2), float(m.group(3)), m.group(4).strip()
        ts = _ag_time(rest)
        note = None if (ts or not rest or re.match(r"^\W*1969", rest)) else rest[:40]      # unparseable wording is shown as it is
        short = "Gemini" if group.lower().startswith("gemini") else "Claude·GPT" if re.search(r"claude|gpt", group, re.I) else group
        pools.append({"name": f"{short} {'5h' if win == 'Five Hour' else '周' if win == 'Weekly' else win}", "group": short,
                      "window": "5h" if win == "Five Hour" else "week" if win == "Weekly" else win.lower(),
                      "left": max(0.0, min(100.0, left)), "resets_at": ts, "note": note})
    return pools


def _agy_usage():
    exe = _ag_exe()
    if not exe:
        return None
    try:
        kw = {}
        if os.name == "nt":
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = 0
            kw = {"startupinfo": si, "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
        run = subprocess.run([exe, "--print", "/usage"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                             errors="replace", timeout=45, stdin=subprocess.DEVNULL, cwd=str(HOME), **kw)
        out = run.stdout or ""
    except Exception as exc:
        return {"present": True, "ok": False, "pools": [], "error": type(exc).__name__}
    pools = parse_agy_usage(out)
    snippet = re.sub(r"\s+", " ", re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", out)).strip()[:160]
    return {"present": True, "ok": bool(pools), "pools": pools, "method": "agy",
            "error": None if pools else f"no_quota_in_output (exit {run.returncode}, {len(out)} chars): {snippet or '空输出'}"}


def antigravity_snapshot():
    viaagy = _agy_usage()
    if viaagy is not None:
        return viaagy
    procs = _ag_processes()
    if not procs:
        _ag_state.clear()
        return {"present": False}
    out = {"present": True, "ok": False, "pools": [], "error": "no_endpoint"}
    for pid, cmd in procs:
        m = re.search(r"--csrf_token[= ]+([A-Za-z0-9._-]+)", cmd)
        token = m.group(1) if m else ""
        cand = ([_ag_state["port"]] if _ag_state.get("pid") == pid and _ag_state.get("port") else []) + [p for p in _ag_ports(pid) if p != _ag_state.get("port")]
        for port in cand:
            for method in ("RetrieveUserQuotaSummary", "GetUserStatus"):
                try:
                    pools = parse_antigravity_quota(_ag_call(port, token, method))
                except Exception as exc:
                    out["error"] = type(exc).__name__
                    continue
                if pools:
                    _ag_state.update({"pid": pid, "port": port})
                    return {"present": True, "ok": True, "pools": pools, "method": method}
                out["error"] = "no_quota_in_answer"
    _ag_state.clear()
    return out


# How often each part is re-read in the background (seconds). Longer = less disk and CPU.
TTL = {"antigravity": 600, "codex": 30, "api": 60, "calls": 4, "claude": 15, "dsh": 30, "claude-subagents": 6, "arch-sessions": 15}


def snapshot(fresh=False, lite=False):
    """Everything the pages show. lite=True is the island: it skips the parts only the dashboard draws."""
    errors = []
    codex_sessions, codex_limits = _guard(errors, "codex", lambda: cached("codex", TTL["codex"], codex_snapshot), ({}, None))
    codex_limits = _guard(errors, "codex-live", lambda: {**codex_with_live(codex_limits, fresh), **codex_tokens(codex_sessions)}, {"windows": []})
    api, opencode_sessions = _guard(errors, "api", lambda: cached("api", TTL["api"], api_snapshot), ({"today": 0, "month": 0, "providers": [], "billing": {}}, {}))
    calls = _guard(errors, "calls", lambda: cached("calls", TTL["calls"], lambda: calls_snapshot(codex_sessions, opencode_sessions)), [])
    dismissed = set(_guard(errors, "dismissed", dismissed_ids, []))
    for c in calls:
        c["dismissed"] = c["call_id"] in dismissed
    claude_now = _guard(errors, "claude", lambda: cached("claude", TTL["claude"], claude_snapshot), {"sessions": [], "windows": []})
    ag_now = _guard(errors, "antigravity", lambda: cached("antigravity", TTL["antigravity"], antigravity_snapshot), {"present": False})
    dsh_now = _guard(errors, "dsh", lambda: cached("dsh", TTL["dsh"], dsh_snapshot), {"present": False, "providers": []})
    out = {
        "generated_at": time.time(),
        "setup": _guard(errors, "setup", lambda: setup_items(claude_now, codex_limits, dsh_now), []),
        "claude": claude_now,
        "codex": codex_limits,
        "api": api,
        "dismissed": sorted(dismissed),
        "restart_needed": restart_needed(),
        "dsh": dsh_now,
        "antigravity": ag_now,
        "errors": errors,
    }
    if lite:
        out["calls"] = [_slim_call(c, True) for c in _island_calls(calls, dismissed)]
        return out
    today = local_day(time.time())
    real = [c for c in calls if not c["probe"]]
    deleg = _guard(errors, "delegation", lambda: delegation_summary(calls), {"agents": [], "totals": {}})
    csub = _guard(errors, "claude-subagents", lambda: cached("claude-subagents", TTL["claude-subagents"], claude_subagents), [])
    arch = _guard(errors, "arch", lambda: cached("arch-sessions", TTL["arch-sessions"], arch_sessions), {"main": {}, "advisor": {}})
    seen_models = [arch.get("main", {}).get("model"), arch.get("advisor", {}).get("model")] + [a.get("model") for a in csub] + [a.get("model") for a in deleg.get("agents", [])]
    out.update({
        "calls": [_slim_call(c) for c in calls],
        "delegation": deleg,
        "claude_agents": csub,
        "arch_roles": arch,
        "model_prices": _guard(errors, "prices", lambda: model_price_list(seen_models), []),
        "summary": {
            "calls_today": sum(1 for c in real if c["created_at"] and local_day(c["created_at"]) == today),
            "running": sum(1 for c in real if c["state"] == "running"),
            "waiting": sum(1 for c in real if c["state"] == "waiting"),
            "failed": sum(1 for c in real if unresolved(c)),
        },
    })
    return out


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, body, ctype, code=200):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            self._send((ROOT / "index.html").read_bytes(), "text/html; charset=utf-8")
        elif self.path.startswith("/island"):
            self._send((ROOT / "island.html").read_bytes(), "text/html; charset=utf-8")
        elif self.path.startswith("/api/mem"):
            self._send(json.dumps(memory_report(), ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")
        elif self.path.startswith("/api/data"):
            fresh, lite = "fresh=1" in self.path, "lite=1" in self.path
            if time.time() - _claude_state.get("last_scan", 0) > 300:      # token history: every 5 minutes is plenty
                _claude_state["last_scan"] = time.time()
                threading.Thread(target=claude_scan, daemon=True).start()
            try:
                body = json.dumps(snapshot(fresh, lite), ensure_ascii=False).encode("utf-8")
                self._send(body, "application/json; charset=utf-8")
            except Exception as exc:
                self._send(json.dumps({"error": str(exc)}).encode(), "application/json", 500)
        else:
            self._send(b"not found", "text/plain", 404)

    def do_POST(self):
        # Only the dashboard on this machine may write: reject cross-site requests from other pages.
        origin = self.headers.get("Origin")
        host = self.headers.get("Host", "")
        if self.path not in ("/api/calibrate", "/api/dismiss", "/api/dsh-config"):
            return self._send(b"not found", "text/plain", 404)
        if host.split(":")[0] not in ("127.0.0.1", "localhost") or (
                origin and origin.split("://")[-1].split(":")[0] not in ("127.0.0.1", "localhost")) or \
                "application/json" not in (self.headers.get("Content-Type") or ""):
            return self._send(b'{"error":"forbidden"}', "application/json", 403)
        try:
            length = min(int(self.headers.get("Content-Length") or 0), 65536)
            body = json.loads(self.rfile.read(length) or b"{}")
            if self.path == "/api/dismiss":
                ids = lambda k: [str(x) for x in body.get(k) or [] if isinstance(x, (str, int))][:2000]
                add = ids("ids")
                if body.get("all_bad"):      # everything still showing as an anomaly right now
                    add += [c["call_id"] for c in snapshot()["calls"] if not c["probe"] and unresolved(c)]
                kept = set_dismissed(add=add, remove=ids("restore"), clear=bool(body.get("restore_all")))
                return self._send(json.dumps({"added": add, "dismissed": len(kept)}).encode(), "application/json; charset=utf-8")
            if self.path == "/api/dsh-config":
                save_dsh_config(str(body.get("provider") or ""), body.get("price"), body.get("credit"), body.get("currency"), body.get("recharge"), body.get("balance"))
                return self._send(b'{"ok":true}', "application/json")
            opt = lambda k: None if body.get(k) in (None, "") else float(body[k])
            provider = str(body.get("provider") or "anthropic")[:60]
            result = calibrate(float(body["balance"]), opt("month_spend"), opt("total"), provider, opt("recharge"))
            self._send(json.dumps(result, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")
        except (KeyError, ValueError, TypeError) as exc:
            self._send(json.dumps({"error": f"bad input: {exc}"}).encode(), "application/json", 400)
        except Exception as exc:
            self._send(json.dumps({"error": str(exc)}).encode(), "application/json", 500)


# ── Has the code on disk changed since this process started? ──────────────
# After `git pull` / an update the page and island.html are read fresh, but this process keeps running
# the old Python. Tell the pages so they can ask for a restart instead of failing in confusing ways.
import hashlib

_CODE_FILES = [Path(__file__).resolve(), Path(__file__).resolve().with_name("island.py")]


def _code_state():
    parts = []
    for f in _CODE_FILES:
        try:
            st = f.stat()
            parts.append((st.st_mtime_ns, st.st_size))
        except OSError:
            parts.append(None)
    return parts


def _code_hash():
    h = hashlib.sha1()
    for f in _CODE_FILES:
        try:
            h.update(f.read_bytes())
        except OSError:
            pass
    return h.hexdigest()


_code = {"state": _code_state(), "started": _code_hash(), "now": None}
_code["now"] = _code["started"]


def restart_needed():
    state = _code_state()
    if state != _code["state"]:                  # cheap stat check; re-hash only when a file was touched
        _code.update(state=state, now=_code_hash())
    return _code["now"] != _code["started"]


PORT = 8765


def start_server(port=PORT):
    """Serve in a background thread. Returns None when another instance already owns the port."""
    try:
        server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    except OSError:
        return None
    DATA.mkdir(parents=True, exist_ok=True)
    _claude_load_cache()
    threading.Thread(target=claude_scan, daemon=True).start()
    threading.Thread(target=lambda: (snapshot(False, True), _trim_memory()), daemon=True).start()       # warm what the island needs; the dashboard's extra parts load when it is opened

    def _housekeeping():           # give freed memory back every 5 minutes, so the process does not only ever look bigger
        while True:
            time.sleep(300)
            _trim_memory()
    threading.Thread(target=_housekeeping, daemon=True).start()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def save_dsh_config(pid, price=None, credit=None, currency=None, recharge=None, balance=None):
    """Remember a provider's per-million-token prices and/or the money credited to it (one-time setup)."""
    import math
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,40}", str(pid)):
        raise ValueError("bad provider id")
    num = lambda v: None if v in (None, "") else float(v)
    config = read_json(CONFIG_FILE) or {}
    cur = (currency or "").upper() or None
    if price:
        p = {k: num(price.get(k)) for k in ("input", "output", "cache_read", "cache_write")}
        p = {k: v for k, v in p.items() if v is not None}
        if any(not math.isfinite(v) or v < 0 for v in p.values()) or "input" not in p:
            raise ValueError("input price is required and prices must be >= 0")
        if cur:
            p["currency"] = cur
        config.setdefault("dsh_prices", {})[pid] = p
    if credit not in (None, ""):
        c = float(credit)
        if not math.isfinite(c) or c < 0:
            raise ValueError("credit must be >= 0")
        config.setdefault("dsh_credit", {})[pid] = c
        if pid == "deepseek":
            config.setdefault("deepseek_total", {})[cur or "CNY"] = c
    if recharge not in (None, ""):
        r = float(recharge)
        if not math.isfinite(r) or r < 0:
            raise ValueError("recharge must be >= 0")
        if r > 0:
            config.setdefault("dsh_recharge", {})[pid] = r
        else:
            (config.get("dsh_recharge") or {}).pop(pid, None)
    if balance not in (None, ""):
        b = float(balance)
        if not math.isfinite(b) or b < 0:
            raise ValueError("balance must be >= 0")
        card = next((c for c in dsh_snapshot().get("providers", []) if c["id"] == pid), None)
        cost_now = (card or {}).get("cost_all")
        if cost_now is None:
            raise ValueError("先填单价，才能按实际余额校准")
        anchors = config.setdefault("dsh_anchor", {})
        old = anchors.get(pid) or {}
        factor = float(old.get("factor") or 1.0)
        if old and cost_now - float(old.get("cost", 0)) >= 0.5 and float(old.get("balance", 0)) > b:
            learned = min(max((float(old["balance"]) - b) / (cost_now - float(old["cost"])), 0.3), 5.0)
            factor = round(0.7 * learned + 0.3 * factor, 3)     # real spend ÷ estimated spend, blended
        anchors[pid] = {"balance": b, "cost": cost_now, "factor": factor, "at": time.time()}
    tmp = CONFIG_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, CONFIG_FILE)
    with _ttl_lock:
        _ttl_cache.pop("dsh", None)
        for k in [k for k in _ttl_cache if str(k).startswith("deepseek-balance")]:
            _ttl_cache.pop(k, None)
    return config


def set_dsh_config(args):
    if args.dsh_price:
        pid, nums = args.dsh_price[0], [float(x) for x in args.dsh_price[1:]]
        if len(nums) < 2:
            print("need at least INPUT and OUTPUT price per million tokens")
            return 2
        save_dsh_config(pid, dict(zip(("input", "output", "cache_read", "cache_write"), nums)), None, args.currency)
        print(f"price for {pid} saved")
    if args.dsh_credit:
        save_dsh_config(args.dsh_credit[0], None, args.dsh_credit[1], args.currency)
        print(f"credit for {args.dsh_credit[0]} saved")
    if args.deepseek_total:
        save_dsh_config("deepseek", None, args.deepseek_total[1], args.deepseek_total[0])
        print(f"DeepSeek total credited saved ({args.deepseek_total[0].upper()})")
    return 0


def dsh_calls_debug():
    codex_sessions, _ = codex_snapshot()
    for task, info in _inspect_all():
        if task["provider"] != "dsh":
            continue
        sess = dsh_session(info.get("native_session_id")) if info.get("native_session_id") else None
        created = iso_to_ts(task.get("created_at"))
        finished = iso_to_ts((info.get("result") or {}).get("finished_at"))
        sel = task.get("native_options") or {}
        row = {"name": (task.get("communication") or {}).get("name"), "at": datetime.fromtimestamp(created).strftime("%m-%d %H:%M") if created else None,
               "autoswarm": {"model": task.get("model") or sel.get("model"), "effort": task.get("effort") or sel.get("variant")},
               "session_found": bool(sess), "session_last": {"model": (sess or {}).get("model"), "effort": (sess or {}).get("effort")} if sess else None,
               "this_call": dict(zip(("provider", "model", "effort"), dsh_call_config(sess, created, finished))) if sess else None,
               "headers_seen": [(h[1], h[2], h[3]) for h in (sess or {}).get("headers", [])][-4:]}
        print(json.dumps(row, ensure_ascii=False))
    return 0


def codex_calls_debug():
    """Summary of how Codex / DSH dispatches are recorded and which source the island files them under. No prompts, no secrets."""
    def clean(v, depth=0):
        if isinstance(v, dict):
            return {k: ("***" if re.search(r"key|token|secret|auth|password|bearer", k, re.I) else clean(x, depth + 1)) for k, x in v.items()} if depth < 3 else "{...}"
        if isinstance(v, list):
            return [clean(x, depth + 1) for x in v[:6]]
        if isinstance(v, str):
            return "***" if re.search(r"sk-[A-Za-z0-9]|bearer ", v, re.I) else v[:100]
        return v
    groups = {}
    for task, info in _inspect_all():
        if task["provider"] not in ("codex", "dsh"):
            continue
        cmd = task.get("command")
        sig = json.dumps({"provider": task["provider"], "provider_args": clean(task.get("provider_args") or {}),
                          "command": clean(cmd if isinstance(cmd, (list, dict)) else str(cmd or "")[:100]),
                          "native_options_keys": sorted((task.get("native_options") or {}).keys()),
                          "route": task.get("route")}, ensure_ascii=False, sort_keys=True)
        g = groups.setdefault(sig, {"count": 0, "models": {}, "example": None})
        g["count"] += 1
        m = task.get("model") or (task.get("native_options") or {}).get("model") or "-"
        g["models"][m] = g["models"].get(m, 0) + 1
        g["example"] = g["example"] or (task.get("communication") or {}).get("name")
        g["filed"] = "Codex API" if task["provider"] == "codex" and codex_route(task) == "api" else ("Codex 桌面端" if task["provider"] == "codex" else "DSH")
    for sig, g in sorted(groups.items(), key=lambda kv: -kv[1]["count"]):
        print(json.dumps({"count": g["count"], "filed_under": g["filed"], "example_agent": g["example"], "models": g["models"], "recorded": json.loads(sig)}, ensure_ascii=False))
    if not groups:
        print("没有找到 Codex / DSH 的派活记录")
    return 0


def find_desktop():
    print("Searching AppData for Claude Desktop's plan-usage-history.json (up to a minute)...", flush=True)
    files = list(dict.fromkeys(desktop_history_files()[1] + wide_search(limit=60.0, depth=8)))
    rows = []
    for f in files:
        samples = (read_json(f) or {}).get("samples") or []
        rows.append((max((x.get("t", 0) for x in samples), default=0), f, len(samples)))
    if not rows:
        print("NOT FOUND. Open Claude Desktop, go to Settings -> Usage once, wait a minute, then run this again.\n"
              "If it still fails, send the output of --quota-debug to the developer.")
        return 1
    rows.sort(reverse=True)
    for t, f, n in rows:
        print(f"{datetime.fromtimestamp(t / 1000).strftime('%Y-%m-%d %H:%M') if t else 'empty'}  {n} samples  {f}")
    folder = str(rows[0][1].parent)
    config = read_json(CONFIG_FILE) or {}
    known = config.get("claude_desktop_data") or []
    if folder not in known:
        config["claude_desktop_data"] = known + [folder]
        tmp = CONFIG_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, CONFIG_FILE)
    print(f"\nRemembered: {folder}\nThe island picks it up within a minute; no restart needed.")
    return 0


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--open", action="store_true")
    parser.add_argument("--calibrate", type=float, metavar="BALANCE",
                        help="record the API balance the Console shows now (USD) and exit")
    parser.add_argument("--month", type=float, help="with --calibrate: this month's spend shown in the Console")
    parser.add_argument("--total", type=float, help="with --calibrate: total credit ever topped up")
    parser.add_argument("--provider", default="anthropic", help="with --calibrate: OpenCode provider id (anthropic, openai, ...)")
    parser.add_argument("--renew-token", action="store_true",
                        help="ask Claude Code to renew the terminal login token now and report which method worked")
    parser.add_argument("--dsh-price", nargs="+", metavar=("PROVIDER", "PRICE"),
                        help="price per million tokens for a DSH provider: PROVIDER INPUT OUTPUT [CACHE_READ [CACHE_WRITE]]")
    parser.add_argument("--dsh-credit", nargs=2, metavar=("PROVIDER", "TOTAL"),
                        help="money you put into a DSH provider in total, to show the remaining estimate")
    parser.add_argument("--deepseek-total", nargs=2, metavar=("CURRENCY", "TOTAL"),
                        help="everything ever credited to DeepSeek (top-ups + grants), to show an exact used amount")
    parser.add_argument("--currency", default=None, help="with --dsh-price: currency the prices are in")
    parser.add_argument("--codex-calls", action="store_true", help="show, per Codex dispatch, the recorded fields and whether it is filed under Codex desktop or Codex API")
    parser.add_argument("--arch-role", nargs="+", metavar="VALUE",
                        help="name the main agent / advisor session for the architecture view: main|advisor NAME [MODEL [EFFORT]]")
    parser.add_argument("--time-snapshot", action="store_true", help="time each part of the data snapshot (to find what makes the dashboard slow)")
    parser.add_argument("--arch-sessions", action="store_true", help="list recent Claude sessions with their titles and which one matches main/advisor")
    parser.add_argument("--dsh-calls", action="store_true", help="show, per DSH dispatch, the model/effort AutoSwarm recorded vs what the session shows")
    parser.add_argument("--find-desktop", action="store_true",
                        help="search this PC for Claude Desktop's usage file and remember where it is")
    parser.add_argument("--quota-debug", action="store_true",
                        help="print where the Claude 5-hour / weekly numbers come from (no secrets) and exit")
    args = parser.parse_args()
    if args.renew_token:
        iso = lambda ts: datetime.fromtimestamp(ts, timezone.utc).astimezone().strftime("%m-%d %H:%M:%S") if ts else None
        r = renew_claude_token()
        r["before"], r["after"] = iso(r.get("before")), iso(r.get("after"))
        print(json.dumps(r, ensure_ascii=False, indent=2))
        return 0
    if args.quota_debug:
        return quota_debug()
    if args.find_desktop:
        return find_desktop()
    if args.arch_role:
        return set_arch_role(args.arch_role)
    if args.time_snapshot:
        time_snapshot()
        return
    if args.arch_sessions:
        return arch_sessions_debug()
    if args.dsh_calls:
        return dsh_calls_debug()
    if args.codex_calls:
        return codex_calls_debug()
    if args.dsh_price or args.dsh_credit or args.deepseek_total:
        return set_dsh_config(args)
    if args.calibrate is not None:
        print(json.dumps(calibrate(args.calibrate, args.month, args.total, args.provider), ensure_ascii=False))
        return 0
    url = f"http://127.0.0.1:{args.port}/"
    server = start_server(args.port)
    if args.open:
        webbrowser.open(url)
    if server:
        print("Dashboard:", url, flush=True)
        threading.Event().wait()


if __name__ == "__main__":
    sys.exit(main())
