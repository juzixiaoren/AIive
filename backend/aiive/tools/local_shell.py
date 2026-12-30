"""本机 Bash 执行器：真实 bash 子进程 + 超时终止 + 流式日志 + 环境隔离。

约束：
- 只用真实 bash（PATH / 显式配置 / 常见 Git Bash 安装路径），找不到时返回
  shell_unavailable，绝不静默回退到 cmd / powershell。
- 继承启动环境，允许任务和命令覆盖环境变量。
- 前台先缓存有界前缀，只有需要续读才创建日志。后台会话保留实时日志。
- 两路共享回填预算。日志达到容量上限后继续记录真实字节数和失败尾部。
- 超时后终止整个进程树（POSIX 进程组 / Windows taskkill /T），避免遗留子进程。
"""
from __future__ import annotations

import codecs
import logging
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, final
from collections.abc import Callable

from aiive.config import settings
from aiive.runtime.tool_output_store import StreamingLog
from aiive.tools.page_limits import ARTIFACT_PAGE_BYTES, OBSERVATION_CHARS

logger = logging.getLogger(__name__)

# 管道分片大小：一次最多读入这么多字节，读完立刻写日志，内存占用与输出总量无关。
_PIPE_CHUNK = 64 * 1024
# 等待读取线程收尾的上限（进程被终止后管道通常立即 EOF）。
_JOIN_TIMEOUT = 10.0

_WINDOWS_BASH_CANDIDATES = (
    r"C:\Program Files\Git\bin\bash.exe",
    r"C:\Program Files\Git\usr\bin\bash.exe",
    r"C:\Program Files (x86)\Git\bin\bash.exe",
    r"C:\Program Files\Git\mingw64\bin\bash.exe",
)


_VERSION_CACHE: dict[str, str] = {}


def resolve_bash() -> str | None:
    """按 显式配置 → PATH → 常见 Git Bash 路径 的顺序解析真实 bash。"""
    candidates: list[str] = []
    configured = (settings.shell_bash_path or "").strip()
    if configured:
        candidates.append(configured)
    discovered = shutil.which("bash")
    if discovered:
        candidates.append(discovered)
    if sys.platform.startswith("win"):
        # Git 可安装在非系统盘；PATH 通常只包含 Git/cmd，不包含 Bash。
        git = shutil.which("git")
        if git:
            git_root = Path(git).parent.parent
            candidates.extend(str(git_root / relative) for relative in ("bin/bash.exe", "usr/bin/bash.exe"))
        candidates.extend(_WINDOWS_BASH_CANDIDATES)
    seen: set[str] = set()
    for candidate in candidates:
        path = Path(candidate).expanduser()
        key = str(path).casefold()
        if key in seen:
            continue
        seen.add(key)
        if path.is_file() and bash_version(str(path)):
            return str(path)
    return None


def bash_version(path: str) -> str:
    """返回 bash 自报版本首行；失败返回空串（不缓存失败，便于修复后重试）。"""
    cached = _VERSION_CACHE.get(path)
    if cached is not None:
        return cached
    try:
        proc = subprocess.run(
            [path, "--version"], capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=3, check=False, stdin=subprocess.DEVNULL,
            env=shell_env(),
        )
        if proc.returncode != 0:
            return ""
        lines = (proc.stdout or "").splitlines()
        version = lines[0].strip() if lines else ""
    except (OSError, subprocess.SubprocessError):
        return ""
    if "gnu bash" not in version.casefold():
        return ""
    _VERSION_CACHE[path] = version
    return version


def shell_env(overlay: dict[str, str | None] | None = None) -> dict[str, str]:
    """与 Git、测试共用子进程环境，保留任务指定的覆盖值。"""
    from aiive.project_paths import worker_subprocess_env

    env = worker_subprocess_env()
    for name, value in (overlay or {}).items():
        if value is None:
            env.pop(name, None)
        else:
            env[name] = value
    if "HOME" not in env and env.get("USERPROFILE"):
        env["HOME"] = env["USERPROFILE"]
    return env


def shell_timeout(timeout_seconds: float | None = None, *, background: bool = False) -> float:
    maximum = settings.aiive_shell_session_max_seconds if background else settings.shell_max_timeout_seconds
    return max(1.0, min(float(timeout_seconds or settings.shell_default_timeout_seconds),
                        float(maximum)))


def run_bash(
    command: str, *, cwd: str, timeout_seconds: float | None = None,
    cancel_check: Callable[[], bool] | None = None, env: dict[str, str | None] | None = None,
    keep_logs: bool = False, on_start: Callable[[dict[str, str]], None] | None = None,
    background: bool = False,
) -> dict[str, Any]:
    """在真实 bash 中执行单条命令并返回结构化结果。"""
    started = time.monotonic()
    bash = resolve_bash()
    if bash is None:
        return _failure(
            "shell_unavailable",
            "未找到 bash；请安装 Git Bash 或设置 AIIVE_SHELL_BASH_PATH。",
            started,
        )
    workdir = Path(cwd).expanduser()
    if not workdir.is_dir():
        return _failure("cwd_not_found", f"工作目录不存在或不是目录: {cwd}", started)

    timeout = shell_timeout(timeout_seconds, background=background)
    output_limit = max(1, int(settings.shell_max_output_bytes))
    preview_chars = min(settings.shell_output_preview_chars, OBSERVATION_CHARS)
    max_log_bytes = max(4096, int(settings.shell_max_log_bytes))
    argv = [bash, "-c", command]
    windows = sys.platform.startswith("win")
    out_capture = _Capture("run_shell_stdout", max_log_bytes, output_limit, keep_logs)
    err_capture = _Capture("run_shell_stderr", max_log_bytes, output_limit, keep_logs)
    timed_out = False
    cancelled = False
    # 进程正常结束视为已确认；终止进程树后由 _terminate_tree 回填真实结论。
    terminated = True
    try:
        proc = subprocess.Popen(
            argv,
            cwd=str(workdir),
            env=shell_env(env),
            bufsize=0,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=not windows,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if windows else 0,
        )
        out_stream = proc.stdout
        err_stream = proc.stderr
        if out_stream is None or err_stream is None:  # pragma: no cover - PIPE 必不为 None
            raise RuntimeError("bash_pipe_unavailable")
        pumps = [
            threading.Thread(target=_pump, args=(out_stream, out_capture), daemon=True),
            threading.Thread(target=_pump, args=(err_stream, err_capture), daemon=True),
        ]
        for pump in pumps:
            pump.start()
        try:
            if on_start:
                on_start({key: path for key, capture in (("stdout", out_capture), ("stderr", err_capture))
                          if (path := capture.live_path) is not None})
            deadline = time.monotonic() + timeout
            while proc.poll() is None:
                if cancel_check is not None and cancel_check():
                    cancelled = True
                    terminated = _terminate_tree(proc)
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(argv, timeout)
                try:
                    proc.wait(timeout=min(0.1, remaining))
                except subprocess.TimeoutExpired:
                    continue
        except subprocess.TimeoutExpired:
            timed_out = True
            terminated = _terminate_tree(proc)
        except BaseException:
            _terminate_tree(proc)
            raise
        for pump in pumps:
            pump.join(timeout=_JOIN_TIMEOUT)
    finally:
        # Reserve equal space under contention. A short stream gives the other
        # its unused share without changing an explicit per-stream limit.
        out = out_capture.prefix(preview_chars)
        err = err_capture.prefix(preview_chars)
        if len(out) + len(err) > OBSERVATION_CHARS:
            split = max(OBSERVATION_CHARS - len(err), min(len(out), OBSERVATION_CHARS // 2))
            out, err = out[:split], err[:OBSERVATION_CHARS - split]
        out_text = out_capture.close(out)
        err_text = err_capture.close(err)

    out_next, out_next_char = _next_position(out_text)
    err_next, err_next_char = _next_position(err_text)
    exit_code = None if timed_out and not keep_logs else proc.returncode
    result: dict[str, Any] = {
        "ok": (not timed_out) and exit_code == 0,
        "exit_code": exit_code,
        "stdout": out_text,
        "stderr": err_text,
        "stdout_bytes": out_capture.total_bytes,
        "stderr_bytes": err_capture.total_bytes,
        "stdout_log": out_capture.path,
        "stderr_log": err_capture.path,
        "stdout_next_byte_offset": out_capture.consumed,
        "stderr_next_byte_offset": err_capture.consumed,
        "stdout_next_offset": out_next,
        "stdout_next_char_offset": out_next_char,
        "stderr_next_offset": err_next,
        "stderr_next_char_offset": err_next_char,
        "preview_chars": preview_chars,
        "timed_out": timed_out,
        "timeout_seconds": timeout,
        "duration_ms": int((time.monotonic() - started) * 1000),
        # truncated: 预览是否被截（完整内容在日志里）；capture_truncated: 日志本身是否达到容量上限。
        "truncated": {
            "stdout": out_capture.consumed < out_capture.total_bytes,
            "stderr": err_capture.consumed < err_capture.total_bytes,
        },
        "capture_truncated": {
            "stdout": out_capture.capture_truncated,
            "stderr": err_capture.capture_truncated,
        },
        "cwd": str(workdir),
        "shell": {"kind": "bash", "path": bash, "version": bash_version(bash)},
    }
    if not result["ok"]:
        result["diagnostics"] = {
            stream: tail for stream, capture in (("stdout", out_capture), ("stderr", err_capture))
            if (tail := capture.omitted_tail())
        }
    if exit_code not in (None, 0):
        result.update(error_type="shell_exit_nonzero", error=f"Bash exited with code {exit_code}")
    if out_capture.log_error or err_capture.log_error:
        result["log_error"] = out_capture.log_error or err_capture.log_error
    if cancelled:
        result.update(
            ok=False,
            error_type="execution_unknown",
            error="Process stopped after cancellation; partial effects require reconciliation",
            cancelled=True,
            outcome_known=False,
            side_effect_started=True,
            terminated=terminated,
        )
    if timed_out:
        result["error_type"] = "timeout"
        result["side_effect_started"] = True
        result["terminated"] = terminated
        # 只有确认进程已停止，超时才是"结果已知、副作用已开始"；否则进程可能
        # 仍在运行并继续产生副作用，执行结果本身就是未知的。
        if terminated:
            result["outcome_known"] = True
            result["error"] = f"命令在 {timeout:.0f}s 内未结束，已终止进程树。"
        else:
            result["outcome_known"] = False
            result["error"] = (
                f"命令在 {timeout:.0f}s 内未结束，且进程树终止未确认；"
                "执行结果与副作用均无法确认，需要人工核验。"
            )
    return result


def _next_position(text: str) -> tuple[int, int]:
    """把前缀文本换算成（下一行行号，行内字符偏移），供 read_text_file 续读。"""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    return normalized.count("\n"), len(normalized.rpartition("\n")[2])


def _pump(stream: Any, capture: "_Capture") -> None:
    """后台读取一路管道并写入捕获器，避免管道写满阻塞子进程。"""
    try:
        while True:
            chunk = stream.read(_PIPE_CHUNK)
            if not chunk:
                break
            capture.write(chunk)
    except (OSError, ValueError):
        logger.warning("读取 bash 输出流失败", exc_info=True)
    finally:
        try:
            stream.close()
        except (OSError, ValueError):
            pass


@final
class _Capture:
    """Keep a bounded prefix for the response and a rolling tail for failures."""

    def __init__(self, tool_name: str, max_bytes: int, memory_limit: int, live: bool = False) -> None:
        self._name = tool_name
        self._max_bytes = max_bytes
        self._memory_limit = memory_limit
        self._live = live
        self._memory = bytearray()
        self._tail = bytearray()
        self._log: StreamingLog | None = None
        self.log_error = ""
        self.total_bytes = 0
        self.consumed = 0
        self.capture_truncated = False
        self.path = ""
        if live:
            self._open_log()

    def _open_log(self) -> None:
        try:
            self._log = StreamingLog(self._name, max_bytes=self._max_bytes)
            self._log.write(bytes(self._memory))
        except OSError:
            self._log_failed()

    def _log_failed(self) -> None:
        logger.warning("工具输出日志写入失败: %s", self._name, exc_info=True)
        self.log_error = "log_write_failed"
        if self._log is not None:
            self._log.abort()
            self._log = None

    @property
    def live_path(self) -> str | None:
        return str(self._log.tmp_path) if self._log is not None else None

    def write(self, chunk: bytes) -> None:
        self.total_bytes += len(chunk)
        self._tail.extend(chunk[-ARTIFACT_PAGE_BYTES:])
        del self._tail[:-ARTIFACT_PAGE_BYTES]
        if self.total_bytes > self._memory_limit and self._log is None and not self.log_error:
            self._open_log()
        self._memory.extend(chunk[:self._memory_limit - len(self._memory)])
        if self._log is not None:
            try:
                self._log.write(chunk)
                if self._live:
                    self._log.flush()
            except OSError:
                self._log_failed()

    def prefix(self, chars: int) -> str:
        # Keep undecodable bytes reversible until we have the exact log cursor.
        decoder = codecs.getincrementaldecoder("utf-8")(errors="surrogateescape")
        return decoder.decode(bytes(self._memory), final=len(self._memory) == self.total_bytes)[:chars]

    def close(self, prefix: str) -> str:
        data = prefix.encode("utf-8", errors="surrogateescape")
        self.consumed = len(data)
        if self.consumed < self.total_bytes and self._log is None and not self.log_error:
            self._open_log()
        if self._log is not None:
            try:
                self.path = str(self._log.close())
                self.capture_truncated = self._log.capture_truncated
            except OSError:
                self._log_failed()
        if self.log_error:
            self.capture_truncated = self.consumed < self.total_bytes
        return data.decode("utf-8", errors="replace")

    def omitted_tail(self) -> str:
        remaining = self.total_bytes - self.consumed
        if remaining <= 0:
            return ""
        return self._tail[-remaining:].decode("utf-8", errors="ignore")


def _failure(error_type: str, message: str, started: float) -> dict[str, Any]:
    # 启动前失败：命令一定没有执行，显式声明没有产生外部副作用。
    return {
        "ok": False,
        "error_type": error_type,
        "error": message,
        "outcome_known": True,
        "side_effect_started": False,
        "exit_code": None,
        "stdout": "",
        "stderr": "",
        "stdout_bytes": 0,
        "stderr_bytes": 0,
        "stdout_log": "",
        "stderr_log": "",
        "stdout_next_offset": 0,
        "stdout_next_char_offset": 0,
        "stderr_next_offset": 0,
        "stderr_next_char_offset": 0,
        "timed_out": False,
        "duration_ms": int((time.monotonic() - started) * 1000),
        "truncated": {"stdout": False, "stderr": False},
        "capture_truncated": {"stdout": False, "stderr": False},
    }


def _kill_process_tree(proc: subprocess.Popen[bytes]) -> None:
    """按平台尽力终止整个进程树；是否真的停止由 _terminate_tree 确认。"""
    if sys.platform.startswith("win"):
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True, timeout=10, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass
        try:
            proc.kill()
        except OSError:
            pass
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (OSError, ProcessLookupError):
        try:
            proc.kill()
        except OSError:
            pass


def _terminate_tree(proc: subprocess.Popen[bytes]) -> bool:
    """终止进程树并确认子进程已经退出。

    只有 wait 成功返回才算"已确认停止"；否则命令可能仍在运行、继续产生副作用，
    调用方必须按执行结果未知上报，不能报告已知。
    """
    _kill_process_tree(proc)
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        logger.warning("进程树终止未确认，可能仍在运行: pid=%s", proc.pid)
        return False
    return True
