#!/usr/bin/env python3
"""生成播放器的默认占位封面（1920x1080，16:9）。

设计说明：
  - 与播放器/面板一致的深色科技风底色，中心一个"待播"图标
  - 加轻微网格纹理和径向光晕，避免大片纯色的廉价感
  - 尺寸固定 1920x1080，和播放器容器的 16:9 一致，不会变形
"""

import os

from PIL import Image, ImageDraw, ImageFont, ImageFilter

W, H = 1920, 1080
BG_TOP = (16, 20, 30)
BG_BOTTOM = (10, 13, 20)
ACCENT = (233, 84, 32)          # Ubuntu 橙
ACCENT_DIM = (120, 44, 18)
FG = (160, 176, 198)
FG_DIM = (92, 106, 128)
FG_FAINT = (60, 71, 88)

FONT_CANDIDATES = [
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
]


def find_font(size):
    for path in FONT_CANDIDATES:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                continue
    return ImageFont.load_default()


def centered_text(d, text, font, y, fill, width=W):
    bbox = d.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    d.text(((width - tw) / 2, y), text, font=font, fill=fill)


def main(out_path):
    img = Image.new("RGB", (W, H), BG_BOTTOM)
    d = ImageDraw.Draw(img)

    # --- 垂直渐变背景 ---
    for y in range(H):
        t = y / (H - 1)
        r = int(BG_TOP[0] + (BG_BOTTOM[0] - BG_TOP[0]) * t)
        g = int(BG_TOP[1] + (BG_BOTTOM[1] - BG_TOP[1]) * t)
        b = int(BG_TOP[2] + (BG_BOTTOM[2] - BG_TOP[2]) * t)
        d.line([(0, y), (W, y)], fill=(r, g, b))

    # --- 淡网格纹理 ---
    grid = Image.new("RGB", (W, H), (0, 0, 0))
    gd = ImageDraw.Draw(grid)
    step = 64
    for x in range(0, W, step):
        gd.line([(x, 0), (x, H)], fill=(26, 32, 45))
    for y in range(0, H, step):
        gd.line([(0, y), (W, y)], fill=(26, 32, 45))
    img = Image.blend(img, grid, 0.35)
    d = ImageDraw.Draw(img)

    # --- 中心径向光晕（单独一层做模糊） ---
    glow = Image.new("RGB", (W, H), (0, 0, 0))
    gdr = ImageDraw.Draw(glow)
    cx, cy = W // 2, H // 2 - 40
    for radius, color in ((420, (18, 24, 36)), (280, (26, 34, 50)), (150, (34, 44, 64))):
        gdr.ellipse([cx - radius, cy - radius, cx + radius, cy + radius], fill=color)
    glow = glow.filter(ImageFilter.GaussianBlur(90))
    img = Image.blend(img, Image.blend(img, glow, 0.9), 0.75)
    d = ImageDraw.Draw(img)

    # --- 中央"待播"图标：圆环 + 摄像头轮廓 ---
    ring_r = 118
    d.ellipse([cx - ring_r, cy - ring_r, cx + ring_r, cy + ring_r],
              outline=ACCENT_DIM, width=6)
    d.ellipse([cx - ring_r + 14, cy - ring_r + 14, cx + ring_r - 14, cy + ring_r - 14],
              outline=(46, 56, 74), width=2)

    # 摄像机机身
    body_w, body_h = 116, 78
    bx0, by0 = cx - body_w // 2 - 12, cy - body_h // 2
    d.rounded_rectangle([bx0, by0, bx0 + body_w, by0 + body_h], radius=10,
                        outline=FG_DIM, width=5)
    # 镜头
    lens_r = 22
    lx, ly = bx0 + body_w // 2, by0 + body_h // 2
    d.ellipse([lx - lens_r, ly - lens_r, lx + lens_r, ly + lens_r],
              outline=FG_DIM, width=5)
    # 镜头旁边的取景器小三角
    d.polygon([(bx0 + body_w - 4, ly - 16), (bx0 + body_w + 34, ly - 28),
               (bx0 + body_w + 34, ly + 28), (bx0 + body_w - 4, ly + 16)],
              outline=FG_DIM, width=4)

    # --- 主标题 ---
    title_font = find_font(84)
    centered_text(d, "直播尚未开始", title_font, cy + 196, FG)

    # 标题下的橙色短线
    d.rectangle([cx - 46, cy + 316, cx + 46, cy + 321], fill=ACCENT)

    # --- 副标题 ---
    sub_font = find_font(36)
    centered_text(d, "画面开启后将自动播放，请稍候", sub_font, cy + 356, FG_DIM)

    # --- 底部状态条 ---
    d.rectangle([0, H - 4, W, H], fill=(26, 32, 45))
    tip_font = find_font(28)
    centered_text(d, "本页面每 3 秒自动检测一次直播状态", tip_font, H - 92, FG_FAINT)

    # --- 四角装饰（取景框感） ---
    m, ln = 56, 56
    for (x0, y0, dx, dy) in (
        (m, m, 1, 1), (W - m, m, -1, 1), (m, H - m, 1, -1), (W - m, H - m, -1, -1)
    ):
        d.line([(x0, y0), (x0 + dx * ln, y0)], fill=(38, 47, 63), width=4)
        d.line([(x0, y0), (x0, y0 + dy * ln)], fill=(38, 47, 63), width=4)

    img.save(out_path, "JPEG", quality=90, optimize=True)
    print("已生成:", out_path, os.path.getsize(out_path), "字节")


if __name__ == "__main__":
    import sys
    target = sys.argv[1] if len(sys.argv) > 1 else "/opt/live/web/players/poster-default.jpg"
    main(target)
