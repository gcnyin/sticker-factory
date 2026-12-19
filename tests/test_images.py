from pathlib import Path
import json
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image

from sticker.agents.antigravity import (
    parse_master_selection, parse_pack_review, parse_profile, review_pack,
)
from sticker.pipeline.images import caption_layer, check_subject, render, split_grid
from sticker.pipeline.workflow import builtin_names, template, validate_style


class ImageTest(unittest.TestCase):
    def setUp(self):
        self.grid = Image.new("RGBA", (513, 513))
        for index, color in enumerate(("red", "green", "blue", "yellow")):
            x = (index % 2) * 256 + 20
            y = (index // 2) * 256 + 20
            self.grid.paste(color, (x, y, x + 60, y + 80))

    def test_odd_grid_order_crop_and_outline(self):
        cells = split_grid(self.grid)
        self.assertEqual([im.size for im in cells], [(60, 80)] * 4)
        self.assertEqual([im.getpixel((0, 0))[:3] for im in cells],
                         [(255, 0, 0), (0, 128, 0), (0, 0, 255), (255, 255, 0)])
        result = render(cells[0], 512, 0.08)
        self.assertEqual(result.getpixel((256, 40)), (255, 255, 255, 255))
        self.assertEqual(result.getpixel((256, 30))[3], 0)
        self.assertEqual(result.getpixel((256, 50)), (255, 0, 0, 255))

    def test_opaque_empty_duplicate_and_bleed(self):
        with self.assertRaisesRegex(ValueError, "没有透明背景"):
            split_grid(Image.new("RGBA", (512, 512), "white"))
        with self.assertRaisesRegex(ValueError, "没有有效前景"):
            split_grid(Image.new("RGBA", (512, 512)))
        self.grid.paste("red", (276, 20, 336, 100))
        with self.assertRaisesRegex(ValueError, "右上格.*重复"):
            split_grid(self.grid)
        self.grid.paste("blue", (18, 200, 35, 300))
        with self.assertRaisesRegex(ValueError, "左上格.*跨格.*左下格.*跨格"):
            split_grid(self.grid)

        # 单图 border=1：保留至少 1px 透明闭合外框即允许通过，0px 贴边仍拦截；默认四宫格 1% 阈值不变
        single = Image.new("RGBA", (512, 512))
        single.paste("purple", (20, 1, 490, 511))
        with self.assertRaisesRegex(ValueError, "触边或跨格"):
            check_subject(single)
        self.assertEqual(check_subject(single, border=1), (20, 1, 490, 511))
        touching = Image.new("RGBA", (512, 512))
        touching.paste("purple", (20, 0, 490, 511))
        with self.assertRaisesRegex(ValueError, "触边或跨格"):
            check_subject(touching, border=1)

    def test_text_fit_and_errors(self):
        for text in ("收到！", "真的非常非常开心！"):
            layer = caption_layer(text, 512)
            left, top, right, bottom = layer.getbbox()
            self.assertTrue(0 < left < right < layer.width)
            self.assertTrue(0 < top < bottom < layer.height)
        for text in ("😢", " ", "啊" * 40, "两\n行"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                caption_layer(text, 512)

    def test_profile_requires_visual_evidence_and_features(self):
        profile = dict(read_ok=True, code="654321", hair="黑发", eyes="", outfit="",
                       face="", accessories="", must_preserve=[])
        valid = json.dumps({"structured_output": profile})
        self.assertEqual(parse_profile(valid, "654321")["hair"], "黑发")
        for output in ("未读取", "{}", json.dumps(dict(profile, hair="")),
                       json.dumps(dict(profile, read_ok=False)), json.dumps(dict(profile, code="123456"))):
            with self.subTest(output=output), self.assertRaises(ValueError):
                parse_profile(output, "654321")

    def test_builtin_styles_and_pack_review_parsing(self):
        styles = builtin_names("styles")
        self.assertEqual(styles, ["chibi", "clay", "doodle", "meme", "meme_card", "original", "pixel"])
        for name in styles:
            loaded = validate_style(template("styles", name))
            self.assertEqual(loaded["background"], "transparent")
        for bad_style in (
            {}, {"name": "  "}, {"name": "x", "padding": True}, {"name": "x", "padding": 0.5},
            {"name": "x", "card_background": "yellow"}, {"name": "x", "card_zoom": True},
            {"name": "x", "card_zoom": 3.0},
        ):
            with self.subTest(bad_style=bad_style), self.assertRaises(ValueError):
                validate_style(bad_style)

        # 验证方形奶黄底大头梗图（card_background + card_zoom 超框裁切）排版不越界且保留纯色底
        tall_subj = Image.new("RGBA", (320, 480))
        tall_subj.paste("red", (10, 10, 310, 470))
        lbl = caption_layer("不赖", 512)
        card = render(tall_subj, 512, 0.06, lbl, card_background="#fff4b8", card_zoom=1.24)
        self.assertEqual(card.size, (512, 512))
        self.assertEqual(card.getchannel("A").getextrema(), (255, 255))
        self.assertEqual(card.getpixel((4, 256)), (255, 244, 184, 255))

        base = {
            "read_ok": True, "code": "654321", "consistency_score": 95,
            "critical": False, "outliers": [], "summary": "整套高度一致",
        }
        parsed = parse_pack_review(json.dumps({"structured_output": base}), "654321", ["001", "002"])
        self.assertTrue(parsed["passed"])
        flagged = parse_pack_review(json.dumps({"structured_output": dict(
            base, outliers=[{"id": "002", "issue": "线宽偏细"}],
        )}), "654321", ["001", "002"])
        self.assertFalse(flagged["passed"])
        for invalid in (
            dict(base, code="000000"),
            dict(base, consistency_score=True),
            dict(base, critical="no"),
            dict(base, summary=" "),
            dict(base, outliers=[{"id": "999", "issue": "未知编号"}]),
            dict(base, outliers=[{"id": ["001"], "issue": "非字符串编号"}]),
            dict(base, outliers=[{"id": "001", "issue": "重复"}, {"id": "001", "issue": "重复"}]),
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                parse_pack_review(json.dumps(invalid), "654321", ["001", "002"])

        # 验证超过 36 张时的分页整套复核与合并
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "raw").mkdir()
            sample = Image.new("RGBA", (256, 256))
            sample.paste("blue", (32, 32, 224, 224))
            sample.save(root / "original.png")
            sample.save(root / "master.png")
            ids = [f"{i:03}" for i in range(1, 39)]
            actions = {}
            for key in ids:
                sample.save(root / f"raw/{key}.png")
                actions[key] = dict(name=key, expression="笑", pose="挥手", effects="")
            work = root / "work"
            work.mkdir()
            logs = root / "logs"

            def fake_run(args, cwd, log_dir, timeout):
                log_dir.mkdir(parents=True)
                page_outlier = [{"id": "038", "issue": "比例略大"}] if (cwd.name == "page-02") else []
                return json.dumps({"status": "SUCCESS", "structured_output": {
                    "read_ok": True, "code": "123456", "consistency_score": 92,
                    "critical": False, "outliers": page_outlier, "summary": "分页完成",
                }})

            with patch("sticker.agents.antigravity.secrets.randbelow", return_value=23456), \
                 patch("sticker.agents.antigravity.run", side_effect=fake_run):
                merged = review_pack(root, work, logs, ids, actions, {"name": "日系Q版"})
            self.assertFalse(merged["passed"])
            self.assertEqual(merged["outliers"], [{"id": "038", "issue": "比例略大"}])
            self.assertTrue((work / "pack_review.png").is_file())

    def test_master_selection_parsing_and_tiebreak(self):
        payload = {
            "read_ok": True,
            "code": "654321",
            "best_id": "01",
            "ratings": [
                {"id": "01", "identity": 95, "style": 95, "anatomy": 95, "composition": 95,
                 "critical": True, "feedback": "01 有严重配饰遗漏"},
                {"id": "02", "identity": 93, "style": 92, "anatomy": 94, "composition": 93,
                 "critical": False, "feedback": "02 结构完整均衡"},
            ],
        }
        # 即使模型把 critical=True 的 01 填进 best_id，确定性选优也优先选无 critical 的最高分 02
        res = parse_master_selection(json.dumps({"structured_output": payload}), "654321", ["01", "02"])
        self.assertEqual(res["selected"], "02")
        self.assertTrue(res["passed"])
        for bad in (
            dict(payload, best_id="99"),
            dict(payload, ratings=payload["ratings"][:1]),
            dict(payload, ratings=[dict(payload["ratings"][0], id=["01"]), payload["ratings"][1]]),
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parse_master_selection(json.dumps(bad), "654321", ["01", "02"])
