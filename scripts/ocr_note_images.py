#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
图文笔记 OCR · 逐页还原图片里的文字

与 ocr_transcript.py 的区别：视频是「按时间抽帧 + 只裁底部字幕区」，
图文笔记是「每张图就是一页 + 全图识别」，且必须保留行结构才能还原排版。

产物：
  note_pages.jsonl     每页 {"page": N, "file": "images/01.webp", "lines": [...], "text": "..."}
  transcript_note.txt   纯文本，页间以 ── 第 N 页 ── 分隔

stdout 只输出摘要 JSON，不灌全文（低 token 契约）。

用法：
  python ocr_note_images.py <out_dir> [--images-dir <dir>] [--score 0.5]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

try:
    from rapidocr_onnxruntime import RapidOCR
except ImportError:
    RapidOCR = None

IMAGE_EXTS = {".webp", ".jpg", ".jpeg", ".png", ".gif", ".bmp"}


def _missing_hint() -> str:
    """区分「装错解释器」与「根本没装」，给可操作指引。"""
    rt = Path(__file__).with_name("runtime.json")
    try:
        info = json.loads(rt.read_text(encoding="utf-8")).get("ocr") or {}
    except (OSError, json.JSONDecodeError):
        info = {}
    if info.get("available") and info.get("path"):
        return (f"当前解释器没有 rapidocr_onnxruntime。本机已装好的 OCR 解释器是："
                f"{info['path']} —— 请用它运行本脚本")
    return ("未检测到 rapidocr_onnxruntime。请先安装依赖："
            "python -m pip install -r requirements-ocr.txt")


def list_pages(images_dir: Path) -> list[Path]:
    files = [p for p in images_dir.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTS]
    # 文件名 01..NN 是本 skill 的固定命名，直接按名排序即页码顺序
    return sorted(files, key=lambda p: p.name)


def group_lines(raw_items: list) -> list[dict]:
    """把 OCR 的散点结果还原成「行」：同 y 合并、按 x 排序。

    RapidOCR 返回 [[box, text, score], ...]，box 是四点坐标。图文卡片常见
    多栏排版（左标题右说明），只按返回顺序拼接会串行，必须先按 y 聚行再按 x 排。

    容差取 0.8 倍行高，且与簇内**任一**成员比较（不是只比最后一个）：
    表格类排版里单元格内换行会让同一行的几个单元格 y 各不相同
    （实测「2生成图片 / 选模板→… / 是多 Agent 并行」y=402/387/418），
    只比相邻项会导致同一表格行被拆成三行。
    """
    spans = []
    for item in raw_items:
        try:
            box, text, score = item[0], item[1], item[2]
        except (IndexError, TypeError):
            continue
        text = str(text or "").strip()
        if not text:
            continue
        ys = [float(pt[1]) for pt in box]
        xs = [float(pt[0]) for pt in box]
        try:
            s = float(score)
        except (TypeError, ValueError):
            s = 0.0
        spans.append({
            "cy": (max(ys) + min(ys)) / 2, "x": min(xs), "x2": max(xs),
            "h": max(ys) - min(ys), "text": text, "score": s,
        })
    if not spans:
        return []

    spans.sort(key=lambda r: (r["cy"], r["x"]))
    clusters: list[list[dict]] = []
    for sp in spans:
        tol = max(6.0, sp["h"] * 0.8)
        target = None
        for cluster in reversed(clusters[-3:]):  # 只需回看最近几簇，避免跨段误并
            if any(abs(sp["cy"] - r["cy"]) <= max(tol, r["h"] * 0.8) for r in cluster):
                target = cluster
                break
        if target is None:
            clusters.append([sp])
        else:
            target.append(sp)

    lines = []
    for cluster in clusters:
        cluster.sort(key=lambda r: r["x"])
        text = " ".join(r["text"] for r in cluster if r["text"]).strip()
        if not text:
            continue
        lines.append({
            "text": text,
            "y": round(sum(r["cy"] for r in cluster) / len(cluster), 1),
            "h": round(max(r["h"] for r in cluster), 1),
            "x": round(min(r["x"] for r in cluster), 1),
            "score": round(min(r["score"] for r in cluster), 3),
        })
        # 保留簇内原始坐标：多栏 / 斜置卡片靠 x 区间才能重整，
        # 只给合并后的行，下游（人或 AI）无法再分列。
        lines[-1]["spans"] = [
            {"x": round(r["x"], 1), "x2": round(r["x2"], 1),
             "y": round(r["cy"], 1), "h": round(r["h"], 1), "t": r["text"]}
            for r in cluster
        ]
    return lines


def ocr_region(engine, arr, score_threshold: float) -> tuple[list[dict], float]:
    try:
        res = engine(arr)
    except Exception:  # noqa: BLE001 - 单区域失败不该中断整批
        return [], 0.0
    if not res or not res[0]:
        return [], 0.0
    kept = [it for it in res[0] if float(it[2] or 0) >= score_threshold]
    lines = group_lines(kept)
    scores = [ln["score"] for ln in lines]
    return lines, (min(scores) if scores else 0.0)


def _pad_flat_block(arr):
    """扁长块补边：RapidOCR 的检测模型对 1080x116 这种极端长宽比会直接返回空。

    实测同一块补到 1080x238 就能识别（TEMPLATES/05/05，score 0.87），
    单纯放大 2 倍反而仍然为空——它要的是高度够，不是像素多。
    返回 (补边后的图, 上方补了多少像素)。
    """
    import numpy as np

    h, w = arr.shape[:2]
    target = int(w * 0.22)
    if h >= target:
        return arr, 0
    pad = target - h
    top = pad // 2
    edge = np.concatenate([arr[0, :], arr[-1, :], arr[:, 0], arr[:, -1]])
    fill = np.median(edge, axis=0).astype(np.uint8)
    out = np.pad(arr, ((top, pad - top), (0, 0), (0, 0)), constant_values=0)
    out[0:top, :, :] = fill
    out[top + h:, :, :] = fill
    return out, top


def _ocr_block(engine, img, box, score_threshold: float) -> list[dict]:
    """裁剪一个格子做 OCR，并把块内坐标平移回全图。"""
    x1, y1, x2, y2 = box
    sub, top = _pad_flat_block(img[y1:y2, x1:x2])
    lines, _ = ocr_region(engine, sub, score_threshold)
    for ln in lines:
        ln["x"] = round(ln["x"] + x1, 1)
        ln["y"] = round(ln["y"] - top + y1, 1)
        for sp in ln.get("spans") or []:
            sp["x"] = round(sp["x"] + x1, 1)
            sp["x2"] = round(sp["x2"] + x1, 1)
            sp["y"] = round(sp["y"] - top + y1, 1)
    return lines


def ocr_page(engine, path: Path, score_threshold: float,
             split_collage: bool = True) -> tuple[list[dict], float, dict | None, list[dict]]:
    """返回 (所有行, 最低分, 拼贴信息或 None, 分块列表)。

    拼贴图（如「四套模板效果图」）不能整图 OCR：并排的两张卡在同一 y 高度的
    文字会被 group_lines 聚成同一行，文字不丢但顺序全乱。检测到拼贴就逐个
    格子裁剪后单独识别，再按「从左到右、从上到下」拼回去。
    """
    import numpy as np
    from PIL import Image

    img = np.array(Image.open(path).convert("RGB"))

    regions = None
    if split_collage:
        try:
            from collage_split import detect_collage
            regions = detect_collage(img)
        except Exception:  # noqa: BLE001 - 切分失败就退回整图，不影响主流程
            regions = None

    if not regions:
        lines, score = ocr_region(engine, img, score_threshold)
        return lines, score, None, []

    blocks, all_lines = [], []
    for b in regions["boxes"]:
        lines = _ocr_block(engine, img, b["box"], score_threshold)
        if not lines:
            continue
        blocks.append({
            "i": len(blocks) + 1,
            "box": b["box"],
            "lines": lines,
            "text": "\n".join(ln["text"] for ln in lines),
            "chars": sum(len(ln["text"]) for ln in lines),
        })
        all_lines.extend(lines)

    if not blocks:
        return [], 0.0, None, []
    info = {
        "cols": regions["cols"],
        "size": regions["size"],
        "count": len(blocks),
        "skipped": regions["count"] - len(blocks),
    }
    scores = [ln["score"] for ln in all_lines]
    return all_lines, (min(scores) if scores else 0.0), info, blocks


def _plain_body(rec: dict) -> str:
    """纯文本正文。拼贴页按格子加分隔标记，让读的人知道这是四张卡而不是一段话。"""
    blocks = rec.get("blocks") or []
    if not blocks:
        return str(rec.get("text") or "").strip()
    n = len(blocks)
    parts = [f"［拼贴 {b['i']}/{n}］\n{b['text']}" for b in blocks if b.get("text")]
    return "\n\n".join(parts)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("out_dir")
    ap.add_argument("--images-dir", default=None, help="默认 <out_dir>/images")
    ap.add_argument("--score", type=float, default=0.5)
    ap.add_argument("--no-collage", action="store_true",
                    help="关闭拼贴图自动切分，一律整图识别（默认开启自动切分）")
    args = ap.parse_args()

    out_dir = Path(args.out_dir).resolve()
    images_dir = Path(args.images_dir).resolve() if args.images_dir else out_dir / "images"
    if not out_dir.exists():
        print(json.dumps({"ok": False, "error": f"目录不存在: {out_dir}"}, ensure_ascii=False))
        return 1
    if not images_dir.exists():
        print(json.dumps({
            "ok": False,
            "error": f"图片目录不存在: {images_dir}。图文笔记请先用 "
                     f"extract_douyin.mjs --mode l2 下载图片",
        }, ensure_ascii=False))
        return 1
    if RapidOCR is None:
        print(json.dumps({"ok": False, "error": _missing_hint()}, ensure_ascii=False))
        return 1

    pages = list_pages(images_dir)
    if not pages:
        print(json.dumps({"ok": False, "error": f"{images_dir} 下没有图片文件"}, ensure_ascii=False))
        return 1

    try:
        engine = RapidOCR()
    except Exception as e:  # noqa: BLE001 - 引擎初始化失败通常是模型缺失
        print(json.dumps({"ok": False, "error": f"OCR 引擎初始化失败: {e}"}, ensure_ascii=False))
        return 1

    records, failures = [], []
    for idx, path in enumerate(pages, start=1):
        lines, score, collage, blocks = ocr_page(
            engine, path, args.score, split_collage=not args.no_collage)
        rel = f"images/{path.name}"
        if not lines:
            failures.append(rel)
        rec = {
            "page": idx,
            "file": rel,
            "lines": lines,
            "text": "\n".join(ln["text"] for ln in lines),
            "chars": sum(len(ln["text"]) for ln in lines),
            "score": round(score, 3),
        }
        if collage:
            rec["collage"] = collage
            rec["blocks"] = blocks
        records.append(rec)
        flag = f" collage={collage['cols']}列/{collage['count']}块" if collage else ""
        print(f"[note-ocr] {idx}/{len(pages)} {path.name} lines={len(lines)}{flag}",
              file=sys.stderr, flush=True)

    jsonl = out_dir / "note_pages.jsonl"
    jsonl.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n", encoding="utf-8",
    )
    plain = out_dir / "transcript_note.txt"
    blocks = []
    for r in records:
        body = _plain_body(r)
        if body:
            blocks.append(f"── 第 {r['page']} 页 ──\n{body}")
    plain.write_text("\n\n".join(blocks) + "\n", encoding="utf-8")

    print(json.dumps({
        "ok": True,
        "pages": len(records),
        "chars": sum(r["chars"] for r in records),
        "lines": sum(len(r["lines"]) for r in records),
        "collages": [{"page": r["page"], "cols": r["collage"]["cols"],
                      "blocks": r["collage"]["count"]}
                     for r in records if r.get("collage")],
        "emptyPages": failures,
        "jsonlPath": str(jsonl),
        "transcriptPath": str(plain),
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
