# -*- coding: utf-8 -*-
"""
make_icon.py —— 手写一个 .ico（不依赖 pillow）。

ICO 里每一帧就是「一个 40 字节的 BITMAPINFOHEADER + 倒序的 BGRA 像素」，
所以用 struct 直接拼就行。画一个圆角方块 + 白色下箭头。

    python make_icon.py
"""

import struct
from pathlib import Path

ACCENT = (0xEB, 0x6F, 0x2F)      # 注意：这里写成 BGR 顺序 → 实际是 #2F6FEB
WHITE = (0xFF, 0xFF, 0xFF)


def rounded_rect_alpha(x, y, size, radius, inset):
    """点在圆角矩形内 → 1，否则 0（用距离场算，带 1px 抗锯齿）。"""
    x0, y0 = inset, inset
    x1, y1 = size - inset, size - inset
    cx = min(max(x, x0 + radius), x1 - radius)
    cy = min(max(y, y0 + radius), y1 - radius)
    dx, dy = x - cx, y - cy
    d = (dx * dx + dy * dy) ** 0.5
    if x < x0 or x > x1 or y < y0 or y > y1:
        return 0.0
    return max(0.0, min(1.0, radius - d + 0.5)) if d > radius else 1.0


def arrow(x, y, size):
    """白色下箭头（含底部横条）。返回 0..1 的覆盖度，边缘做 1px 抗锯齿。"""
    s = size
    cx = s / 2
    # 竖杆
    shaft_w = s * 0.115
    shaft_top = s * 0.20
    shaft_bot = s * 0.47
    # 箭头三角
    head_top = s * 0.43
    head_bot = s * 0.70
    head_half = s * 0.20
    # 底座
    base_top = s * 0.76
    base_bot = s * 0.83
    base_half = s * 0.21

    def hit(x, y):
        # 竖杆
        if abs(x - cx) <= shaft_w and shaft_top <= y <= shaft_bot:
            return True
        # 三角：随 y 增大而变窄
        if head_top <= y <= head_bot:
            t = (y - head_top) / (head_bot - head_top)
            if abs(x - cx) <= head_half * (1 - t):
                return True
        # 底座
        if base_top <= y <= base_bot and abs(x - cx) <= base_half:
            return True
        return False

    # 中心命中 → 实心；只有周边命中 → 边缘半透明（1px 抗锯齿）
    for ddx, ddy in ((0, 0), (-1, 0), (1, 0), (0, -1), (0, 1),
                     (-1, -1), (1, -1), (-1, 1), (1, 1)):
        if hit(x + ddx, y + ddy):
            return 1.0 if (ddx == 0 and ddy == 0) else 0.45
    return 0.0


def render(size):
    """返回 BGRA 像素（自上而下的行，稍后翻转）。"""
    inset = size * 0.045
    radius = size * 0.26
    rows = []
    for y in range(size):
        row = []
        for x in range(size):
            px_x, px_y = x + 0.5, y + 0.5
            a_bg = rounded_rect_alpha(px_x, px_y, size, radius, inset)
            if a_bg <= 0:
                row.append((0, 0, 0, 0))
                continue
            a_fg = arrow(px_x, px_y, size)
            b, g, r = ACCENT
            if a_fg > 0:
                r = int(r * (1 - a_fg) + WHITE[2] * a_fg)
                g = int(g * (1 - a_fg) + WHITE[1] * a_fg)
                b = int(b * (1 - a_fg) + WHITE[0] * a_fg)
            row.append((b, g, r, int(255 * a_bg)))
        rows.append(row)
    return rows


def bmp_payload(rows, size):
    header = struct.pack(
        "<IiiHHIIiiII",
        40, size, size * 2, 1, 32, 0, size * size * 4, 0, 0, 0, 0,
    )
    body = bytearray()
    for y in range(size - 1, -1, -1):            # BMP 是自下而上
        for (b, g, r, a) in rows[y]:
            body += bytes((b, g, r, a))
    mask_row = ((size + 31) // 32) * 4           # 1bpp 掩码，按 4 字节对齐
    return header + bytes(body) + b"\x00" * (mask_row * size)


def main():
    sizes = [16, 32, 48, 64, 128, 256]
    images = [(s, bmp_payload(render(s), s)) for s in sizes]

    offset = 6 + 16 * len(images)
    out = bytearray(struct.pack("<HHH", 0, 1, len(images)))
    for size, data in images:
        out += struct.pack(
            "<BBBBHHII",
            0 if size >= 256 else size, 0 if size >= 256 else size,
            0, 0, 1, 32, len(data), offset,
        )
        offset += len(data)
    for _size, data in images:
        out += data

    path = Path(__file__).resolve().parent / "app.ico"
    path.write_bytes(bytes(out))
    print(f"wrote {path} ({len(out)} bytes, {len(images)} 个尺寸)")


if __name__ == "__main__":
    main()
