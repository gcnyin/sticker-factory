"""单个角色、多批次的串行工作流。stage 表示下一步要做的事。"""
from contextlib import contextmanager
import copy
from datetime import datetime, timezone
import errno
import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import time
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml

from sticker.agents import antigravity, codex
from . import batch
from .images import check_subject, export_pack, load_image

PACKAGE = Path(__file__).resolve().parents[1]
VISUAL = ("name", "expression", "pose", "effects")


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def save_json(path: Path, data: dict) -> None:
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", "utf-8")
    temp.replace(path)


def project(name: str) -> Path:
    if (not name.strip() or not name.isprintable() or name.startswith("-")
            or name in (".", "..") or "/" in name or "\\" in name):
        raise ValueError("角色名必须是单个目录名")
    root = Path("projects") / name
    if root.is_symlink():
        raise ValueError("项目目录不能是符号链接")
    return root


def valid_id(key) -> bool:
    return isinstance(key, str) and re.fullmatch(r"[0-9]{3}", key) is not None


def valid_version_tag(tag) -> bool:
    return isinstance(tag, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,31}", tag) is not None


def _version_prefix(state: dict) -> str:
    ver = state.get("version", "v1")
    if ver in (None, "", "v1"):
        return ""
    if not valid_version_tag(ver):
        raise ValueError("tasks.json 中的 version 字段无效")
    return f"{ver}-"


def _path_occupied(path: Path) -> bool:
    return path.exists() or path.is_symlink()


@contextmanager
def lock_project(root: Path):
    if root.is_symlink():
        raise ValueError("项目目录不能是符号链接")
    if not root.is_dir() or not (root / "tasks.json").is_file():
        raise FileNotFoundError(f"未找到项目：{root}")
    lock_file = root / ".lock"
    if lock_file.is_symlink():
        raise ValueError("锁文件不能是符号链接")
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(lock_file, flags, 0o600)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError("锁文件不能是符号链接") from exc
        raise
    handle = os.fdopen(fd, "a+", encoding="utf-8")
    acquired = False
    try:
        for attempt_idx in range(5):
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError as exc:
                if attempt_idx == 4:
                    raise RuntimeError(f"项目 {root.name} 正在运行中，请勿并发操作") from exc
                time.sleep(0.01)
        yield
    finally:
        try:
            if acquired:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


def is_locked(root: Path) -> bool:
    lock_file = root / ".lock"
    if lock_file.is_symlink() or not lock_file.is_file():
        return False
    try:
        fd = os.open(lock_file, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return False
    try:
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            return False
    except OSError:
        return False


def builtin_pack_ids() -> set[str]:
    reserved = set()
    packs_dir = PACKAGE / "packs"
    if packs_dir.is_dir():
        for path in packs_dir.glob("*.yaml"):
            items = yaml.safe_load(path.read_text("utf-8"))
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, dict) and valid_id(item.get("id")):
                        reserved.add(item["id"])
    return reserved


def allocate_custom_id(state: dict, requested_id: str | None = None, *, extra_used: set[str] | None = None) -> str:
    existing = set(state["actions"]) | (extra_used or set())
    reserved = builtin_pack_ids() | {k for k in state.get("reserved_ids", []) if valid_id(k)}
    blocked = existing | reserved
    if requested_id is not None:
        raw = requested_id.strip()
        if not re.fullmatch(r"[0-9]{1,3}", raw) or int(raw) == 0:
            raise ValueError("自定义编号需为 001 至 999 之间的数字")
        key = raw.zfill(3)
        if key in existing:
            raise ValueError(f"动作编号 {key} 已存在")
        if key in reserved:
            raise ValueError(f"动作编号 {key} 为模板保留编号，请改用其他编号")
        return key

    candidate = max([0, *map(int, blocked)]) + 1
    if candidate <= 999:
        return f"{candidate:03}"
    base = max([0, *map(int, reserved)]) + 1
    for num in (*range(base, 1000), *range(1, base)):
        key = f"{num:03}"
        if key not in blocked:
            return key
    raise ValueError("三位编号已用尽")


def template(folder: str, value: str):
    path = Path(value)
    if path.suffix not in (".yaml", ".yml"):
        if path.name != value:
            raise ValueError("自定义模板请指定 YAML 文件")
        path = PACKAGE / folder / f"{value}.yaml"
    return yaml.safe_load(path.read_text("utf-8"))


def builtin_names(folder: str) -> list[str]:
    directory = PACKAGE / folder
    if not directory.is_dir():
        return []
    return sorted(p.stem for p in directory.glob("*.yaml"))


def validate_style(style) -> dict:
    if not isinstance(style, dict) or not isinstance(style.get("name"), str) or not style["name"].strip():
        raise ValueError("风格 YAML 需要非空 name 字段")
    padding = style.get("padding", 0.08)
    if type(padding) not in (int, float) or not 0.04 <= padding <= 0.2:
        raise ValueError("风格 padding 需在 0.04 至 0.2 之间")
    card_bg = style.get("card_background")
    if card_bg is not None and not (isinstance(card_bg, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", card_bg)):
        raise ValueError("风格 card_background 需为 #RRGGBB 十六进制颜色")
    card_zoom = style.get("card_zoom", 1.0)
    if type(card_zoom) not in (int, float) or not 0.8 <= card_zoom <= 1.6:
        raise ValueError("风格 card_zoom 需在 0.8 至 1.6 之间")
    return style


def _style_export_options(style) -> tuple[float, str | None, float]:
    if not isinstance(style, dict):
        return 0.08, None, 1.0
    padding = style.get("padding", 0.08)
    if type(padding) not in (int, float) or not 0.04 <= padding <= 0.2:
        padding = 0.08
    card_bg = style.get("card_background")
    if not (isinstance(card_bg, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", card_bg)):
        card_bg = None
    card_zoom = style.get("card_zoom", 1.0)
    if type(card_zoom) not in (int, float) or not 0.8 <= card_zoom <= 1.6:
        card_zoom = 1.0
    return float(padding), card_bg, float(card_zoom)


def parse_actions(items, count):
    if not isinstance(items, list) or not 1 <= count <= len(items):
        raise ValueError("动作清单数量不足或 count 小于 1")
    actions, captions = {}, {}
    for item in items[:count]:
        if not isinstance(item, dict) or not all(isinstance(item.get(k), str) for k in (*VISUAL, "text")):
            raise ValueError("动作需要 name、expression、pose、effects、text 字符串")
        key = item.get("id")
        if not valid_id(key) or key in actions:
            raise ValueError("id 必须是互不重复的三位数字字符串")
        actions[key] = {field: item[field] for field in VISUAL}
        captions[key] = item["text"]
    return actions, captions


def initialize(source: Path, name: str, style_name: str, pack: str, master: Path | None,
               count=4, layout="grid", review="ai", pack_review=False,
               master_candidates=1, auto_approve_master=False) -> Path:
    root = project(name)
    if root.exists():
        raise ValueError(f"{root} 已存在，请使用 resume 或更换角色名")
    if pack_review and review != "ai":
        raise ValueError("整套自动复核需要启用 AI 审核模式（--review ai）")
    if type(master_candidates) is not int or not 1 <= master_candidates <= 4:
        raise ValueError("候选母图数量需在 1 至 4 之间")
    if master and master_candidates > 1:
        raise ValueError("已指定 --master 时不能同时生成多张候选母图")
    style = validate_style(template("styles", style_name))
    items = template("packs", pack)
    actions, captions = parse_actions(items, count)
    reserved_ids = sorted({item["id"] for item in items if isinstance(item, dict) and valid_id(item.get("id"))})

    root.parent.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=root.parent) as scratch:
        temp = Path(scratch)
        raw = temp / "raw"
        raw.mkdir()
        shutil.copyfile(source, raw / "source")
        load_image(raw / "source").save(temp / "original.png")
        if master:
            image = load_image(master)
            check_subject(image, border=1)
            image.save(temp / "master.png")
        state = {
            "stage": "analyze", "status": "pending", "prompt_version": 2, "version": "v1",
            "layout": layout, "review": review, "pack_review_enabled": bool(pack_review),
            "master_candidates": master_candidates,
            "auto_approve_master": bool(auto_approve_master),
            "jobs": {k: batch.job() for k in actions},
            "style": style, "actions": actions, "reserved_ids": reserved_ids,
            "attempts": {}, "size": 512,
            "original_sha256": digest(temp / "original.png"),
            "master_sha256": digest(temp / "master.png") if master else None,
        }
        (temp / "captions.yaml").write_text(yaml.safe_dump(captions, allow_unicode=True), "utf-8")
        save_json(temp / "tasks.json", state)
        temp.rename(root)
    return root


def attempt(root: Path, state: dict) -> tuple[Path, Path]:
    stage = state["stage"]
    prefix = _version_prefix(state)
    count = state["attempts"].get(stage, 0) + 1
    while (_path_occupied(root / "raw" / f"{prefix}{stage}-{count:03}")
           or _path_occupied(root / "logs" / f"{prefix}{stage}-{count:03}")):
        count += 1
    state["attempts"][stage] = count
    name = f"{prefix}{stage}-{count:03}"
    state["logs"] = f"logs/{name}"
    save_json(root / "tasks.json", state)
    work = root / "raw" / name
    work.mkdir()
    return work, root / state["logs"]


def _valid_master_pool(root: Path, state: dict, *, renumber: bool = True) -> list[dict]:
    raw_pool = state.get("master_pool")
    if not isinstance(raw_pool, list):
        return []
    resolved_root = root.resolve()
    pool = []
    for idx, entry in enumerate(raw_pool, start=1):
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            continue
        rel = Path(entry["path"])
        if rel.is_absolute() or ".." in rel.parts:
            continue
        cur = root
        if any((cur := cur / part).is_symlink() for part in rel.parts[:-1]):
            continue
        cand = root / rel
        if (not cand.is_symlink() and cand.is_file()
                and cand.resolve().is_relative_to(resolved_root)
                and digest(cand) == entry.get("sha256")):
            orig_id = entry.get("id")
            preserved_id = (
                orig_id if isinstance(orig_id, str) and re.fullmatch(r"[0-9]{2}", orig_id) and orig_id != "00"
                else f"{idx:02}"
            )
            pool.append({
                "id": f"{len(pool) + 1:02}" if renumber else preserved_id,
                "path": entry["path"],
                "sha256": entry["sha256"],
            })
    return pool


def _write_master_atomic(src: Path, root: Path) -> str:
    target = root / "master.png"
    if target.is_symlink():
        raise ValueError("master.png 不能是符号链接")
    temp = root / "master.png.tmp"
    shutil.copyfile(src, temp)
    temp.replace(target)
    return digest(target)


def generate(root: Path, state: dict) -> None:
    for key in ("original", "master"):
        expected = state.get(f"{key}_sha256")
        if expected:
            ref = root / f"{key}.png"
            if ref.is_symlink() or not ref.is_file() or digest(ref) != expected:
                raise ValueError(f"{key}.png 已变化或缺失，请还原文件或新建项目")
    stage = state["stage"]
    if stage == "master":
        target_count = state.get("master_candidates", 1)
        if type(target_count) is not int or not 1 <= target_count <= 4:
            target_count = 1
        pool = _valid_master_pool(root, state)
        if len(pool) < target_count:
            work, logs = attempt(root, state)
            profile = json.loads((root / "character.json").read_text("utf-8"))
            master = codex.draw(root, work, logs, state["style"], profile)
            check_subject(master, border=1)
            cand_path = work / "master.png"
            master.save(cand_path)
            pool.append({
                "id": f"{len(pool) + 1:02}",
                "path": str(cand_path.relative_to(root)),
                "sha256": digest(cand_path),
            })
            state["master_pool"] = pool
        if len(pool) >= target_count:
            if target_count == 1 and not state.get("auto_approve_master"):
                state["master_sha256"] = _write_master_atomic(root / pool[0]["path"], root)
                state["stage"] = "confirm"
            else:
                state["stage"] = "master_select"
        return

    if stage == "master_select":
        target_count = state.get("master_candidates", 1)
        if type(target_count) is not int or not 1 <= target_count <= 4:
            target_count = 1
        pool = _valid_master_pool(root, state)
        state["master_pool"] = pool
        if len(pool) < target_count:
            state["stage"] = "master"
            return
        work, logs = attempt(root, state)
        profile = json.loads((root / "character.json").read_text("utf-8"))
        selection = antigravity.select_master(root, work, logs, pool, profile, state["style"])
        chosen = next(item for item in pool if item["id"] == selection["selected"])
        state["master_sha256"] = _write_master_atomic(root / chosen["path"], root)
        auto_ok = bool(state.get("auto_approve_master") and selection["passed"])
        state["master_selection"] = dict(
            selection,
            logs=state["logs"],
            sheet=str((work / "master_select.png").relative_to(root)),
            auto_approved=auto_ok,
        )
        if auto_ok:
            state["profile"] = profile
            state["pack_review_rounds"] = 0
            state.pop("pack_review_done", None)
            batch.schedule(state)
        else:
            if state.get("auto_approve_master"):
                print("候选母图评分未达自动确认阈值或存在关键问题，已暂停在 confirm 供人工核对。", flush=True)
            state["stage"] = "confirm"
        return

    work, logs = attempt(root, state)
    if stage == "analyze":
        profile = antigravity.analyze(root / "original.png", work, logs)
        save_json(root / "character.json", profile)
        if state["master_sha256"]:
            if state.get("auto_approve_master"):
                state["profile"] = profile
                state["pack_review_rounds"] = 0
                state.pop("pack_review_done", None)
                batch.schedule(state)
            else:
                state["stage"] = "confirm"
        else:
            state["stage"] = "master"
    elif stage == "review":
        batch.review_batch(root, state, work, logs)
    elif stage == "pack_review":
        batch.review_pack_stage(root, state, work, logs)
    else:
        batch.draw_batch(root, state, work, logs)


def read_state(root: Path) -> dict:
    state = json.loads((root / "tasks.json").read_text("utf-8"))
    if not isinstance(state, dict) or not isinstance(state.get("stage"), str) or not state["stage"].strip():
        raise ValueError("tasks.json 缺少有效的 stage 字段")
    if state.get("version") not in (None, "") and not valid_version_tag(state["version"]):
        raise ValueError("tasks.json 中的 version 字段无效")
    actions = state.get("actions")
    if (not isinstance(actions, dict) or not actions or not all(map(valid_id, actions))
            or not all(isinstance(v, dict) for v in actions.values())):
        raise ValueError("tasks.json 中的动作编号无效")
    if "jobs" not in state:  # 兼容第一阶段项目
        status = "accepted" if state["stage"] in ("complete", "export") else "queued"
        state.update(layout="grid", review="local", jobs={k: batch.job(status) for k in actions})
        if state["stage"] == "grid":
            batch.schedule(state)
    jobs = state.get("jobs")
    if not isinstance(jobs, dict) or set(jobs) != set(actions):
        raise ValueError("任务编号与动作清单不一致")
    for item in jobs.values():
        if (not isinstance(item, dict) or not isinstance(item.get("status"), str)
                or type(item.get("redraws", 0)) is not int or item.get("redraws", 0) < 0
                or not isinstance(item.get("history", []), list)):
            raise ValueError("tasks.json 中的任务记录格式无效")
    return state


def run(root: Path, *, approve=False, size=None, review=None, pack_review=None) -> None:
    with lock_project(root):
        _run(root, approve=approve, size=size, review=review, pack_review=pack_review)


def _run(root: Path, *, approve=False, size=None, review=None, pack_review=None) -> None:
    tasks = root / "tasks.json"
    state = read_state(root)
    if "pending_captions" in state:
        path = root / "captions.yaml"
        captions = yaml.safe_load(path.read_text("utf-8"))
        if not isinstance(captions, dict):
            raise ValueError("captions.yaml 格式无效")
        for key, value in state.pop("pending_captions").items():
            captions.setdefault(key, value)
        temp = path.with_suffix(".tmp")
        temp.write_text(yaml.safe_dump(captions, allow_unicode=True), "utf-8")
        temp.replace(path)
        save_json(tasks, state)
    if size is not None:
        if state["stage"] not in ("export", "complete"):
            raise ValueError("尚有表情未通过检查，请先 resume")
        state.update(stage="export", size=size)
    if approve:
        if state["stage"] != "confirm":
            raise ValueError("当前不在母图确认阶段")
        next_review = review or state.get("review", "ai")
        next_pack_review = state.get("pack_review_enabled", False) if pack_review is None else bool(pack_review)
        if next_pack_review and next_review != "ai":
            raise ValueError("整套自动复核需要启用 AI 审核模式（--review ai）")
        state["review"] = next_review
        state["pack_review_enabled"] = next_pack_review
        state["pack_review_rounds"] = 0
        state.pop("pack_review_done", None)
        state["profile"] = json.loads((root / "character.json").read_text("utf-8"))
        batch.schedule(state)

    while state["stage"] != "complete":
        stage = state["stage"]
        state.pop("error", None)
        state.pop("logs", None)
        if stage == "confirm":
            state["status"] = "waiting"
            save_json(tasks, state)
            print(f"请核对 {root}/master.png 和 character.json。确认后运行 "
                  f"uv run sticker resume {shlex.quote(root.name)} --approve-master")
            return
        if stage == "manual":
            state["status"] = "waiting"
            save_json(tasks, state)
            issues = [f"{k} {v.get('feedback', '')}" for k, v in state["jobs"].items() if v["status"] == "manual"]
            if not issues and isinstance(state.get("pack_review"), dict):
                issues = [str(state["pack_review"].get("summary", "整套一致性复核未通过"))]
            raise RuntimeError("以下表情待人工复核，请使用 retry --ids 指定编号：" + "，".join(issues))
        state["status"] = "running"
        save_json(tasks, state)
        try:
            if stage == "export":
                captions = yaml.safe_load((root / "captions.yaml").read_text("utf-8"))
                pad, card_bg, card_zoom = _style_export_options(state.get("style"))
                export_pack(root, list(state["actions"]), captions, state["size"],
                            pad, card_background=card_bg, card_zoom=card_zoom)
                state["stage"] = "complete"
            elif stage in ("analyze", "master", "master_select", "grid", "single", "review", "pack_review"):
                print(f"{stage} {' '.join(state.get('batch', []))}", flush=True)
                generate(root, state)
            else:
                raise ValueError(f"未知阶段 {stage}")
        except (Exception, KeyboardInterrupt) as exc:
            state.update(status="failed", error=str(exc) or "已中断")
            save_json(tasks, state)
            details = root / state.get("logs", "tasks.json")
            raise RuntimeError(f"{stage} 失败：{state['error']}（详见 {details}）") from exc
        state["status"] = "complete" if state["stage"] == "complete" else "pending"
        save_json(tasks, state)
    print(f"已导出 {len(state['actions'])} 组表情。请复核 {root}/preview.png，压缩包位于 {root}/stickers.zip")


def extend(root: Path, *, pack=None, description=None, text=None, action_id=None,
           on_conflict="error", pack_review=False) -> None:
    if on_conflict not in ("error", "skip", "renumber"):
        raise ValueError("on_conflict 需为 error、skip 或 renumber")
    with lock_project(root):
        state = read_state(root)
        if state["stage"] != "complete":
            raise ValueError("请先完成当前任务再追加")
        if pack_review:
            if state.get("review") != "ai":
                raise ValueError("当前项目为本地审核模式，整套自动复核需要 AI 审核")
            state["pack_review_enabled"] = True
        if pack:
            items = template("packs", pack)
            raw_actions, raw_additions = parse_actions(items, len(items) if isinstance(items, list) else 0)
            actions, additions = {}, {}
            allocated: set[str] = set()
            # 允许从 daily 前四张增补到完整套装，并支持编号冲突处理策略。
            for key, action in raw_actions.items():
                caption = raw_additions[key]
                if key in state["actions"]:
                    if action == state["actions"][key]:
                        continue
                    if on_conflict == "skip":
                        continue
                    if on_conflict == "renumber":
                        new_key = allocate_custom_id(state, extra_used=allocated | set(raw_actions))
                        allocated.add(new_key)
                        actions[new_key] = action
                        additions[new_key] = caption
                        continue
                    raise ValueError(
                        f"动作编号 {key} 已被其他动作占用（可用 --on-conflict skip 跳过或 renumber 重新编号）"
                    )
                actions[key] = action
                additions[key] = caption
            if not actions:
                raise ValueError("该清单中的动作都已存在")
            reserved = set(state.get("reserved_ids", [])) | set(raw_actions)
            state["reserved_ids"] = sorted(k for k in reserved if valid_id(k))
        else:
            if not description or not description.strip():
                raise ValueError("请提供动作描述")
            key = allocate_custom_id(state, action_id)
            actions = {key: dict(name="自定义", expression="", pose=description, effects="")}
            additions = {key: text or description}

        path = root / "captions.yaml"
        captions = yaml.safe_load(path.read_text("utf-8"))
        if not isinstance(captions, dict) or set(captions) != set(state["actions"]):
            raise ValueError("请先检查 captions.yaml 的已有编号")
        merged_actions = {**state["actions"], **actions}
        merged_jobs = {**state["jobs"], **{key: batch.job() for key in actions}}
        state["actions"] = dict(sorted(merged_actions.items()))
        state["jobs"] = {key: merged_jobs[key] for key in state["actions"]}
        state["pack_review_rounds"] = 0
        state.pop("pack_review_done", None)
        state.pop("pack_review", None)
        state["status"] = "pending"
        batch.schedule(state)
        # 先提交任务和新增配字；即使中断，resume 也可以恢复配字。
        state["pending_captions"] = additions
        save_json(root / "tasks.json", state)
        _run(root)


def retry(root: Path, ids: str, reason: str) -> None:
    with lock_project(root):
        state = read_state(root)
        if state["stage"] not in ("manual", "complete"):
            raise ValueError("请先 resume 完成当前批次")
        keys = [part.strip().zfill(3) for part in ids.split(",") if part.strip()]
        if not keys or not all(k in state["jobs"] for k in keys):
            raise ValueError("请指定已存在的表情编号")
        for key in dict.fromkeys(keys):
            item = state["jobs"][key]
            item.update(status="requested", redraws=0, feedback=reason or item.get("feedback", ""))
        state["pack_review_rounds"] = 0
        state.pop("pack_review_done", None)
        state.pop("pack_review", None)
        batch.schedule(state)
        state["status"] = "pending"
        save_json(root / "tasks.json", state)
        _run(root)


def review_pack_project(root: Path, *, auto_retry=False) -> dict:
    with lock_project(root):
        state = read_state(root)
        if state["stage"] == "pack_review":
            raise ValueError("当前正处于整套复核阶段，请运行 resume 继续")
        if state["stage"] != "complete":
            raise ValueError("请先完成全部表情生成后再执行整套复核")
        ids = list(state["actions"])
        if len(ids) < 2:
            raise ValueError("整套一致性复核至少需要 2 张表情")
        if auto_retry and state.get("review") != "ai":
            raise ValueError("当前项目为本地审核模式，不支持自动重画复核；请先运行不带 --auto-retry 的复核")
        for key in ("original", "master"):
            ref = root / f"{key}.png"
            expected = state.get(f"{key}_sha256")
            if ref.is_symlink() or not ref.is_file() or (expected and digest(ref) != expected):
                raise ValueError(f"{key}.png 已变化或缺失，请还原文件或新建项目")
        for key in ids:
            candidate_path = root / f"raw/{key}.png"
            if not candidate_path.is_file() or candidate_path.is_symlink():
                raise ValueError(f"缺少有效的候选切片 raw/{key}.png")

        attempts = state.get("attempts") if isinstance(state.get("attempts"), dict) else {}
        prefix = _version_prefix(state)
        count = attempts.get("pack_review", 0) + 1
        while (_path_occupied(root / "raw" / f"{prefix}pack_review-{count:03}")
               or _path_occupied(root / "logs" / f"{prefix}pack_review-{count:03}")):
            count += 1
        attempts["pack_review"] = count
        state["attempts"] = attempts
        attempt_name = f"{prefix}pack_review-{count:03}"
        save_json(root / "tasks.json", state)
        work = root / "raw" / attempt_name
        work.mkdir()
        logs = root / "logs" / attempt_name
        print(f"pack_review {' '.join(ids)}", flush=True)
        try:
            report = antigravity.review_pack(root, work, logs, ids, state["actions"], state["style"])
        except (Exception, KeyboardInterrupt) as exc:
            msg = str(exc) or "已中断"
            raise RuntimeError(f"pack_review 失败：{msg}（详见 {logs}）") from exc

        report = dict(
            report,
            logs=f"logs/{attempt_name}",
            sheet=f"raw/{attempt_name}/pack_review.png",
        )
        state["pack_review"] = report
        state["pack_review_done"] = report["passed"]
        save_json(root / "tasks.json", state)

        if auto_retry and not report["passed"]:
            outliers = report["outliers"]
            if not outliers:
                raise RuntimeError(f"整套复核未通过但未定位到具体单张编号，请人工检查：{report['summary']}")
            for item in outliers:
                state["jobs"][item["id"]].update(
                    status="requested",
                    redraws=0,
                    feedback=f"整套一致性复核：{item['issue']}",
                )
            state["pack_review_enabled"] = True
            state["pack_review_rounds"] = 1
            state.pop("pack_review_done", None)
            batch.schedule(state)
            state["status"] = "pending"
            save_json(root / "tasks.json", state)
            _run(root)
            return read_state(root)["pack_review"]
        return report


def format_pack_review(name: str, report: dict) -> str:
    verdict = "通过" if report.get("passed") else "需关注"
    lines = [
        f"项目：{name} | 整套一致性复核：{verdict}（得分：{report.get('consistency_score', '-')}/100，"
        f"严重问题：{'是' if report.get('critical') else '否'}）",
        f"拼图：{report.get('sheet', '-')} | 日志：{report.get('logs', '-')}",
        f"总结：{report.get('summary', '')}",
    ]
    outliers = report.get("outliers") or []
    if outliers:
        for item in outliers:
            lines.append(f"异常编号 {item['id']}：{item['issue']}")
        ids_arg = ",".join(item["id"] for item in outliers)
        lines.append(f"建议重画：uv run sticker retry {shlex.quote(name)} --ids {ids_arg}")
    return "\n".join(lines)


def inspect_project(root: Path) -> dict:
    if root.is_symlink():
        raise ValueError("项目目录不能是符号链接")
    if not root.is_dir() or not (root / "tasks.json").is_file():
        raise FileNotFoundError(f"未找到项目：{root}")
    state = read_state(root)
    locked = is_locked(root)
    jobs = state["jobs"]
    counts = {k: 0 for k in ("accepted", "queued", "review", "retry", "requested", "manual")}
    for item in jobs.values():
        st = item.get("status", "queued")
        counts[st] = counts.get(st, 0) + 1
    manual_items = [
        {"id": k, "feedback": str(v.get("feedback", ""))}
        for k, v in jobs.items() if v.get("status") == "manual"
    ]
    stage = state["stage"]
    raw_status = state.get("status")
    status = raw_status if isinstance(raw_status, str) and raw_status else "pending"
    stale_running = status == "running" and not locked
    qname = shlex.quote(root.name)
    if locked:
        next_step = "项目正在运行中，请等待当前进程完成"
    elif stage == "confirm":
        next_step = f"核对 {root}/master.png 与 character.json 后运行：uv run sticker resume {qname} --approve-master"
    elif stage == "manual":
        ids = ",".join(item["id"] for item in manual_items) or "<编号>"
        next_step = f"查看未通过项后运行：uv run sticker retry {qname} --ids {ids} --reason \"修改建议\""
    elif stage == "complete":
        next_step = f"已完成（预览：{root}/preview.png；改配字后运行 uv run sticker export {qname}）"
    else:
        next_step = f"运行：uv run sticker resume {qname}"
    style = state.get("style")
    style_name = style.get("name", "") if isinstance(style, dict) and isinstance(style.get("name"), str) else ""
    raw_batch = state.get("batch")
    batch_ids = [str(x) for x in raw_batch] if isinstance(raw_batch, list) else []
    raw_attempts = state.get("attempts")
    attempts = {str(k): v for k, v in raw_attempts.items() if type(v) is int} if isinstance(raw_attempts, dict) else {}
    pack_review = state.get("pack_review") if isinstance(state.get("pack_review"), dict) else None
    master_pool = _valid_master_pool(root, state)
    master_sel = state.get("master_selection") if isinstance(state.get("master_selection"), dict) else None
    version = state.get("version") if isinstance(state.get("version"), str) and state.get("version") else "v1"
    layout = state.get("layout") if isinstance(state.get("layout"), str) else "grid"
    review_mode = state.get("review") if isinstance(state.get("review"), str) else "local"
    size = state.get("size") if type(state.get("size")) is int else 512
    error = str(state["error"]) if state.get("error") is not None else None
    logs = state.get("logs") if isinstance(state.get("logs"), str) else None
    return {
        "name": root.name,
        "path": str(root),
        "version": version,
        "stage": stage,
        "status": "interrupted" if stale_running else status,
        "raw_status": status,
        "locked": locked,
        "style": style_name,
        "layout": layout,
        "review": review_mode,
        "size": size,
        "has_master": (root / "master.png").is_file(),
        "has_output": (root / "stickers.zip").is_file() and (root / "preview.png").is_file(),
        "master_pool_count": len(master_pool),
        "master_selected": master_sel.get("selected") if master_sel else None,
        "total": len(jobs),
        "counts": counts,
        "redraws": sum(item.get("redraws", 0) for item in jobs.values()),
        "batch": batch_ids,
        "attempts": attempts,
        "error": error,
        "logs": logs,
        "manual_items": manual_items,
        "pack_review": pack_review,
        "next_step": next_step,
    }


def list_projects(base: Path = Path("projects")) -> list[dict]:
    if not base.is_dir() or base.is_symlink():
        return []
    results = []
    for entry in sorted(base.iterdir(), key=lambda p: p.name):
        if entry.is_symlink() or not entry.is_dir() or not (entry / "tasks.json").is_file():
            continue
        try:
            results.append(inspect_project(entry))
        except (OSError, ValueError) as exc:
            results.append({
                "name": entry.name, "path": str(entry), "version": "-",
                "stage": "invalid", "status": "failed", "raw_status": "failed",
                "locked": False, "style": "", "layout": "-", "review": "-",
                "size": 0, "has_master": False, "has_output": False,
                "master_pool_count": 0, "master_selected": None,
                "total": 0, "counts": {"accepted": 0, "queued": 0, "review": 0, "retry": 0, "requested": 0, "manual": 0},
                "redraws": 0, "batch": [], "attempts": {}, "error": str(exc),
                "logs": None, "manual_items": [], "pack_review": None,
                "next_step": f"请检查损坏的 {entry}/tasks.json",
            })
    return results


def format_status(info: dict | list[dict]) -> str:
    if isinstance(info, list):
        if not info:
            return "当前没有项目（目录 projects/ 为空或不存在）。"
        lines = []
        for item in info:
            passed = item["counts"].get("accepted", 0)
            lock_tag = " [运行锁]" if item["locked"] else ""
            lines.append(
                f"{item['name']} ({item['version']}) | 阶段:{item['stage']} 状态:{item['status']}{lock_tag} | "
                f"通过:{passed}/{item['total']} | 风格:{item['style'] or '-'}"
            )
        return "\n".join(lines)

    c = info["counts"]
    lock_note = "（当前有活跃进程持锁）" if info["locked"] else (
        "（原进程已退出，可安全 resume）" if info["raw_status"] == "running" else ""
    )
    lines = [
        f"项目：{info['name']}（路径：{info['path']}，版本：{info['version']}）",
        f"阶段：{info['stage']} | 状态：{info['status']}{lock_note}",
        f"配置：风格={info['style'] or '-'}，布局={info['layout']}，审核={info['review']}，尺寸={info['size']}px",
        (
            f"进度：已通过 {c['accepted']}/{info['total']}（待生成 {c['queued']}，待审核 {c['review']}，"
            f"自动补画 {c['retry']}，指定重画 {c['requested']}，待人工 {c['manual']}，累计补画 {info['redraws']} 次）"
        ),
    ]
    if info["batch"]:
        lines.append(f"当前批次：{' '.join(info['batch'])}")
    if info["attempts"]:
        attempts_str = "，".join(f"{k}:{v}" for k, v in info["attempts"].items())
        lines.append(f"调用统计：{attempts_str}")
    if info.get("master_pool_count", 0) > 1:
        sel = info.get("master_selected") or "-"
        lines.append(f"候选母图：共 {info['master_pool_count']} 张，当前选用 {sel}")
    if info["pack_review"]:
        pr = info["pack_review"]
        lines.append(f"整套复核：{'通过' if pr.get('passed') else '需关注'}（一致性 {pr.get('consistency_score', '-')} 分）")
    if info["error"]:
        log_hint = f"（日志：{info['path']}/{info['logs']}）" if info["logs"] else ""
        lines.append(f"最近错误：{info['error']}{log_hint}")
    for item in info["manual_items"]:
        lines.append(f"待人工复核 {item['id']}：{item['feedback']}")
    if info["stage"] == "manual" and not info["manual_items"] and info["pack_review"]:
        lines.append(f"整套复核意见：{info['pack_review'].get('summary', '')}")
    lines.append(f"下一步：{info['next_step']}")
    return "\n".join(lines)


def select_master_candidate(root: Path, *, candidate: str | None = None,
                            file: Path | None = None) -> dict:
    if bool(candidate) == bool(file):
        raise ValueError("请指定候选母图编号（如 02）或 --file 外部母图路径（二选一）")
    with lock_project(root):
        state = read_state(root)
        if state["stage"] != "confirm":
            raise ValueError("只能在母图确认阶段（confirm）切换或替换母图")
        if candidate is not None:
            raw = candidate.strip()
            if not re.fullmatch(r"[0-9]{1,2}", raw) or int(raw) == 0:
                raise ValueError("候选母图编号需为 01 至 99 之间的数字")
            cid = raw.zfill(2)
            pool = _valid_master_pool(root, state, renumber=False)
            match = next((item for item in pool if item["id"] == cid), None)
            if not match:
                raise ValueError(f"未找到有效的候选母图 {cid}")
            src = root / match["path"]
            check_subject(load_image(src, png=True), border=1)
            sha = _write_master_atomic(src, root)
            selected = cid
        else:
            assert file is not None
            image = load_image(file)
            check_subject(image, border=1)
            target = root / "master.png"
            if target.is_symlink():
                raise ValueError("master.png 不能是符号链接")
            temp = root / "master.png.tmp"
            image.save(temp, format="PNG")
            temp.replace(target)
            sha = digest(target)
            selected = "custom"
        state["master_sha256"] = sha
        sel_info = state.get("master_selection")
        if isinstance(sel_info, dict):
            sel_info = dict(sel_info, selected=selected)
        else:
            sel_info = {"selected": selected}
        state["master_selection"] = sel_info
        save_json(root / "tasks.json", state)
        return {"name": root.name, "selected": selected, "master_sha256": sha}


def _existing_version_note(root: Path, tag: str) -> str:
    manifest_path = root / "versions" / tag / "manifest.json"
    if manifest_path.is_symlink() or not manifest_path.is_file():
        return ""
    try:
        data = json.loads(manifest_path.read_text("utf-8"))
        return data.get("note", "") if isinstance(data, dict) and isinstance(data.get("note"), str) else ""
    except (OSError, ValueError):
        return ""


def _effective_note(root: Path, state: dict, tag: str) -> str:
    state_note = state.get("version_note")
    if isinstance(state_note, str) and state_note and state.get("version", "v1") == tag:
        return state_note
    return _existing_version_note(root, tag)


def _save_version_unlocked(root: Path, state: dict, *, tag: str, note: str = "",
                           overwrite: bool = False) -> dict:
    if not valid_version_tag(tag):
        raise ValueError("版本标签需以字母或数字开头，仅含字母、数字、点、下划线或短横线（最长 32 位）")
    versions_dir = root / "versions"
    if versions_dir.is_symlink():
        raise ValueError("versions 目录不能是符号链接")
    versions_dir.mkdir(exist_ok=True)
    target = versions_dir / tag
    if target.is_symlink():
        raise ValueError("版本目录不能是符号链接")
    if _path_occupied(target) and not overwrite:
        raise ValueError(f"版本 {tag} 已存在（可更换标签或使用 --overwrite）")

    resolved_root = root.resolve()
    with TemporaryDirectory(dir=versions_dir) as scratch:
        scratch_dir = Path(scratch)
        staged = scratch_dir / "snapshot"
        staged.mkdir()
        for fname in ("original.png", "captions.yaml", "character.json",
                      "master.png", "preview.png", "stickers.zip"):
            src = root / fname
            if src.is_symlink():
                raise ValueError(f"{fname} 不能是符号链接")
            if src.is_file():
                shutil.copyfile(src, staged / fname)
        if not (staged / "original.png").is_file() or not (staged / "captions.yaml").is_file():
            raise ValueError("项目缺少 original.png 或 captions.yaml，无法保存版本")

        out_dir = root / "output"
        if out_dir.is_symlink():
            raise ValueError("output 目录不能是符号链接")
        if out_dir.is_dir():
            for folder in ("transparent", "with_text"):
                sub = out_dir / folder
                if sub.is_symlink():
                    raise ValueError(f"output/{folder} 不能是符号链接")
                if sub.is_dir():
                    dest_sub = staged / "output" / folder
                    dest_sub.mkdir(parents=True, exist_ok=True)
                    for png in sub.glob("*.png"):
                        if png.is_symlink():
                            raise ValueError(f"{png} 不能是符号链接")
                        if png.is_file():
                            shutil.copyfile(png, dest_sub / png.name)

        raw_dir = root / "raw"
        if raw_dir.is_symlink():
            raise ValueError("raw 目录不能是符号链接")
        staged_raw = staged / "raw"
        staged_raw.mkdir()
        rel_files: set[Path] = set()
        if (raw_dir / "source").is_file() and not (raw_dir / "source").is_symlink():
            rel_files.add(Path("raw/source"))
        if raw_dir.is_dir():
            for png in raw_dir.glob("*.png"):
                if valid_id(png.stem) and png.is_file() and not png.is_symlink():
                    rel_files.add(Path("raw") / png.name)
        for entry in _valid_master_pool(root, state, renumber=False):
            rel_files.add(Path(entry["path"]))
        for meta_key in ("master_selection", "pack_review"):
            meta = state.get(meta_key)
            if isinstance(meta, dict) and isinstance(meta.get("sheet"), str):
                rel_files.add(Path(meta["sheet"]))
        for job_item in state["jobs"].values():
            for hist in job_item.get("history", []):
                if isinstance(hist, dict):
                    for hkey in ("candidate", "source"):
                        if isinstance(hist.get(hkey), str):
                            rel_files.add(Path(hist[hkey]))
        for rel in sorted(rel_files):
            if rel.is_absolute() or ".." in rel.parts:
                continue
            cur = root
            if any((cur := cur / part).is_symlink() for part in rel.parts[:-1]):
                continue
            src = root / rel
            if (not src.is_symlink() and src.is_file()
                    and src.resolve().is_relative_to(resolved_root)):
                dest = staged / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, dest)

        snap_state = dict(state, version=tag)
        if note:
            snap_state["version_note"] = note
        else:
            snap_state.pop("version_note", None)
        save_json(staged / "tasks.json", snap_state)
        accepted = sum(1 for j in state["jobs"].values() if j.get("status") == "accepted")
        style = state.get("style")
        style_name = style.get("name", "") if isinstance(style, dict) and isinstance(style.get("name"), str) else ""
        manifest = {
            "tag": tag,
            "note": note,
            "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "stage": state["stage"],
            "status": state.get("status", "pending"),
            "style": style_name,
            "total": len(state["jobs"]),
            "accepted": accepted,
            "master_sha256": state.get("master_sha256"),
            "original_sha256": state.get("original_sha256"),
        }
        save_json(staged / "manifest.json", manifest)

        if target.exists():
            backup = scratch_dir / "backup"
            target.rename(backup)
            try:
                staged.rename(target)
            except Exception:
                if not target.exists() and backup.exists():
                    backup.rename(target)
                raise
        else:
            staged.rename(target)
    return manifest


def save_version(root: Path, *, tag: str | None = None, note: str = "",
                 overwrite: bool = False) -> dict:
    with lock_project(root):
        state = read_state(root)
        active_tag = state.get("version")
        current_tag = active_tag if valid_version_tag(active_tag) else "v1"
        target_tag = tag if tag is not None else current_tag
        if note:
            effective_note = note
        elif target_tag == current_tag:
            effective_note = _effective_note(root, state, current_tag)
        else:
            effective_note = _existing_version_note(root, target_tag)
        manifest = _save_version_unlocked(root, state, tag=target_tag,
                                          note=effective_note, overwrite=overwrite)
        changed = False
        if state.get("version") != current_tag:
            state["version"] = current_tag
            changed = True
        if target_tag == current_tag and effective_note and state.get("version_note") != effective_note:
            state["version_note"] = effective_note
            changed = True
        if changed:
            save_json(root / "tasks.json", state)
        return manifest


def list_versions(root: Path) -> list[dict]:
    if root.is_symlink():
        raise ValueError("项目目录不能是符号链接")
    if not root.is_dir() or not (root / "tasks.json").is_file():
        raise FileNotFoundError(f"未找到项目：{root}")
    state = read_state(root)
    raw_ver = state.get("version")
    active_tag = raw_ver if valid_version_tag(raw_ver) else "v1"
    versions_dir = root / "versions"
    saved_map: dict[str, dict] = {}
    if versions_dir.is_dir() and not versions_dir.is_symlink():
        for entry in sorted(versions_dir.iterdir(), key=lambda p: p.name):
            if entry.is_symlink() or not entry.is_dir() or not valid_version_tag(entry.name):
                continue
            if not (entry / "tasks.json").is_file():
                continue
            try:
                vstate = read_state(entry)
            except (OSError, ValueError):
                continue
            manifest = {}
            mpath = entry / "manifest.json"
            if mpath.is_file() and not mpath.is_symlink():
                try:
                    loaded = json.loads(mpath.read_text("utf-8"))
                    if isinstance(loaded, dict):
                        manifest = loaded
                except (OSError, ValueError):
                    pass
            vstyle = vstate.get("style")
            sname = vstyle.get("name", "") if isinstance(vstyle, dict) and isinstance(vstyle.get("name"), str) else ""
            saved_map[entry.name] = {
                "tag": entry.name,
                "active": entry.name == active_tag,
                "saved": True,
                "stage": vstate["stage"],
                "status": vstate.get("status", "pending"),
                "style": sname,
                "total": len(vstate["jobs"]),
                "accepted": sum(1 for j in vstate["jobs"].values() if j.get("status") == "accepted"),
                "master_sha256": vstate.get("master_sha256"),
                "note": manifest.get("note", "") if isinstance(manifest.get("note"), str) else "",
                "updated_at": manifest.get("updated_at", "") if isinstance(manifest.get("updated_at"), str) else "",
            }

    style = state.get("style")
    active_style = style.get("name", "") if isinstance(style, dict) and isinstance(style.get("name"), str) else ""
    prior = saved_map.get(active_tag, {})
    active_note = (
        state["version_note"] if isinstance(state.get("version_note"), str) and state["version_note"]
        else prior.get("note", "")
    )
    saved_map[active_tag] = {
        "tag": active_tag,
        "active": True,
        "saved": bool(prior),
        "stage": state["stage"],
        "status": state.get("status", "pending"),
        "style": active_style,
        "total": len(state["jobs"]),
        "accepted": sum(1 for j in state["jobs"].values() if j.get("status") == "accepted"),
        "master_sha256": state.get("master_sha256"),
        "note": active_note,
        "updated_at": prior.get("updated_at", ""),
    }
    return [saved_map[k] for k in sorted(saved_map)]


def create_version(root: Path, *, tag: str | None = None, style_name: str | None = None,
                   pack: str | None = None, count: int | None = None,
                   master: Path | None = None, master_candidates: int = 1,
                   auto_approve_master: bool = False, layout: str | None = None,
                   review: str | None = None, pack_review: bool | None = None,
                   keep_captions: bool = False, note: str = "",
                   start_run: bool = True) -> dict:
    if type(master_candidates) is not int or not 1 <= master_candidates <= 4:
        raise ValueError("候选母图数量需在 1 至 4 之间")
    if master and master_candidates > 1:
        raise ValueError("已指定 --master 时不能同时生成多张候选母图")
    with lock_project(root):
        state = read_state(root)
        orig_path = root / "original.png"
        expected_orig = state.get("original_sha256")
        if orig_path.is_symlink() or not orig_path.is_file() or (expected_orig and digest(orig_path) != expected_orig):
            raise ValueError("original.png 已变化或缺失，无法派生新版本")
        char_path = root / "character.json"
        if char_path.is_symlink() or not char_path.is_file():
            raise ValueError("请先完成角色特征分析（缺少 character.json）后再创建新版本")
        profile = json.loads(char_path.read_text("utf-8"))
        if (not isinstance(profile, dict)
                or not all(isinstance(profile.get(f), str) for f in antigravity.FIELDS)
                or not any(profile[f].strip() for f in antigravity.FIELDS)
                or not isinstance(profile.get("must_preserve"), list)):
            raise ValueError("character.json 缺少有效的角色特征字段")
        cap_path = root / "captions.yaml"
        if cap_path.is_symlink() or not cap_path.is_file():
            raise ValueError("缺少 captions.yaml")
        old_captions = yaml.safe_load(cap_path.read_text("utf-8"))
        if not isinstance(old_captions, dict):
            raise ValueError("captions.yaml 格式无效")

        raw_ver = state.get("version")
        current_tag = raw_ver if valid_version_tag(raw_ver) else "v1"
        versions_dir = root / "versions"
        if tag is not None:
            if not valid_version_tag(tag):
                raise ValueError("版本标签需以字母或数字开头，仅含字母、数字、点、下划线或短横线（最长 32 位）")
            if tag == current_tag or _path_occupied(versions_dir / tag):
                raise ValueError(f"版本 {tag} 已存在")
            new_tag = tag
        else:
            idx = 2
            while f"v{idx}" == current_tag or _path_occupied(versions_dir / f"v{idx}"):
                idx += 1
            new_tag = f"v{idx}"

        next_style = (validate_style(template("styles", style_name))
                      if style_name else validate_style(copy.deepcopy(state.get("style"))))
        next_layout = layout or (state.get("layout") if state.get("layout") in ("grid", "single") else "grid")
        next_review = review or (state.get("review") if state.get("review") in ("ai", "local") else "ai")
        next_pack_review = (
            bool(state.get("pack_review_enabled", False)) if pack_review is None else bool(pack_review)
        )
        if next_pack_review and next_review != "ai":
            if pack_review:
                raise ValueError("整套自动复核需要启用 AI 审核模式（--review ai）")
            next_pack_review = False

        if pack:
            items = template("packs", pack)
            target_n = count if count is not None else (len(items) if isinstance(items, list) else 0)
            actions, captions = parse_actions(items, target_n)
            reserved_ids = sorted({item["id"] for item in items if isinstance(item, dict) and valid_id(item.get("id"))})
            if keep_captions:
                for key in captions:
                    if isinstance(old_captions.get(key), str) and old_captions[key].strip():
                        captions[key] = old_captions[key]
        else:
            keys = list(state["actions"])
            if count is not None:
                if not 1 <= count <= len(keys):
                    raise ValueError("未指定新动作包时，--count 需在 1 至当前动作总数之间")
                keys = keys[:count]
            actions = {k: copy.deepcopy(state["actions"][k]) for k in keys}
            captions = {}
            for k in keys:
                text = old_captions.get(k)
                captions[k] = text if isinstance(text, str) and text.strip() else actions[k].get("name", k)
            reserved_ids = sorted(k for k in state.get("reserved_ids", []) if valid_id(k))

        master_img = None
        if master:
            master_img = load_image(master)
            check_subject(master_img, border=1)

        for check_path in (root / "master.png", root / "preview.png",
                           root / "stickers.zip", root / "output", root / "raw"):
            if check_path.is_symlink():
                raise ValueError(f"{check_path.name} 不能是符号链接")

        # 先将当前版本完整归档，确保切换新版本绝不丢失既有成果。
        _save_version_unlocked(
            root, state, tag=current_tag,
            note=_effective_note(root, state, current_tag), overwrite=True,
        )

        for artifact in ("master.png", "preview.png", "stickers.zip"):
            apath = root / artifact
            if apath.is_file():
                apath.unlink()
        if (root / "output").is_dir():
            shutil.rmtree(root / "output")
        if (root / "raw").is_dir():
            for png in (root / "raw").glob("*.png"):
                if valid_id(png.stem) and png.is_file() and not png.is_symlink():
                    png.unlink()
        else:
            (root / "raw").mkdir()

        master_sha = None
        next_stage = "master"
        if master_img is not None:
            temp_master = root / "master.png.tmp"
            master_img.save(temp_master, format="PNG")
            temp_master.replace(root / "master.png")
            master_sha = digest(root / "master.png")
            next_stage = "confirm"

        new_state = {
            "stage": next_stage,
            "status": "pending",
            "prompt_version": 2,
            "version": new_tag,
            "layout": next_layout,
            "review": next_review,
            "pack_review_enabled": next_pack_review,
            "master_candidates": master_candidates,
            "auto_approve_master": bool(auto_approve_master),
            "jobs": {k: batch.job() for k in actions},
            "style": next_style,
            "actions": actions,
            "reserved_ids": reserved_ids,
            "attempts": {},
            "size": state.get("size") if type(state.get("size")) is int else 512,
            "original_sha256": digest(orig_path),
            "master_sha256": master_sha,
        }
        if note:
            new_state["version_note"] = note
        if master_sha and auto_approve_master:
            new_state["profile"] = profile
            batch.schedule(new_state)

        cap_tmp = cap_path.with_suffix(".tmp")
        cap_tmp.write_text(yaml.safe_dump(captions, allow_unicode=True), "utf-8")
        cap_tmp.replace(cap_path)
        save_json(root / "tasks.json", new_state)

        if start_run:
            _run(root)
        return inspect_project(root)


def checkout_version(root: Path, tag: str) -> dict:
    if not valid_version_tag(tag):
        raise ValueError("版本标签无效")
    with lock_project(root):
        snap = root / "versions" / tag
        if snap.is_symlink() or not snap.is_dir() or not (snap / "tasks.json").is_file():
            raise FileNotFoundError(f"未找到版本快照：{tag}")
        for dirpath, dirnames, filenames in os.walk(snap, followlinks=False):
            base = Path(dirpath)
            for entry_name in (*dirnames, *filenames):
                if (base / entry_name).is_symlink():
                    raise ValueError(f"版本快照 {tag} 中包含符号链接：{entry_name}")
        for req in ("original.png", "captions.yaml"):
            if not (snap / req).is_file():
                raise ValueError(f"版本快照 {tag} 缺少有效的 {req}")
        target_state = read_state(snap)

        state = read_state(root)
        raw_ver = state.get("version")
        current_tag = raw_ver if valid_version_tag(raw_ver) else "v1"
        if tag == current_tag:
            return inspect_project(root)

        for check_path in (root / "original.png", root / "captions.yaml", root / "character.json",
                           root / "master.png", root / "preview.png", root / "stickers.zip",
                           root / "output", root / "raw"):
            if check_path.is_symlink():
                raise ValueError(f"{check_path.name} 不能是符号链接")

        _save_version_unlocked(
            root, state, tag=current_tag,
            note=_effective_note(root, state, current_tag), overwrite=True,
        )

        for fname in ("original.png", "captions.yaml", "character.json",
                      "master.png", "preview.png", "stickers.zip"):
            src = snap / fname
            dst = root / fname
            if src.is_symlink():
                raise ValueError(f"版本快照 {tag} 中的 {fname} 不能是符号链接")
            if src.is_file():
                tmp = root / f".{fname}.tmp"
                shutil.copyfile(src, tmp)
                tmp.replace(dst)
            elif dst.is_file():
                dst.unlink()

        if (root / "output").is_dir():
            shutil.rmtree(root / "output")
        snap_out = snap / "output"
        if snap_out.is_symlink():
            raise ValueError(f"版本快照 {tag} 中的 output 不能是符号链接")
        if snap_out.is_dir():
            resolved_snap = snap.resolve()
            with TemporaryDirectory(dir=root) as scratch:
                staged_out = Path(scratch) / "output"
                staged_out.mkdir()
                for folder in ("transparent", "with_text"):
                    sub = snap_out / folder
                    if sub.is_symlink():
                        raise ValueError(f"版本快照 {tag} 中的 output/{folder} 不能是符号链接")
                    if sub.is_dir():
                        dest_sub = staged_out / folder
                        dest_sub.mkdir(parents=True, exist_ok=True)
                        for png in sub.glob("*.png"):
                            if png.is_symlink():
                                raise ValueError(f"版本快照 {tag} 中的 {png.name} 不能是符号链接")
                            if png.is_file() and png.resolve().is_relative_to(resolved_snap):
                                shutil.copyfile(png, dest_sub / png.name)
                staged_out.rename(root / "output")

        raw_root = root / "raw"
        raw_root.mkdir(exist_ok=True)
        for png in raw_root.glob("*.png"):
            if valid_id(png.stem) and png.is_file() and not png.is_symlink():
                png.unlink()
        snap_raw = snap / "raw"
        if snap_raw.is_symlink():
            raise ValueError(f"版本快照 {tag} 中的 raw 不能是符号链接")
        resolved_root = root.resolve()
        resolved_snap = snap.resolve()
        if snap_raw.is_dir():
            for item in snap_raw.rglob("*"):
                if item.is_symlink():
                    raise ValueError(f"版本快照 {tag} 中的 {item.name} 不能是符号链接")
                if not item.is_file() or not item.resolve().is_relative_to(resolved_snap):
                    continue
                rel = item.relative_to(snap_raw)
                cur = raw_root
                for part in rel.parts[:-1]:
                    cur = cur / part
                    if cur.is_symlink():
                        raise ValueError(f"raw 子目录 {cur} 不能是符号链接")
                dst = raw_root / rel
                if dst.is_symlink():
                    raise ValueError(f"{dst} 不能是符号链接")
                dst.parent.mkdir(parents=True, exist_ok=True)
                if dst.resolve().is_relative_to(resolved_root):
                    tmp = dst.with_name(f".{dst.name}.tmp")
                    shutil.copyfile(item, tmp)
                    tmp.replace(dst)

        restored_note = _existing_version_note(root, tag)
        target_state["version"] = tag
        if restored_note:
            target_state["version_note"] = restored_note
        else:
            target_state.pop("version_note", None)
        save_json(root / "tasks.json", target_state)
        return inspect_project(root)


def format_versions(name: str, items: list[dict]) -> str:
    lines = [f"项目 {name} 的版本列表："]
    for item in items:
        mark = "* " if item["active"] else "  "
        saved = "已归档" if item["saved"] else "当前工作区"
        note = f" | 备注:{item['note']}" if item.get("note") else ""
        lines.append(
            f"{mark}{item['tag']} [{saved}] | 阶段:{item['stage']} 状态:{item['status']} | "
            f"通过:{item['accepted']}/{item['total']} | 风格:{item['style'] or '-'}{note}"
        )
    return "\n".join(lines)


def update_captions_and_export(root: Path, captions_patch: dict, *, size: int | None = None) -> dict:
    if not isinstance(captions_patch, dict) or not captions_patch:
        raise ValueError("请提供有效的配字字典")
    if size is not None and (type(size) is not int or not 128 <= size <= 1024):
        raise ValueError("导出尺寸需为 128 至 1024 之间的整数")
    with lock_project(root):
        state = read_state(root)
        if state["stage"] not in ("export", "complete"):
            raise ValueError("尚有表情未通过检查，请先完成生成后再修改配字导出")
        cap_path = root / "captions.yaml"
        if cap_path.is_symlink() or not cap_path.is_file():
            raise ValueError("缺少有效的 captions.yaml")
        current = yaml.safe_load(cap_path.read_text("utf-8"))
        if not isinstance(current, dict):
            raise ValueError("captions.yaml 格式无效")
        ids = list(state["actions"])
        unknown = set(captions_patch) - set(ids)
        if unknown:
            raise ValueError(f"存在未知表情编号：{', '.join(sorted(map(str, unknown)))}")
        merged = {k: current.get(k, "") for k in ids}
        for key, val in captions_patch.items():
            if not isinstance(val, str):
                raise ValueError(f"编号 {key} 的配字必须是字符串")
            merged[key] = val
        target_size = size if size is not None else (state.get("size") if type(state.get("size")) is int else 512)
        if type(target_size) is not int or not 128 <= target_size <= 1024:
            raise ValueError("导出尺寸需为 128 至 1024 之间的整数")
        for check in (root / "output", root / "preview.png", root / "stickers.zip"):
            if check.is_symlink():
                raise ValueError(f"{check.name} 不能是符号链接")
        padding, card_bg, card_zoom = _style_export_options(state.get("style"))
        # 先完成渲染与压缩包导出校验，确保缺字或超长时绝不污染 captions.yaml 与既有成品。
        export_pack(root, ids, merged, target_size, padding,
                    card_background=card_bg, card_zoom=card_zoom)
        cap_tmp = cap_path.with_suffix(".tmp")
        cap_tmp.write_text(yaml.safe_dump(merged, allow_unicode=True), "utf-8")
        cap_tmp.replace(cap_path)
        state.update(stage="complete", status="complete", size=target_size)
        state.pop("error", None)
        state.pop("logs", None)
        save_json(root / "tasks.json", state)
        return inspect_project(root)


def project_detail(root: Path) -> dict:
    summary = inspect_project(root)
    state = read_state(root)
    captions = {}
    cap_path = root / "captions.yaml"
    if cap_path.is_file() and not cap_path.is_symlink():
        try:
            loaded = yaml.safe_load(cap_path.read_text("utf-8"))
            if isinstance(loaded, dict):
                captions = {str(k): str(v) for k, v in loaded.items() if isinstance(v, (str, int, float))}
        except (OSError, yaml.YAMLError):
            captions = {}
    profile = None
    char_path = root / "character.json"
    if char_path.is_file() and not char_path.is_symlink():
        try:
            loaded_prof = json.loads(char_path.read_text("utf-8"))
            if isinstance(loaded_prof, dict):
                profile = loaded_prof
        except (OSError, ValueError):
            profile = None

    pool = _valid_master_pool(root, state, renumber=False)
    sel = state.get("master_selection") if isinstance(state.get("master_selection"), dict) else {}
    sel_ratings = sel.get("ratings") if isinstance(sel.get("ratings"), dict) else {}
    master_candidates = []
    for item in pool:
        cid = item["id"]
        rating = sel_ratings.get(cid) if isinstance(sel_ratings.get(cid), dict) else None
        master_candidates.append({
            "id": cid,
            "selected": sel.get("selected") == cid,
            "rating": rating,
        })

    resolved_root = root.resolve()

    def _mtime(rel: str) -> int:
        if not rel:
            return 0
        rel_p = Path(rel)
        if rel_p.is_absolute() or ".." in rel_p.parts:
            return 0
        cur = root
        if any((cur := cur / part).is_symlink() for part in rel_p.parts[:-1]):
            return 0
        p = root / rel_p
        try:
            if p.is_symlink() or not p.is_file() or not p.resolve().is_relative_to(resolved_root):
                return 0
            return p.stat().st_mtime_ns
        except OSError:
            return 0

    stickers = []
    for key, action in state["actions"].items():
        job_item = state["jobs"][key]
        hist = job_item.get("history", [])
        latest = hist[-1] if hist and isinstance(hist[-1], dict) else {}
        cand_rel = latest.get("candidate") if isinstance(latest.get("candidate"), str) else ""
        raw_mt = _mtime(f"raw/{key}.png") or _mtime(cand_rel)
        wt_mt = _mtime(f"output/with_text/{key}.png")
        tr_mt = _mtime(f"output/transparent/{key}.png")
        stickers.append({
            "id": key,
            "action": action,
            "caption": captions.get(key, ""),
            "status": job_item.get("status", "queued"),
            "redraws": job_item.get("redraws", 0),
            "feedback": job_item.get("feedback", ""),
            "history_count": len(hist),
            "review": latest.get("review") if isinstance(latest.get("review"), dict) else None,
            "error": latest.get("error") if isinstance(latest.get("error"), str) else None,
            "has_with_text": wt_mt > 0,
            "has_transparent": tr_mt > 0,
            "has_raw": raw_mt > 0,
            "mtime": max(wt_mt, tr_mt, raw_mt),
        })

    return {
        "summary": summary,
        "profile": profile,
        "style": state.get("style") if isinstance(state.get("style"), dict) else {},
        "pack_review_enabled": bool(state.get("pack_review_enabled", False)),
        "master_candidates": master_candidates,
        "master_selection": sel or None,
        "stickers": stickers,
        "versions": list_versions(root),
        "mtimes": {
            "original": _mtime("original.png"),
            "master": _mtime("master.png"),
            "preview": _mtime("preview.png"),
            "zip": _mtime("stickers.zip"),
        },
    }
