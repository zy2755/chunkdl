# -*- coding: utf-8 -*-
"""
make_ext_assets.py —— 给浏览器扩展做两件一次性的事：

1. 往 manifest.json 里塞一个固定的 "key"。
   为什么要塞：扩展 ID 由这个公钥算出来（SHA-256 前 16 字节），跟它被解压到哪个
   目录无关。这样宿主清单里的 allowed_origins 就能提前写死，不用等你加载完扩展
   再回头改配置 —— 也就不用「先装扩展、再去注册宿主」这种别扭顺序。

2. 生成 16/32/48/128 四个 PNG 图标。
   纯 zlib + struct 手写 PNG，不装 pillow。先按 4 倍分辨率画，再 4×4 平均降采样，
   小尺寸下的圆角和箭头才不会糊成一团。

    python make_ext_assets.py
"""

from __future__ import annotations

import base64
import json
import struct
import zlib
from pathlib import Path

EXT = Path(__file__).resolve().parent.parent / "extension"
ACCENT = (0x2F, 0x6F, 0xEB)          # #2F6FEB
WHITE = (0xFF, 0xFF, 0xFF)


# ---------------------------------------------------------------------------
# 画图（和桌面图标的形状保持一致）
# ---------------------------------------------------------------------------

def rounded_rect_alpha(x: float, y: float, size: float, radius: float, inset: float) -> float:
    x0, y0 = inset, inset
    x1, y1 = size - inset, size - inset
    if x < x0 or x > x1 or y < y0 or y > y1:
        return 0.0
    cx = min(max(x, x0 + radius), x1 - radius)
    cy = min(max(y, y0 + radius), y1 - radius)
    d = ((x - cx) ** 2 + (y - cy) ** 2) ** 0.5
    if d <= radius:
        return 1.0
    return max(0.0, min(1.0, radius - d + 0.5))


def arrow_hit(x: float, y: float, s: float) -> bool:
    cx = s / 2
    shaft_w = s * 0.115
    if abs(x - cx) <= shaft_w and s * 0.20 <= y <= s * 0.47:
        return True
    if s * 0.43 <= y <= s * 0.70:
        t = (y - s * 0.43) / (s * 0.27)
        if abs(x - cx) <= s * 0.20 * (1 - t):
            return True
    if s * 0.76 <= y <= s * 0.83 and abs(x - cx) <= s * 0.21:
        return True
    return False


def render_rgba(size: int) -> list[bytearray]:
    """返回自上而下的 RGBA 行（未预乘）。"""
    inset = size * 0.045
    radius = size * 0.26
    rows: list[bytearray] = []
    for py in range(size):
        row = bytearray()
        for px in range(size):
            x, y = px + 0.5, py + 0.5
            a_bg = rounded_rect_alpha(x, y, size, radius, inset)
            if a_bg <= 0:
                row += b"\x00\x00\x00\x00"
                continue
            r, g, b = ACCENT
            if arrow_hit(x, y, size):
                r, g, b = WHITE
            row += bytes((r, g, b, int(255 * a_bg)))
        rows.append(row)
    return rows


def downsample(rows: list[bytearray], src: int, factor: int) -> list[bytearray]:
    """4×4 平均降采样，边缘自然带抗锯齿。"""
    dst = src // factor
    out: list[bytearray] = []
    for y in range(dst):
        row = bytearray()
        for x in range(dst):
            acc = [0, 0, 0, 0]
            for dy in range(factor):
                line = rows[y * factor + dy]
                base = (x * factor) * 4
                for dx in range(factor):
                    o = base + dx * 4
                    acc[0] += line[o]
                    acc[1] += line[o + 1]
                    acc[2] += line[o + 2]
                    acc[3] += line[o + 3]
            n = factor * factor
            row += bytes((acc[0] // n, acc[1] // n, acc[2] // n, acc[3] // n))
        out.append(row)
    return out


# ---------------------------------------------------------------------------
# PNG 编码
# ---------------------------------------------------------------------------

def _chunk(tag: bytes, data: bytes) -> bytes:
    return (struct.pack(">I", len(data)) + tag + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))


def png_bytes(rows: list[bytearray], size: int) -> bytes:
    raw = b"".join(b"\x00" + bytes(r) for r in rows)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
        + _chunk(b"IDAT", zlib.compress(raw, 9))
        + _chunk(b"IEND", b"")
    )


def make_icons() -> None:
    out = EXT / "icons"
    out.mkdir(parents=True, exist_ok=True)
    cache: dict[int, list[bytearray]] = {}
    for size in (16, 32, 48, 128):
        big = size * 4
        if big not in cache:
            cache[big] = render_rgba(big)
        rows = downsample(cache[big], big, 4)
        path = out / f"icon{size}.png"
        path.write_bytes(png_bytes(rows, size))
        print(f"  {path.name}: {path.stat().st_size} bytes")


# ---------------------------------------------------------------------------
# 固定 key
# ---------------------------------------------------------------------------

def ensure_key() -> str:
    path = EXT / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if manifest.get("key"):
        key = manifest["key"]
        print("  key 已存在，跳过生成")
    else:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa

        private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        der = private.public_key().public_bytes(
            encoding=serialization.Encoding.DER,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        key = base64.b64encode(der).decode("ascii")
        # 只留公钥：Chrome 只需要它来算扩展 ID，私钥完全用不上
        manifest["key"] = key
        path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8")
        print(f"  已写入 key（{len(key)} 字符）")

    import hashlib
    digest = hashlib.sha256(base64.b64decode(key)).hexdigest()[:32]
    ext_id = "".join(chr(ord("a") + int(c, 16)) for c in digest)
    print(f"  扩展 ID: {ext_id}")
    return ext_id


def main() -> None:
    print("[1/2] 图标")
    make_icons()
    print("[2/2] 扩展 key")
    ensure_key()


if __name__ == "__main__":
    main()
