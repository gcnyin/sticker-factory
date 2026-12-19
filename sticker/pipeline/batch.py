"""每张表情独立保留候选、审核和补画记录。"""
import hashlib
import shutil
from pathlib import Path

from sticker.agents import antigravity, codex
from .images import check_subject, inspect_grid


def job(status="queued"):
    return {"status": status, "history": [], "redraws": 0}


def schedule(state: dict) -> None:
    jobs = state["jobs"]
    for status in ("review", "retry", "requested", "queued"):
        keys = [k for k, item in jobs.items() if item["status"] == status]
        if not keys:
            continue
        state.pop("pack_review_done", None)
        if status == "review":
            state.update(stage="review", batch=keys[:4])
        elif status == "queued" and len(keys) >= 4 and state["layout"] == "grid":
            state.update(stage="grid", batch=keys[:4])
        else:
            state.update(stage="single", batch=keys[:1])
        return
    state.pop("batch", None)
    if not all(j["status"] == "accepted" for j in jobs.values()):
        state["stage"] = "manual"
    elif (state.get("pack_review_enabled") and state.get("review") == "ai"
          and len(jobs) > 1 and not state.get("pack_review_done")):
        state["stage"] = "pack_review"
    else:
        state["stage"] = "export"


def reject(item: dict, feedback: str) -> None:
    item["status"] = "retry" if item["redraws"] < 2 else "manual"
    item["feedback"] = feedback


def accept(root: Path, key: str, item: dict) -> None:
    candidate = item["history"][-1]["candidate"]
    shutil.copyfile(root / candidate, root / f"raw/{key}.png")
    item["status"] = "accepted"
    item.pop("feedback", None)


def draw_batch(root: Path, state: dict, work: Path, logs: Path) -> None:
    keys = state["batch"]
    jobs = state["jobs"]
    actions = [state["actions"][key] for key in keys]
    image = codex.draw(root, work, logs, state["style"], state["profile"], actions,
                       jobs[keys[0]].get("feedback", ""))
    if len(keys) == 4:
        cells = inspect_grid(image)
        source = "grid.png"
    else:
        source = "single.png"
        try:
            cells = [(image.crop(check_subject(image, border=1)), "")]
        except ValueError as exc:
            cells = [(None, str(exc))]

    # 先落盘，完整处理完一批才变更各编号状态。
    records = {}
    seen = {item["history"][-1].get("digest") for item in jobs.values()
            if item["status"] == "accepted" and item["history"]}
    for key, (cell, error) in zip(keys, cells):
        record = {"source": str((work / source).relative_to(root))}
        if cell is not None:
            fingerprint = hashlib.sha256(str(cell.size).encode() + cell.tobytes()).hexdigest()
            if fingerprint in seen:
                error = "与已通过的表情完全重复"
            else:
                seen.add(fingerprint)
                path = work / f"{key}.png"
                cell.save(path)
                record.update(candidate=str(path.relative_to(root)), digest=fingerprint)
        if error:
            record["error"] = error
        records[key] = record

    for key, record in records.items():
        item = jobs[key]
        if item["status"] == "retry":
            item["redraws"] += 1
        item["history"].append(record)
        if "error" in record:
            reject(item, record["error"])
        elif state["review"] == "ai":
            item["status"] = "review"
        else:
            accept(root, key, item)
    schedule(state)


def review_batch(root: Path, state: dict, work: Path, logs: Path) -> None:
    jobs = state["jobs"]
    candidates = {k: jobs[k]["history"][-1]["candidate"] for k in state["batch"]}
    ratings = antigravity.review(root, work, logs, candidates, state["actions"])
    for key, rating in ratings.items():
        item = jobs[key]
        item["history"][-1].update(review=rating, review_logs=state["logs"])
        if rating["passed"]:
            accept(root, key, item)
        else:
            reject(item, rating["feedback"])
    schedule(state)


def review_pack_stage(root: Path, state: dict, work: Path, logs: Path) -> None:
    jobs = state["jobs"]
    ids = list(state["actions"])
    report = antigravity.review_pack(root, work, logs, ids, state["actions"], state["style"])
    report = dict(
        report,
        logs=state["logs"],
        sheet=str((work / "pack_review.png").relative_to(root)),
    )
    state["pack_review"] = report
    if report["passed"]:
        state["pack_review_done"] = True
        schedule(state)
        return
    rounds = state.get("pack_review_rounds", 0)
    outliers = report["outliers"]
    if outliers and rounds < 1:
        state["pack_review_rounds"] = rounds + 1
        for item in outliers:
            reject(jobs[item["id"]], f"整套一致性复核：{item['issue']}")
        schedule(state)
    elif outliers:
        for item in outliers:
            jobs[item["id"]].update(status="manual", feedback=f"整套一致性复核：{item['issue']}")
        schedule(state)
    else:
        state.pop("batch", None)
        state["stage"] = "manual"
