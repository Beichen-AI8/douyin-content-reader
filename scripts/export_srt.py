#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从 segments.json 导出标准 SRT 字幕，便于导入剪映 / PR / 播放器。

零新依赖、零网络。只吃本地已产出的 ASR 分段（带 start/end 秒）。
**自动跟随融合判定**：若 fusion.json 的 primarySource 为 OCR（ASR 疑似方言失效、
正文已切硬字幕骨架），则默认改从 ocr_lines.jsonl 导出，避免导出乱码字幕。
可用 --asr / --ocr 显式覆盖。

用法：
  python scripts/export_srt.py <out_dir> [--out <file>] [--ocr]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def srt_time(sec: float) -> str:
    ms = max(0, int(round(sec * 1000)))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def from_segments(p: Path) -> list[tuple[float, float, str]]:
    rows = json.loads(p.read_text(encoding="utf-8")).get("segments", []) or []
    out = []
    for r in rows:
        text = str(r.get("text", "")).strip()
        if not text:
            continue
        try:
            start = float(r.get("start", 0) or 0)
            end = float(r.get("end", 0) or 0)
        except (TypeError, ValueError):
            continue
        if end <= start:
            end = start + 2.0
        out.append((start, end, text))
    return out


def from_ocr(p: Path) -> list[tuple[float, float, str]]:
    out = []
    for raw in p.read_text(encoding="utf-8").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            d = json.loads(raw)
        except json.JSONDecodeError:
            continue
        text = str(d.get("text", "")).strip()
        if not text:
            continue
        try:
            t = float(d.get("t", 0) or 0)
        except (TypeError, ValueError):
            t = 0.0
        out.append((t, t + 3.0, text))
    return sorted(out, key=lambda x: x[0])


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("out_dir")
    ap.add_argument("--out", default=None, help="输出路径；默认 <out_dir>/字幕.srt")
    ap.add_argument("--ocr", action="store_true", help="强制从 ocr_lines.jsonl 导出（画面硬字幕版）")
    ap.add_argument("--asr", action="store_true", help="强制从 segments.json 导出（忽略融合判定）")
    args = ap.parse_args()

    src = Path(args.out_dir).resolve()
    use_ocr = args.ocr
    if not args.ocr and not args.asr:
        fp = src / "fusion.json"
        if fp.exists():
            try:
                use_ocr = json.loads(fp.read_text(encoding="utf-8")).get("primarySource") == "OCR"
            except (OSError, json.JSONDecodeError):
                use_ocr = False
    source = src / ("ocr_lines.jsonl" if use_ocr else "segments.json")
    if not source.exists():
        print(json.dumps({"ok": False, "error": f"缺少 {source}"}, ensure_ascii=False))
        return 1
    try:
        cues = from_ocr(source) if use_ocr else from_segments(source)
    except (OSError, json.JSONDecodeError) as e:
        print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False))
        return 1
    if not cues:
        print(json.dumps({"ok": False, "error": "无有效字幕行"}, ensure_ascii=False))
        return 1

    blocks = []
    for i, (a, b, text) in enumerate(cues, 1):
        blocks.append(f"{i}\n{srt_time(a)} --> {srt_time(b)}\n{text}\n")
    out = Path(args.out).resolve() if args.out else src / "字幕.srt"
    out.write_text("\n".join(blocks), encoding="utf-8")
    print(json.dumps({"ok": True, "out": str(out), "cues": len(cues),
                      "source": "OCR" if use_ocr else "ASR"}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
