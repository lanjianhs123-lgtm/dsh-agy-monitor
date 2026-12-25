#!/usr/bin/env python3
"""DSH -> Antigravity CLI (agy -p) 轻量派单封装脚本（纯标准库）。

用途：
- 严格调用本机官方未修改的 `agy.exe -p`（无头模式），100% 符合 Google Antigravity
  允许从外部 harness 调用 `agy -p` 作为子代理/工具的政策。
- 解决 Windows 终端多行文本、引号转义与 UTF-8 中文编码问题，并自动避开 Windows 下
  `--mode auto` 不可用导致的沙盒回退告警。
- 自动按工作区 + 会话名记录 `conversation_id` 与上一轮累计用量，精确计算本轮增量
  (`delta_usage` / `delta_duration_seconds`)，避免看板重复计算。
- 完整记录真实错误（429 / 超时 / 权限被拒）并支持 429 自动切换备选模型重试一次。
- 超时也会写入账本，并向 stdout 返回精简摘要，避免撑爆 DSH Lead 上下文。
"""

from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
import uuid

def default_agy_candidates() -> list[Path]:
    candidates: list[Path] = []
    env_path = os.environ.get("AGY_PATH", "").strip()
    if env_path:
        candidates.append(Path(env_path))
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        candidates.append(Path(local_app) / "agy" / "bin" / "agy.exe")
    candidates.append(Path.home() / "AppData" / "Local" / "agy" / "bin" / "agy.exe")
    return candidates


GLOBAL_HISTORY_FILE = Path.home() / ".agy-bridge" / "history.jsonl"
LIVE_STATE_FILE = Path.home() / ".agy-bridge" / "live_state.json"
TRACES_DIR = Path.home() / ".agy-bridge" / "traces"

USAGE_KEYS = (
    "input_tokens",
    "output_tokens",
    "thinking_tokens",
    "cache_read_tokens",
    "total_tokens",
)

MODEL_ALIASES: dict[str, str] = {
    "fast": "gemini-4-hydrogen-low",
    "hydrogen": "gemini-4-hydrogen-medium",
    "hydrogen-high": "gemini-4-hydrogen-high",
    "helium": "gemini-helium-medium",
    "helium-high": "gemini-helium-high",
    "neon-low": "gemini-4-neon-low",
    "neon": "gemini-4-neon-medium",
    "neon-high": "gemini-4-neon-high",
    "neon-xhigh": "gemini-4-neon-xhigh",
    "carbon": "gemini-4-carbon-medium",
    "carbon-high": "gemini-4-carbon-high",
    "sonnet-low": "claude-sonnet-5-5-low",
    "sonnet": "claude-sonnet-5-5-medium",
    "sonnet-high": "claude-sonnet-5-5-high",
    "opus": "claude-opus-5-5-medium",
    "opus-high": "claude-opus-5-5-high",
    "orchestrator": "gemini-pro-orchestrator-neon",
}

NOISE_STDERR_SUBSTRINGS = (
    "sandboxing on Windows requires Windows 11 24H2 or later",
)


def resolve_agy_exe(explicit: str | None) -> str:
    if explicit:
        return explicit
    for candidate in default_agy_candidates():
        if candidate.is_file():
            return str(candidate)
    found = shutil.which("agy") or shutil.which("agy.exe")
    if found:
        return found
    raise FileNotFoundError(
        "未找到 agy 可执行文件，请将其加入 PATH、设置环境变量 AGY_PATH 或通过 --agy-path 指定。"
    )


def resolve_model(name: str) -> str:
    return MODEL_ALIASES.get(name.strip().lower(), name.strip())


def resolve_effective_mode(requested_mode: str) -> str:
    # Windows 下 --mode auto 会因缺少沙盒内核支持反复打印 warning 并回退默认模式
    if sys.platform == "win32" and requested_mode == "auto":
        return "accept-edits"
    return requested_mode


def load_sessions(state_file: Path) -> dict[str, dict]:
    if not state_file.is_file():
        return {}
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_sessions(state_file: Path, data: dict[str, dict]) -> None:
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def read_prompt(args: argparse.Namespace) -> str:
    if args.file:
        text = Path(args.file).read_text(encoding="utf-8")
    elif args.prompt is not None:
        text = args.prompt
    elif not sys.stdin.isatty():
        text = sys.stdin.read()
    else:
        raise ValueError("请通过 -p、-f <文件> 或标准输入提供任务内容。")
    text = text.strip()
    if not text:
        raise ValueError("任务内容不能为空。")
    return text


def parse_json_output(raw: str) -> dict | None:
    raw = raw.strip()
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        for line in reversed(raw.splitlines()):
            line = line.strip()
            if line.startswith("{") and line.endswith("}"):
                try:
                    parsed = json.loads(line)
                    if isinstance(parsed, dict):
                        return parsed
                except json.JSONDecodeError:
                    continue
        return None


def filter_stderr(stderr: str) -> str:
    lines = []
    for line in (stderr or "").splitlines():
        if any(noise in line for noise in NOISE_STDERR_SUBSTRINGS):
            continue
        if line.strip():
            lines.append(line.rstrip())
    return "\n".join(lines).strip()


def normalize_usage(raw_usage: dict | None) -> dict[str, int]:
    u = raw_usage or {}
    return {k: int(u.get(k) or 0) for k in USAGE_KEYS}


def compute_deltas(
    cur_usage: dict[str, int],
    cur_duration: float,
    prev_entry: dict | None,
    conv_id: str,
) -> tuple[dict[str, int], float]:
    """根据同一 conversation_id 的上一轮累计值计算本轮真实增量。"""
    if not prev_entry or not conv_id or prev_entry.get("conversation_id") != conv_id:
        return dict(cur_usage), round(max(0.0, cur_duration), 3)

    prev_usage = normalize_usage(prev_entry.get("last_usage"))
    delta_usage: dict[str, int] = {}
    for k in USAGE_KEYS:
        cur_v = cur_usage[k]
        prev_v = prev_usage[k]
        delta_usage[k] = cur_v - prev_v if cur_v >= prev_v else cur_v

    prev_dur = float(prev_entry.get("last_duration_seconds") or 0.0)
    delta_dur = cur_duration - prev_dur if cur_duration >= prev_dur else cur_duration
    return delta_usage, round(max(0.0, delta_dur), 3)


def find_prev_session_entry(
    sessions: dict[str, dict], session_name: str, resume_id: str | None
) -> dict | None:
    saved = sessions.get(session_name)
    if isinstance(saved, dict):
        if not resume_id or saved.get("conversation_id") == resume_id:
            return saved
    if resume_id:
        for val in sessions.values():
            if isinstance(val, dict) and val.get("conversation_id") == resume_id:
                return val
    return None


def find_recent_project_session(
    sessions: dict[str, dict],
    max_age_hours: float = 4.0,
    max_turns: int = 6,
) -> tuple[str, dict] | None:
    """查找同项目最近活跃且未超轮数的会话，防止误换 --session 别名导致冷启动。"""
    now = datetime.now()
    best: tuple[datetime, str, dict] | None = None
    for name, entry in sessions.items():
        if not isinstance(entry, dict) or not entry.get("conversation_id"):
            continue
        turn_count = int(entry.get("turn_count") or entry.get("last_num_turns") or 0)
        if turn_count >= max_turns:
            continue
        upd_str = str(entry.get("updated_at") or "").strip()
        if not upd_str:
            continue
        try:
            upd_dt = datetime.fromisoformat(upd_str)
        except ValueError:
            continue
        age_hours = (now - upd_dt).total_seconds() / 3600.0
        if age_hours < 0 or age_hours > max_age_hours:
            continue
        if best is None or upd_dt > best[0]:
            best = (upd_dt, name, entry)
    if best is None:
        return None
    return best[1], best[2]


def classify_error(
    returncode: int,
    parsed: dict | None,
    stderr: str,
    timed_out: bool,
) -> tuple[str, str]:
    """识别错误类别并保留完整错误原因，避免 429/超时被 response 文本掩盖。"""
    if timed_out:
        return "TIMEOUT", filter_stderr(stderr) or "subprocess timeout expired"

    parts: list[str] = []
    parsed_err = str((parsed or {}).get("error") or "").strip()
    if parsed_err:
        parts.append(parsed_err)

    denied = (parsed or {}).get("denied_actions") or []
    denied_names = [
        str(d.get("action") or d.get("display_name") or d)
        for d in denied
        if isinstance(d, dict)
    ]
    if denied_names:
        parts.append(f"denied_actions: {', '.join(denied_names)}")

    clean_stderr = filter_stderr(stderr)
    if clean_stderr and clean_stderr not in parsed_err:
        parts.append(clean_stderr)

    status = str((parsed or {}).get("status") or "").upper()
    response_text = str((parsed or {}).get("response") or "").strip()
    merged = " | ".join(p for p in parts if p).strip()
    hay = f"{merged}\n{response_text}".lower()

    if returncode == 0 and parsed and status in ("", "SUCCESS", "COMPLETED", "OK") and not parsed_err:
        if denied_names and not response_text:
            return "PERMISSION_DENIED", merged or "无头模式工具权限被自动拒绝"
        return "NONE", ""

    if any(
        kw in hay
        for kw in (
            "resource_exhausted",
            "credits balance is too low",
            "code 429",
            "quota",
            "429",
        )
    ):
        return "QUOTA_429", merged or "RESOURCE_EXHAUSTED (429)"

    if any(kw in hay for kw in ("print_timeout", "print timeout", "deadline_exceeded")):
        return "TIMEOUT", merged or "print timeout"

    if denied_names and not response_text:
        return "PERMISSION_DENIED", merged or "无头模式工具权限被自动拒绝"

    if returncode != 0 or not parsed or status not in ("", "SUCCESS", "COMPLETED", "OK"):
        return "PROCESS_ERROR", merged or f"exit_code={returncode}, status={status or 'UNKNOWN'}"

    return "NONE", ""


def build_cmd(
    agy_exe: str,
    model_id: str,
    effective_mode: str,
    timeout: int,
    use_skip_perms: bool,
    resume_id: str | None,
    add_dirs: list[str],
    prompt: str,
    output_format: str = "stream-json",
) -> list[str]:
    cmd: list[str] = [
        agy_exe,
        "--model",
        model_id,
        "--mode",
        effective_mode,
        "--output-format",
        output_format,
        "--print-timeout",
        f"{timeout}s",
    ]
    if use_skip_perms:
        cmd.append("--dangerously-skip-permissions")
    if resume_id:
        cmd.extend(["--resume", resume_id])
    for extra in add_dirs:
        cmd.extend(["--add-dir", str(Path(extra).resolve())])
    cmd.append(f"-p={prompt}")
    return cmd


_live_lock = threading.Lock()


def update_live_state(dispatch_id: str, payload: dict) -> None:
    """原子更新 ~/.agy-bridge/live_state.json，供看板 1.5s 实时透视框读取。"""
    now_ts = time.time()
    with _live_lock:
        try:
            LIVE_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            data: dict = {"dispatches": {}}
            if LIVE_STATE_FILE.is_file():
                try:
                    loaded = json.loads(LIVE_STATE_FILE.read_text(encoding="utf-8", errors="replace"))
                    if isinstance(loaded, dict) and isinstance(loaded.get("dispatches"), dict):
                        data = loaded
                except Exception:
                    pass
            dispatches: dict = data.setdefault("dispatches", {})
            # 清理超过 120s 的已完成旧条目
            stale_keys = [
                k for k, v in dispatches.items()
                if isinstance(v, dict)
                and v.get("phase") in ("done", "error")
                and (now_ts - float(v.get("updated_at") or 0)) > 120.0
            ]
            for k in stale_keys:
                dispatches.pop(k, None)

            entry = dict(dispatches.get(dispatch_id) or {})
            entry.update(payload)
            entry["dispatch_id"] = dispatch_id
            entry["updated_at"] = now_ts
            dispatches[dispatch_id] = entry

            tmp_file = LIVE_STATE_FILE.with_suffix(f".tmp.{os.getpid()}")
            tmp_file.write_text(
                json.dumps(data, ensure_ascii=False),
                encoding="utf-8",
            )
            os.replace(tmp_file, LIVE_STATE_FILE)
        except Exception:
            pass


def parse_stream_event(line: str) -> dict | None:
    text = (line or "").strip()
    if not text.startswith("{") or not text.endswith("}"):
        return None
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        return None


_trace_lock = threading.Lock()


def append_trace_event(trace_file: Path, record: dict) -> None:
    """实时追加一行 NDJSON 轨迹事件并立刻 flush，供监控台 1.5s 轮询展示。"""
    with _trace_lock:
        try:
            trace_file.parent.mkdir(parents=True, exist_ok=True)
            with trace_file.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
                fh.flush()
        except Exception:
            pass


def _summarize_tool_action(tool_name: str, params: dict | None) -> str:
    """将 tool_name + tool_info.parameters 压成简短人类可读动作。"""
    tn = (tool_name or "").strip().lower()
    p = params if isinstance(params, dict) else {}
    target = ""
    for k in ("Path", "path", "TargetFile", "FilePath", "file_path", "DirectoryPath"):
        if p.get(k):
            val = str(p[k]).replace("\\", "/")
            parts = [x for x in val.split("/") if x]
            target = "/".join(parts[-2:]) if len(parts) >= 2 else val
            break
    if not target:
        for k in ("CommandLine", "command", "cmd"):
            if p.get(k):
                target = str(p[k]).strip().splitlines()[0][:70]
                break
    if not target:
        for k in ("pattern", "query", "Pattern", "Query", "url", "Url"):
            if p.get(k):
                target = str(p[k]).strip()[:60]
                break

    verbs = {
        "read_file": "读取",
        "view_file": "查看",
        "write_file": "写入",
        "write_to_file": "写入",
        "edit_file": "编辑",
        "replace_file_content": "修改",
        "multi_replace_file_content": "修改",
        "run_command": "运行命令",
        "grep_search": "搜索",
        "find_by_name": "查找",
        "list_dir": "浏览目录",
        "search_web": "联网搜索",
    }
    verb = verbs.get(tn, f"调用 {tool_name}" if tool_name else "执行工具")
    return f"{verb} {target}".strip() if target else verb


def classify_step_event(evt: dict) -> tuple[str, str, int]:
    """从 stream-json 的 step_update 中提取 (phase, action_label, step_index)。"""
    su = evt.get("step_update") or {}
    step_type = str(su.get("step_type") or "").strip().lower()
    tool_name = str(su.get("tool_name") or su.get("tool") or "").strip()
    tool_info = su.get("tool_info") if isinstance(su.get("tool_info"), dict) else {}
    params = tool_info.get("parameters") if isinstance(tool_info.get("parameters"), dict) else None
    step_index = int(su.get("step_index") or 0)
    if step_type in ("agent_response", "thinking", "reasoning", "user_input", "system_message"):
        return (
            "agy_thinking",
            ("正在推理生成回复" if step_type in ("agent_response", "thinking", "reasoning") else "已接收指令"),
            step_index,
        )
    if step_type == "tool" or tool_name:
        return "agy_working", _summarize_tool_action(tool_name or str(tool_info.get("name") or ""), params), step_index
    if step_type:
        return "agy_working", f"执行步骤: {step_type}", step_index
    return "agy_thinking", "正在处理中", step_index


def invoke_agy(
    cmd: list[str],
    work_dir: Path,
    timeout: int,
    env: dict[str, str],
    on_event: object = None,
) -> tuple[int, str, str, float, bool]:
    start = time.monotonic()
    stderr_chunks: list[str] = []
    stdout_lines: list[str] = []
    timed_out_flag = threading.Event()
    result_payload_json: list[str] = []

    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(work_dir),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=env,
        )
    except OSError as exc:
        return 1, "", str(exc), round(time.monotonic() - start, 2), False

    def _drain_stderr() -> None:
        assert proc.stderr is not None
        try:
            for sline in proc.stderr:
                stderr_chunks.append(sline)
        except Exception:
            pass

    def _kill_on_timeout() -> None:
        timed_out_flag.set()
        try:
            proc.kill()
        except Exception:
            pass

    err_thread = threading.Thread(target=_drain_stderr, daemon=True)
    err_thread.start()
    timer = threading.Timer(timeout + 30, _kill_on_timeout)
    timer.daemon = True
    timer.start()

    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            stdout_lines.append(line)
            evt = parse_stream_event(line)
            if evt:
                etype = evt.get("event")
                if etype == "result" and isinstance(evt.get("result"), dict):
                    result_payload_json.append(json.dumps(evt["result"], ensure_ascii=False))
                if callable(on_event):
                    try:
                        on_event(evt)
                    except Exception:
                        pass
        proc.wait()
    finally:
        timer.cancel()
        err_thread.join(timeout=2.0)

    wall = round(time.monotonic() - start, 2)
    raw_stderr = "".join(stderr_chunks)
    if timed_out_flag.is_set():
        return (
            124,
            result_payload_json[-1] if result_payload_json else "".join(stdout_lines),
            raw_stderr or f"agy subprocess timeout after {timeout + 30}s",
            wall,
            True,
        )
    raw_stdout = result_payload_json[-1] if result_payload_json else "".join(stdout_lines)
    return proc.returncode or 0, raw_stdout, raw_stderr, wall, False


def write_history_entry(entry: dict) -> None:
    try:
        GLOBAL_HISTORY_FILE.parent.mkdir(parents=True, exist_ok=True)
        with GLOBAL_HISTORY_FILE.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        pass


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(
        description="调用本机官方 agy -p 执行任务，支持自动会话复用、增量记账与 429 自动切换备选模型。"
    )
    parser.add_argument("-p", "--prompt", help="任务指令文本")
    parser.add_argument("-f", "--file", help="从 UTF-8 文本文件读取任务指令")
    parser.add_argument(
        "--cwd",
        default=os.getcwd(),
        help="agy 执行的工作目录（默认当前目录）",
    )
    parser.add_argument(
        "--model",
        default="helium-high",
        help="模型 ID 或别名（fast/helium/helium-high/neon/neon-high/sonnet/opus/orchestrator，默认 helium-high）",
    )
    parser.add_argument(
        "--fallback-model",
        default="sonnet",
        help="触发 429/配额耗尽时自动切换重试的备选模型（默认 sonnet）",
    )
    parser.add_argument(
        "--no-fallback",
        action="store_true",
        help="禁用 429 自动切换备选模型",
    )
    parser.add_argument(
        "--mode",
        choices=("auto", "accept-edits", "plan"),
        default="accept-edits",
        help="agy 执行模式（默认 accept-edits；Windows 下 auto 会自动映射为 accept-edits 以消除沙盒告警）",
    )
    parser.add_argument(
        "--dangerously-skip-permissions",
        "--skip-permissions",
        action="store_true",
        dest="skip_permissions",
        help="透传 --dangerously-skip-permissions 自动放行无头模式下的工具权限",
    )
    parser.add_argument(
        "--no-skip-permissions",
        action="store_true",
        help="禁用默认附带的 --dangerously-skip-permissions",
    )
    parser.add_argument(
        "--session",
        default="default",
        help="本地会话别名，同工作区同别名自动 --resume 续接上下文（默认 default）",
    )
    parser.add_argument(
        "--resume",
        help="显式指定要续接的 conversation_id（优先级高于 --session）",
    )
    parser.add_argument(
        "--new",
        action="store_true",
        help="忽略已保存的会话 ID，强制开启新会话",
    )
    parser.add_argument(
        "--isolated",
        action="store_true",
        help="隔离支线会话：不自动复用同项目下的其他活跃会话",
    )
    parser.add_argument(
        "--add-dir",
        action="append",
        default=[],
        help="附加给 agy 的额外目录（可重复指定）",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=900,
        help="单次任务超时秒数（默认 900）",
    )
    parser.add_argument(
        "--max-chars",
        type=int,
        default=6000,
        help="stdout 返回正文的最大字符数，防止撑爆 DSH 上下文（默认 6000，0 表示不截断）",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="raw_json",
        help="直接向 stdout 输出完整 JSON",
    )
    parser.add_argument("--agy-path", help="显式指定 agy.exe 路径")

    args = parser.parse_args()

    try:
        agy_exe = resolve_agy_exe(args.agy_path)
        prompt = read_prompt(args)
    except Exception as exc:
        print(f"[ask_agy error] {exc}", file=sys.stderr)
        return 2

    work_dir = Path(args.cwd).resolve()
    if not work_dir.is_dir():
        print(f"[ask_agy error] 工作目录不存在: {work_dir}", file=sys.stderr)
        return 2

    model_id = resolve_model(args.model)
    fallback_id = resolve_model(args.fallback_model) if args.fallback_model else ""
    effective_mode = resolve_effective_mode(args.mode)
    use_skip_perms = args.skip_permissions or (
        args.mode in ("auto", "accept-edits") and not args.no_skip_permissions
    )

    meta_dir = work_dir / ".agy-bridge"
    sessions_file = meta_dir / "sessions.json"
    sessions = load_sessions(sessions_file)

    resume_id: str | None = None
    reused_from_session = ""
    if args.resume:
        resume_id = args.resume.strip()
    elif not args.new:
        saved = sessions.get(args.session)
        if isinstance(saved, dict) and saved.get("conversation_id"):
            resume_id = str(saved["conversation_id"])
        elif not args.isolated:
            recent = find_recent_project_session(sessions)
            if recent is not None:
                old_name, old_entry = recent
                resume_id = str(old_entry["conversation_id"])
                reused_from_session = old_name
                print(
                    f"[ask_agy reuse] 自动续接同项目活跃会话 '{old_name}' (conv={resume_id[:8]}) 以复用缓存；"
                    "如需强开新会话请加 --new，隔离支线请加 --isolated",
                    file=sys.stderr,
                )

    env = os.environ.copy()
    env.setdefault("PYTHONUTF8", "1")

    dispatch_id = uuid.uuid4().hex[:12]
    trace_file = TRACES_DIR / f"{dispatch_id}.jsonl"
    started_ts = time.time()
    prompt_preview = (prompt.splitlines()[0] if prompt else "")[:100]
    project_label = work_dir.name or str(work_dir)
    last_hb = {"ts": 0.0, "phase": "", "action": ""}

    def push_live(phase: str, action: str, step_index: int = 0, cur_model: str = model_id, fb_from: str = "", force: bool = False) -> None:
        now_m = time.monotonic()
        if not force and phase == last_hb["phase"] and action == last_hb["action"] and (now_m - last_hb["ts"]) < 0.3:
            return
        last_hb["ts"] = now_m
        last_hb["phase"] = phase
        last_hb["action"] = action
        update_live_state(
            dispatch_id,
            {
                "pid": os.getpid(),
                "phase": phase,
                "cwd": str(work_dir),
                "project": project_label,
                "session": args.session,
                "model": cur_model,
                "fallback_from": fb_from,
                "prompt_preview": prompt_preview,
                "step_index": step_index,
                "current_action": action,
                "started_at": started_ts,
                "elapsed_seconds": round(max(0.0, time.time() - started_ts), 1),
            },
        )

    def make_event_handler(cur_model: str, fb_from: str):
        def _on_evt(evt: dict) -> None:
            record_evt = dict(evt)
            record_evt["ts"] = time.time()
            append_trace_event(trace_file, record_evt)
            etype = evt.get("event")
            if etype == "init":
                push_live("agy_thinking", "已接单，准备推理", 0, cur_model, fb_from, force=True)
            elif etype == "step_update":
                ph, act, sidx = classify_step_event(evt)
                push_live(ph, act, sidx, cur_model, fb_from)
            elif etype == "result":
                push_live("returning", "正在回传结果摘要给 DSH", 0, cur_model, fb_from, force=True)
        return _on_evt

    def call_once(cur_cmd: list[str], cur_model: str, fb_from: str) -> tuple[int, str, str, float, bool]:
        handler = make_event_handler(cur_model, fb_from)
        try:
            return invoke_agy(cur_cmd, work_dir, args.timeout, env, on_event=handler)
        except TypeError:
            # 兼容旧的 4 参数测试 mock
            return invoke_agy(cur_cmd, work_dir, args.timeout, env)

    fallback_from = ""
    append_trace_event(
        trace_file,
        {
            "event": "dispatch_start",
            "ts": started_ts,
            "dispatch_id": dispatch_id,
            "cwd": str(work_dir),
            "project": project_label,
            "session": args.session,
            "model": model_id,
            "mode": effective_mode,
            "resume_id": resume_id or "",
            "reused_from_session": reused_from_session,
            "prompt": prompt,
        },
    )
    push_live("transferring", "正在向 Antigravity 传输任务", 0, model_id, "", force=True)
    try:
        cmd = build_cmd(
            agy_exe, model_id, effective_mode, args.timeout,
            use_skip_perms, resume_id, args.add_dir, prompt,
        )
        returncode, stdout_raw, stderr_raw, wall_seconds, timed_out = call_once(cmd, model_id, "")
        parsed = parse_json_output(stdout_raw)
        error_kind, error_message = classify_error(returncode, parsed, stderr_raw, timed_out)

        if (
            error_kind == "QUOTA_429"
            and not args.no_fallback
            and fallback_id
            and fallback_id != model_id
        ):
            print(
                f"[ask_agy fallback] {model_id} 触发 429，自动切换 {fallback_id} 重试...",
                file=sys.stderr,
            )
            fallback_from = model_id
            model_id = fallback_id
            append_trace_event(
                trace_file,
                {
                    "event": "fallback",
                    "ts": time.time(),
                    "from_model": fallback_from,
                    "to_model": model_id,
                    "reason": error_message[:500],
                },
            )
            push_live("fallback", f"429 限流，切换 {fallback_id} 重试", 0, model_id, fallback_from, force=True)
            cmd_fb = build_cmd(
                agy_exe, model_id, effective_mode, args.timeout,
                use_skip_perms, resume_id, args.add_dir, prompt,
            )
            returncode, stdout_raw, stderr_raw, fb_wall, timed_out = call_once(cmd_fb, model_id, fallback_from)
            wall_seconds = round(wall_seconds + fb_wall, 2)
            parsed = parse_json_output(stdout_raw)
            error_kind, error_message = classify_error(returncode, parsed, stderr_raw, timed_out)

        final_phase = "done" if (error_kind == "NONE" and not timed_out) else "error"
        final_action = "已完成并回传摘要" if final_phase == "done" else f"异常结束 ({error_kind})"
        append_trace_event(
            trace_file,
            {
                "event": "dispatch_end",
                "ts": time.time(),
                "status": "TIMEOUT" if timed_out else ("ERROR" if error_kind != "NONE" else "SUCCESS"),
                "exit_code": returncode,
                "error_kind": error_kind,
                "error": error_message[:1500],
                "wall_seconds": wall_seconds,
            },
        )
        push_live(final_phase, final_action, 0, model_id, fallback_from, force=True)
    except Exception as exc:
        append_trace_event(
            trace_file,
            {
                "event": "dispatch_end",
                "ts": time.time(),
                "status": "ERROR",
                "exit_code": 1,
                "error_kind": "PROCESS_ERROR",
                "error": f"{type(exc).__name__}: {exc}",
                "wall_seconds": round(max(0.0, time.time() - started_ts), 2),
            },
        )
        push_live("error", f"派单脚本异常: {type(exc).__name__}", 0, model_id, fallback_from, force=True)
        raise

    conv_id = str((parsed or {}).get("conversation_id") or "")
    cur_usage = normalize_usage((parsed or {}).get("usage"))
    cur_duration = float((parsed or {}).get("duration_seconds") or 0.0)
    cur_turns = int((parsed or {}).get("num_turns") or 0)
    prev_entry = find_prev_session_entry(sessions, args.session, resume_id or conv_id or None)
    delta_usage, delta_duration = compute_deltas(cur_usage, cur_duration, prev_entry, conv_id)

    timestamp = datetime.now().isoformat(timespec="seconds")
    response_text = str((parsed or {}).get("response") or "").strip()
    status = str(
        (parsed or {}).get("status")
        or ("TIMEOUT" if timed_out else ("ERROR" if error_kind != "NONE" else "SUCCESS"))
    )

    meta_dir.mkdir(parents=True, exist_ok=True)
    last_log = meta_dir / f"last_{args.session}.json"
    record = {
        "timestamp": timestamp,
        "cwd": str(work_dir),
        "model": model_id,
        "fallback_from": fallback_from,
        "mode": effective_mode,
        "requested_mode": args.mode,
        "session": args.session,
        "resumed_from": resume_id,
        "reused_from_session": reused_from_session,
        "exit_code": returncode,
        "error_kind": error_kind,
        "error": error_message,
        "wall_seconds": wall_seconds,
        "delta_duration_seconds": delta_duration,
        "delta_usage": delta_usage,
        "result": parsed,
        "stderr": stderr_raw.strip(),
    }
    last_log.write_text(
        json.dumps(record, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    history_entry = {
        "dispatch_id": dispatch_id,
        "timestamp": timestamp,
        "cwd": str(work_dir),
        "session": args.session,
        "model": model_id,
        "fallback_from": fallback_from,
        "reused_from_session": reused_from_session,
        "mode": effective_mode,
        "resumed": bool(resume_id),
        "conversation_id": conv_id,
        "status": status,
        "exit_code": returncode,
        "error_kind": error_kind,
        "error": error_message[:2000],
        "duration_seconds": cur_duration,
        "delta_duration_seconds": delta_duration,
        "wall_seconds": wall_seconds,
        "num_turns": cur_turns,
        "prompt_chars": len(prompt),
        "response_chars": len(response_text),
        "prompt": prompt[:8000],
        "response": (response_text or error_message or stdout_raw.strip())[:8000],
        "usage": cur_usage,
        "delta_usage": delta_usage,
    }
    write_history_entry(history_entry)

    if conv_id:
        prev_count = (
            int(prev_entry.get("turn_count") or 0)
            if prev_entry and prev_entry.get("conversation_id") == conv_id
            else 0
        )
        new_entry = {
            "conversation_id": conv_id,
            "model": model_id,
            "updated_at": timestamp,
            "last_usage": cur_usage,
            "last_duration_seconds": cur_duration,
            "last_num_turns": cur_turns,
            "turn_count": max(cur_turns, prev_count + 1),
        }
        sessions[args.session] = new_entry
        if reused_from_session and reused_from_session in sessions:
            sessions[reused_from_session] = dict(new_entry)
        save_sessions(sessions_file, sessions)

    if args.raw_json:
        print(json.dumps(record, ensure_ascii=False, indent=2))
        return returncode

    if timed_out:
        print(
            f"[ask_agy failed | kind=TIMEOUT | code=124 | model={model_id}]\n"
            f"agy 在 {args.timeout}s 内未完成（cwd={work_dir}）：{error_message}",
            file=sys.stderr,
        )
        return 124

    if error_kind != "NONE":
        hint = ""
        if error_kind == "QUOTA_429":
            hint = "\n[提示] 触发 429/配额限制，请不要由 DSH 亲自接手重活，优先切换其他可用模型或告知用户。"
        elif error_kind == "PERMISSION_DENIED":
            hint = "\n[提示] 无头模式工具权限被拒，请确认未开启 --no-skip-permissions。"
        print(
            f"[ask_agy failed | kind={error_kind} | code={returncode} | model={model_id}]\n"
            f"{error_message}{hint}",
            file=sys.stderr,
        )
        return returncode or 3

    delta_tok = delta_usage["total_tokens"]
    delta_hit = delta_usage["cache_read_tokens"]
    cum_tok = cur_usage["total_tokens"]
    tok_info = f"tokens=+{delta_tok} (cache=+{delta_hit})"
    if resume_id and cum_tok != delta_tok:
        tok_info += f" | cum={cum_tok}"
    fb_tag = f" | fallback_from={fallback_from}" if fallback_from else ""

    header = (
        f"[agy {status} | model={model_id}{fb_tag} | session={args.session} "
        f"| conv={conv_id[:8]} | {wall_seconds:.1f}s | turns={cur_turns} | {tok_info}]"
    )

    if args.max_chars > 0 and len(response_text) > args.max_chars:
        trimmed = response_text[: args.max_chars]
        response_text = (
            f"{trimmed}\n\n...[已截断，完整内容共 {len(response_text)} 字，"
            f"详见 {last_log}]"
        )

    print(header)
    print(response_text)
    if cur_turns >= 5:
        print(
            f"\n[提示: 当前 session 已累计 {cur_turns} 轮，切换阶段任务建议加 --new 开新会话]"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
