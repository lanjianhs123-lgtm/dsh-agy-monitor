#!/usr/bin/env python3
"""生成协作监控台专属多尺寸高清图标（app_icon.ico + favicon.svg）。"""

from __future__ import annotations

from pathlib import Path
from PIL import Image, ImageDraw

BASE_DIR = Path(__file__).resolve().parent
ICO_PATH = BASE_DIR / "app_icon.ico"
SVG_PATH = BASE_DIR / "favicon.svg"

SVG_CONTENT = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" width="64" height="64">
  <rect x="2" y="2" width="60" height="60" rx="15" fill="#0E1522" stroke="#222F45" stroke-width="2"/>
  <path d="M 32 14 A 18 18 0 0 1 49.1 26.4" fill="none" stroke="#60A5FA" stroke-width="5.2" stroke-linecap="round"/>
  <path d="M 48.2 39.8 A 18 18 0 1 1 25.8 15.1" fill="none" stroke="#22C55E" stroke-width="5.2" stroke-linecap="round"/>
  <circle cx="32" cy="32" r="5.5" fill="#34D399"/>
  <circle cx="32" cy="32" r="10.2" fill="none" stroke="#34D399" stroke-opacity="0.28" stroke-width="2"/>
</svg>
"""


def render_icon(size: int = 1024) -> Image.Image:
    """在 4x 超采样画布上绘制抗锯齿深曜石双弧仪表图标。"""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    pad = int(size * 0.04)
    radius = int(size * 0.23)
    # 圆角底板
    draw.rounded_rectangle(
        [pad, pad, size - pad, size - pad],
        radius=radius,
        fill=(14, 21, 37, 255),
        outline=(36, 48, 71, 255),
        width=max(2, int(size * 0.025)),
    )

    # 双弧外环（DSH 青蓝 + AGY 紫罗兰）
    arc_margin = int(size * 0.21)
    arc_box = [arc_margin, arc_margin, size - arc_margin, size - arc_margin]
    arc_width = max(4, int(size * 0.088))

    def draw_round_arc(start_deg: float, end_deg: float, color: tuple[int, int, int, int]) -> None:
        import math
        draw.arc(arc_box, start=start_deg, end=end_deg, fill=color, width=arc_width)
        cx = cy = size / 2
        r = (size / 2) - arc_margin - arc_width / 2
        cap_r = arc_width / 2 - 1
        for deg in (start_deg, end_deg):
            rad = math.radians(deg)
            x = cx + r * math.cos(rad)
            y = cy + r * math.sin(rad)
            draw.ellipse([x - cap_r, y - cap_r, x + cap_r, y + cap_r], fill=color)

    # 翡翠绿主弧（Antigravity 主力承接）
    draw_round_arc(34, 252, (34, 197, 94, 255))
    # 冷钢蓝副弧（DSH 轻量调度）
    draw_round_arc(278, 344, (96, 165, 250, 255))

    # 中心翡翠绿健康指示点与柔和外环
    cx = cy = size / 2
    ring_r = size * 0.165
    draw.ellipse(
        [cx - ring_r, cy - ring_r, cx + ring_r, cy + ring_r],
        fill=(34, 197, 94, 42),
        outline=(34, 197, 94, 96),
        width=max(2, int(size * 0.022)),
    )
    dot_r = size * 0.092
    draw.ellipse(
        [cx - dot_r, cy - dot_r, cx + dot_r, cy + dot_r],
        fill=(34, 197, 94, 255),
    )

    return img


def main() -> None:
    SVG_PATH.write_text(SVG_CONTENT, encoding="utf-8", newline="\n")
    master = render_icon(1024)
    sizes = [16, 24, 32, 48, 64, 128, 256]
    frames = [master.resize((s, s), Image.Resampling.LANCZOS) for s in sizes]
    frames[-1].save(
        ICO_PATH,
        format="ICO",
        sizes=[(s, s) for s in sizes],
        append_images=frames[:-1],
    )
    print(f"Generated {ICO_PATH} ({ICO_PATH.stat().st_size} bytes)")
    print(f"Generated {SVG_PATH} ({SVG_PATH.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
