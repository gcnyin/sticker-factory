"""四宫格检查和本地成品排版。"""
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

FONT = Path(__file__).resolve().parents[1] / "fonts/ZCOOLKuaiLe-Regular.ttf"
POSITIONS = ("左上", "右上", "左下", "右下")


def load_image(path: Path, *, png=False) -> Image.Image:
    try:
        with Image.open(path) as image:
            if png and image.format != "PNG":
                raise ValueError(f"{path} 必须是真正的 PNG")
            if image.width * image.height > 25_000_000:
                raise ValueError(f"{path} 超过 2500 万像素")
            image.load()
            return ImageOps.exif_transpose(image).convert("RGBA")
    except (Image.DecompressionBombWarning, Image.DecompressionBombError) as exc:
        raise ValueError(f"{path} 超过 2500 万像素") from exc


def check_subject(image: Image.Image, *, border: int | None = None) -> tuple[int, int, int, int]:
    if min(image.size) < 128:
        raise ValueError("图片短边至少需要 128 像素")
    alpha = image.getchannel("A")
    low, high = alpha.getextrema()
    if low > 0:
        raise ValueError("没有透明背景（白底或绘制的棋盘格也不合格）")
    box = alpha.point(lambda a: 255 if a > 16 else 0).getbbox()
    if not box or high < 128:
        raise ValueError("没有有效前景")
    left, top, right, bottom = box
    w, h = image.size
    if min(right - left, bottom - top) < min(w, h) // 10:
        raise ValueError("前景过小")
    min_margin = max(1, min(w, h) // 100) if border is None else max(1, border)
    if min(left, top, w - right, h - bottom) < min_margin:
        raise ValueError("前景触边或跨格，请留出透明分隔带")
    return box


def inspect_grid(grid: Image.Image) -> list[tuple[Image.Image | None, str]]:
    w, h = grid.size
    if w != h or w < 256:
        raise ValueError("四宫格应为至少 256×256 的正方形")
    cells = []
    for index, label in enumerate(POSITIONS):
        row, col = divmod(index, 2)
        cell = grid.crop((w * col // 2, h * row // 2, w * (col + 1) // 2, h * (row + 1) // 2))
        try:
            subject = cell.crop(check_subject(cell))
            if any(subject == other for other, _ in cells):
                raise ValueError("与前面的表情完全重复")
            cells.append((subject, ""))
        except ValueError as exc:
            cells.append((None, f"{label}格{exc}"))
    return cells


def split_grid(grid: Image.Image) -> list[Image.Image]:
    cells = inspect_grid(grid)
    problems = [error for _, error in cells if error]
    if problems:
        raise ValueError("，".join(problems))
    return [cell for cell, _ in cells]


def caption_layer(text: str, size: int) -> Image.Image:
    if not isinstance(text, str) or not text.strip() or len(text) > 80 or not text.isprintable():
        raise ValueError("配字需为 1 至 80 个可打印字符，且不能全为空格")
    font = ImageFont.truetype(FONT, 48)
    missing = bytes(font.getmask("\U0010ffff"))
    for char in text:
        if bytes(font.getmask(char)) == missing:
            raise ValueError(f"站酷快乐体缺字：{char}")
    layer = Image.new("RGBA", (size, size // 5))
    draw = ImageDraw.Draw(layer)
    for px in range(size // 6, size // 18 - 1, -1):
        font = ImageFont.truetype(FONT, px)
        stroke = max(1, px // 13)
        x, y, right, bottom = draw.textbbox((0, 0), text, font=font, stroke_width=stroke)
        width, height = right - x, bottom - y
        if width <= size * 0.92 and height <= layer.height - 2:
            origin = ((size - width) // 2 - x, (layer.height - height) // 2 - y)
            draw.text(origin, text, fill="#472824", font=font, stroke_width=stroke, stroke_fill="white")
            return layer
    raise ValueError(f"配字过长，请缩短：{text}")


def render(subject: Image.Image, size: int, padding: float, caption=None, *,
           card_background: str | None = None, card_zoom: float = 1.0) -> Image.Image:
    margin = round(size * padding)
    radius = max(2, size // 64)
    if card_background is not None:
        result = Image.new("RGBA", (size, size), card_background)
        box = max(1, round(size * card_zoom))
        body = ImageOps.contain(subject, (box, box), Image.Resampling.LANCZOS)
        x = (size - body.width) // 2
        y = max(-round(size * 0.02), size - body.height) if body.height > size else (size - body.height) // 2
        src_left = max(0, -x)
        src_top = max(0, -y)
        src_right = min(body.width, size - x)
        src_bottom = min(body.height, size - y)
        if src_right > src_left and src_bottom > src_top:
            clipped = body.crop((src_left, src_top, src_right, src_bottom))
            result.alpha_composite(clipped, (max(0, x), max(0, y)))
        if caption is not None:
            cap_y = max(0, size - max(6, margin // 2) - caption.height)
            result.alpha_composite(caption, (0, cap_y))
        return result

    space = size - 2 * margin
    height = space if caption is None else space - caption.height - 2 * radius
    body = ImageOps.contain(subject, (space, height), Image.Resampling.LANCZOS)
    front = Image.new("RGBA", (size, size))
    front.alpha_composite(body, ((size - body.width) // 2, margin + (height - body.height) // 2))
    result = Image.new("RGBA", front.size, "white")
    result.putalpha(front.getchannel("A").filter(ImageFilter.MaxFilter(2 * radius + 1)))
    result.alpha_composite(front)
    if caption is not None:
        result.alpha_composite(caption, (0, size - margin - caption.height))
    return result


def export_pack(root: Path, ids: list[str], captions: dict, size: int, padding: float, *,
                card_background: str | None = None, card_zoom: float = 1.0) -> None:
    if not isinstance(captions, dict) or set(captions) != set(ids):
        raise ValueError(f"captions.yaml 必须包含这些字符串编号：{', '.join(ids)}")
    columns = 1 if len(ids) == 1 else 2 if len(ids) <= 4 else 4
    rows = (len(ids) + columns - 1) // columns
    tile = min(size, 512, 8192 // rows)
    preview = Image.new("RGB", (tile * columns, tile * rows), "#e2e6ed")
    # 配字或图片处理失败时保留上一版成品。
    with TemporaryDirectory(dir=root) as scratch:
        staging = Path(scratch)
        with ZipFile(staging / "stickers.zip", "w", ZIP_DEFLATED) as archive:
            for index, key in enumerate(ids):
                subject = load_image(root / f"raw/{key}.png", png=True)
                label = caption_layer(captions[key], size)
                for folder, caption in (("transparent", None), ("with_text", label)):
                    bg = card_background if caption is not None else None
                    zoom = card_zoom if caption is not None else 1.0
                    sticker = render(subject, size, padding, caption,
                                     card_background=bg, card_zoom=zoom)
                    path = staging / f"output/{folder}/{key}.png"
                    path.parent.mkdir(parents=True, exist_ok=True)
                    sticker.save(path)
                    archive.write(path, f"{folder}/{key}.png")
                if card_background is not None and tile >= 64:
                    pad = max(4, tile // 48)
                    sticker.thumbnail((tile - 2 * pad, tile - 2 * pad), Image.Resampling.LANCZOS)
                    preview.paste(
                        sticker,
                        (index % columns * tile + (tile - sticker.width) // 2,
                         index // columns * tile + (tile - sticker.height) // 2),
                        sticker,
                    )
                else:
                    sticker.thumbnail((tile, tile), Image.Resampling.LANCZOS)
                    preview.paste(sticker, (index % columns * tile, index // columns * tile), sticker)
        preview.save(staging / "preview.png")
        for check in (root / "preview.png", root / "stickers.zip", root / "output",
                      root / "output/transparent", root / "output/with_text"):
            if check.is_symlink():
                raise ValueError(f"{check.name} 不能是符号链接")
        for path in staging.rglob("*"):
            if path.is_file():
                target = root / path.relative_to(staging)
                if target.is_symlink():
                    raise ValueError(f"{target.name} 不能是符号链接")
                target.parent.mkdir(parents=True, exist_ok=True)
                path.replace(target)
