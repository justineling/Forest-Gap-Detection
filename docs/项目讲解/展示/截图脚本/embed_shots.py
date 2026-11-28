"""把截图压成 JPEG、存进 docs/项目讲解/展示/图片/，再以 base64 内联进产品手册。

为什么内联：本项目文档红线是"单文件自包含、零 <img>"（scripts/check_docs.py），
所以截图放在内联 SVG 的 <image href="data:image/jpeg;base64,…"> 里：离线双击能看，也不触发 <img> 检查。

完整流程（仓库根目录）：
  1. 启动瓦片服务与前端（见 capture-manual-screenshots.mjs 顶部）；
  2. 导出一份真实交付包到 tmp/practice/export/（截"一页报告"和"手机外业导航"要用）：
       在桌面端导出对话框里把输出目录设为 tmp/practice/export，或调用瓦片服务 POST /export-async；
  3. node docs/项目讲解/展示/截图脚本/capture-manual-screenshots.mjs
  4. .venv/Scripts/python.exe docs/项目讲解/展示/截图脚本/embed_shots.py

页面里这样占位（href 留空或是旧图都行，脚本按 data-shot 原地替换）：
  <svg viewBox="0 0 1440 900" role="img" aria-label="…"><image data-shot="01-工作区全景" width="1440" height="900" href=""/></svg>
"""
from __future__ import annotations

import base64
import io
import re
import sys
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parents[4]
SRC = ROOT / "tmp" / "manual-shots"
DST = ROOT / "docs" / "项目讲解" / "展示" / "图片"
PAGES = [ROOT / "docs" / "项目讲解" / "展示" / "产品手册.html"]

# 每张图的处理：最大宽度（像素）、裁掉底部只保留前多少像素高（None = 不裁）、JPEG 质量
RULES = {
    "01-工作区全景": (1440, None, 80),
    "02-放大看空地": (1440, None, 82),
    "03-导出交付包": (1440, None, 80),
    "04-使用帮助": (1440, None, 80),
    "05-一页汇总报告": (1240, 1120, 80),
    "06-手机外业导航": (780, 1400, 80),
}


def main() -> int:
    DST.mkdir(parents=True, exist_ok=True)
    uris: dict[str, tuple[str, int, int]] = {}
    for name, (max_w, crop_h, q) in RULES.items():
        src = SRC / f"{name}.png"
        if not src.exists():
            print(f"✗ 缺截图 {src}（先运行 capture-manual-screenshots.mjs）")
            return 1
        im = Image.open(src).convert("RGB")
        if crop_h and im.height > crop_h:
            im = im.crop((0, 0, im.width, crop_h))
        if im.width > max_w:
            im = im.resize((max_w, round(im.height * max_w / im.width)), Image.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=q, optimize=True, progressive=True)
        data = buf.getvalue()
        (DST / f"{name}.jpg").write_bytes(data)
        uris[name] = ("data:image/jpeg;base64," + base64.b64encode(data).decode("ascii"), im.width, im.height)
        print(f"✓ {name}.jpg  {im.width}×{im.height}  {len(data) / 1024:.0f} KB")

    pat = re.compile(r'<image data-shot="([^"]+)" width="\d+" height="\d+" href="[^"]*"\s*/>')
    for page in PAGES:
        if not page.exists():
            print(f"（跳过：{page} 还不存在）")
            continue
        html = page.read_text(encoding="utf-8")
        missing: list[str] = []

        def sub(m: re.Match) -> str:
            name = m.group(1)
            if name not in uris:
                missing.append(name)
                return m.group(0)
            uri, w, h = uris[name]
            return f'<image data-shot="{name}" width="{w}" height="{h}" href="{uri}"/>'

        html2 = pat.sub(sub, html)
        # viewBox 跟随实际尺寸（裁剪或缩放后可能变化）
        for name, (_u, w, h) in uris.items():
            html2 = re.sub(r'viewBox="0 0 \d+ \d+"(\s+role="img"[^>]*>\s*<image data-shot="' + re.escape(name) + '")',
                           f'viewBox="0 0 {w} {h}"\\1', html2)
        page.write_text(html2, encoding="utf-8")
        print(f"已内联到 {page.relative_to(ROOT)}（{page.stat().st_size / 1024:.0f} KB）" +
              (f"；页面里有未知的 data-shot：{missing}" if missing else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
