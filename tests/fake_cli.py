"""离线测试用。由测试在临时 PATH 下安装为 agy 和 codex。"""
import json
import os
import sys
from pathlib import Path

from PIL import Image, ImageDraw

args = sys.argv[1:]
mode = os.getenv("FAKE_MODE")
if Path("master_select.png").is_file():
    assert Path(sys.argv[0]).name == "agy"
    with Image.open("master_select.png") as img:
        assert img.crop((0, img.height - 96, img.width, img.height)).getextrema()[0] == (0, 255)
    payload = json.loads(args[args.index("-p") + 1].splitlines()[-1])
    ids = list(payload["候选"])
    if mode == "bad_master_select":
        print(json.dumps({"status": "SUCCESS", "structured_output": {
            "read_ok": True, "code": "123456", "best_id": "99", "ratings": [],
        }}))
        sys.exit(0)
    best = "02" if "02" in ids else ids[0]
    ratings = []
    for cid in ids:
        base_score = 82 if mode == "low_master_score" else (97 if cid == best else 91)
        ratings.append({
            "id": cid, "identity": base_score, "style": base_score,
            "anatomy": base_score, "composition": base_score,
            "critical": False, "feedback": f"候选 {cid} 评估完成",
        })
    print(json.dumps({"status": "SUCCESS", "structured_output": {
        "read_ok": True, "code": "123456", "best_id": best, "ratings": ratings,
    }}))
    sys.exit(0)
if Path("pack_review.png").is_file():
    assert Path(sys.argv[0]).name == "agy"
    with Image.open("pack_review.png") as img:
        assert img.crop((0, img.height - 96, img.width, img.height)).getextrema()[0] == (0, 255)
    payload = json.loads(args[args.index("-p") + 1].splitlines()[-1])
    ids = list(payload["动作"])
    if mode == "bad_pack_review":
        print(json.dumps({"status": "SUCCESS", "structured_output": {
            "read_ok": True, "code": "123456", "consistency_score": 95,
            "critical": False, "outliers": [{"id": "999", "issue": "不存在的编号"}],
            "summary": "异常测试",
        }}))
        sys.exit(0)
    outliers = []
    score = 96
    cwd_name = Path.cwd().name
    if mode == "pack_always_outlier" and "002" in ids:
        outliers = [{"id": "002", "issue": "线条偏细，请按母图加粗轮廓"}]
        score = 84
    elif mode == "pack_outlier_once" and "003" in ids and cwd_name == "pack_review-001":
        outliers = [{"id": "003", "issue": "头身比略偏大，请与母图保持一致"}]
        score = 86
    elif mode == "pack_global_fail":
        score = 80
    print(json.dumps({"status": "SUCCESS", "structured_output": {
        "read_ok": True, "code": "123456", "consistency_score": score,
        "critical": False, "outliers": outliers,
        "summary": "存在跨格比例漂移" if (outliers or score < 90) else "整套头身比、线宽与配色高度统一",
    }}))
    sys.exit(0)
if Path("review.png").is_file():
    assert Path(sys.argv[0]).name == "agy"
    tasks = json.loads(args[args.index("-p") + 1].splitlines()[-1])
    ratings = []
    for key in tasks:
        reject = key == "002" and (mode == "always_reject" or (mode == "reject" and len(tasks) > 1))
        ratings.append(dict(id=key, identity=98, style=97, action=95, anatomy=100,
                            composition=95, critical=reject, feedback="请补上发带" if reject else "一致"))
    if mode == "bad_review":
        ratings = []
    print(json.dumps({"status": "SUCCESS", "structured_output": {
        "read_ok": True, "code": "123456", "ratings": ratings,
    }}))
    sys.exit(0)
assert Path("original.png").is_file()
if mode == "quota":
    print("quota exceeded", file=sys.stderr)
    sys.exit(2)

if Path(sys.argv[0]).name == "agy":
    assert "--json-schema" in args
    assert "123456" not in " ".join(args)
    with Image.open("original.png") as img:
        assert img.crop((0, img.height - 96, img.width, img.height)).getextrema()[0] == (0, 255)
    if mode == "denied":
        print("permission denied", file=sys.stderr)
    print(json.dumps({"result": json.dumps({
        "read_ok": True, "code": "000000" if mode == "blind" else "123456",
        "face": "", "hair": "银发", "eyes": "蓝眼", "outfit": "校服",
        "accessories": "", "must_preserve": ["银发"],
    })}))
else:
    assert args[0] == "exec" and "--json" in args and args[-1].startswith("$imagegen")
    assert "银发" in args[-1] and any(
        s in args[-1] for s in (
            "日系Q版", "原画半身", "轻松涂鸦", "复古像素", "立体黏土",
            "粗线呆萌大头涂鸦", "方形奶黄底大头梗图",
        )
    )
    assert "card_background" not in args[-1]
    assert "好开心！" not in args[-1]
    target = "grid.png" if args.count("-i") == 2 else "master.png"
    if "single.png" in args[-1]:
        target = "single.png"
    assert target in args[-1] and not Path(target).exists()
    print('{"type":"turn.completed"}')
    if (mode == "missing"
            or (mode == "cross_missing" and target == "single.png")
            or (mode == "fail_master_2" and target == "master.png" and Path.cwd().name.endswith("-002"))):
        sys.exit(0)
    if mode == "corrupt":
        Path(target).write_bytes(b"invalid")
        sys.exit(0)
    image = Image.new("RGBA", (512, 512))
    draw = ImageDraw.Draw(image)
    if target == "master.png":
        color = "blue" if Path.cwd().name == "master-001" else (30, (int(Path.cwd().name[-3:]) * 45) % 255, 220)
        draw.ellipse((64, 64, 448, 448), color)
    elif target == "single.png":
        assert Path("master.png").exists()
        if mode == "reject":
            assert "请补上发带" in args[-1]
        if mode == "pack_outlier_once":
            assert "整套一致性复核" in args[-1]
        draw.ellipse((64, 64, 448, 448), (128, int(Path.cwd().name[-3:]), 200))
    else:
        assert Path("master.png").exists()
        for i, color in enumerate(("#efa341", "#ee6b64", "#799cdf", "#7cbf92")):
            if Path.cwd().name != "grid-001":
                color = (int(Path.cwd().name[-3:]), i * 50, 150)
            x, y = i % 2 * 256, i // 2 * 256
            draw.rounded_rectangle((x + 50, y + 38, x + 206, y + 218), 32, color)
        if mode in ("cross", "cross_missing"):
            draw.line((180, 128, 300, 128), "red", 8)
    image.save(target)
