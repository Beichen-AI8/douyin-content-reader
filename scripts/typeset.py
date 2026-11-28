#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
通用排版引擎：把带时间戳的稿子排成可读 Markdown 成品。

自动适配两种视频：
  - meta.authority.chapters 非空 → 按章节时间戳切分，带目录 + 章节标题
  - chapters 为空                → 按时间戳段落排（无目录）

默认正文优先取「全订正稿_带时间戳.txt」（finalize_transcript.py 产物），
不存在时回退「融合稿.txt」，也可 --text 显式指定。

用法：
  python scripts/typeset.py <out_dir> [--text <file>] [--out <file>]
                            [--assign "<秒>=<章节序号>"] [--no-chapters]
--assign 可重复，用于人工微调个别段落的章节归属（默认不做任何微调）。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

TS_RE = re.compile(r"^\[(\d{2}):(\d{2})\]\s*(.*)$")


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def parse_ts(path: Path) -> list[tuple[int, str]]:
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        m = TS_RE.match(line.strip())
        if m:
            rows.append((int(m.group(1)) * 60 + int(m.group(2)), m.group(3).strip()))
    return [(s, t) for s, t in rows if t]


def stamp(sec: int) -> str:
    return f"{sec // 60:02d}:{sec % 60:02d}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("out_dir")
    ap.add_argument("--text", default=None, help="正文文件；默认优先 全订正稿_带时间戳.txt")
    ap.add_argument("--out", default=None, help="输出文件；默认 <out_dir>/干净稿_排版.md")
    ap.add_argument("--assign", action="append", default=[],
                    help="人工微调：<秒>=<章节序号，0起>，可重复")
    ap.add_argument("--no-chapters", action="store_true", help="强制按时间戳段落排，不用章节")
    args = ap.parse_args()

    src = Path(args.out_dir).resolve()
    meta_path = src / "meta.json"
    if not meta_path.exists():
        print(json.dumps({"ok": False, "error": f"缺少 {meta_path}"}, ensure_ascii=False))
        return 1
    try:
        meta = read_json(meta_path)
    except (OSError, json.JSONDecodeError) as e:
        print(json.dumps({"ok": False, "error": f"meta 解析失败: {e}"}, ensure_ascii=False))
        return 1

    if args.text:
        text_path = Path(args.text).resolve()
    else:
        prefer = src / "全订正稿_带时间戳.txt"
        text_path = prefer if prefer.exists() else src / "融合稿.txt"
    if not text_path.exists():
        print(json.dumps({"ok": False, "error": f"缺少正文 {text_path}"}, ensure_ascii=False))
        return 1
    paras = parse_ts(text_path)
    if not paras:
        print(json.dumps({"ok": False, "error": "正文无有效时间戳段落"}, ensure_ascii=False))
        return 1

    out_path = Path(args.out).resolve() if args.out else src / "干净稿_排版.md"

    stats = meta.get("stats", {}) or {}
    fusion = {}
    fp = src / "fusion.json"
    if fp.exists():
        try:
            fusion = read_json(fp)
        except (OSError, json.JSONDecodeError):
            fusion = {}
    adj_count = None
    apth = src / "adjudication.json"
    if apth.exists():
        try:
            j = read_json(apth)
            adj_count = len(j) if isinstance(j, list) else len(j.get("items") or j.get("results") or [])
        except (OSError, json.JSONDecodeError):
            pass

    chapters = [] if args.no_chapters else (meta.get("authority", {}) or {}).get("chapters", []) or []
    lines = [f"# {meta.get('title', '（无标题）')}", "",
             f"> **作者**：{meta.get('author', '—')}",
             f"> **时长**：{meta.get('durationText', '—')} ｜ **来源**：抖音（免登录提取 · L0+L2+L3）",
             f"> **互动**：👍 {stats.get('digg', '—')} ｜ 💬 {stats.get('comment', '—')} ｜ "
             f"⭐ {stats.get('collect', '—')} ｜ 🔗 {stats.get('share', '—')}"]
    quality = []
    if adj_count is not None:
        quality.append(f"T3 裁决 {adj_count} 条")
    if fusion:
        quality.append(f"已裁决 {fusion.get('resolved', '—')} ｜ 存疑 {fusion.get('doubtful', '—')}")
    finalized = (src / "回填记录.md").exists()
    if quality:
        hint = "存疑见 `存疑清单.md`"
        if finalized:
            hint += "，替换明细见 `回填记录.md`"
        lines.append("> **质量**：" + " ｜ ".join(quality) + f"（{hint}）")

    # 机器转写可信度声明（2026-11-13 真实方言样本实跑后新增，阶段 0 批判 + 审计留痕）：
    # 自动稿 ≠ 作者原话，必须让使用者一眼知道误差来源与核对入口，不能只报「已完成」。
    level = fusion.get("qualityLevel", "ok") if fusion else "ok"
    primary = fusion.get("primarySource", "ASR") if fusion else "ASR"
    lines += ["", "> **机器转写可信度声明**：本文由本地 ASR（faster-whisper `base` / CPU int8 / "
              "`language=zh`）+ 画面 OCR 三信源融合自动生成，**不是作者逐字原稿**。",
              "> ASR 常见同音字错、方言/口音硬套普通话；OCR 常见形近字错；专有名词以 "
              "`meta.json` 的接口原稿为准。引用关键数据、人名、数字前请回看原视频核对。"]
    if level != "ok" or primary != "ASR":
        lines.append(f"> ⚠ **本条质量标记：`{level}`** ｜ 正文骨架：`{primary}`。详见 `质量提示.md`、`修正记录.md`。")
        if primary == "OCR":
            lines.append("> ASR 疑似方言/口音失效，正文已改取画面硬字幕；`修正记录.md` 中的 ASR/OCR 分歧表仅作审计，未作用于正文。")
    lines += ["> 每条自动订正的依据见 `修正记录.md`（ASR→采纳→规则），存疑未裁决项见 `存疑清单.md`。",
              "", "---", ""]

    mode = "chapters" if chapters else "timeline"
    if mode == "chapters":
        desc = [str(c.get("desc", "")) for c in chapters]
        detail = [str(c.get("detail", "")) for c in chapters]
        bounds = [float(c.get("timestamp", 0)) / 1000.0 for c in chapters] + [float("inf")]
        overrides = {}
        for raw in args.assign:
            try:
                s, i = raw.split("=", 1)
                overrides[int(float(s))] = int(i)
            except ValueError:
                pass

        def chapter_of(start: int) -> int:
            for sec, idx in overrides.items():
                if abs(start - sec) < 1.0 and 0 <= idx < len(desc):
                    return idx
            if start < bounds[0]:
                return 0
            for i in range(len(desc)):
                if bounds[i] <= start < bounds[i + 1]:
                    return i
            return len(desc) - 1

        lines += ["## 目录", ""]
        for i, d in enumerate(desc, 1):
            lines.append(f"{i}. {d}")
        lines += ["", "---", ""]
        grouped = [[] for _ in desc]
        for sec, text in paras:
            grouped[chapter_of(sec)].append((sec, text))
        for i, body in enumerate(grouped):
            lines += [f"## {i + 1}. {desc[i]}"]
            if detail[i]:
                lines += ["", f"*{detail[i]}*"]
            lines.append("")
            for sec, text in body:
                lines += [f"**`{stamp(sec)}`**　{text}", ""]
    else:
        lines += ["## 正文", ""]
        for sec, text in paras:
            lines += [f"**`{stamp(sec)}`**　{text}", ""]

    lines += ["---", ""]
    if finalized:
        lines += ["*说明：本稿由 ASR+OCR 双路融合 + T3 裁决回填生成，已自动应用边界明确的订正；*",
                  "*长片段裁决的替换明细见 `回填记录.md`，未裁决项见 `存疑清单.md`；*"]
    else:
        lines += ["*说明：本稿由 ASR+OCR 双路融合生成，未做 T3 裁决回填（该视频无存疑或尚未裁决）；*"]
    lines += ["*无法唯一确定的写法保留原字待原视频核对（不臆造）。*"]

    if not out_path.parent.exists():
        out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(json.dumps({
        "ok": True, "mode": mode, "chapters": len(chapters), "paragraphs": len(paras),
        "source": text_path.name, "out": str(out_path),
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
