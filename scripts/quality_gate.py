#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""转写质量闸门 · 共享给 batch.py（成功判定）与 fuse_transcript.py（正文骨架选择）。

背景（2026-11-13，4 条真实样本实跑）：发现「成功但无用」的静默失败——
方言视频 ASR 崩成「诶 诶 诶」，segments.json 存在、融合跑完、批量仍报 ok:true，
把一堆语气词当干净逐字稿交付。只判「文件是否存在」不足以保证可交付。

实测基线（用于定阈值，勿凭手感调）：
    样本              有效汉字  密度(字/分)  语气词段  重复幻听  OCR汉字
    青海方言(0:31)      10        19         4/7      32%       0
    重庆火锅(1:14)     385       312         0/9      22%     175(23行)
    走出低谷(31:57)   9140       286           0       0%    6295
    溥江访谈(10:35)   3267       309           0       0%    1765

判定原则：保守，宁可漏报不可误伤正常样本。
    unusable     时长>=20s 且 (ASR段数为0 或 有效汉字<30) 且 OCR有效汉字<30
                 → ASR 无内容且画面无字幕兜底，判失败并给可操作提示
                 （废止「密度<60」前置：空稿 effChars=0→density=0 会漏判为 ok）
    asr_degraded 分两类，融合层均改以 OCR 硬字幕为正文骨架（若 OCR 可用）：
                 A 类（ASR 足量但低质）：重复幻听>=15% 或 语气词段占比>=30%
                                       （要求 effChars>=50 且 segCount>=3，极薄片比例不稳不降级）
                 B 类（ASR 严重不足）：effChars<50 且 OCR 完整（>=45字 且 >=5行）
                                       （P4：小猫视频 ASR 仅 16 字/1 段、OCR 52 字/7 行，
                                        原 A 类门槛 segCount>=3 与严格 60/8 阈值双双漏判）
    ok           其余
"""
from __future__ import annotations

import json
import re
from pathlib import Path

CN_RE = re.compile(r"[\u4e00-\u9fff]")
# 语气词/填充词：整段汉字全落在集合内才算「纯语气词段」
FILLERS = set("诶欸哎唉啊呃嗯哦噢喔呀哟吧吗呢嘛哈嘿哼唔呣嚯嗐")

MIN_GATE_SECONDS = 20.0     # 短于 20s 不做密度判定（分母太小会误伤）
MIN_EFF_CHARS = 30          # 有效汉字下限
MIN_OCR_CHARS = 30          # OCR 兜底下限：低于此视为「无画面字幕可救」
MAX_DENSITY = 60.0          # 字/分：正常样本 286~312，方言 19
MIN_REPEAT_RATIO = 0.15    # 重复幻听占比：正常样本 0%，方言 22%/32%
MIN_FILLER_RATIO = 0.30    # 纯语气词段占比：正常样本 0%，青海 4/7
MIN_OCR_PRIMARY_CHARS = 60  # 切 OCR 骨架所需的最小信息量（A 类：ASR 足量、靠重复/语气词降级）
MIN_OCR_PRIMARY_LINES = 8   # 切 OCR 骨架所需的最小行数（A 类）
MIN_OCR_PRIMARY_CHARS_LOOSE = 45  # B 类放宽：ASR 严重不足时，OCR 稍少也值得顶替
MIN_OCR_PRIMARY_LINES_LOOSE = 5   # B 类放宽：小猫视频实数据 52 字/7 行即被原严格阈值漏判


def cn(s: str) -> str:
    return "".join(CN_RE.findall(s or ""))


def parse_duration(text: str | None) -> float:
    """「31分57秒」/「0分31秒」/「01:02:03」→ 秒；解析不了返回 0。"""
    if not text:
        return 0.0
    t = str(text)
    m = re.match(r"(\d+)\s*分\s*(\d+)\s*秒", t)
    if m:
        return int(m.group(1)) * 60 + int(m.group(2))
    m = re.match(r"(\d+):(\d{1,2}):(\d{1,2})", t)
    if m:
        return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3))
    m = re.match(r"(\d+):(\d{1,2})", t)
    if m:
        return int(m.group(1)) * 60 + int(m.group(2))
    return 0.0


def longest_repeat_ratio(text: str, cap: int = 3000) -> float:
    """最长「2~8 字单元连续重复 >=3 次」覆盖的字符占比。

    重复幻听是方言/静音段最典型的低质特征（实测「两种消灯」连出 20+ 次）。
    只扫描前 cap 字：幻听集中在局部，长稿无需全扫，避免 O(n^2) 拖慢融合。
    """
    s = text[:cap]
    n = len(s)
    if n < 6:
        return 0.0
    best = 0
    for length in range(2, 9):
        for i in range(0, n - length * 3 + 1):
            unit = s[i:i + length]
            j, count = i, 0
            while s[j:j + length] == unit:
                count += 1
                j += length
            if count >= 3 and count * length > best:
                best = count * length
    return best / n


def compute_metrics(segs: list[dict], ocr_lines: list[dict], duration_s: float) -> dict:
    """纯函数：输入已加载的 ASR 段 / OCR 行 / 时长，输出质量指标。"""
    texts = [str(s.get("text", "")) for s in segs]
    all_cn = "".join(cn(t) for t in texts)
    eff_chars = sum(1 for c in all_cn if c not in FILLERS)
    filler_segs = sum(
        1 for t in texts
        if cn(t) and all(c in FILLERS for c in cn(t))
    )
    ocr_text = "".join(cn(str(l.get("text", ""))) for l in ocr_lines)
    ocr_chars = len(ocr_text)
    # 时长取不到时用 ASR 段末尾兜底
    if duration_s <= 0 and segs:
        try:
            duration_s = max(float(s.get("end", 0) or 0) for s in segs)
        except (TypeError, ValueError):
            duration_s = 0.0
    density = eff_chars / (duration_s / 60.0) if duration_s >= 10 else 0.0
    return {
        "durationSec": round(duration_s, 1),
        "segCount": len(segs),
        "asrChars": len(all_cn),
        "effChars": eff_chars,
        "fillerSegs": filler_segs,
        "fillerRatio": round(filler_segs / len(segs), 3) if segs else 0.0,
        "repeatRatio": round(longest_repeat_ratio(all_cn), 3),
        "ocrChars": ocr_chars,
        "ocrLines": len(ocr_lines),
        "densityPerMin": round(density, 1),
    }


def assess(m: dict) -> tuple[str, str]:
    """返回 (level, reason)。level ∈ ok / asr_degraded / unusable。

    reason 只在非 ok 时给出，且必须可操作（告诉使用者下一步做什么）。
    """
    # 1) 无内容且无兜底：静默失败，判失败
    #    asr_empty：ASR 段数为 0 或有效汉字不足；ocr_empty：画面字幕也救不了。
    #    绝不能用「密度>0」做前置条件——空稿 effChars=0 时 density 也为 0，
    #    会绕过判定被误判为 ok（实测 0:22 空稿：segCount=0, effChars=0, density=0）。
    asr_empty = m["segCount"] == 0 or m["effChars"] < MIN_EFF_CHARS
    ocr_empty = m["ocrChars"] < MIN_OCR_CHARS
    if m["durationSec"] >= MIN_GATE_SECONDS and asr_empty and ocr_empty:
        return "unusable", (
            f"转写内容疑似失效：有效汉字仅 {m['effChars']} 字、密度 "
            f"{m['densityPerMin']} 字/分（正常口播 280~310），语气词段 "
            f"{m['fillerSegs']}/{m['segCount']}，画面字幕 {m['ocrChars']} 字无兜底。"
            f"常见于方言/口音、纯音乐或无口播视频。建议：① 人工核对原视频；"
            f"② 若确为方言，改用 --model small/medium（需该模型已在本机缓存）；"
            f"③ 关键内容请人工转写，不要直接引用本稿。"
        )
    # 2) B 类：ASR 严重不足但画面字幕完整 → 切 OCR 顶替（P4 对称漏洞）
    #    ASR 有效汉字 < 50（连「足量」门槛都够不上，含 effChars<30 的空稿残留情形——
    #    那种情况 step1 因 OCR 兜底下限未触发 unusable，此处补判降级）。
    #    只要 OCR 提供 >=45 字 / >=5 行硬字幕即顶替；不要求 segCount>=3
    #    （极薄 ASR 段数本就少，正是此漏洞漏判的场景）。
    #    要求时长 >= MIN_GATE_SECONDS，极短片样本量太小不据此降级。
    if (m["durationSec"] >= MIN_GATE_SECONDS
            and m["effChars"] < 50
            and m["ocrChars"] >= MIN_OCR_PRIMARY_CHARS_LOOSE
            and m["ocrLines"] >= MIN_OCR_PRIMARY_LINES_LOOSE):
        return "asr_degraded", (
            f"ASR 内容严重不足（有效汉字仅 {m['effChars']} 字，未达足量门槛 50），"
            f"但画面硬字幕完整（OCR {m['ocrChars']} 字 / {m['ocrLines']} 行）。"
            f"正文已改以 OCR 硬字幕为骨架，避免把残缺 ASR 当逐字稿交付。"
        )
    # 3) A 类：ASR 有内容但呈现低质特征（重复幻听 / 通篇语气词）
    #    要求最小样本量：极短片（单段 / 几十字）的比例指标不稳定，不据此降级。
    if (m["effChars"] >= 50 and m["segCount"] >= 3 and
            (m["repeatRatio"] >= MIN_REPEAT_RATIO or m["fillerRatio"] >= MIN_FILLER_RATIO)):
        return "asr_degraded", (
            f"ASR 疑似低质：重复幻听占比 {m['repeatRatio']:.0%}、语气词段占比 "
            f"{m['fillerRatio']:.0%}；常见于方言/口音导致 Whisper 硬套普通话。"
        )
    return "ok", ""


def load_metrics(item_dir: Path) -> dict:
    """batch.py 用：从产物目录读回指标。文件异常时返回全零，交给上层按「信息不足」放行。"""
    def read_json(p: Path):
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}

    segs = read_json(item_dir / "segments.json").get("segments", []) or []
    ocr_lines = []
    op = item_dir / "ocr_lines.jsonl"
    if op.exists():
        try:
            for raw in op.read_text(encoding="utf-8").splitlines():
                raw = raw.strip()
                if raw:
                    ocr_lines.append(json.loads(raw))
        except (OSError, json.JSONDecodeError):
            ocr_lines = []
    meta = read_json(item_dir / "meta.json")
    dur = parse_duration(meta.get("durationText"))
    return compute_metrics(segs, ocr_lines, dur)


def build_ocr_segments(ocr_lines: list[dict]) -> list[dict]:
    """fuse 用：把 OCR 硬字幕行转成 ASR seg 形状，作为替代正文骨架。"""
    rows = []
    for l in sorted(ocr_lines, key=lambda x: float(x.get("t", 0) or 0)):
        text = str(l.get("text", "")).strip()
        if not text:
            continue
        try:
            t = float(l.get("t", 0) or 0)
        except (TypeError, ValueError):
            t = 0.0
        rows.append({"start": t, "end": t, "text": text})
    return rows


def ocr_primary_available(m: dict) -> bool:
    """OCR 是否足够完整，可以顶替 ASR 当正文骨架。

    A 类（ASR 足量、靠重复/语气词降级，effChars>=50）要求严格 60 字 / 8 行；
    B 类（ASR 严重不足，effChars<50）放宽到 45 字 / 5 行——此时 ASR 本就残缺，
    OCR 稍少也值得顶替（小猫视频实数据：52 字/7 行即被原严格阈值漏判）。
    """
    if m["effChars"] < 50:
        return (m["ocrChars"] >= MIN_OCR_PRIMARY_CHARS_LOOSE
                and m["ocrLines"] >= MIN_OCR_PRIMARY_LINES_LOOSE)
    return m["ocrChars"] >= MIN_OCR_PRIMARY_CHARS and m["ocrLines"] >= MIN_OCR_PRIMARY_LINES
