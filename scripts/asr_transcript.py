#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ASR 信源 A · Whisper 本地语音转文字

自包含实现（只用 faster_whisper + ffmpeg，不依赖任何外部 skill 路径）。
产物：segments.json（带时间戳，融合层对齐用）、transcript_asr.txt。
stdout 只输出摘要 JSON，不灌全文（低 token 契约）。

用法：
  python asr_transcript.py <video> <out_dir> [--meta meta.json] [--model base] [--prompt "..."]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

DEFAULT_PROMPT = "以下是一段中文口播视频，内容涉及个人成长、心理学、行为经济学与人生感悟。"


def _missing_hint() -> str:
    """faster_whisper 导入失败时，区分「装错解释器」与「根本没装」，给可操作指引。

    小白最容易踩的两个坑：①本机多 Python，装到了另一个；②完全没装。
    只报「请以 runtime.json 指定的解释器运行」对第二种情况毫无帮助。
    """
    rt = Path(__file__).with_name("runtime.json")
    try:
        info = json.loads(rt.read_text(encoding="utf-8")).get("asr") or {}
    except (OSError, json.JSONDecodeError):
        info = {}
    if info.get("available") and info.get("path"):
        return (f"当前解释器没有 faster-whisper。本机已装好的 ASR 解释器是："
                f"{info['path']} —— 请用它运行本脚本（不要用裸 python）")
    return ("未检测到 faster-whisper。请先安装依赖："
            "python -m pip install -r requirements-asr.txt"
            "（需 Python 3.10–3.12；3.13 无 ctranslate2 wheel 装不上）")


def ffmpeg_bin() -> str:
    exe = shutil.which("ffmpeg")
    if not exe:
        raise RuntimeError("系统未找到 ffmpeg（ASR 需要抽取 16k 单声道音频）")
    return exe


def probe(video: str) -> dict:
    """用 ffmpeg -i 读时长与音轨，避免依赖 ffprobe。"""
    p = subprocess.run(
        [ffmpeg_bin(), "-hide_banner", "-i", video],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
    )
    err = p.stderr or ""
    return {"has_audio": "Audio:" in err, "has_video": "Video:" in err}


def extract_audio(video: str, out_dir: Path) -> Path:
    wav = out_dir / "audio16k.wav"
    p = subprocess.run(
        [ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-y", "-i", video,
         "-vn", "-ac", "1", "-ar", "16000", "-acodec", "pcm_s16le", str(wav)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300,
    )
    if p.returncode != 0 or not wav.exists() or wav.stat().st_size < 1000:
        raise RuntimeError(f"提取音频失败：{(p.stderr or '')[-400:]}")
    return wav


def build_prompt(meta_path: str | None, explicit: str | None) -> str:
    """领域术语偏置：Whisper 中文同音字高度依赖 initial_prompt。

    中英文分预算（各约 96 字符）：英文专有名词与中文权威词互不挤占。
    早期只取 terms[:12] 漏掉英文产品名；改成英文优先后又把中文词挤光，
    实测「剪映→剪印」「Claude Code→CloudCode」两边都修不好。
    同类内按长度升序——长搜索句信息密度低且吃预算。
    """
    if explicit:
        return explicit[:220]
    if not meta_path or not Path(meta_path).exists():
        return DEFAULT_PROMPT
    try:
        meta = json.loads(Path(meta_path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return DEFAULT_PROMPT
    authority = meta.get("authority") or {}

    en_items: list[str] = []
    # description 是接口文字原稿、零误差，抽出其中的英文字母词最值钱
    for token in re.findall(r"[A-Za-z][A-Za-z0-9.\-]*(?:\s+[A-Za-z0-9.\-]+){0,2}",
                            str(meta.get("description") or "")):
        token = token.strip(" .-")
        if 2 <= len(token) <= 28:
            en_items.append(token)

    zh_items: list[str] = []
    zh_items.extend(authority.get("suggestWords") or [])
    zh_items.extend(c.get("desc") for c in (authority.get("chapters") or []) if c.get("desc"))
    zh_items.extend(authority.get("hashtags") or [])
    zh_items.extend(authority.get("terms") or [])

    seen: set[str] = set()

    def pick(items: list, budget: int, by_len: bool = True) -> list[str]:
        """by_len=True 短词优先（中文联想词）；False 保持原序（英文按描述出现序）。"""
        src = sorted((str(x).strip() for x in items if str(x).strip()), key=len) if by_len \
            else [str(x).strip() for x in items if str(x).strip()]
        out, used = [], 0
        for w in src:
            if w in seen:
                continue
            seen.add(w)
            out.append(w)
            used += len(w) + 1  # 顿号
            if used >= budget:
                break
        return out

    # 英文按描述出现序：长度排序会把最核心的「Claude Opus 5.5」挤出预算
    picked = pick(en_items, 96, by_len=False) + pick(zh_items, 96)
    return ("以下是一段中文口播视频，可能涉及：" + "、".join(picked))[:220] if picked else DEFAULT_PROMPT


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("video")
    ap.add_argument("out_dir")
    ap.add_argument("--meta", default=None, help="meta.json，用于自动生成领域术语 prompt")
    ap.add_argument("--model", default="base")
    ap.add_argument("--prompt", default=None)
    ap.add_argument("--keep-audio", action="store_true")
    args = ap.parse_args()

    video = Path(args.video).resolve()
    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    if not video.exists():
        print(json.dumps({"ok": False, "error": f"视频不存在: {video}"}, ensure_ascii=False))
        return 1

    try:
        from faster_whisper import WhisperModel
    except ImportError:
        print(json.dumps({"ok": False, "error": _missing_hint()}, ensure_ascii=False))
        return 1

    info = probe(str(video))
    if not info["has_audio"]:
        print(json.dumps({"ok": False, "error": "视频无音轨，无法 ASR"}, ensure_ascii=False))
        return 1

    try:
        wav = extract_audio(str(video), out_dir)
        prompt = build_prompt(args.meta, args.prompt)
        # HF_ENDPOINT 走国内镜像；模型已缓存时不会发起下载
        os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
        model = WhisperModel(args.model, device="cpu", compute_type="int8", cpu_threads=4)
        segments, sinfo = model.transcribe(
            str(wav), language="zh", beam_size=5, vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 400}, initial_prompt=prompt,
        )
        rows = [
            {"start": round(s.start, 2), "end": round(s.end, 2), "text": s.text.strip()}
            for s in segments if s.text.strip()
        ]
    except Exception as e:  # noqa: BLE001 - 顶层统一转 JSON 错误契约
        print(json.dumps({"ok": False, "error": f"ASR 失败: {e}"}, ensure_ascii=False))
        return 1
    finally:
        if not args.keep_audio:
            wav_path = out_dir / "audio16k.wav"
            if wav_path.exists():
                try:
                    wav_path.unlink()
                except OSError:
                    pass

    (out_dir / "segments.json").write_text(
        json.dumps({"model": args.model, "language": getattr(sinfo, "language", "zh"),
                    "prompt": prompt, "segments": rows}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    plain = out_dir / "transcript_asr.txt"
    plain.write_text("\n".join(r["text"] for r in rows) + "\n", encoding="utf-8")

    chars = sum(len(r["text"]) for r in rows)
    print(json.dumps({
        "ok": True, "segments": len(rows), "chars": chars,
        "model": args.model, "prompt": prompt,
        "segmentsPath": str(out_dir / "segments.json"),
        "transcriptPath": str(plain),
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
