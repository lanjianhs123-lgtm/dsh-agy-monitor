#!/usr/bin/env python3
"""DSH + Antigravity 协作分工与费用监控看板后端（纯 Python 3.14 标准库）。"""

from __future__ import annotations

import argparse
try:
    from compression import zstd as _stdlib_zstd  # Python 3.14+
    def _zstd_decompress(data: bytes) -> bytes:
        return _stdlib_zstd.decompress(data)
except ImportError:
    import zstandard as _zstandard  # type: ignore
    def _zstd_decompress(data: bytes) -> bytes:
        return _zstandard.ZstdDecompressor().decompress(data)
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import subprocess
import threading
import time
from urllib.parse import parse_qs, urlparse
import webbrowser

BASE_DIR = Path(__file__).resolve().parent
INDEX_HTML = BASE_DIR / "index.html"
FAVICON_SVG = BASE_DIR / "favicon.svg"
APP_ICON = BASE_DIR / "app_icon.ico"
FONTS_DIR = BASE_DIR / "fonts"
APP_VERSION = "3.1"

FONT_MIME = {
    ".woff2": "font/woff2",
    ".woff": "font/woff",
    ".ttf": "font/ttf",
    ".css": "text/css; charset=utf-8",
}

HOME_DIR = Path.home()
DSH_SESSIONS_DIR = HOME_DIR / ".dsh" / "sessions"
BRIDGE_DIR = HOME_DIR / ".agy-bridge"
HISTORY_FILE = BRIDGE_DIR / "history.jsonl"
LIVE_STATE_FILE = BRIDGE_DIR / "live_state.json"
TRACES_DIR = BRIDGE_DIR / "traces"
PRICING_FILE = BRIDGE_DIR / "pricing.json"


def _resolve_agy_exe() -> str:
    import shutil
    env_path = os.environ.get("AGY_PATH", "").strip()
    if env_path and Path(env_path).is_file():
        return env_path
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        cand = Path(local_app) / "agy" / "bin" / "agy.exe"
        if cand.is_file():
            return str(cand)
    cand_home = Path.home() / "AppData" / "Local" / "agy" / "bin" / "agy.exe"
    if cand_home.is_file():
        return str(cand_home)
    return shutil.which("agy") or shutil.which("agy.exe") or "agy"

CACHE_SCHEMA_VERSION = 4

# 默认人民币估算单价（元 / 百万 tokens），按渠道和模型匹配，用户可在看板随时修改
DEFAULT_PRICING: dict[str, dict[str, float]] = {
    "deepseek-account": {"input_miss": 0.0, "input_hit": 0.0, "output": 0.0},
    "deepseek-v4.1-flash": {"input_miss": 1.0, "input_hit": 0.1, "output": 2.0},
    "deepseek-flash": {"input_miss": 1.0, "input_hit": 0.1, "output": 2.0},
    "deepseek-v4-pro": {"input_miss": 2.0, "input_hit": 0.2, "output": 8.0},
    "qwen3.8-max": {"input_miss": 2.0, "input_hit": 0.4, "output": 8.0},
    "deepseek-chat": {"input_miss": 2.0, "input_hit": 0.2, "output": 3.0},
    "deepseek-reasoner": {"input_miss": 2.0, "input_hit": 0.2, "output": 3.0},
    "default_paid": {"input_miss": 1.0, "input_hit": 0.1, "output": 2.0},
}

READ_GREP_TOOLS = frozenset({"read", "grep", "glob", "read_file", "search", "find"})
SHELL_TOOLS = frozenset({"pwsh", "bash", "shell", "exec", "run_command", "terminal"})
POLL_TOOLS = frozenset({"job_output", "check_job", "wait", "job_status"})
WRITE_TOOLS = frozenset({"write", "edit", "write_file", "edit_file", "patch"})

ERROR_LABELS = {
    "QUOTA_429": "429 额度耗尽",
    "TIMEOUT": "执行超时",
    "PERMISSION_DENIED": "权限被拒",
    "PROCESS_ERROR": "执行失败",
    "NONE": "",
}

NOISE_STDERR_SUBSTRINGS = (
    "sandboxing on Windows requires Windows 11 24H2 or later",
)

_session_cache: dict[str, tuple[float, int, int, dict]] = {}
_cache_lock = threading.Lock()
_live_tail_cache: dict[str, tuple[float, int, dict]] = {}
_trace_parse_cache: dict[str, tuple[float, int, int, dict]] = {}
_live_lock = threading.Lock()
_usage_cache: dict[str, object] = {"ts": 0.0, "data": None}
_usage_lock = threading.Lock()


def load_pricing() -> dict[str, dict[str, float]]:
    merged = {k: dict(v) for k, v in DEFAULT_PRICING.items()}
    if PRICING_FILE.is_file():
        try:
            saved = json.loads(PRICING_FILE.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                for k, v in saved.items():
                    if isinstance(v, dict):
                        merged[k] = {
                            "input_miss": float(v.get("input_miss", 2.0)),
                            "input_hit": float(v.get("input_hit", 0.2)),
                            "output": float(v.get("output", 4.0)),
                        }
        except Exception:
            pass
    return merged


def save_pricing(data: dict) -> dict[str, dict[str, float]]:
    cleaned: dict[str, dict[str, float]] = {}
    for k, v in data.items():
        if isinstance(v, dict):
            cleaned[str(k)] = {
                "input_miss": max(0.0, float(v.get("input_miss", 0.0))),
                "input_hit": max(0.0, float(v.get("input_hit", 0.0))),
                "output": max(0.0, float(v.get("output", 0.0))),
            }
    PRICING_FILE.parent.mkdir(parents=True, exist_ok=True)
    PRICING_FILE.write_text(
        json.dumps(cleaned, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return load_pricing()


def estimate_cost_cny(
    provider: str,
    model: str,
    input_miss: int,
    input_hit: int,
    output_tokens: int,
    pricing: dict[str, dict[str, float]],
) -> float:
    prov = (provider or "").strip().lower()
    if prov in ("agy", "agy-cli", "antigravity"):
        return 0.0
    m = (model or "").strip().lower()
    rates = pricing.get(f"{prov}:{m}") or pricing.get(prov) or pricing.get(m)
    if not rates:
        for key in sorted(pricing.keys(), key=len, reverse=True):
            if key == "default_paid":
                continue
            if key in m or key in prov:
                rates = pricing[key]
                break
    if not rates:
        rates = pricing.get("default_paid", DEFAULT_PRICING["default_paid"])
    cost = (
        (input_miss / 1_000_000.0) * rates["input_miss"]
        + (input_hit / 1_000_000.0) * rates["input_hit"]
        + (output_tokens / 1_000_000.0) * rates["output"]
    )
    return round(cost, 6)


def _clean_stderr(text: str) -> str:
    lines = []
    for line in (text or "").splitlines():
        if any(noise in line for noise in NOISE_STDERR_SUBSTRINGS):
            continue
        if line.strip():
            lines.append(line.rstrip())
    return "\n".join(lines).strip()


def _detect_error_kind(text: str) -> str:
    low = (text or "").lower()
    if any(
        kw in low
        for kw in ("resource_exhausted", "credits balance is too low", "code 429", "quota", "429")
    ):
        return "QUOTA_429"
    if any(kw in low for kw in ("print_timeout", "print timeout", "deadline_exceeded", "timeout")):
        return "TIMEOUT"
    if "denied_actions" in low or "权限被自动拒绝" in low or "permission denied" in low:
        return "PERMISSION_DENIED"
    return "PROCESS_ERROR"


def _recover_legacy_error(rec: dict) -> tuple[str, str]:
    """回溯旧账本中缺失的 error/error_kind，优先关联对应 last_{session}.json。"""
    explicit_err = str(rec.get("error") or "").strip()
    explicit_kind = str(rec.get("error_kind") or "").strip().upper()
    if explicit_err or (explicit_kind and explicit_kind != "NONE"):
        kind = explicit_kind if explicit_kind and explicit_kind != "NONE" else _detect_error_kind(explicit_err)
        return kind, explicit_err

    status = str(rec.get("status") or "SUCCESS").upper()
    exit_code = int(rec.get("exit_code") or 0)
    if exit_code == 0 and status in ("SUCCESS", "COMPLETED", "OK"):
        return "NONE", ""

    cwd = str(rec.get("cwd") or "")
    session = str(rec.get("session") or "default")
    conv_id = str(rec.get("conversation_id") or "")
    err_parts: list[str] = []

    if cwd:
        last_file = Path(cwd) / ".agy-bridge" / f"last_{session}.json"
        if last_file.is_file():
            try:
                last_data = json.loads(last_file.read_text(encoding="utf-8", errors="replace"))
                last_res = last_data.get("result") or {}
                last_conv = str(last_res.get("conversation_id") or "")
                if (conv_id and last_conv == conv_id) or (not conv_id and not last_conv):
                    res_err = str(last_res.get("error") or "").strip()
                    last_stderr = _clean_stderr(str(last_data.get("stderr") or ""))
                    if res_err:
                        err_parts.append(res_err)
                    if last_stderr and last_stderr not in res_err:
                        err_parts.append(last_stderr)
            except Exception:
                pass

    resp = str(rec.get("response") or "").strip()
    if not err_parts and resp:
        err_parts.append(resp)

    merged = " | ".join(err_parts).strip()
    return _detect_error_kind(merged), merged[:2000]


def _classify_dsh_health(
    steps: int, dispatched_agy_calls: int, cost_cny: float
) -> tuple[str, str, float | None, bool]:
    """判定 DSH 付费会话是否健康（是否做到薄 Lead、不绕开 AGY）。"""
    if dispatched_agy_calls > 0:
        ratio = round(steps / dispatched_agy_calls, 1)
        if ratio <= 6.0:
            return "green", f"🟢 {ratio}步/单", ratio, False
        if ratio <= 12.0:
            return "amber", f"🟡 {ratio}步/单", ratio, False
        return "red", f"🔴 {ratio}步/单", ratio, True

    if steps < 15 and cost_cny < 0.2:
        return "green", "🟢 轻量对话", None, False
    if steps < 30:
        return "amber", f"🟡 未派单 ({steps}步)", None, False
    return "red", f"🔴 绕开AGY ({steps}步)", None, True


def parse_dsh_session(path: Path) -> dict | None:
    try:
        st = path.stat()
    except OSError:
        return None

    key = str(path)
    with _cache_lock:
        cached = _session_cache.get(key)
        if (
            cached
            and cached[0] == CACHE_SCHEMA_VERSION
            and cached[1] == st.st_mtime
            and cached[2] == st.st_size
        ):
            return cached[3]

    try:
        raw = _zstd_decompress(path.read_bytes()).decode("utf-8", errors="replace")
    except Exception:
        return None

    session_id = path.parent.name
    cwd = ""
    created_ms = int(st.st_mtime * 1000)
    last_ms = int(st.st_mtime * 1000)
    delegation_depth = 0
    title = ""
    first_user_text = ""

    dispatched_agy_calls = 0
    read_grep_calls = 0
    shell_calls = 0
    poll_calls = 0
    write_calls = 0
    compacts = 0

    buckets: dict[tuple[str, str], dict[str, int]] = {}

    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            evt = json.loads(line)
        except json.JSONDecodeError:
            continue

        etype = str(evt.get("type") or "")
        etime = evt.get("time")
        if isinstance(etime, (int, float)) and etime > 0:
            last_ms = max(last_ms, int(etime))

        if "compact" in etype.lower():
            compacts += 1

        if etype == "session":
            session_id = str(evt.get("id") or session_id)
            cwd = str(evt.get("cwd") or cwd)
            if isinstance(evt.get("createdAt"), (int, float)):
                created_ms = int(evt["createdAt"])
            delegation_depth = int(evt.get("delegationDepth") or 0)
        elif etype == "session/title":
            t = (evt.get("data") or {}).get("title")
            if t:
                title = str(t).strip()
        elif etype == "user/message" and not first_user_text:
            data_u = evt.get("data") or {}
            src_u = data_u.get("source") or {}
            if src_u.get("kind") in ("user-approval", "system"):
                continue
            msg = data_u.get("message") if isinstance(data_u.get("message"), dict) else data_u
            content = msg.get("content")
            if isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and part.get("type") == "text":
                        txt = str(part.get("text") or "").strip()
                        if txt:
                            first_user_text = txt[:400]
                            break
            elif isinstance(content, str) and content.strip():
                first_user_text = content.strip()[:400]
        elif etype == "tool/call":
            data = evt.get("data") or {}
            tname = str(data.get("name") or data.get("toolName") or data.get("tool") or "").lower()
            raw_call = json.dumps(data, ensure_ascii=False)
            is_agy_dispatch = "ask_agy.py" in raw_call
            if is_agy_dispatch:
                dispatched_agy_calls += 1
            elif tname in READ_GREP_TOOLS:
                read_grep_calls += 1
            elif tname in SHELL_TOOLS:
                shell_calls += 1
            elif tname in POLL_TOOLS:
                poll_calls += 1
            elif tname in WRITE_TOOLS:
                write_calls += 1
        elif etype == "assistant/message":
            data = evt.get("data") or {}
            usage = data.get("usage")
            if not isinstance(usage, dict):
                continue
            source = ((data.get("message") or {}).get("source") or {})
            provider = str(source.get("provider") or "deepseek-official")
            model = str(source.get("model") or "unknown")
            bkey = (provider, model)
            b = buckets.setdefault(
                bkey,
                {
                    "steps": 0,
                    "input_miss": 0,
                    "input_hit": 0,
                    "output": 0,
                    "total": 0,
                    "max_ctx": 0,
                },
            )
            in_miss = int(usage.get("inputTokens") or 0)
            in_hit = int(usage.get("cacheReadTokens") or 0)
            b["steps"] += 1
            b["input_miss"] += in_miss
            b["input_hit"] += in_hit
            b["output"] += int(usage.get("outputTokens") or 0)
            b["total"] += int(usage.get("totalTokens") or 0)
            if in_miss + in_hit > b["max_ctx"]:
                b["max_ctx"] = in_miss + in_hit

    if not buckets:
        return None

    bucket_list = []
    for (prov, mod), vals in buckets.items():
        steps = max(1, vals["steps"])
        avg_ctx = round((vals["input_miss"] + vals["input_hit"]) / steps)
        bucket_list.append({"provider": prov, "model": mod, "avg_ctx": avg_ctx, **vals})

    result = {
        "session_id": session_id,
        "cwd": cwd or path.parent.parent.name,
        "created_ms": created_ms,
        "last_ms": last_ms,
        "delegation_depth": delegation_depth,
        "title": title or (first_user_text[:60] if first_user_text else session_id),
        "first_user_text": first_user_text,
        "dispatched_agy_calls": dispatched_agy_calls,
        "read_grep_calls": read_grep_calls,
        "shell_calls": shell_calls,
        "poll_calls": poll_calls,
        "write_calls": write_calls,
        "compacts": compacts,
        "buckets": bucket_list,
    }

    with _cache_lock:
        _session_cache[key] = (CACHE_SCHEMA_VERSION, st.st_mtime, st.st_size, result)
    return result


def load_agy_bridge_history() -> list[dict]:
    """全量按顺序读取 history.jsonl，按 conversation_id 差分后返回真实单次增量。"""
    items: list[dict] = []
    if not HISTORY_FILE.is_file():
        return items

    prev_by_conv: dict[str, dict[str, float | int]] = {}
    try:
        for idx, line in enumerate(
            HISTORY_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
        ):
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue

            ts_str = str(rec.get("timestamp") or "")
            try:
                dt = datetime.fromisoformat(ts_str)
                ts_ms = int(dt.timestamp() * 1000)
            except Exception:
                ts_ms = int(time.time() * 1000)

            conv_id = str(rec.get("conversation_id") or "")
            usage = rec.get("usage") or {}
            cum_in = int(usage.get("input_tokens") or 0)
            cum_hit = int(usage.get("cache_read_tokens") or 0)
            cum_out = int(usage.get("output_tokens") or 0)
            cum_tot = int(usage.get("total_tokens") or (cum_in + cum_out))
            cum_dur = float(rec.get("duration_seconds") or 0.0)

            saved_delta = rec.get("delta_usage")
            prev = prev_by_conv.get(conv_id) if conv_id else None

            if isinstance(saved_delta, dict):
                in_tok = int(saved_delta.get("input_tokens") or 0)
                hit_tok = int(saved_delta.get("cache_read_tokens") or 0)
                out_tok = int(saved_delta.get("output_tokens") or 0)
                tot_tok = int(saved_delta.get("total_tokens") or (in_tok + out_tok))
            elif prev is not None:
                in_tok = cum_in - int(prev["in"]) if cum_in >= int(prev["in"]) else cum_in
                hit_tok = cum_hit - int(prev["hit"]) if cum_hit >= int(prev["hit"]) else cum_hit
                out_tok = cum_out - int(prev["out"]) if cum_out >= int(prev["out"]) else cum_out
                tot_tok = cum_tot - int(prev["tot"]) if cum_tot >= int(prev["tot"]) else cum_tot
            else:
                in_tok, hit_tok, out_tok, tot_tok = cum_in, cum_hit, cum_out, cum_tot

            wall_sec = float(rec.get("wall_seconds") or 0.0)
            saved_delta_dur = rec.get("delta_duration_seconds")
            if wall_sec > 0:
                eff_dur = wall_sec
            elif saved_delta_dur is not None:
                eff_dur = float(saved_delta_dur)
            elif prev is not None:
                eff_dur = cum_dur - float(prev["dur"]) if cum_dur >= float(prev["dur"]) else cum_dur
            else:
                eff_dur = cum_dur

            if conv_id:
                prev_by_conv[conv_id] = {
                    "in": cum_in,
                    "hit": cum_hit,
                    "out": cum_out,
                    "tot": cum_tot,
                    "dur": cum_dur,
                }

            status = str(rec.get("status") or "SUCCESS").upper()
            exit_code = int(rec.get("exit_code") or 0)
            is_err = exit_code != 0 or status not in ("SUCCESS", "COMPLETED", "OK")
            error_kind, error_msg = _recover_legacy_error(rec)
            error_label = ERROR_LABELS.get(error_kind, "执行失败") if is_err else ""
            fallback_from = str(rec.get("fallback_from") or "")
            prompt_text = str(rec.get("prompt") or "")
            turns = int(rec.get("num_turns") or 1)
            is_resumed = bool(rec.get("resumed"))

            if is_err:
                health, health_badge = "red", f"❌ {error_label or '执行失败'}"
            else:
                health, health_badge = "green", "✅ 成功"

            items.append(
                {
                    "id": f"agy-cli-{idx}-{conv_id[:8]}",
                    "executor": "agy-cli",
                    "executor_label": "Antigravity (agy -p)",
                    "billing": "quota",
                    "provider": "agy-cli",
                    "model": str(rec.get("model") or "gemini-4-neon-medium"),
                    "fallback_from": fallback_from,
                    "mode": str(rec.get("mode") or "accept-edits"),
                    "cwd": str(rec.get("cwd") or ""),
                    "project": project_name(str(rec.get("cwd") or "")),
                    "session": str(rec.get("session") or "default"),
                    "title": prompt_text.splitlines()[0][:80] if prompt_text else "(无标题任务)",
                    "prompt": prompt_text,
                    "response": str(rec.get("response") or ""),
                    "status": status,
                    "exit_code": exit_code,
                    "error_kind": error_kind,
                    "error_label": error_label,
                    "error": error_msg,
                    "duration_seconds": round(max(0.0, eff_dur), 1),
                    "cum_duration_seconds": round(max(0.0, cum_dur), 1),
                    "turns": turns,
                    "resumed": is_resumed,
                    "timestamp_ms": ts_ms,
                    "timestamp": ts_str,
                    "input_miss": in_tok,
                    "input_hit": hit_tok,
                    "output": out_tok,
                    "total_tokens": tot_tok,
                    "cum_total_tokens": cum_tot,
                    "cost_cny": 0.0,
                    "health": health,
                    "health_badge": health_badge,
                    "is_anomaly": is_err,
                    "dispatched_agy_calls": 0,
                    "steps_per_agy": None,
                    "tool_breakdown": None,
                    "prompt_chars": int(rec.get("prompt_chars") or len(prompt_text)),
                    "response_chars": int(rec.get("response_chars") or len(str(rec.get("response") or ""))),
                    "billing_mode": "quota",
                    "max_ctx_tokens": 0,
                    "avg_ctx_tokens": 0,
                    "compacts": 0,
                }
            )
    except Exception:
        pass
    return items


def project_name(cwd: str) -> str:
    if not cwd:
        return "未分类"
    clean = cwd.replace("/", "\\").rstrip("\\")
    parts = [p for p in clean.split("\\") if p]
    if not parts:
        return cwd
    if len(parts) >= 2 and parts[-1].lower() in ("src", "app", "clean"):
        return f"{parts[-2]}/{parts[-1]}"
    return parts[-1]


def fetch_agy_usage(force: bool = False) -> dict:
    now = time.time()
    with _usage_lock:
        if not force and _usage_cache["data"] and (now - float(_usage_cache["ts"])) < 60:
            return dict(_usage_cache["data"])  # type: ignore[arg-type]

    agy_exe = _resolve_agy_exe()
    rows: list[dict] = []
    error = ""
    try:
        proc = subprocess.run(
            [agy_exe, "usage"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
        )
        if proc.returncode == 0:
            for line in proc.stdout.splitlines():
                parts = [p.strip() for p in line.split("\t")]
                if len(parts) >= 3 and "%" in parts[2]:
                    pct_str = parts[2].replace("%", "").strip()
                    try:
                        pct = int(float(pct_str))
                    except ValueError:
                        pct = 0
                    rows.append(
                        {
                            "group": parts[0],
                            "metric": parts[1],
                            "remaining_pct": pct,
                            "reset_at": parts[3] if len(parts) >= 4 else "",
                        }
                    )
        else:
            error = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
    except Exception as exc:
        error = str(exc)

    payload = {
        "updated_at": datetime.now().isoformat(timespec="seconds"),
        "rows": rows,
        "error": error,
    }
    with _usage_lock:
        _usage_cache["ts"] = now
        _usage_cache["data"] = payload
    return payload


def build_overview(days: int) -> dict:
    pricing = load_pricing()
    now_ms = int(time.time() * 1000)
    cutoff_ms = now_ms - days * 86_400_000 if days > 0 else 0

    tasks: list[dict] = []

    # 1. 先全量完成差分，再按时间窗口过滤
    for item in load_agy_bridge_history():
        if cutoff_ms and item["timestamp_ms"] < cutoff_ms:
            continue
        tasks.append(item)

    # 2. 扫描 DSH 会话日志
    seen_paid_sessions_tools: set[str] = set()
    total_dsh_read_grep = 0
    total_dsh_poll = 0
    dispatched_steps_sum = 0
    dispatched_agy_sum = 0
    bypassed_dsh_cost = 0.0
    bypassed_session_ids: set[str] = set()

    if DSH_SESSIONS_DIR.is_dir():
        for zfile in DSH_SESSIONS_DIR.glob("*/*/session.v4.jsonl.zstd"):
            try:
                if cutoff_ms and int(zfile.stat().st_mtime * 1000) < cutoff_ms:
                    continue
            except OSError:
                continue
            parsed = parse_dsh_session(zfile)
            if not parsed:
                continue
            if cutoff_ms and parsed["last_ms"] < cutoff_ms:
                continue

            for idx, b in enumerate(parsed["buckets"]):
                prov = b["provider"]
                mod = b["model"]
                is_agy_plugin = prov.lower() == "agy"
                cost = estimate_cost_cny(
                    prov,
                    mod,
                    b["input_miss"],
                    b["input_hit"],
                    b["output"],
                    pricing,
                )
                dispatched_calls = parsed["dispatched_agy_calls"]
                if is_agy_plugin:
                    executor = "dsh-agy"
                    label = "DSH-AGY 插件"
                    billing = "quota"
                    billing_mode = "quota"
                    health, health_badge, steps_per_agy, is_anomaly = "green", "插件直连", None, False
                    breakdown = None
                else:
                    is_account = prov.lower() == "deepseek-account"
                    if parsed["delegation_depth"] > 0:
                        executor = "dsh-subagent"
                        label = "DSH 子代理 (账号额度)" if is_account else "DSH 子代理 (API)"
                    else:
                        executor = "dsh-lead"
                        label = "DSH 账号额度" if is_account else "DSH Lead (API)"
                    billing = "paid"
                    billing_mode = "account" if is_account else "api"
                    health, health_badge, steps_per_agy, is_anomaly = _classify_dsh_health(
                        b["steps"], dispatched_calls, cost
                    )
                    breakdown = {
                        "agy": dispatched_calls,
                        "read_grep": parsed["read_grep_calls"],
                        "shell": parsed["shell_calls"],
                        "poll": parsed["poll_calls"],
                        "write": parsed["write_calls"],
                    }
                    sid = parsed["session_id"]
                    if sid not in seen_paid_sessions_tools:
                        seen_paid_sessions_tools.add(sid)
                        total_dsh_read_grep += parsed["read_grep_calls"]
                        total_dsh_poll += parsed["poll_calls"]
                    if dispatched_calls > 0:
                        dispatched_steps_sum += b["steps"]
                        dispatched_agy_sum += dispatched_calls
                    elif b["steps"] >= 15:
                        bypassed_dsh_cost += cost
                        bypassed_session_ids.add(sid)

                dt_str = datetime.fromtimestamp(
                    parsed["last_ms"] / 1000.0
                ).isoformat(timespec="seconds")

                tasks.append(
                    {
                        "id": f"dsh-{parsed['session_id']}-{idx}",
                        "executor": executor,
                        "executor_label": label,
                        "billing": billing,
                        "provider": prov,
                        "model": mod,
                        "mode": f"depth={parsed['delegation_depth']}"
                        + (f" · 派单agy×{dispatched_calls}" if dispatched_calls else ""),
                        "cwd": parsed["cwd"],
                        "project": project_name(parsed["cwd"]),
                        "session": parsed["session_id"][:18],
                        "title": parsed["title"],
                        "prompt": parsed["first_user_text"],
                        "response": (
                            f"DSH 会话累计 {b['steps']} 步模型调用"
                            + (
                                f"，通过 ask_agy.py 派单 {dispatched_calls} 次"
                                f"（{steps_per_agy} 步/单）。"
                                if dispatched_calls
                                else "（未通过 ask_agy.py 派单）。"
                            )
                        ),
                        "status": "COMPLETED",
                        "exit_code": 0,
                        "error_kind": "NONE",
                        "error_label": "",
                        "error": "",
                        "duration_seconds": round(
                            max(0, parsed["last_ms"] - parsed["created_ms"]) / 1000.0, 1
                        ),
                        "cum_duration_seconds": round(
                            max(0, parsed["last_ms"] - parsed["created_ms"]) / 1000.0, 1
                        ),
                        "turns": b["steps"],
                        "resumed": False,
                        "timestamp_ms": parsed["last_ms"],
                        "timestamp": dt_str,
                        "input_miss": b["input_miss"],
                        "input_hit": b["input_hit"],
                        "output": b["output"],
                        "total_tokens": b["total"],
                        "cum_total_tokens": b["total"],
                        "cost_cny": cost,
                        "health": health,
                        "health_badge": health_badge,
                        "is_anomaly": is_anomaly,
                        "dispatched_agy_calls": dispatched_calls,
                        "steps_per_agy": steps_per_agy,
                        "tool_breakdown": breakdown,
                        "billing_mode": billing_mode,
                        "max_ctx_tokens": b.get("max_ctx", 0),
                        "avg_ctx_tokens": b.get("avg_ctx", 0),
                        "compacts": parsed.get("compacts", 0),
                    }
                )

    tasks.sort(key=lambda x: x["timestamp_ms"], reverse=True)

    # 3. 汇总统计与按项目聚合
    paid_cost = 0.0
    paid_tokens = 0
    paid_miss = 0
    paid_hit = 0
    paid_out = 0
    paid_count = 0

    agy_cli_tokens = 0
    agy_cli_count = 0
    agy_cli_miss = 0
    agy_cli_out = 0
    agy_error_count = 0
    agy_plugin_tokens = 0
    agy_plugin_count = 0
    agy_plugin_miss = 0
    agy_plugin_out = 0
    estimated_saved_cny = 0.0
    anomaly_total = 0

    projects_map: dict[str, dict] = {}

    for t in tasks:
        if t.get("is_anomaly"):
            anomaly_total += 1
        proj = t["project"]
        pm = projects_map.setdefault(
            proj,
            {
                "project": proj,
                "cwd": t["cwd"],
                "dsh_cost_cny": 0.0,
                "dsh_tokens": 0,
                "dsh_count": 0,
                "agy_tokens": 0,
                "agy_count": 0,
                "anomaly_count": 0,
                "bypassed_cost_cny": 0.0,
                "_disp_steps": 0,
                "_disp_agy": 0,
                "last_ms": 0,
            },
        )
        pm["last_ms"] = max(pm["last_ms"], t["timestamp_ms"])
        if t.get("is_anomaly"):
            pm["anomaly_count"] += 1

        if t["billing"] == "paid":
            paid_cost += t["cost_cny"]
            paid_tokens += t["total_tokens"]
            paid_miss += t["input_miss"]
            paid_hit += t["input_hit"]
            paid_out += t["output"]
            paid_count += 1
            pm["dsh_cost_cny"] += t["cost_cny"]
            pm["dsh_tokens"] += t["total_tokens"]
            pm["dsh_count"] += 1
            if t.get("dispatched_agy_calls", 0) > 0:
                pm["_disp_steps"] += t["turns"]
                pm["_disp_agy"] += t["dispatched_agy_calls"]
            elif t["turns"] >= 15:
                pm["bypassed_cost_cny"] += t["cost_cny"]
        else:
            estimated_saved_cny += estimate_cost_cny(
                "deepseek-official",
                "deepseek-v4-pro",
                t["input_miss"],
                t["input_hit"],
                t["output"],
                pricing,
            )
            pm["agy_tokens"] += t["total_tokens"]
            pm["agy_count"] += 1
            if t["executor"] == "agy-cli":
                agy_cli_tokens += t["total_tokens"]
                agy_cli_count += 1
                agy_cli_miss += t["input_miss"]
                agy_cli_out += t["output"]
                if t.get("is_anomaly"):
                    agy_error_count += 1
            else:
                agy_plugin_tokens += t["total_tokens"]
                agy_plugin_count += 1
                agy_plugin_miss += t["input_miss"]
                agy_plugin_out += t["output"]

    projects = sorted(
        projects_map.values(),
        key=lambda x: (x["dsh_cost_cny"], x["agy_tokens"] + x["dsh_tokens"]),
        reverse=True,
    )
    for p in projects:
        p["dsh_cost_cny"] = round(p["dsh_cost_cny"], 4)
        p["bypassed_cost_cny"] = round(p["bypassed_cost_cny"], 4)
        da = p.pop("_disp_agy")
        ds = p.pop("_disp_steps")
        p["avg_steps_per_agy"] = round(ds / da, 1) if da > 0 else None

    agy_total_tokens = agy_cli_tokens + agy_plugin_tokens
    all_tokens = paid_tokens + agy_total_tokens
    agy_token_share = round((agy_total_tokens / all_tokens) * 100, 1) if all_tokens else 0.0

    agy_eff = agy_cli_miss + agy_cli_out + agy_plugin_miss + agy_plugin_out
    paid_eff = paid_miss + paid_out
    all_eff = agy_eff + paid_eff
    agy_effective_share = round((agy_eff / all_eff) * 100, 1) if all_eff else 0.0

    paid_cache_rate = (
        round((paid_hit / (paid_miss + paid_hit)) * 100, 1)
        if (paid_miss + paid_hit) > 0
        else 0.0
    )
    avg_steps_per_agy = (
        round(dispatched_steps_sum / dispatched_agy_sum, 1) if dispatched_agy_sum > 0 else None
    )
    agy_success_rate = (
        round(((agy_cli_count - agy_error_count) / agy_cli_count) * 100, 1)
        if agy_cli_count > 0
        else 100.0
    )
    bypassed_dsh_count = len(bypassed_session_ids)

    # 整体健康红绿灯判定
    issues: list[str] = []
    if bypassed_dsh_cost >= 5.0:
        issues.append(f"绕开 AGY 花费 ¥{bypassed_dsh_cost:.2f}（{bypassed_dsh_count} 个会话）")
    if avg_steps_per_agy is not None and avg_steps_per_agy > 12.0:
        issues.append(f"派单会话平均 {avg_steps_per_agy} 步/单（目标 ≤6）")
    if agy_cli_count > 0 and agy_success_rate < 80.0:
        issues.append(f"AGY 成功率偏低 {agy_success_rate}%（报错 {agy_error_count} 次）")

    if issues:
        health_grade = "red"
        health_label = "告警：存在绕开 AGY 或高频超标"
        health_detail = "；".join(issues)
    elif (
        (avg_steps_per_agy is not None and avg_steps_per_agy > 6.0)
        or bypassed_dsh_count > 0
        or agy_error_count > 0
    ):
        health_grade = "amber"
        health_label = "亚健康：DSH 仍偏重或有偶发异常"
        parts = []
        if avg_steps_per_agy is not None:
            parts.append(f"每派 1 单 DSH 自转 {avg_steps_per_agy} 步")
        if bypassed_dsh_count > 0:
            parts.append(f"未派单会话 ¥{bypassed_dsh_cost:.2f}（{bypassed_dsh_count} 个）")
        if agy_error_count > 0:
            parts.append(f"AGY 报错 {agy_error_count} 次")
        health_detail = "；".join(parts)
    else:
        health_grade = "green"
        health_label = "健康：薄 DSH + 主力 AGY"
        ratio_str = f"{avg_steps_per_agy} 步/单" if avg_steps_per_agy is not None else "无超标"
        health_detail = f"协作顺畅（{ratio_str}，AGY 成功率 {agy_success_rate}%，无绕开黑洞）"

    return {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "days": days,
        "summary": {
            "paid_cost_cny": round(paid_cost, 4),
            "paid_tokens": paid_tokens,
            "paid_count": paid_count,
            "paid_cache_rate": paid_cache_rate,
            "agy_cli_count": agy_cli_count,
            "agy_cli_tokens": agy_cli_tokens,
            "agy_plugin_count": agy_plugin_count,
            "agy_plugin_tokens": agy_plugin_tokens,
            "agy_total_tokens": agy_total_tokens,
            "agy_token_share": agy_token_share,
            "agy_effective_share": agy_effective_share,
            "estimated_saved_cny": round(estimated_saved_cny, 4),
            "health_grade": health_grade,
            "health_label": health_label,
            "health_detail": health_detail,
            "avg_steps_per_agy": avg_steps_per_agy,
            "bypassed_dsh_cost_cny": round(bypassed_dsh_cost, 4),
            "bypassed_dsh_count": bypassed_dsh_count,
            "agy_error_count": agy_error_count,
            "agy_success_rate": agy_success_rate,
            "total_dsh_read_grep": total_dsh_read_grep,
            "total_dsh_poll": total_dsh_poll,
            "anomaly_count": anomaly_total,
        },
        "projects": projects,
        "tasks": tasks[:300],
        "pricing": pricing,
        "default_pricing": DEFAULT_PRICING,
    }


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    import sys as _sys
    if _sys.platform == "win32":
        import ctypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        k32 = ctypes.windll.kernel32
        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            code = ctypes.c_ulong(0)
            ok = k32.GetExitCodeProcess(handle, ctypes.byref(code))
            return bool(ok) and code.value == STILL_ACTIVE
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _inspect_dsh_live_tail(zfile: Path) -> dict | None:
    try:
        st = zfile.stat()
    except OSError:
        return None
    key = str(zfile)
    with _live_lock:
        cached = _live_tail_cache.get(key)
        if cached and cached[0] == st.st_mtime and cached[1] == st.st_size:
            return cached[2]
    try:
        raw = _zstd_decompress(zfile.read_bytes()).decode("utf-8", errors="replace")
    except Exception:
        return None

    cwd = ""
    model = ""
    provider = ""
    step = 0
    ctx_tokens = 0
    dispatched_agy = 0
    last_time_ms = int(st.st_mtime * 1000)
    last_event = ""
    last_tool_name = ""
    last_tool_is_agy = False
    turn_ended = False
    open_jobs: dict[str, tuple[str, bool]] = {}
    feed: list[dict] = []

    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            evt = json.loads(line)
        except json.JSONDecodeError:
            continue
        etype = str(evt.get("type") or "")
        etime = evt.get("time")
        if isinstance(etime, (int, float)) and etime > 0:
            last_time_ms = max(last_time_ms, int(etime))
        d = evt.get("data") or {}
        last_event = etype

        if etype == "session":
            cwd = str(d.get("cwd") or evt.get("cwd") or cwd)
        elif etype == "turn/start":
            turn_ended = False
        elif etype == "turn/end":
            turn_ended = True
        elif etype == "step/start":
            turn_ended = False
            step = max(step, int(d.get("step") or step))
        elif etype == "assistant/message":
            u = d.get("usage")
            if isinstance(u, dict):
                ctx_tokens = int(u.get("inputTokens") or 0) + int(u.get("cacheReadTokens") or 0)
            src = ((d.get("message") or {}).get("source") or {})
            if src.get("model"):
                model = str(src["model"])
            if src.get("provider"):
                provider = str(src["provider"])
        elif etype == "tool/call":
            tname = str(d.get("name") or d.get("toolName") or d.get("tool") or "").strip()
            raw_args = str(d.get("arguments") or "")
            is_agy = "ask_agy.py" in raw_args
            last_tool_name = tname
            last_tool_is_agy = is_agy
            if is_agy:
                dispatched_agy += 1
            if etime:
                ts_lbl = datetime.fromtimestamp(float(etime) / 1000.0).strftime("%H:%M:%S")
                act_txt = "调用 ask_agy.py 派单给 Antigravity" if is_agy else f"执行工具 {tname}"
                feed.append({
                    "ts_ms": int(etime),
                    "time": ts_lbl,
                    "actor": "bridge" if is_agy else "dsh",
                    "project": project_name(cwd),
                    "text": f"第 {step} 步 · {act_txt}",
                })
        elif etype == "job/registered":
            jid = str(d.get("jobId") or "")
            jlabel = str(d.get("label") or "")
            if jid:
                open_jobs[jid] = (str(d.get("kind") or "job"), "ask_agy.py" in jlabel)
        elif etype == "job/settled":
            jid = str(d.get("jobId") or "")
            open_jobs.pop(jid, None)

    result = {
        "session_id": zfile.parent.name,
        "cwd": cwd,
        "project": project_name(cwd),
        "model": model,
        "provider": provider,
        "step": step,
        "ctx_tokens": ctx_tokens,
        "dispatched_agy": dispatched_agy,
        "last_time_ms": last_time_ms,
        "last_event": last_event,
        "last_tool_name": last_tool_name,
        "last_tool_is_agy": last_tool_is_agy,
        "turn_ended": turn_ended,
        "open_jobs": open_jobs,
        "feed": feed[-6:],
    }
    with _live_lock:
        _live_tail_cache[key] = (st.st_mtime, st.st_size, result)
    return result


def build_live_status() -> dict:
    """实时链路透视数据（供前端 1.5s 轮询）：融合 ask_agy 心跳与活跃 DSH 会话。"""
    now = time.time()
    now_ms = int(now * 1000)

    # 1. 读取 ask_agy.py 写入的 live_state.json
    agy_active: dict | None = None
    agy_recent: dict | None = None
    live_feed: list[dict] = []

    if LIVE_STATE_FILE.is_file():
        try:
            raw_live = json.loads(LIVE_STATE_FILE.read_text(encoding="utf-8", errors="replace"))
            dispatches = raw_live.get("dispatches") if isinstance(raw_live, dict) else {}
            if isinstance(dispatches, dict):
                candidates = sorted(
                    (v for v in dispatches.values() if isinstance(v, dict)),
                    key=lambda x: float(x.get("updated_at") or 0),
                    reverse=True,
                )
                for item in candidates:
                    phase = str(item.get("phase") or "")
                    upd = float(item.get("updated_at") or 0)
                    age = max(0.0, now - upd)
                    pid = int(item.get("pid") or 0)
                    ts_lbl = datetime.fromtimestamp(upd).strftime("%H:%M:%S") if upd else ""
                    if phase in ("transferring", "agy_thinking", "agy_working", "fallback", "returning"):
                        if age <= 30.0 or _is_pid_alive(pid):
                            if agy_active is None:
                                agy_active = dict(item)
                                agy_active["elapsed_seconds"] = round(
                                    max(0.0, now - float(item.get("started_at") or upd)), 1
                                )
                            live_feed.append({
                                "ts_ms": int(upd * 1000),
                                "time": ts_lbl,
                                "actor": "bridge" if phase in ("transferring", "fallback", "returning") else "agy",
                                "project": str(item.get("project") or project_name(str(item.get("cwd") or ""))),
                                "text": str(item.get("current_action") or phase),
                            })
                    elif age <= 20.0 and agy_recent is None:
                        agy_recent = dict(item)
                        live_feed.append({
                            "ts_ms": int(upd * 1000),
                            "time": ts_lbl,
                            "actor": "bridge",
                            "project": str(item.get("project") or project_name(str(item.get("cwd") or ""))),
                            "text": str(item.get("current_action") or phase),
                        })
        except Exception:
            pass

    # 2. 扫描最近 15 分钟内活跃的 DSH 会话（仅看 mtime 最大的前 2 个）
    dsh_tail: dict | None = None
    if DSH_SESSIONS_DIR.is_dir():
        recent_files: list[tuple[float, Path]] = []
        for zfile in DSH_SESSIONS_DIR.glob("*/*/session.v4.jsonl.zstd"):
            try:
                mt = zfile.stat().st_mtime
                if (now - mt) <= 900.0:
                    recent_files.append((mt, zfile))
            except OSError:
                continue
        recent_files.sort(key=lambda x: x[0], reverse=True)
        for _mt, zfile in recent_files[:2]:
            info = _inspect_dsh_live_tail(zfile)
            if info and (dsh_tail is None or info["last_time_ms"] > dsh_tail["last_time_ms"]):
                dsh_tail = info

    # 3. 合成 DSH 节点
    dsh_state = "idle"
    dsh_label = "空闲 · 待命"
    dsh_action = "当前无活跃会话"
    dsh_project = ""
    dsh_step = 0
    dsh_ctx = 0
    dsh_model = ""
    dsh_warning = False
    dsh_idle_sec = 9999

    if dsh_tail:
        dsh_project = dsh_tail["project"]
        dsh_step = dsh_tail["step"]
        dsh_ctx = dsh_tail["ctx_tokens"]
        dsh_model = dsh_tail["model"]
        dsh_idle_sec = max(0, int((now_ms - dsh_tail["last_time_ms"]) / 1000))
        open_jobs: dict = dsh_tail["open_jobs"]
        has_open_agy_job = any(is_agy for _kind, is_agy in open_jobs.values())
        non_agy_jobs = [kind for kind, is_agy in open_jobs.values() if not is_agy]
        last_ev = dsh_tail["last_event"]

        if agy_active is not None or has_open_agy_job:
            dsh_state = "waiting_agy"
            dsh_label = "等待 AGY 回传"
            dsh_action = "任务已派发，等待 Antigravity 完成后回收摘要"
        elif dsh_idle_sec <= 90 and not dsh_tail["turn_ended"]:
            if last_ev == "tool/call" and dsh_tail["last_tool_is_agy"]:
                dsh_state = "waiting_agy"
                dsh_label = "正在派单给 AGY"
                dsh_action = "调用 ask_agy.py 传输任务"
            elif last_ev == "tool/call" or non_agy_jobs:
                tool_desc = dsh_tail["last_tool_name"] or (non_agy_jobs[0] if non_agy_jobs else "工具")
                dsh_state = "tooling"
                dsh_label = f"正在执行工具 · {tool_desc}"
                dsh_action = f"DSH 自己调用了 {tool_desc}"
            else:
                dsh_state = "thinking"
                dsh_label = "DSH 单独思考中"
                dsh_action = f"正在推理下一步（第 {dsh_step} 步）"
            if dsh_step >= 10 and dsh_tail["dispatched_agy"] == 0:
                dsh_warning = True
        else:
            dsh_state = "idle"
            dsh_label = "空闲 · 待命"
            dsh_action = f"上次活动 {dsh_project}（{dsh_idle_sec}s 前）"
        live_feed.extend(dsh_tail["feed"])

    # 4. 合成传输通道 (bridge) 与 Antigravity 节点
    bridge_state = "idle"
    bridge_label = "待命"
    bridge_elapsed = 0.0

    agy_state = "idle"
    agy_label = "空闲 · 待命"
    agy_action = "等待 DSH 派单"
    agy_model = ""
    agy_project = ""
    agy_step = 0
    agy_elapsed = 0.0

    if agy_active is not None:
        ph = str(agy_active.get("phase") or "agy_working")
        agy_model = str(agy_active.get("model") or "")
        agy_project = str(agy_active.get("project") or "")
        agy_step = int(agy_active.get("step_index") or 0)
        agy_elapsed = float(agy_active.get("elapsed_seconds") or 0.0)
        bridge_elapsed = agy_elapsed
        if ph == "transferring":
            bridge_state, bridge_label = "sending", "传输任务 →"
            agy_state, agy_label = "receiving", "正在接单"
            agy_action = str(agy_active.get("current_action") or "接收任务指令")
        elif ph == "fallback":
            bridge_state, bridge_label = "fallback", "429 切换模型"
            agy_state, agy_label = "thinking", "切换重试中"
            agy_action = str(agy_active.get("current_action") or "自动切换备选模型")
        elif ph == "returning":
            bridge_state, bridge_label = "returning", "← 回传摘要"
            agy_state, agy_label = "returning", "回传结果"
            agy_action = str(agy_active.get("current_action") or "回传精简摘要")
        elif ph == "agy_thinking":
            bridge_state, bridge_label = "active", "通道运行中"
            agy_state, agy_label = "thinking", "推理思考中"
            agy_action = str(agy_active.get("current_action") or "正在分析问题")
        else:
            bridge_state, bridge_label = "active", "通道运行中"
            agy_state, agy_label = "working", "正在解决问题"
            agy_action = str(agy_active.get("current_action") or "调用工具改码/自测")
    elif agy_recent is not None:
        ph = str(agy_recent.get("phase") or "done")
        agy_model = str(agy_recent.get("model") or "")
        agy_project = str(agy_recent.get("project") or "")
        agy_elapsed = float(agy_recent.get("elapsed_seconds") or 0.0)
        if ph == "done":
            bridge_state, bridge_label = "returning", "← 已完成回传"
            agy_state, agy_label = "done", "刚完成任务"
            agy_action = str(agy_recent.get("current_action") or "结果已回传给 DSH")
        else:
            bridge_state, bridge_label = "error", "异常中断"
            agy_state, agy_label = "error", "执行异常"
            agy_action = str(agy_recent.get("current_action") or "查看异常审计明细")

    # 5. 顶层总状态
    if bridge_state == "sending":
        overall_state, overall_tone, overall_label = "transferring", "agy", "正在向 Antigravity 传输任务"
        overall_detail = f"{agy_project or '工作区'} · {agy_model} · 已耗时 {agy_elapsed:.0f}s"
    elif bridge_state == "fallback":
        overall_state, overall_tone, overall_label = "fallback", "amber", "遇到 429 限流，正在自动切换备选模型"
        overall_detail = agy_action
    elif agy_state in ("thinking", "working"):
        overall_state, overall_tone, overall_label = "agy_working", "agy", f"Antigravity 正在解决问题（{agy_label}）"
        overall_detail = f"{agy_project} · {agy_model} · {agy_action} · 已耗时 {agy_elapsed:.0f}s"
    elif bridge_state == "returning":
        overall_state, overall_tone, overall_label = "returning", "agy", "正在向 DSH 回传摘要"
        overall_detail = f"{agy_project} · {agy_action}"
    elif bridge_state == "error":
        overall_state, overall_tone, overall_label = "error", "red", "Antigravity 刚刚异常中断"
        overall_detail = agy_action
    elif dsh_state == "waiting_agy":
        overall_state, overall_tone, overall_label = "transferring", "agy", "等待 Antigravity 响应"
        overall_detail = f"{dsh_project} · {dsh_action}"
    elif dsh_state in ("thinking", "tooling"):
        overall_state = "dsh_working" if dsh_state == "tooling" else "dsh_thinking"
        overall_tone = "red" if dsh_warning else "dsh"
        overall_label = (
            f"注意：{dsh_label}（已走 {dsh_step} 步未派单 AGY）"
            if dsh_warning
            else dsh_label
        )
        overall_detail = f"{dsh_project} · {dsh_model} · 上下文 {dsh_ctx // 1000}K"
    else:
        overall_state, overall_tone, overall_label = "idle", "muted", "全链路空闲 · 等待新任务"
        overall_detail = (
            f"最近活动：{dsh_project}（{dsh_idle_sec}s 前）"
            if dsh_tail and dsh_idle_sec < 86400
            else "暂无正在进行的任务"
        )

    live_feed.sort(key=lambda x: int(x.get("ts_ms") or 0), reverse=True)
    return {
        "ts": datetime.now().strftime("%H:%M:%S"),
        "overall_state": overall_state,
        "overall_tone": overall_tone,
        "overall_label": overall_label,
        "overall_detail": overall_detail,
        "dsh": {
            "state": dsh_state,
            "label": dsh_label,
            "action": dsh_action,
            "project": dsh_project,
            "model": dsh_model,
            "step": dsh_step,
            "ctx_tokens": dsh_ctx,
            "idle_seconds": dsh_idle_sec if dsh_tail else None,
            "warning": dsh_warning,
        },
        "bridge": {
            "state": bridge_state,
            "label": bridge_label,
            "elapsed_seconds": bridge_elapsed,
        },
        "agy": {
            "state": agy_state,
            "label": agy_label,
            "action": agy_action,
            "project": agy_project,
            "model": agy_model,
            "step": agy_step,
            "elapsed_seconds": agy_elapsed,
        },
        "feed": live_feed[:5],
    }


def _short_path(val: str) -> str:
    clean = str(val or "").replace("\\", "/")
    parts = [p for p in clean.split("/") if p]
    return "/".join(parts[-2:]) if len(parts) >= 2 else clean


def _friendly_tool_summary(tool_name: str, args_obj: dict | str | None) -> tuple[str, str]:
    """返回 (verb_label, target_summary)，用于对话流里的简洁工具步。"""
    tn = (tool_name or "").strip().lower()
    params: dict = {}
    if isinstance(args_obj, dict):
        params = args_obj
    elif isinstance(args_obj, str) and args_obj.strip().startswith("{"):
        try:
            loaded = json.loads(args_obj)
            if isinstance(loaded, dict):
                params = loaded
        except json.JSONDecodeError:
            pass

    target = ""
    if params.get("description"):
        target = str(params["description"]).strip().splitlines()[0][:80]
    if not target:
        for k in ("Path", "path", "file_path", "TargetFile", "FilePath", "DirectoryPath"):
            if params.get(k):
                target = _short_path(str(params[k]))
                break
    if not target:
        for k in ("CommandLine", "command", "cmd"):
            if params.get(k):
                cmd_line = str(params[k]).strip().splitlines()[0][:90]
                target = cmd_line
                break
    if not target:
        for k in ("pattern", "Pattern", "query", "Query", "name", "url", "Url", "job_id"):
            if params.get(k):
                target = str(params[k]).strip()[:70]
                break

    verb_map = {
        "read": "读取",
        "read_file": "读取",
        "view_file": "查看",
        "write": "写入",
        "write_file": "写入",
        "write_to_file": "写入",
        "edit": "编辑",
        "edit_file": "编辑",
        "replace_file_content": "修改",
        "multi_replace_file_content": "修改",
        "grep": "搜索",
        "grep_search": "搜索",
        "glob": "查找文件",
        "find_by_name": "查找文件",
        "list_dir": "浏览目录",
        "pwsh": "执行命令",
        "bash": "执行命令",
        "run_command": "执行命令",
        "job_output": "读取任务输出",
        "job_kill": "结束后台任务",
        "skill": "加载技能",
        "search_web": "联网搜索",
        "todo_write": "更新待办",
        "create_goal": "设定目标",
    }
    verb = verb_map.get(tn, f"调用 {tool_name}" if tool_name else "工具调用")
    return verb, target


def _extract_agy_cmd_args(cmd_text: str) -> tuple[str, str]:
    """从调用 ask_agy.py 的命令行里提取 (--session, --cwd)。"""
    sess = ""
    cwd = ""
    m_sess = re.search(r'--session\s+(?:"([^"]+)"|\'([^\']+)\'|([^\s]+))', cmd_text or "")
    if m_sess:
        sess = next((g for g in m_sess.groups() if g), "")
    m_cwd = re.search(r'--cwd\s+(?:"([^"]+)"|\'([^\']+)\'|([^\s]+))', cmd_text or "")
    if m_cwd:
        cwd = next((g for g in m_cwd.groups() if g), "")
    return sess, cwd


def _extract_text_from_parts(content: object) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        chunks = []
        for p in content:
            if isinstance(p, dict) and p.get("type") == "text" and p.get("text"):
                chunks.append(str(p["text"]))
        return "\n".join(chunks).strip()
    return ""


def parse_agy_trace_file(trace_file: Path) -> dict | None:
    """读取 ~/.agy-bridge/traces/<dispatch_id>.jsonl 并聚合为 Antigravity 步级对话轮次。"""
    if not trace_file.is_file():
        return None
    try:
        st = trace_file.stat()
    except OSError:
        return None

    dispatch_id = trace_file.stem
    conv_id = ""
    session = "default"
    cwd = ""
    project = ""
    model = ""
    mode = ""
    prompt = ""
    started_at = st.st_mtime
    updated_at = st.st_mtime
    ended = False
    status = "RUNNING"
    error_kind = "NONE"
    error_msg = ""
    response = ""
    fallback_from = ""
    fallbacks: list[dict] = []
    steps_map: dict[int, dict] = {}
    step_order: list[int] = []
    wall_seconds = 0.0
    usage_total: dict = {}

    try:
        lines = trace_file.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None

    for line in lines:
        if not line.strip():
            continue
        try:
            evt = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(evt, dict):
            continue
        ts = float(evt.get("ts") or 0.0)
        if ts > 0:
            updated_at = max(updated_at, ts)
        etype = str(evt.get("event") or "")

        if etype == "dispatch_start":
            started_at = ts or started_at
            conv_id = str(evt.get("resume_id") or conv_id)
            session = str(evt.get("session") or session)
            cwd = str(evt.get("cwd") or cwd)
            project = str(evt.get("project") or project_name(cwd))
            model = str(evt.get("model") or model)
            mode = str(evt.get("mode") or mode)
            prompt = str(evt.get("prompt") or prompt)
        elif etype == "init":
            if evt.get("conversation_id"):
                conv_id = str(evt["conversation_id"])
            init_d = evt.get("init") or {}
            if init_d.get("model"):
                model = str(init_d["model"])
        elif etype == "fallback":
            from_m = str(evt.get("from_model") or "")
            to_m = str(evt.get("to_model") or "")
            fallback_from = from_m or fallback_from
            if to_m:
                model = to_m
            fallbacks.append({
                "from_model": from_m,
                "to_model": to_m,
                "reason": str(evt.get("reason") or ""),
                "ts": ts,
            })
        elif etype == "step_update":
            su = evt.get("step_update") or {}
            if su.get("conversation_id"):
                conv_id = str(su["conversation_id"])
            sidx = int(su.get("step_index") or 0)
            stype = str(su.get("step_type") or "").strip().lower()
            if stype in ("user_input", "system_message"):
                continue
            if sidx not in steps_map:
                step_order.append(sidx)
                steps_map[sidx] = {
                    "step_index": sidx,
                    "step_type": stype,
                    "state": str(su.get("state") or "ACTIVE"),
                    "tool_name": "",
                    "verb": "",
                    "target": "",
                    "parameters": "",
                    "output": "",
                    "text": "",
                    "duration_seconds": 0.0,
                    "thinking_tokens": 0,
                }
            st_item = steps_map[sidx]
            st_item["step_type"] = stype or st_item["step_type"]
            st_item["state"] = str(su.get("state") or st_item["state"])
            if su.get("duration_seconds") is not None:
                st_item["duration_seconds"] = round(float(su["duration_seconds"] or 0.0), 2)
            if isinstance(su.get("usage"), dict):
                st_item["thinking_tokens"] = int(su["usage"].get("thinking_tokens") or st_item["thinking_tokens"])
            if su.get("text_delta"):
                st_item["text"] += str(su["text_delta"])
            if stype == "tool" or su.get("tool_name"):
                tinfo = su.get("tool_info") if isinstance(su.get("tool_info"), dict) else {}
                tname = str(su.get("tool_name") or tinfo.get("name") or st_item["tool_name"] or "")
                params = tinfo.get("parameters") if isinstance(tinfo.get("parameters"), dict) else None
                verb, target = _friendly_tool_summary(tname, params)
                st_item["tool_name"] = tname
                st_item["verb"] = verb
                if target:
                    st_item["target"] = target
                if params is not None:
                    st_item["parameters"] = json.dumps(params, ensure_ascii=False, indent=2)[:2500]
                if tinfo.get("output") is not None:
                    st_item["output"] = str(tinfo["output"])[:3000]
        elif etype == "result":
            res = evt.get("result") or {}
            if res.get("conversation_id"):
                conv_id = str(res["conversation_id"])
            if res.get("response"):
                response = str(res["response"]).strip()
            if res.get("status"):
                status = str(res["status"]).upper()
            if res.get("error"):
                error_msg = str(res["error"]).strip()
            if isinstance(res.get("usage"), dict):
                usage_total = res["usage"]
            if res.get("duration_seconds") is not None:
                wall_seconds = round(float(res["duration_seconds"] or 0.0), 1)
        elif etype == "dispatch_end":
            ended = True
            if evt.get("status"):
                status = str(evt["status"]).upper()
            error_kind = str(evt.get("error_kind") or error_kind)
            if evt.get("error") and not error_msg:
                error_msg = str(evt["error"]).strip()
            if evt.get("wall_seconds") is not None:
                wall_seconds = round(float(evt["wall_seconds"] or 0.0), 1)

    now = time.time()
    active = (not ended) and (now - updated_at <= 900.0)
    if not ended and not active:
        status = "INTERRUPTED"

    steps = [steps_map[i] for i in step_order]
    if not response:
        # 流式进行中或尚未收到 result 时，取最后一个 agent_response 文本实时展示
        for s in reversed(steps):
            if s["step_type"] == "agent_response" and s["text"].strip():
                response = s["text"].strip()
                break

    elapsed = wall_seconds if (ended and wall_seconds > 0) else round(max(0.0, (updated_at if ended else now) - started_at), 1)
    latest_action = ""
    if active:
        for s in reversed(steps):
            if s["state"] == "ACTIVE":
                latest_action = (
                    f"{s['verb']} {s['target']}".strip()
                    if s["step_type"] == "tool"
                    else "正在推理回复"
                )
                break
        if not latest_action:
            latest_action = "正在接单处理"
    elif status in ("SUCCESS", "COMPLETED", "OK"):
        latest_action = f"已完成（{len(steps)} 步）"
    else:
        latest_action = ERROR_LABELS.get(error_kind, status or "已结束")

    return {
        "dispatch_id": dispatch_id,
        "conversation_id": conv_id,
        "session": session,
        "cwd": cwd,
        "project": project or project_name(cwd),
        "model": model,
        "fallback_from": fallback_from,
        "mode": mode,
        "prompt": prompt,
        "response": response,
        "status": status,
        "active": active,
        "started_at": started_at,
        "updated_at": updated_at,
        "timestamp": datetime.fromtimestamp(updated_at).isoformat(timespec="seconds"),
        "elapsed_seconds": elapsed,
        "error_kind": error_kind,
        "error_label": ERROR_LABELS.get(error_kind, "") if error_kind != "NONE" else "",
        "error": error_msg,
        "fallbacks": fallbacks,
        "steps": steps,
        "has_trace": True,
        "usage": usage_total,
        "latest_action": latest_action,
    }


def _load_all_agy_turns() -> list[dict]:
    """合并 traces/*.jsonl（完整实时步级）与旧版 history.jsonl（降级摘要），按 dispatch_id/时间去重。"""
    turns: list[dict] = []
    seen_dispatch_ids: set[str] = set()
    seen_hist_keys: set[tuple[str, str]] = set()

    if TRACES_DIR.is_dir():
        for tf in sorted(TRACES_DIR.glob("*.jsonl"), key=lambda p: p.stat().st_mtime):
            parsed = parse_agy_trace_file(tf)
            if not parsed:
                continue
            turns.append(parsed)
            seen_dispatch_ids.add(parsed["dispatch_id"])
            if parsed["conversation_id"]:
                seen_hist_keys.add((parsed["conversation_id"], parsed["timestamp"][:16]))

    for h in load_agy_bridge_history():
        # 从 history.jsonl 记录里取出 dispatch_id（若新版已落盘）
        hist_cid = h["id"].split("-", 3)[-1] if h["id"].count("-") >= 3 else ""
        # 重新读取原始 dispatch_id 匹配用：通过 load_agy_bridge_history 已有字段做近似防重
        key_min = (h.get("timestamp") or "")[:16]
        if any(
            t["session"] == h["session"]
            and t["project"] == h["project"]
            and t["timestamp"][:16] == key_min
            and (not h["prompt"] or t["prompt"][:40] == h["prompt"][:40])
            for t in turns
        ):
            continue
        ts_ms = int(h.get("timestamp_ms") or 0)
        ts_sec = ts_ms / 1000.0 if ts_ms else time.time()
        turns.append({
            "dispatch_id": h["id"],
            "conversation_id": h.get("conversation_id") or "",
            "session": h["session"],
            "cwd": h["cwd"],
            "project": h["project"],
            "model": h["model"],
            "fallback_from": h.get("fallback_from") or "",
            "mode": h.get("mode") or "",
            "prompt": h.get("prompt") or "",
            "response": h.get("response") or "",
            "status": h.get("status") or "SUCCESS",
            "active": False,
            "started_at": max(0.0, ts_sec - float(h.get("duration_seconds") or 0.0)),
            "updated_at": ts_sec,
            "timestamp": h.get("timestamp") or "",
            "elapsed_seconds": float(h.get("duration_seconds") or 0.0),
            "error_kind": h.get("error_kind") or "NONE",
            "error_label": h.get("error_label") or "",
            "error": h.get("error") or "",
            "fallbacks": [],
            "steps": [],
            "has_trace": False,
            "usage": {"total_tokens": h.get("total_tokens", 0), "cache_read_tokens": h.get("input_hit", 0)},
            "latest_action": f"历史摘要 · {h.get('health_badge') or h.get('status')}",
        })

    turns.sort(key=lambda x: float(x.get("updated_at") or 0.0))
    return turns


def _find_dsh_session_file(session_id: str) -> Path | None:
    if not DSH_SESSIONS_DIR.is_dir() or not session_id:
        return None
    for zfile in DSH_SESSIONS_DIR.glob("*/*/session.v4.jsonl.zstd"):
        if zfile.parent.name == session_id or zfile.parent.name.startswith(session_id):
            return zfile
    return None


def _match_agy_turn_for_dsh_call(
    sess_name: str, call_cwd: str, call_ts_sec: float, agy_turns: list[dict]
) -> dict | None:
    """将 DSH 会话中的 ask_agy.py tool/call 精准关联到对应的 Antigravity 轮次。"""
    best = None
    best_delta = 1e18
    for t in agy_turns:
        if sess_name and t.get("session") != sess_name:
            continue
        if call_cwd and t.get("cwd"):
            if Path(call_cwd).name.lower() != Path(t["cwd"]).name.lower():
                continue
        start_diff = abs(float(t.get("started_at") or 0.0) - call_ts_sec)
        end_diff = abs(float(t.get("updated_at") or 0.0) - call_ts_sec)
        delta = min(start_diff, end_diff)
        # 允许 300s 内的启动/结束窗口匹配
        if delta <= 300.0 and delta < best_delta:
            best_delta = delta
            best = t
    return best


def build_sessions_list(days: int = 14) -> dict:
    """返回左侧「实时现场与对话列表」，按活跃状态与最近时间排序。"""
    now = time.time()
    cutoff = now - days * 86_400 if days > 0 else 0

    agy_turns = _load_all_agy_turns()
    # 按 conversation_id（无则按 dispatch_id）聚合成多轮对话
    agy_groups: dict[str, list[dict]] = {}
    for t in agy_turns:
        if cutoff and float(t.get("updated_at") or 0.0) < cutoff and not t.get("active"):
            continue
        gid = t.get("conversation_id") or t.get("dispatch_id")
        agy_groups.setdefault(gid, []).append(t)

    items: list[dict] = []
    for gid, grp in agy_groups.items():
        grp.sort(key=lambda x: float(x.get("started_at") or 0.0))
        first_t = grp[0]
        last_t = grp[-1]
        is_active = any(x.get("active") for x in grp)
        is_err = last_t.get("status") not in ("SUCCESS", "COMPLETED", "OK", "RUNNING")
        if is_active:
            state_tone, state_label = "agy", "运行中"
        elif is_err:
            state_tone, state_label = "red", last_t.get("error_label") or "异常"
        else:
            state_tone, state_label = "green", "已完成"
        title_raw = (first_t.get("prompt") or "").strip().splitlines()
        title = title_raw[0][:70] if title_raw else last_t.get("session") or "AGY 任务"
        items.append({
            "id": gid,
            "kind": "agy",
            "title": title,
            "subtitle": last_t.get("session") or "",
            "project": last_t.get("project") or "",
            "cwd": last_t.get("cwd") or "",
            "model": last_t.get("model") or "",
            "active": is_active,
            "state_tone": state_tone,
            "state_label": state_label,
            "latest_action": last_t.get("latest_action") or "",
            "step_count": len(grp),
            "updated_ms": int(float(last_t.get("updated_at") or 0.0) * 1000),
            "updated_at": last_t.get("timestamp") or "",
            "has_agy_dispatch": True,
            "has_trace": any(x.get("has_trace") for x in grp),
            "is_anomaly": is_err,
            "warning": False,
        })

    # DSH 会话（按最新 40 个文件）
    if DSH_SESSIONS_DIR.is_dir():
        zfiles: list[tuple[float, Path]] = []
        for zfile in DSH_SESSIONS_DIR.glob("*/*/session.v4.jsonl.zstd"):
            try:
                mt = zfile.stat().st_mtime
                if cutoff and mt < cutoff:
                    continue
                zfiles.append((mt, zfile))
            except OSError:
                continue
        zfiles.sort(key=lambda x: x[0], reverse=True)
        for mt, zfile in zfiles[:40]:
            parsed = parse_dsh_session(zfile)
            if not parsed:
                continue
            sid = parsed["session_id"]
            total_steps = sum(b["steps"] for b in parsed["buckets"])
            disp = int(parsed.get("dispatched_agy_calls") or 0)
            age_sec = max(0.0, now - (parsed["last_ms"] / 1000.0))
            is_active = age_sec <= 75.0
            tail = _inspect_dsh_live_tail(zfile) if age_sec <= 300.0 else None
            if tail and tail.get("turn_ended"):
                is_active = False
            warning = (total_steps >= 15 and disp == 0) or (disp > 0 and total_steps / disp > 12.0)
            if is_active and tail:
                has_open_agy = any(is_agy for _k, is_agy in (tail.get("open_jobs") or {}).values())
                if has_open_agy:
                    state_tone, state_label = "agy", "等待 AGY"
                    latest_action = "已派单给 Antigravity 执行中"
                elif tail.get("last_event") == "tool/call" or tail.get("open_jobs"):
                    tn = tail.get("last_tool_name") or "工具"
                    state_tone, state_label = ("red" if warning else "dsh"), f"执行 {tn}"
                    latest_action = f"第 {total_steps} 步 · DSH 执行 {tn}"
                else:
                    state_tone, state_label = ("red" if warning else "dsh"), "思考中"
                    latest_action = f"第 {total_steps} 步 · DSH 单独思考"
            else:
                if disp > 0:
                    ratio = round(total_steps / disp, 1)
                    state_tone = "green" if ratio <= 6 else ("amber" if ratio <= 12 else "red")
                    state_label = f"{ratio}步/单"
                    latest_action = f"共 {total_steps} 步 · 派单 AGY {disp} 次"
                elif warning:
                    state_tone, state_label = "red", f"绕开AGY({total_steps}步)"
                    latest_action = f"共 {total_steps} 步 · 未派单 AGY"
                else:
                    state_tone, state_label = "muted", f"{total_steps}步"
                    latest_action = f"共 {total_steps} 步"
            primary_model = parsed["buckets"][0]["model"] if parsed["buckets"] else ""
            items.append({
                "id": sid,
                "kind": "dsh",
                "title": parsed["title"] or sid[:18],
                "subtitle": sid[:16],
                "project": project_name(parsed["cwd"]),
                "cwd": parsed["cwd"],
                "model": primary_model,
                "active": is_active,
                "state_tone": state_tone,
                "state_label": state_label,
                "latest_action": latest_action,
                "step_count": total_steps,
                "updated_ms": int(parsed["last_ms"]),
                "updated_at": datetime.fromtimestamp(parsed["last_ms"] / 1000.0).isoformat(timespec="seconds"),
                "has_agy_dispatch": disp > 0,
                "has_trace": True,
                "is_anomaly": warning,
                "warning": warning,
            })

    items.sort(key=lambda x: (1 if x["active"] else 0, int(x.get("updated_ms") or 0)), reverse=True)
    return {
        "ts": datetime.now().strftime("%H:%M:%S"),
        "items": items,
    }


def build_agy_conversation_trace(conv_or_dispatch_id: str) -> dict:
    turns = _load_all_agy_turns()
    matched = [
        t for t in turns
        if t.get("conversation_id") == conv_or_dispatch_id or t.get("dispatch_id") == conv_or_dispatch_id
    ]
    if not matched:
        return {"found": False, "kind": "agy", "id": conv_or_dispatch_id, "turns": []}
    matched.sort(key=lambda x: float(x.get("started_at") or 0.0))
    first_t = matched[0]
    last_t = matched[-1]
    title_line = (first_t.get("prompt") or "").strip().splitlines()
    return {
        "found": True,
        "kind": "agy",
        "id": conv_or_dispatch_id,
        "title": title_line[0][:90] if title_line else last_t.get("session") or "AGY 对话",
        "project": last_t.get("project") or "",
        "cwd": last_t.get("cwd") or "",
        "session": last_t.get("session") or "",
        "model": last_t.get("model") or "",
        "active": any(x.get("active") for x in matched),
        "live_label": last_t.get("latest_action") or "",
        "conversation_id": str(last_t.get("conversation_id") or ""),
        "turns": matched,
    }


def build_dsh_session_trace(session_id: str, limit: int = 80) -> dict:
    zfile = _find_dsh_session_file(session_id)
    if not zfile:
        return {"found": False, "kind": "dsh", "id": session_id, "items": []}
    try:
        st = zfile.stat()
    except OSError:
        return {"found": False, "kind": "dsh", "id": session_id, "items": []}

    cache_key = f"{zfile}:{limit}"
    # 注意：如果关联了活跃的 ask_agy trace，不能直接用静态 zstd 缓存而错过 AGY 子轨迹更新，
    # 所以在返回前只缓存 DSH 基础解析结果，再实时挂载 agy_dispatch。
    with _live_lock:
        cached = _trace_parse_cache.get(cache_key)
    if cached and cached[0] == CACHE_SCHEMA_VERSION and cached[1] == st.st_mtime and cached[2] == st.st_size:
        base_result = json.loads(json.dumps(cached[3], ensure_ascii=False))
    else:
        try:
            raw = _zstd_decompress(zfile.read_bytes()).decode("utf-8", errors="replace")
        except Exception:
            return {"found": False, "kind": "dsh", "id": session_id, "items": []}

        cwd = ""
        title = ""
        model = ""
        dispatched_agy = 0
        total_steps = 0
        turn_ended = False
        items: list[dict] = []
        current_turn: dict | None = None
        tools_by_call_id: dict[str, dict] = {}
        last_ms = int(st.st_mtime * 1000)
        last_event = ""

        for line in raw.splitlines():
            if not line.strip():
                continue
            try:
                evt = json.loads(line)
            except json.JSONDecodeError:
                continue
            etype = str(evt.get("type") or "")
            etime = evt.get("time")
            ts_ms = int(etime) if isinstance(etime, (int, float)) and etime > 0 else last_ms
            if ts_ms > last_ms:
                last_ms = ts_ms
            last_event = etype
            ts_lbl = datetime.fromtimestamp(ts_ms / 1000.0).strftime("%H:%M:%S")
            d = evt.get("data") or {}

            if etype == "session":
                cwd = str(d.get("cwd") or evt.get("cwd") or cwd)
            elif etype == "session/title":
                t_str = str(d.get("title") or "").strip()
                if t_str:
                    title = t_str
            elif etype == "turn/start":
                turn_ended = False
            elif etype == "turn/end":
                turn_ended = True
            elif etype == "user/message":
                src = d.get("source") or {}
                skind = str(src.get("kind") or "user")
                msg_obj = d.get("message") if isinstance(d.get("message"), dict) else d
                txt = _extract_text_from_parts(msg_obj.get("content"))
                if not txt:
                    continue
                if skind in ("user-approval", "system"):
                    items.append({
                        "kind": "system",
                        "key": f"sys-{len(items)}",
                        "ts_ms": ts_ms,
                        "time": ts_lbl,
                        "text": txt[:240],
                    })
                else:
                    items.append({
                        "kind": "user",
                        "key": f"usr-{len(items)}",
                        "ts_ms": ts_ms,
                        "time": ts_lbl,
                        "text": txt[:6000],
                    })
                    current_turn = None
            elif etype == "step/start":
                step_no = int(d.get("step") or (total_steps + 1))
                total_steps = max(total_steps, step_no)
                current_turn = {
                    "kind": "dsh_turn",
                    "key": f"step-{step_no}-{ts_ms}",
                    "step": step_no,
                    "ts_ms": ts_ms,
                    "time": ts_lbl,
                    "model": model,
                    "reasoning": "",
                    "text": "",
                    "ctx_tokens": 0,
                    "tools": [],
                }
                items.append(current_turn)
            elif etype == "assistant/message":
                msg = d.get("message") or {}
                src = msg.get("source") or {}
                if src.get("model"):
                    model = str(src["model"])
                if current_turn is None:
                    total_steps += 1
                    current_turn = {
                        "kind": "dsh_turn",
                        "key": f"step-{total_steps}-{ts_ms}",
                        "step": total_steps,
                        "ts_ms": ts_ms,
                        "time": ts_lbl,
                        "model": model,
                        "reasoning": "",
                        "text": "",
                        "ctx_tokens": 0,
                        "tools": [],
                    }
                    items.append(current_turn)
                current_turn["model"] = model
                u = d.get("usage")
                if isinstance(u, dict):
                    current_turn["ctx_tokens"] = int(u.get("inputTokens") or 0) + int(u.get("cacheReadTokens") or 0)
                content = msg.get("content")
                if isinstance(content, list):
                    for part in content:
                        if not isinstance(part, dict):
                            continue
                        pt = part.get("type")
                        if pt == "reasoning" and part.get("text"):
                            current_turn["reasoning"] += str(part["text"])
                        elif pt == "text" and part.get("text"):
                            current_turn["text"] += str(part["text"])
                elif isinstance(content, str) and content.strip():
                    current_turn["text"] += content
                current_turn["reasoning"] = current_turn["reasoning"].strip()[:4000]
                current_turn["text"] = current_turn["text"].strip()[:6000]
            elif etype == "tool/call":
                call_id = str(d.get("callId") or d.get("id") or "")
                tname = str(d.get("name") or d.get("toolName") or "").strip()
                raw_args = d.get("arguments")
                args_str = raw_args if isinstance(raw_args, str) else json.dumps(raw_args or {}, ensure_ascii=False)
                verb, target = _friendly_tool_summary(tname, raw_args)
                is_agy = "ask_agy.py" in args_str
                if is_agy:
                    dispatched_agy += 1
                agy_sess, agy_cwd = _extract_agy_cmd_args(args_str) if is_agy else ("", "")
                if current_turn is None:
                    total_steps += 1
                    current_turn = {
                        "kind": "dsh_turn",
                        "key": f"step-{total_steps}-{ts_ms}",
                        "step": total_steps,
                        "ts_ms": ts_ms,
                        "time": ts_lbl,
                        "model": model,
                        "reasoning": "",
                        "text": "",
                        "ctx_tokens": 0,
                        "tools": [],
                    }
                    items.append(current_turn)
                tool_item = {
                    "call_id": call_id or f"tc-{len(current_turn['tools'])}",
                    "name": tname,
                    "verb": "派单给 Antigravity" if is_agy else verb,
                    "target": (f"session={agy_sess}" if agy_sess else target),
                    "args_preview": args_str[:2500],
                    "output_preview": "",
                    "state": "running",
                    "start_ms": ts_ms,
                    "duration_seconds": 0.0,
                    "is_agy_dispatch": is_agy,
                    "agy_session": agy_sess,
                    "agy_cwd": agy_cwd,
                    "agy_dispatch": None,
                }
                current_turn["tools"].append(tool_item)
                if call_id:
                    tools_by_call_id[call_id] = tool_item
            elif etype == "tool/result":
                msg = d.get("message") or {}
                cid = str(msg.get("toolCallId") or (msg.get("source") or {}).get("callId") or "")
                out_txt = _extract_text_from_parts(msg.get("content"))
                if cid and cid in tools_by_call_id:
                    ti = tools_by_call_id[cid]
                    ti["state"] = "done"
                    ti["duration_seconds"] = round(max(0.0, (ts_ms - ti["start_ms"]) / 1000.0), 1)
                    ti["output_preview"] = out_txt[:3000]

        total_items = len(items)
        truncated = False
        if limit > 0 and total_items > limit:
            first_user = [it for it in items if it["kind"] == "user"][:1]
            tail_items = items[-limit:]
            if first_user and first_user[0] not in tail_items:
                items = first_user + tail_items
            else:
                items = tail_items
            truncated = True

        base_result = {
            "found": True,
            "kind": "dsh",
            "id": zfile.parent.name,
            "title": title or (next((it["text"][:70] for it in items if it["kind"] == "user"), zfile.parent.name)),
            "project": project_name(cwd),
            "cwd": cwd,
            "model": model,
            "total_steps": total_steps,
            "dispatched_agy": dispatched_agy,
            "last_ms": last_ms,
            "last_event": last_event,
            "turn_ended": turn_ended,
            "total_items": total_items,
            "truncated": truncated,
            "items": items,
        }
        with _live_lock:
            _trace_parse_cache[cache_key] = (CACHE_SCHEMA_VERSION, st.st_mtime, st.st_size, base_result)
        base_result = json.loads(json.dumps(base_result, ensure_ascii=False))

    # 实时挂载 ask_agy 子轨迹（确保运行中的 Antigravity 步骤每秒更新）
    if base_result.get("dispatched_agy", 0) > 0:
        agy_turns = _load_all_agy_turns()
        for it in base_result["items"]:
            if it.get("kind") != "dsh_turn":
                continue
            for tc in it.get("tools") or []:
                if tc.get("is_agy_dispatch"):
                    matched_turn = _match_agy_turn_for_dsh_call(
                        tc.get("agy_session") or "",
                        tc.get("agy_cwd") or base_result.get("cwd") or "",
                        float(tc.get("start_ms") or 0) / 1000.0,
                        agy_turns,
                    )
                    if matched_turn:
                        tc["agy_dispatch"] = matched_turn
                        if matched_turn.get("active"):
                            tc["state"] = "running"

    age_sec = max(0.0, time.time() - (float(base_result.get("last_ms") or 0) / 1000.0))
    active = (not base_result.get("turn_ended")) and age_sec <= 75.0
    base_result["active"] = active
    if active:
        last_it = base_result["items"][-1] if base_result["items"] else None
        running_tools = [tc for tc in (last_it.get("tools") or []) if tc.get("state") == "running"] if last_it and last_it.get("kind") == "dsh_turn" else []
        if running_tools:
            rt = running_tools[-1]
            if rt.get("agy_dispatch") and rt["agy_dispatch"].get("active"):
                base_result["live_label"] = f"Antigravity · {rt['agy_dispatch'].get('latest_action') or '处理中'}"
            else:
                base_result["live_label"] = f"DSH 正在{rt['verb']} {rt['target']}".strip()
        else:
            base_result["live_label"] = f"DSH 正在思考第 {base_result.get('total_steps', 0)} 步..."
    else:
        base_result["live_label"] = f"已完成 · 共 {base_result.get('total_steps', 0)} 步"
    return base_result


class DashboardHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        return

    def _send_json(self, payload: object, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path in ("/", "/index.html"):
            body = INDEX_HTML.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return

        if parsed.path == "/api/health":
            self._send_json(
                {
                    "ok": True,
                    "app": "collab-dashboard",
                    "version": APP_VERSION,
                    "pid": os.getpid(),
                }
            )
            return

        if parsed.path == "/favicon.svg" and FAVICON_SVG.is_file():
            body = FAVICON_SVG.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "image/svg+xml")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self.end_headers()
            self.wfile.write(body)
            return

        if parsed.path == "/favicon.ico" and APP_ICON.is_file():
            body = APP_ICON.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "image/x-icon")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self.end_headers()
            self.wfile.write(body)
            return

        if parsed.path.startswith("/fonts/"):
            rel_name = parsed.path[len("/fonts/"):]
            if not rel_name or "/" in rel_name or "\\" in rel_name or ".." in rel_name:
                self.send_error(HTTPStatus.BAD_REQUEST, "Invalid font path")
                return
            font_path = (FONTS_DIR / rel_name).resolve()
            try:
                in_dir = font_path.is_relative_to(FONTS_DIR.resolve())
            except ValueError:
                in_dir = False
            mime = FONT_MIME.get(font_path.suffix.lower())
            if not in_dir or not font_path.is_file() or not mime:
                self.send_error(HTTPStatus.NOT_FOUND, "Font Not Found")
                return
            body = font_path.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "public, max-age=604800")
            self.end_headers()
            self.wfile.write(body)
            return

        if parsed.path == "/api/overview":
            qs = parse_qs(parsed.query)
            try:
                days = int((qs.get("days") or ["7"])[0])
            except ValueError:
                days = 7
            self._send_json(build_overview(days))
            return

        if parsed.path == "/api/live":
            self._send_json(build_live_status())
            return

        if parsed.path == "/api/sessions":
            qs = parse_qs(parsed.query)
            try:
                days = int((qs.get("days") or ["14"])[0])
            except ValueError:
                days = 14
            self._send_json(build_sessions_list(days))
            return

        if parsed.path == "/api/trace":
            qs = parse_qs(parsed.query)
            kind = (qs.get("kind") or ["dsh"])[0].lower()
            tid = (qs.get("id") or [""])[0].strip()
            try:
                limit = int((qs.get("limit") or ["80"])[0])
            except ValueError:
                limit = 80
            if kind == "agy":
                self._send_json(build_agy_conversation_trace(tid))
            else:
                self._send_json(build_dsh_session_trace(tid, limit=limit))
            return

        if parsed.path == "/api/usage":
            qs = parse_qs(parsed.query)
            force = (qs.get("force") or ["0"])[0] == "1"
            self._send_json(fetch_agy_usage(force=force))
            return

        self.send_error(HTTPStatus.NOT_FOUND, "Not Found")

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/api/pricing":
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                data = json.loads(raw.decode("utf-8"))
                updated = save_pricing(data)
                self._send_json({"ok": True, "pricing": updated})
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=400)
            return
        if parsed.path == "/api/takeover":
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                data = json.loads(raw.decode("utf-8"))
                res = launch_agy_takeover(
                    mode=str(data.get("mode") or "hub"),
                    conversation_id=str(data.get("conversation_id") or ""),
                    cwd=str(data.get("cwd") or ""),
                    theme=str(data.get("theme") or "dark"),
                    open_browser=bool(data.get("open_browser", True)),
                )
                status_code = 200 if res.get("ok") else 400
                self._send_json(res, status=status_code)
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=400)
            return
        self.send_error(HTTPStatus.NOT_FOUND, "Not Found")


def _is_hub_alive(port: int = 4400) -> bool:
    import urllib.request
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=0.8) as resp:
            return resp.status == 200
    except Exception:
        return False


def launch_agy_takeover(
    mode: str = "hub",
    conversation_id: str = "",
    cwd: str = "",
    theme: str = "dark",
    open_browser: bool = True,
) -> dict:
    """一键接管 DSH 通过 agy -p 创建的会话（官方 Web Hub 或交互终端 --resume）。"""
    import sys as _sys

    mode_clean = (mode or "hub").strip().lower()
    if mode_clean not in ("hub", "cli"):
        return {"ok": False, "error": f"不支持的接管模式: {mode_clean}"}

    conv_id = (conversation_id or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{0,128}", conv_id):
        return {"ok": False, "error": "非法的 conversation_id"}

    theme_clean = "light" if (theme or "").strip().lower() == "light" else "dark"
    valid_cwd = cwd if (cwd and Path(cwd).is_dir()) else str(Path.home())
    agy_exe = _resolve_agy_exe()

    if mode_clean == "hub":
        hub_port = 4400
        if not _is_hub_alive(hub_port):
            flags = (0x08000000 | 0x00000008) if _sys.platform == "win32" else 0
            subprocess.Popen(
                [agy_exe, "--hub", "--hub-port", str(hub_port)],
                cwd=valid_cwd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=flags,
            )
            deadline = time.monotonic() + 6.0
            while time.monotonic() < deadline:
                if _is_hub_alive(hub_port):
                    break
                time.sleep(0.2)
        if not _is_hub_alive(hub_port):
            return {"ok": False, "error": f"未能启动 Antigravity Web Hub (端口 {hub_port})"}
        url = f"http://127.0.0.1:{hub_port}/?hostTheme={theme_clean}"
        if open_browser:
            webbrowser.open(url)
        return {
            "ok": True,
            "mode": "hub",
            "url": url,
            "conversation_id": conv_id,
            "message": "已打开 Antigravity 官方图形接管控制台",
        }

    # mode == "cli"
    if not conv_id:
        return {"ok": False, "error": "终端直达需要有效的 conversation_id"}
    if _sys.platform == "win32":
        create_new_console = getattr(subprocess, "CREATE_NEW_CONSOLE", 0x00000010)
        subprocess.Popen(
            [agy_exe, "--resume", conv_id],
            cwd=valid_cwd,
            creationflags=create_new_console,
        )
        return {
            "ok": True,
            "mode": "cli",
            "conversation_id": conv_id,
            "message": f"已在交互终端直达会话 {conv_id[:8]}",
        }
    return {
        "ok": True,
        "mode": "cli",
        "conversation_id": conv_id,
        "command": f"agy --resume {conv_id}",
        "message": f"请运行：agy --resume {conv_id}",
    }


def create_dashboard_server(
    host: str = "127.0.0.1", port: int = 18765
) -> tuple[ThreadingHTTPServer, int]:
    """创建并绑定协作监控看板 HTTP 服务（自动尝试 port..port+19）。"""
    for offset in range(20):
        candidate = port + offset
        try:
            return ThreadingHTTPServer((host, candidate), DashboardHandler), candidate
        except OSError:
            continue
    raise OSError(f"无法绑定 {host}:{port}~{port + 19} 范围内的任意端口")


def main() -> int:
    parser = argparse.ArgumentParser(description="DSH + Antigravity 协作监控看板服务")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18765)
    parser.add_argument("--open", action="store_true", help="启动后自动打开浏览器")
    args = parser.parse_args()

    server, bound_port = create_dashboard_server(args.host, args.port)

    url = f"http://{args.host}:{bound_port}"
    print(f"[collab-dashboard] Running at {url}", flush=True)
    if args.open:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
