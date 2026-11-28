#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
图文笔记排版 · 把逐页 OCR 结果整理成可读 Markdown

与 typeset.py 的分工：typeset.py 处理「视频逐字稿」（时间戳 + 章节），
本脚本处理「图文笔记」（页码 + 卡片内容），两者输入产物不同，不合并。

产物：
  图文笔记_排版.md   元数据头 + 作者文案 + 逐页卡片内容（含图片引用）

用法：
  python typeset_note.py <out_dir> [--images-dir <dir>] [--no-images]
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

# 页脚页码（01/05）与页眉英文标签（WORKFLOW 02/05）都不是正文内容
PAGE_NO_RE = re.compile(r"^\s*\d{1,2}\s*/\s*\d{1,2}\s*$")
PAGE_HEAD_RE = re.compile(r"^\s*[A-Z][A-Z0-9 ·&_\-]{2,30}\s+\d{1,2}\s*/\s*\d{1,2}\s*$")


def fmt_num(n) -> str:
    try:
        v = int(n)
    except (TypeError, ValueError):
        return "0"
    if v >= 10000:
        return f"{v / 10000:.1f}万".replace(".0万", "万")
    return str(v)


def fmt_time(ts) -> str:
    if not ts:
        return ""
    from datetime import datetime, timedelta, timezone
    try:
        return datetime.fromtimestamp(int(ts), tz=timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
    except (OSError, ValueError, OverflowError):
        return ""


def clean_lines(lines: list[dict]) -> list[str]:
    out = []
    for ln in lines:
        text = str(ln.get("text") or "").strip()
        if not text or PAGE_NO_RE.match(text) or PAGE_HEAD_RE.match(text):
            continue
        out.append(text)
    return out


def _pos_label(box, size) -> str:
    """拼贴格子的位置标签（左上/右上/左下/右下），横跨整行的标「横跨整行」。"""
    try:
        x1, y1, x2, y2 = [float(v) for v in box]
        W, H = size
    except (TypeError, ValueError):
        return ""
    if (x2 - x1) >= W * 0.8:
        return "横跨整行"
    lr = "左" if (x1 + x2) / 2 < W / 2 else "右"
    tb = "上" if (y1 + y2) / 2 < H / 2 else "下"
    return f"{lr}{tb}"


def _render_lines(lines: list[dict]) -> list[str]:
    texts = clean_lines(lines)
    if not texts:
        return ["> （本格只有页眉/页码类内容，已略过。）", ""]
    return [f"- {t}" for t in texts] + [""]


def build_page_block(page: dict, images_dir_rel: str, include_images: bool) -> str:
    rel = str(page.get("file") or f"images/{page.get('page'):02d}.jpg")
    name = Path(rel).name
    parts = [f"## 第 {page.get('page')} 页", ""]
    if include_images:
        parts += [f"![第 {page.get('page')} 页]({images_dir_rel}/{name})", ""]

    blocks = page.get("blocks") or []
    if blocks:
        size = (page.get("collage") or {}).get("size") or [0, 0]
        n = len(blocks)
        parts += [f"> 本页为拼贴图，已按 {n} 格拆开识别（从左到右、从上到下）。", ""]
        for b in blocks:
            label = _pos_label(b.get("box"), size)
            head = f"### ▸ 拼贴 {b.get('i')}/{n}" + (f"（{label}）" if label else "")
            parts += [head, ""] + _render_lines(b.get("lines") or [])
        return "\n".join(parts)

    texts = clean_lines(page.get("lines") or [])
    if not texts:
        raw = str(page.get("text") or "").strip()
        texts = [raw] if raw else []
    if not texts:
        parts += ["> ⚠️ 本页未识别到文字（可能是纯图或低对比度）。", ""]
    else:
        parts += [f"- {t}" for t in texts] + [""]
    return "\n".join(parts)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("out_dir")
    ap.add_argument("--images-dir", default=None, help="默认 <out_dir>/images")
    ap.add_argument("--no-images", action="store_true", help="不插入图片引用")
    args = ap.parse_args()

    out_dir = Path(args.out_dir).resolve()
    pages_path = out_dir / "note_pages.jsonl"
    if not pages_path.exists():
        print(json.dumps({
            "ok": False,
            "error": f"未找到 {pages_path}。请先运行 ocr_note_images.py 对图片做逐页 OCR。",
        }, ensure_ascii=False))
        return 1

    pages = [json.loads(line) for line in pages_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if not pages:
        print(json.dumps({"ok": False, "error": "note_pages.jsonl 内容为空"}, ensure_ascii=False))
        return 1

    meta = {}
    meta_path = out_dir / "meta.json"
    if meta_path.exists():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            meta = {}

    images_dir_rel = args.images_dir or "images"
    title = str(meta.get("title") or "").strip() or f"图文笔记 {meta.get('awemeId', '')}".strip()
    if len(title) > 80:
        title = title[:80].rstrip() + "…"

    stats = meta.get("stats") or {}
    stat_line = " · ".join([
        f"赞 {fmt_num(stats.get('digg'))}",
        f"评 {fmt_num(stats.get('comment'))}",
        f"藏 {fmt_num(stats.get('collect'))}",
        f"转 {fmt_num(stats.get('share'))}",
    ])
    meta_bits = []
    if meta.get("author"):
        meta_bits.append(f"作者：{meta['author']}")
    if fmt_time(meta.get("createTime")):
        meta_bits.append(f"发布：{fmt_time(meta.get('createTime'))}")
    meta_bits.append(stat_line)
    meta_bits.append(f"{len(pages)} 页图文")
    if meta.get("awemeId"):
        meta_bits.append(f"原链接：https://www.douyin.com/note/{meta['awemeId']}")

    md = [f"# {title}", "", f"> {' ｜ '.join(meta_bits)}", ""]

    desc = str(meta.get("description") or "").strip()
    if desc and len(desc) > len(title) + 10:
        md += ["## 作者文案", ""]
        for para in [p.strip() for p in desc.split("\n") if p.strip()]:
            md += [para, ""]
        md += ["---", ""]

    total_chars = 0
    for page in pages:
        md.append(build_page_block(page, images_dir_rel, not args.no_images))
        total_chars += int(page.get("chars") or 0)

    target = out_dir / "图文笔记_排版.md"
    target.write_text("\n".join(md).rstrip() + "\n", encoding="utf-8")

    print(json.dumps({
        "ok": True,
        "pages": len(pages),
        "chars": total_chars,
        "outPath": str(target),
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
