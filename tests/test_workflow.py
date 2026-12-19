import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import yaml
from PIL import Image

from sticker.cli import main
from sticker.pipeline.images import load_image
from sticker.pipeline.workflow import lock_project, project, save_json

FAKE_CLI = Path(__file__).with_name("fake_cli.py").resolve()


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(temp.name)
        # 只有测试替身在 PATH 中。找不到替身时也不会回退到真实 CLI。
        for cmd in ("agy", "codex"):
            path = Path(cmd)
            path.write_text(f"#!{sys.executable}\n" + FAKE_CLI.read_text("utf-8"), "utf-8")
            path.chmod(0o700)
        env = patch.dict(os.environ, PATH=temp.name, FAKE_MODE="")
        env.start()
        self.addCleanup(env.stop)
        digits = patch("sticker.agents.antigravity.secrets.randbelow", return_value=23456)
        digits.start()
        self.addCleanup(digits.stop)
        exif = Image.Exif()
        exif[274] = 6
        Image.new("RGB", (150, 240), "pink").save("立绘.jpg", exif=exif)
        self.root = project("小白")
        self.start = ["generate", "立绘.jpg", "--name", "小白"]
        self.approve = ["resume", "小白", "--approve-master"]

    def invoke(self, *args, fail=None):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()) as errors:
            result = main(args)
        self.assertEqual(result, 1 if fail else 0, errors.getvalue())
        if fail:
            self.assertIn(fail, errors.getvalue())
        return out.getvalue()

    def state(self):
        return json.loads((self.root / "tasks.json").read_text("utf-8"))

    def test_full_pack_and_local_reexport(self):
        self.invoke(*self.start)
        self.assertEqual(self.state()["status"], "waiting")
        self.assertEqual((self.root / "raw/source").read_bytes(), Path("立绘.jpg").read_bytes())
        self.assertEqual(load_image(self.root / "original.png").size, (240, 150))
        self.invoke(*self.start, fail="已存在")
        self.invoke("resume", "小白")
        self.assertFalse((self.root / "stickers.zip").exists())
        self.invoke(*self.approve)
        self.assertEqual(self.state()["status"], "complete")
        self.assertEqual(load_image(self.root / "preview.png").size, (1024, 1024))
        with zipfile.ZipFile(self.root / "stickers.zip") as archive:
            self.assertIsNone(archive.testzip())
            self.assertEqual(len(archive.namelist()), 8)
            for folder in ("transparent", "with_text"):
                for i in range(1, 5):
                    name = f"{folder}/{i:03}.png"
                    path = self.root / "output" / name
                    self.assertEqual(archive.read(name), path.read_bytes())
                    img = load_image(path)
                    self.assertEqual(img.size, (512, 512))
                    self.assertEqual(img.getchannel("A").getextrema(), (0, 255))
                    if folder == "with_text":
                        self.assertIsNotNone(img.crop((0, 380, 512, 512)).getbbox())
        captions = self.root / "captions.yaml"
        captions.write_text(captions.read_text("utf-8").replace("好开心！", "收到！"), "utf-8")
        with patch("subprocess.run", side_effect=AssertionError("不应请求模型")):
            self.invoke("resume", "小白")
            self.invoke("export", "小白", "--size", "256")
        self.assertEqual(load_image(self.root / "output/with_text/001.png").size, (256, 256))

    def test_failures_and_resume(self):
        for mode, reason in (("denied", "读图权限"), ("blind", "验证读图"), ("quota", "quota")):
            os.environ["FAKE_MODE"] = mode
            self.invoke(*(self.start if mode == "denied" else ["resume", "小白"]), fail=reason)
            self.assertEqual(self.state()["stage"], "analyze")
        status = json.loads((self.root / "logs/analyze-003/status.json").read_text())
        self.assertEqual(status["exit_code"], 2)
        os.environ["FAKE_MODE"] = ""
        self.invoke("resume", "小白")
        for mode, reason in (("cross_missing", "未生成"), ("missing", "未生成"), ("corrupt", "image")):
            os.environ["FAKE_MODE"] = mode
            self.invoke(*(self.approve if mode == "cross_missing" else ["resume", "小白"]), fail=reason)
            self.assertEqual(self.state()["status"], "failed")
            self.assertFalse((self.root / "stickers.zip").exists())
        self.assertTrue((self.root / "raw/grid-001/grid.png").exists())
        os.environ["FAKE_MODE"] = ""
        captions = self.root / "captions.yaml"
        valid = captions.read_bytes()
        captions.write_text(yaml.safe_dump({"001": "少了三条"}))
        self.invoke("resume", "小白", fail="captions.yaml")
        self.assertEqual(self.state()["stage"], "export")
        captions.write_bytes(valid)
        self.invoke("resume", "小白")
        self.assertEqual(self.state()["attempts"], {
            "analyze": 4, "master": 1, "grid": 1, "review": 3, "single": 5,
        })
        self.assertEqual(self.state()["status"], "complete")

    def test_timeout_and_provided_master(self):
        image = Image.new("RGBA", (256, 256))
        image.paste("blue", (20, 20, 210, 210))
        image.save("母图.png")
        with patch("subprocess.run", side_effect=subprocess.TimeoutExpired("agy", 180)):
            self.invoke(*self.start, "--master", "母图.png", fail="超时")
        self.invoke("resume", "小白")
        self.assertEqual(self.state()["attempts"], {"analyze": 2})
        (self.root / "master.png").write_bytes(b"changed")
        self.invoke(*self.approve, fail="已变化")

    def test_master_retry_and_failed_reexport(self):
        os.environ["FAKE_MODE"] = "missing"
        self.invoke(*self.start, fail="master.png")
        self.assertEqual(self.state()["stage"], "master")
        os.environ["FAKE_MODE"] = ""
        self.invoke("resume", "小白")
        self.assertEqual(self.state()["attempts"], {"analyze": 1, "master": 2})
        self.invoke(*self.approve)
        archive = self.root / "stickers.zip"
        before = archive.read_bytes()
        captions = self.root / "captions.yaml"
        captions.write_text(captions.read_text("utf-8").replace("啊？！", "😢"), "utf-8")
        self.invoke("export", "小白", "--size", "128", fail="缺字")
        self.assertEqual(archive.read_bytes(), before)
        self.assertEqual(load_image(self.root / "output/with_text/001.png").size, (512, 512))

    def test_bad_input_leaves_no_project(self):
        self.invoke("generate", "missing", "--name", "小白", fail="missing")
        self.assertFalse(self.root.exists())
        self.invoke("resume", "../outside", fail="目录名")

    def test_24_with_review_resume(self):
        self.invoke(*self.start, "--count", "24")
        os.environ["FAKE_MODE"] = "bad_review"
        self.invoke(*self.approve, fail="审核数量")
        self.assertEqual(self.state()["stage"], "review")
        self.assertEqual(self.state()["attempts"]["grid"], 1)
        self.assertFalse((self.root / "stickers.zip").exists())
        os.environ["FAKE_MODE"] = ""
        self.invoke("resume", "小白")
        self.assertEqual(self.state()["attempts"], {"analyze": 1, "master": 1, "grid": 6, "review": 7})
        self.assertEqual(load_image(self.root / "preview.png").size, (2048, 3072))
        with zipfile.ZipFile(self.root / "stickers.zip") as archive:
            self.assertEqual(len(archive.namelist()), 48)

    def test_rejected_only(self):
        self.invoke(*self.start)
        os.environ["FAKE_MODE"] = "reject"
        self.invoke(*self.approve)
        state = self.state()
        self.assertEqual(state["attempts"]["single"], 1)
        self.assertEqual(state["jobs"]["002"]["redraws"], 1)
        self.assertEqual([len(j["history"]) for j in state["jobs"].values()], [1, 2, 1, 1])
        self.assertEqual(state["status"], "complete")

    def test_manual_retry_append_and_create(self):
        self.invoke(*self.start, "--count", "2", "--layout", "single")
        os.environ["FAKE_MODE"] = "always_reject"
        self.invoke(*self.approve, fail="002")
        self.assertEqual(self.state()["stage"], "manual")
        self.assertEqual(self.state()["jobs"]["002"]["redraws"], 2)
        self.assertFalse((self.root / "stickers.zip").exists())
        self.invoke("export", "小白", fail="未通过")
        os.environ["FAKE_MODE"] = ""
        self.invoke("retry", "小白", "--ids", "2")
        self.assertEqual(self.state()["stage"], "complete")
        self.invoke("export", "小白", "--size", "128")
        self.invoke("append", "小白", "--pack", "work")
        self.invoke("append", "小白", "--pack", "work", fail="都已存在")
        self.invoke("create", "小白", "吃苹果", "--text", "真好吃")
        state = self.state()
        self.assertEqual(len(state["jobs"]), 9)
        self.assertEqual(len(state["jobs"]["001"]["history"]), 1)
        self.assertEqual(len(state["jobs"]["002"]["history"]), 4)
        self.assertEqual(state["actions"]["025"]["pose"], "吃苹果")
        self.assertNotIn("真好吃", json.dumps(state, ensure_ascii=False))

    def test_project_lock_and_status(self):
        self.assertIn("没有项目", self.invoke("status"))
        self.assertEqual(json.loads(self.invoke("status", "--json")), [])
        self.invoke("status", "", fail="目录名")
        self.invoke("status", "不存在", fail="未找到项目")

        self.invoke(*self.start)
        info = json.loads(self.invoke("status", "小白", "--json"))
        self.assertEqual(info["stage"], "confirm")
        self.assertFalse(info["locked"])
        self.assertTrue(info["has_master"])
        self.assertFalse(info["has_output"])
        self.assertIn("--approve-master", info["next_step"])

        with lock_project(self.root):
            locked_info = json.loads(self.invoke("status", "小白", "--json"))
            self.assertTrue(locked_info["locked"])
            self.assertIn("[运行锁]", self.invoke("status"))
            self.invoke(*self.approve, fail="正在运行中")

        # 模拟进程异常中断遗留 status=running 但无活跃文件锁
        stale = self.state()
        stale["status"] = "running"
        save_json(self.root / "tasks.json", stale)
        stale_info = json.loads(self.invoke("status", "小白", "--json"))
        self.assertEqual(stale_info["status"], "interrupted")
        self.assertFalse(stale_info["locked"])

        # 锁文件不能是符号链接
        (self.root / ".lock").unlink()
        (self.root / ".lock").symlink_to(self.root / "tasks.json")
        self.invoke(*self.approve, fail="符号链接")
        (self.root / ".lock").unlink()

        self.invoke(*self.approve)
        for bad_id in (",", "abc", "1000"):
            self.invoke("retry", "小白", "--ids", bad_id, fail="已存在的表情编号")
        self.invoke("retry", "小白", "--ids", "2,002")
        self.assertEqual(len(self.state()["jobs"]["002"]["history"]), 2)

        bad = project("损坏")
        bad.mkdir(parents=True)
        for payload, err in (
            ("{bad json", "Expecting property name"),
            ('{"actions": {"001": {}}}', "stage"),
            ('{"stage": "complete", "actions": {"001": {}}, "jobs": null}', "任务编号"),
            ('{"stage": "complete", "actions": {"001": {}}, "jobs": ["001"]}', "任务编号"),
        ):
            (bad / "tasks.json").write_text(payload, "utf-8")
            all_items = json.loads(self.invoke("status", "--json"))
            self.assertEqual([item["name"] for item in all_items], ["小白", "损坏"])
            self.assertEqual(all_items[0]["stage"], "complete")
            self.assertEqual(all_items[1]["stage"], "invalid")
            self.invoke("status", "损坏", fail=err)

    def test_create_id_reservation_and_append_conflict_strategies(self):
        self.invoke(*self.start)
        self.invoke(*self.approve)
        # 四张项目直接 create 应避开 001-024 模板保留区，从 025 起分配
        self.invoke("create", "小白", "抱奶茶", "--text", "快乐")
        self.assertIn("025", self.state()["actions"])
        self.assertNotIn("005", self.state()["actions"])
        self.invoke("create", "小白", "抢模板号", "--id", "006", fail="模板保留编号")
        self.invoke("create", "小白", "非法编号", "--id", "0", fail="001 至 999")
        self.invoke("create", "小白", "重复编号", "--id", "25", fail="已存在")
        self.invoke("create", "小白", "彩蛋表情", "--id", "999", "--text", "彩蛋")
        self.invoke("create", "小白", "回退分配", "--text", "回退")
        self.assertIn("026", self.state()["actions"])
        # 此时再补齐 daily 的 005-024 不会产生任何冲突，且编号保持升序
        self.invoke("append", "小白", "--pack", "daily")
        keys = list(self.state()["actions"])
        self.assertEqual(keys, sorted(keys))
        self.assertEqual(len(keys), 27)

        # 模拟旧项目已将 005 占用为不同动作时的三种冲突策略
        custom_pack = Path("mini.yaml")
        custom_pack.write_text(yaml.safe_dump([
            dict(id="001", name="开心", expression="笑", pose="挥手", effects="星", text="好"),
            dict(id="005", name="早安", expression="笑", pose="伸懒腰", effects="太阳", text="早"),
            dict(id="006", name="晚安", expression="睡", pose="合十", effects="月亮", text="晚"),
        ], allow_unicode=True), "utf-8")
        self.invoke("generate", "立绘.jpg", "--name", "旧项目", "--count", "1")
        self.invoke("resume", "旧项目", "--approve-master")
        legacy = project("旧项目")
        legacy_state = json.loads((legacy / "tasks.json").read_text("utf-8"))
        legacy_state["actions"]["005"] = dict(name="旧自定义", expression="", pose="喝茶", effects="")
        legacy_state["jobs"]["005"] = legacy_state["jobs"]["001"]
        shutil.copyfile(legacy / "raw/001.png", legacy / "raw/005.png")
        save_json(legacy / "tasks.json", legacy_state)
        (legacy / "captions.yaml").write_text(
            yaml.safe_dump({"001": "好开心！", "005": "喝茶"}, allow_unicode=True), "utf-8"
        )
        self.invoke("append", "旧项目", "--pack", "mini.yaml", fail="已被其他动作占用")
        self.invoke("append", "旧项目", "--pack", "mini.yaml", "--on-conflict", "skip")
        after_skip = json.loads((legacy / "tasks.json").read_text("utf-8"))
        self.assertEqual(after_skip["actions"]["005"]["pose"], "喝茶")
        self.assertIn("006", after_skip["actions"])
        # 再测试 renumber：冲突的 005（早安）被自动重编号到保留区外
        custom_pack2 = Path("mini2.yaml")
        custom_pack2.write_text(yaml.safe_dump([
            dict(id="005", name="早安", expression="笑", pose="伸懒腰", effects="太阳", text="早"),
        ], allow_unicode=True), "utf-8")
        self.invoke("append", "旧项目", "--pack", "mini2.yaml", "--on-conflict", "renumber")
        after_renum = json.loads((legacy / "tasks.json").read_text("utf-8"))
        self.assertEqual(after_renum["actions"]["005"]["pose"], "喝茶")
        self.assertEqual(after_renum["actions"]["025"]["name"], "早安")

    def test_styles_and_pack_review_workflow(self):
        self.invoke(*self.start, "--review", "local", "--pack-review", fail="AI 审核")
        self.invoke("generate", "立绘.jpg", "--name", "像素角色", "--style", "pixel", "--pack-review")
        pixel_root = project("像素角色")
        self.invoke("resume", "像素角色", "--review", "local", "--approve-master", fail="AI 审核")

        # 整套复核异常时停在 pack_review，resume 只重审不重画四宫格
        os.environ["FAKE_MODE"] = "bad_pack_review"
        self.invoke("resume", "像素角色", "--approve-master", fail="异常编号")
        pixel_state = json.loads((pixel_root / "tasks.json").read_text("utf-8"))
        self.assertEqual(pixel_state["stage"], "pack_review")
        self.assertEqual(pixel_state["attempts"]["grid"], 1)
        self.invoke("review-pack", "像素角色", fail="resume")

        # 首次整套复核发现 003 比例脱节 -> 自动单张重画 003 -> 二次整套复核通过后导出
        os.environ["FAKE_MODE"] = "pack_outlier_once"
        # 重置 pack_review 计数以便触发 pack_review-001 -> single -> pack_review-002 闭环
        pixel_state["attempts"].pop("pack_review", None)
        shutil.rmtree(pixel_root / "raw/pack_review-001")
        shutil.rmtree(pixel_root / "logs/pack_review-001")
        save_json(pixel_root / "tasks.json", pixel_state)
        self.invoke("resume", "像素角色")
        done_state = json.loads((pixel_root / "tasks.json").read_text("utf-8"))
        self.assertEqual(done_state["stage"], "complete")
        self.assertTrue(done_state["pack_review"]["passed"])
        self.assertEqual(done_state["jobs"]["003"]["redraws"], 1)
        self.assertEqual(done_state["jobs"]["001"]["redraws"], 0)

        # 已完成项目独立执行 review-pack：即使模型返回异常也不破坏已完成状态与压缩包
        zip_before = (pixel_root / "stickers.zip").read_bytes()
        os.environ["FAKE_MODE"] = "bad_pack_review"
        self.invoke("review-pack", "像素角色", fail="pack_review 失败")
        self.assertEqual(json.loads((pixel_root / "tasks.json").read_text("utf-8"))["stage"], "complete")
        self.assertEqual((pixel_root / "stickers.zip").read_bytes(), zip_before)

        # 独立 review-pack --json 与 --auto-retry（连续脱节一轮后转入 manual，修复后完成）
        os.environ["FAKE_MODE"] = ""
        report = json.loads(self.invoke("review-pack", "像素角色", "--json"))
        self.assertTrue(report["passed"])
        os.environ["FAKE_MODE"] = "pack_always_outlier"
        self.invoke("review-pack", "像素角色", "--auto-retry", fail="002")
        self.assertEqual(json.loads((pixel_root / "tasks.json").read_text("utf-8"))["stage"], "manual")
        os.environ["FAKE_MODE"] = ""
        self.invoke("retry", "像素角色", "--ids", "2")
        self.assertEqual(json.loads((pixel_root / "tasks.json").read_text("utf-8"))["stage"], "complete")

        # 全局低分无单张 outliers 时进入 manual 且不污染最后一张 job，重画任意编号即可恢复整套复核并完成
        self.invoke("generate", "立绘.jpg", "--name", "黏土角色", "--style", "clay", "--pack-review")
        clay_root = project("黏土角色")
        os.environ["FAKE_MODE"] = "pack_global_fail"
        self.invoke("resume", "黏土角色", "--approve-master", fail="跨格比例漂移")
        clay_state = json.loads((clay_root / "tasks.json").read_text("utf-8"))
        self.assertEqual(clay_state["stage"], "manual")
        self.assertTrue(all(j["status"] == "accepted" for j in clay_state["jobs"].values()))
        self.assertIn("整套复核意见", self.invoke("status", "黏土角色"))
        os.environ["FAKE_MODE"] = ""
        self.invoke("retry", "黏土角色", "--ids", "1")
        clay_done = json.loads((clay_root / "tasks.json").read_text("utf-8"))
        self.assertEqual(clay_done["stage"], "complete")
        self.assertEqual(len(clay_done["jobs"]["004"]["history"]), 1)

        # meme_card 风格端到端：transparent 保持透明底，with_text 合成 #fff4b8 方形奶黄底大头梗图
        self.invoke("generate", "立绘.jpg", "--name", "梗图角色", "--style", "meme_card", "--count", "2",
                    "--auto-approve-master")
        meme_root = project("梗图角色")
        self.assertEqual(load_image(meme_root / "output/transparent/001.png").getchannel("A").getextrema(), (0, 255))
        card_img = load_image(meme_root / "output/with_text/001.png")
        self.assertEqual(card_img.getchannel("A").getextrema(), (255, 255))
        self.assertEqual(card_img.getpixel((2, 2)), (255, 244, 184, 255))

    def test_multi_master_selection_and_auto_approve(self):
        self.invoke(*self.start, "--master-candidates", "5", fail="1 至 4")
        ext_master = Image.new("RGBA", (256, 256))
        ext_master.paste("green", (24, 24, 220, 220))
        ext_master.save("外部母图.png")
        self.invoke(*self.start, "--master", "外部母图.png", "--master-candidates", "2", fail="同时生成")

        # 第 2 张母图生成失败时，已生成的第 1 张保留在 master_pool；选优失败时只重跑 master_select
        os.environ["FAKE_MODE"] = "fail_master_2"
        self.invoke("generate", "立绘.jpg", "--name", "多母图", "--master-candidates", "3", fail="master.png")
        mroot = project("多母图")
        mstate = json.loads((mroot / "tasks.json").read_text("utf-8"))
        self.assertEqual(mstate["stage"], "master")
        self.assertEqual(len(mstate["master_pool"]), 1)

        os.environ["FAKE_MODE"] = "bad_master_select"
        self.invoke("resume", "多母图", fail="母图选优")
        mstate = json.loads((mroot / "tasks.json").read_text("utf-8"))
        self.assertEqual(mstate["stage"], "master_select")
        self.assertEqual(len(mstate["master_pool"]), 3)
        self.assertEqual(mstate["attempts"]["master"], 4)

        os.environ["FAKE_MODE"] = ""
        self.invoke("resume", "多母图")
        mstate = json.loads((mroot / "tasks.json").read_text("utf-8"))
        self.assertEqual(mstate["stage"], "confirm")
        self.assertEqual(mstate["attempts"]["master"], 4)  # 未重新调用 Codex 画母图
        self.assertEqual(mstate["master_selection"]["selected"], "02")
        sha_02 = mstate["master_pool"][1]["sha256"]
        sha_01 = mstate["master_pool"][0]["sha256"]
        self.assertNotEqual(sha_01, sha_02)
        self.assertEqual(mstate["master_sha256"], sha_02)

        # 手动切换候选母图 01 与替换外部母图文件
        sha_03 = mstate["master_pool"][2]["sha256"]
        sel1 = json.loads(self.invoke("select-master", "多母图", "1", "--json"))
        self.assertEqual(sel1["selected"], "01")
        self.assertEqual(sel1["master_sha256"], sha_01)
        # 若候选 01 文件被误删，select-master 01 应报错，select-master 02 应准确命中原 02 而非串号到 03
        (mroot / mstate["master_pool"][0]["path"]).unlink()
        self.invoke("select-master", "多母图", "1", fail="未找到有效的候选母图 01")
        sel2 = json.loads(self.invoke("select-master", "多母图", "2", "--json"))
        self.assertEqual(sel2["selected"], "02")
        self.assertEqual(sel2["master_sha256"], sha_02)
        self.assertNotEqual(sel2["master_sha256"], sha_03)
        sel_ext = json.loads(self.invoke("select-master", "多母图", "--file", "外部母图.png", "--json"))
        self.assertEqual(sel_ext["selected"], "custom")
        self.invoke("select-master", "多母图", "1", "--file", "外部母图.png", fail="二选一")

        # --auto-approve-master：低分时安全停在 confirm，高分时自动一路导出完成
        os.environ["FAKE_MODE"] = "low_master_score"
        self.invoke("generate", "立绘.jpg", "--name", "低分拦截",
                    "--master-candidates", "2", "--auto-approve-master")
        self.assertEqual(
            json.loads((project("低分拦截") / "tasks.json").read_text("utf-8"))["stage"], "confirm"
        )
        os.environ["FAKE_MODE"] = ""
        self.invoke("generate", "立绘.jpg", "--name", "自动通关",
                    "--master-candidates", "2", "--auto-approve-master")
        auto_state = json.loads((project("自动通关") / "tasks.json").read_text("utf-8"))
        self.assertEqual(auto_state["stage"], "complete")
        self.assertTrue(auto_state["master_selection"]["auto_approved"])

    def test_character_version_management(self):
        self.invoke(*self.start)
        self.invoke(*self.approve)
        v1_zip = (self.root / "stickers.zip").read_bytes()
        v1_master = (self.root / "master.png").read_bytes()

        # 保存备注并查看版本列表
        self.invoke("version", "save", "小白", "--note", "首版Q版四张")
        self.invoke("version", "save", "小白", fail="已存在")
        self.invoke("version", "save", "小白", "--note", "首版Q版定稿", "--overwrite")
        versions = json.loads(self.invoke("version", "list", "小白", "--json"))
        self.assertEqual(len(versions), 1)
        self.assertEqual(versions[0]["tag"], "v1")
        self.assertEqual(versions[0]["note"], "首版Q版定稿")

        # 复用角色档案派生 v2（切换为 doodle 涂鸦风格 + work 清单前 2 张 + 自动确认完成）
        self.invoke("version", "create", "小白", "--tag", "../bad", fail="版本标签")
        self.invoke(
            "version", "create", "小白", "--style", "doodle", "--pack", "work",
            "--count", "2", "--auto-approve-master", "--note", "涂鸦打工版",
        )
        v2_state = self.state()
        self.assertEqual(v2_state["version"], "v2")
        self.assertEqual(v2_state["stage"], "complete")
        self.assertEqual(v2_state["style"]["name"], "轻松涂鸦")
        self.assertEqual(list(v2_state["actions"]), ["019", "020"])
        # v2 复用了 character.json，因此没有再次调用 analyze
        self.assertNotIn("analyze", v2_state["attempts"])
        v2_zip = (self.root / "stickers.zip").read_bytes()
        self.assertNotEqual(v1_zip, v2_zip)
        # v1 的原始日志和 v2 的命名空间日志互不覆盖
        self.assertTrue((self.root / "logs/grid-001/status.json").is_file())
        self.assertTrue((self.root / "logs/v2-single-001/status.json").is_file())
        # v2 创建时虽带了 --note，但尚未归档到 versions/v2，因此 saved=False 且可直接 version save
        self.assertFalse((self.root / "versions/v2").exists())
        vlist_mid = {v["tag"]: v for v in json.loads(self.invoke("version", "list", "小白", "--json"))}
        self.assertFalse(vlist_mid["v2"]["saved"])
        self.assertEqual(vlist_mid["v2"]["note"], "涂鸦打工版")
        saved_v2 = json.loads(self.invoke("version", "save", "小白", "--json"))
        self.assertEqual(saved_v2["accepted"], 2)
        self.assertEqual(saved_v2["note"], "涂鸦打工版")

        # 防御：快照 output 内若被植入符号链接，checkout 必须在修改工作区前拦截
        secret = Path("外部机密.txt")
        secret.write_text("secret", "utf-8")
        v1_png = self.root / "versions/v1/output/transparent/001.png"
        v1_png_backup = v1_png.read_bytes()
        v1_png.unlink()
        v1_png.symlink_to(secret.resolve())
        self.invoke("version", "checkout", "小白", "v1", fail="符号链接")
        self.assertEqual(self.state()["version"], "v2")
        self.assertEqual((self.root / "stickers.zip").read_bytes(), v2_zip)
        v1_png.unlink()
        v1_png.write_bytes(v1_png_backup)

        # 防御：被篡改的 tasks.json 中含非法 version 路径穿越时必须拦截
        tampered = self.state()
        tampered["version"] = "../../outside"
        save_json(self.root / "tasks.json", tampered)
        self.invoke("status", "小白", fail="version 字段无效")
        save_json(self.root / "tasks.json", v2_state)

        # checkout 切回 v1：完整还原 v1 的母图、4 张动作清单、配字与成品压缩包，且保留其原始备注
        self.invoke("version", "checkout", "小白", "v1")
        restored_v1 = self.state()
        self.assertEqual(restored_v1["version"], "v1")
        self.assertEqual(list(restored_v1["actions"]), ["001", "002", "003", "004"])
        self.assertEqual((self.root / "master.png").read_bytes(), v1_master)
        self.assertEqual((self.root / "stickers.zip").read_bytes(), v1_zip)

        # 再切回 v2 验证双向切换无损
        self.invoke("version", "checkout", "小白", "v2")
        self.assertEqual(list(self.state()["actions"]), ["019", "020"])
        self.assertEqual((self.root / "stickers.zip").read_bytes(), v2_zip)
        all_vers = {v["tag"]: v for v in json.loads(self.invoke("version", "list", "小白", "--json"))}
        self.assertEqual(all_vers["v1"]["note"], "首版Q版定稿")
        self.assertEqual(all_vers["v2"]["note"], "涂鸦打工版")
        self.assertTrue(all_vers["v2"]["active"])
