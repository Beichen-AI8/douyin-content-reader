#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
OCR 信源 B · 烧录字幕还原

产物：
  ocr_lines.jsonl   每行 {"t": 秒, "text": 字幕, "score": 置信度} —— 融合层按时间片对齐用
  transcript_ocr.txt 纯文本（便于直接阅读）
stdout 只输出摘要 JSON，不灌全文（低 token 契约）。

用法：
  python ocr_transcript.py <video> <out_dir> [--interval 3.0] [--score 0.5]
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

try:
    from rapidocr_onnxruntime import RapidOCR
except ImportError:
    RapidOCR = None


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


def extract_frames(video: str, interval: float, tmp_dir: Path) -> list[tuple[float, Path]]:
    """按固定间隔抽帧；返回 (时间戳, 路径)，时间戳供后续对齐。"""
    pattern = tmp_dir / "frame_%06d.png"
    p = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", video,
         "-vf", f"fps=1/{interval}", "-q:v", "2", str(pattern)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=600,
    )
    if p.returncode != 0:
        raise RuntimeError(f"抽帧失败：{(p.stderr or '')[-300:]}")
    files = sorted(tmp_dir.glob("frame_*.png"))
    # frame_%06d 从 1 开始；第 i 张（0-based）对应 i*interval 秒
    return [(i * interval, fp) for i, fp in enumerate(files)]


def ocr_frame(engine, fp: Path, score_threshold: float) -> tuple[str, float]:
    import numpy as np
    from PIL import Image
    img = np.array(Image.open(fp).convert("RGB"))
    h = img.shape[0]
    # 字幕烧录在画面底部；只裁下方 30%，提速并减少无关文字干扰
    sub = img[int(h * 0.70):, :]
    try:
        res = engine(sub)
    except Exception:
        return "", 0.0
    if not res or not res[0]:
        return "", 0.0
    parts, scores = [], []
    for item in res[0]:
        txt, score = item[1], item[2]
        try:
            s = float(score)  # rapidocr 返回字符串，不是 float
        except (TypeError, ValueError):
            s = 0.0
        if s >= score_threshold and str(txt).strip():
            parts.append(str(txt).strip())
            scores.append(s)
    return " ".join(parts).strip(), (min(scores) if scores else 0.0)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("video")
    ap.add_argument("out_dir")
    ap.add_argument("--interval", type=float, default=3.0)
    ap.add_argument("--score", type=float, default=0.5)
    args = ap.parse_args()

    video = Path(args.video).resolve()
    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    if not video.exists():
        print(json.dumps({"ok": False, "error": f"视频不存在: {video}"}, ensure_ascii=False))
        return 1
    if RapidOCR is None:
        print(json.dumps({"ok": False, "error": _missing_hint()}, ensure_ascii=False))
        return 1
    if not shutil.which("ffmpeg"):
        print(json.dumps({"ok": False, "error": "系统未找到 ffmpeg"}, ensure_ascii=False))
        return 1
    if args.interval <= 0:
        print(json.dumps({"ok": False, "error": "--interval 必须 > 0"}, ensure_ascii=False))
        return 1

    try:
        engine = RapidOCR()
        with tempfile.TemporaryDirectory(prefix="dy-ocr-") as td:
            tmp = Path(td)
            frames = extract_frames(str(video), args.interval, tmp)
            if not frames:
                raise RuntimeError("未抽出任何帧（视频可能损坏或无画面）")
            lines, prev = [], ""
            for t, fp in frames:
                text, score = ocr_frame(engine, fp, args.score)
                # 连续重复字幕只保留首次出现，但时间戳保留真实值
                if text and text != prev:
                    lines.append({"t": round(t, 2), "text": text, "score": round(score, 3)})
                    prev = text
                elif not text:
                    prev = ""
    except Exception as e:  # noqa: BLE001 - 顶层统一 JSON 错误契约
        print(json.dumps({"ok": False, "error": f"OCR 失败: {e}"}, ensure_ascii=False))
        return 1

    jsonl = out_dir / "ocr_lines.jsonl"
    jsonl.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in lines) + "\n", encoding="utf-8",
    )
    plain = out_dir / "transcript_ocr.txt"
    plain.write_text("\n".join(r["text"] for r in lines) + "\n", encoding="utf-8")

    chars = sum(len(r["text"]) for r in lines)
    print(json.dumps({
        "ok": True, "frames": len(frames), "lines": len(lines), "chars": chars,
        "interval": args.interval,
        "jsonlPath": str(jsonl), "transcriptPath": str(plain),
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
