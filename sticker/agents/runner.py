"""每次调用独立工作目录，模型文本只作为数据处理。"""
import json
import subprocess
from pathlib import Path
from time import monotonic


def run(args: list[str], cwd: Path, logs: Path, timeout: int) -> str:
    logs.mkdir(parents=True)
    (logs / "args.json").write_text(json.dumps(args, ensure_ascii=False, indent=2), "utf-8")
    start = monotonic()
    status = {"exit_code": None, "timeout": False}
    stdout = logs / ("stdout.jsonl" if args[0] == "codex" else "stdout.json")
    stderr = logs / "stderr.log"
    try:
        with stdout.open("wb") as out, stderr.open("wb") as err:
            result = subprocess.run(
                args, cwd=cwd, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                timeout=timeout, check=False,
            )
            status["exit_code"] = result.returncode
    except subprocess.TimeoutExpired as exc:
        status["timeout"] = True
        raise RuntimeError(f"{args[0]} 超时（{timeout} 秒）") from exc
    except OSError as exc:
        status["error"] = str(exc)
        raise RuntimeError(f"无法运行 {args[0]}：{exc}") from exc
    finally:
        status["elapsed_seconds"] = round(monotonic() - start, 3)
        (logs / "status.json").write_text(json.dumps(status, ensure_ascii=False), "utf-8")

    errors = stderr.read_text("utf-8", errors="replace").strip()
    if result.returncode:
        raise RuntimeError(f"{args[0]} 退出码 {result.returncode}，{errors[-400:] or '请查看日志'}")
    if args[0] == "agy" and any(token in errors.lower() for token in (
        "permission denied", "not authorized", "tool call denied", "permission required",
        "permission was denied", "权限不足", "拒绝访问",
    )):
        raise RuntimeError("agy 读图权限异常，详见 stderr.log")
    # 生图只读本次新文件，避免把可能很大的 JSONL 事件流再读入内存。
    return stdout.read_text("utf-8", errors="replace") if args[0] == "agy" else ""
