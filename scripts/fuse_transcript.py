#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
L3 融合纠错 · 三信源五层漏斗（纯标准库，任意 Python 3.9+ 可跑）

信源：
  A = ASR   segments.json   带时间戳、连贯、同音字错多
  B = OCR   ocr_lines.jsonl 带时间戳、字形准、碎片、可能含作者故意规避字
  C = meta.json authority   接口文字原稿、零识别误差、权威裁决词典

漏斗：
  T0 双路一致            → 直接采纳                     token 0
  T1 权威词命中          → 本地裁决（双向子串匹配）      token 0
  T2 保守字符规则        → 仅高置信情形自动裁           token 0
  T3 剩余分歧            → 打包最小 doubt.json 交 LLM    ~几 KB
  T4 疑似规避写法        → 保留原字 + 标注，绝不自动改   token 0

产物（全部落在 out_dir）：
  融合稿.txt / 修正记录.md / 存疑清单.md / doubt.json / fusion.json / adjudication.json(可选)
stdout 只输出统计摘要 JSON，全文不进对话（低 token 契约）。

用法：
  python fuse_transcript.py <out_dir> [--adjudication adjudication.json] [--no-llm]
"""
from __future__ import annotations

import argparse
import difflib
import json
import re
import sys
from pathlib import Path

CN_RE = re.compile(r"[\u4e00-\u9fff]")


def cn(s: str) -> str:
    return "".join(CN_RE.findall(s or ""))


def strip_repeated_ocr_tokens(lines: list[dict], min_ratio: float = 0.2,
                              min_lines: int = 5) -> int:
    """剥离跨行重复的固定画面元素（关键词云 / 年份水印）。

    实测某条视频每一行 OCR 都是「口播字幕 + 程序员 软件 游戏原画 做视频 作业答案
    修图 工作流 短剧演员 2022 2025 2026」，关键词云占六成字符，淹没真实口播并
    在比对时被当成 OCR 正字（导致 takeB 把关键词云写进正文）。
    判据只用「同一空格分隔 token 出现在 ≥20% 行」——不依赖词表、不针对具体视频。
    门槛定 20% 是因为「做视频」只在后段 20/86 行出现，30% 会漏网。
    """
    from collections import Counter
    n = len(lines)
    if n < min_lines:
        return 0
    tokenized = [[t for t in row.get("text", "").split() if t] for row in lines]
    cnt = Counter()
    for toks in tokenized:
        cnt.update(set(toks))
    floor = max(min_lines, int(n * min_ratio))
    junk = {t for t, c in cnt.items() if c >= floor and len(t) >= 2}
    if not junk:
        return 0
    changed = 0
    for row, toks in zip(lines, tokenized):
        if not any(t in junk for t in toks):
            continue
        kept = [t for t in toks if t not in junk]
        new_text = " ".join(kept)
        if new_text != row.get("text", ""):
            row["text"] = new_text
            row["cn"] = cn(new_text)
            changed += 1
    return changed


def load_inputs(out_dir: Path) -> tuple[list[dict], list[dict], dict]:
    seg_path = out_dir / "segments.json"
    ocr_path = out_dir / "ocr_lines.jsonl"
    meta_path = out_dir / "meta.json"
    if not seg_path.exists():
        raise FileNotFoundError(f"缺少 {seg_path}，请先跑 asr_transcript.py")
    segs = json.loads(seg_path.read_text(encoding="utf-8")).get("segments", [])
    lines = []
    # OCR 文件缺失（视频无烧录字幕 / --fast 跳过 OCR / 手工单条漏跑 OCR）→
    # 优雅降级为纯 ASR，不中断。文件存在但 0 行走同一路径。
    # 仅在内存里标记，不改动 meta.json 原文件；fusion.json 会记录 ocrMissing。
    ocr_missing = not ocr_path.exists()
    if not ocr_missing:
        for raw in ocr_path.read_text(encoding="utf-8").splitlines():
            raw = raw.strip()
            if raw:
                row = json.loads(raw)
                row["cn"] = cn(row.get("text", ""))
                lines.append(row)
    # 先剥掉跨行重复的画面固定元素，再做对齐：否则关键词云会被当作 OCR 正字
    if lines:
        strip_repeated_ocr_tokens(lines)
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
    if ocr_missing:
        meta = {**meta, "_ocrMissing": True}
    return segs, lines, meta


def build_lexicon(meta: dict) -> list[str]:
    """权威词：完整短语，>=2 字、<=12 字。不做 2-gram 泛化（实测会引入噪声）。"""
    authority = meta.get("authority") or {}
    words = set()
    for w in authority.get("terms") or []:
        w = cn(str(w))
        if 2 <= len(w) <= 12:
            words.add(w)
    for w in authority.get("suggestWords") or []:
        w = cn(str(w))
        if 2 <= len(w) <= 12:
            words.add(w)
    for c in authority.get("chapters") or []:
        for key in ("desc", "detail"):
            w = cn(str(c.get(key) or ""))
            if 2 <= len(w) <= 12:
                words.add(w)
    # 长词优先匹配，避免短词抢先造成误判
    return sorted(words, key=len, reverse=True)


def authority_hit(frag: str, lex: list[str]) -> str | None:
    """双向子串匹配：分歧片段在权威词里 / 权威词在分歧片段里。"""
    f = cn(frag)
    if len(f) < 2:
        return None
    for w in lex:
        if w in f or f in w:
            return w
    return None


def authority_with_context(frag: str, lex: list[str],
                           ctx_before: str, ctx_after: str) -> str | None:
    """
    单字分歧（错别字最典型形态）用上下文拼词再查权威词。
    例：ctx「…叫做沉」+ A「没」→「沉没」，命中权威词「沉没成本不参与重大决策」；
        ctx「…叫做沉」+ B「默」→「沉默」，不命中 → 裁决取 A。
    只接受长度 >=4 的权威词命中，避免被「这件事」这类普通短词误判。
    """
    f = cn(frag)
    if not f or len(f) > 3:
        return None
    direct = authority_hit(f, lex)
    if direct and len(direct) >= 4:
        return direct
    tail, head = cn(ctx_before)[-5:], cn(ctx_after)[:5]
    candidates = set()
    for n in range(1, 5):
        candidates.add(tail[-n:] + f)
        candidates.add(f + head[:n])
        candidates.add(tail[-n:] + f + head[:n])
    for cand in candidates:
        if len(cand) < 2:
            continue
        for w in lex:
            # 只接受「拼出的词出现在权威词里」这一方向。
            # 反向 (w in cand) 会让 2 字常见词撞进任意长上下文，产生巧合命中。
            if len(w) >= 4 and cand in w:
                return w
    return None


def is_align_noise(a: str, b: str, tag: str) -> bool:
    """
    局部对齐后残留的错位噪声：两侧都很长且几乎无相似字符。
    注意：OCR 短词 vs ASR 长串（如「谬误」vs「没有命物所以沉默成本」）
    是 ASR 听错的典型形态，**不能**当噪声丢弃，必须进裁决。
    """
    if tag != "replace":
        return False
    ca, cb = cn(a), cn(b)
    if len(ca) < 8 or len(cb) < 8:
        return False
    return difflib.SequenceMatcher(None, ca, cb, autojunk=False).ratio() < 0.35


# ---------------------------------------------------------------- T2 保守规则
# 只对「单字替换」且能明确归类的情形自动裁决；其余一律进 doubt。
# 依据：ASR 错在同音听写（字形无关），OCR 错在形近识别（读音无关）。
SAME_PRON_HINT = {
    "没": "沉没", "默": "沉默", "谬": "谬误", "命": "命误",
    "店": "电影票", "电": "电影", "影": "电影",
}
SHAPE_NEAR = {
    frozenset(("没", "设")), frozenset(("己", "已")), frozenset(("末", "未")),
    frozenset(("土", "士")), frozenset(("日", "曰")), frozenset(("人", "入")),
}


def t2_verdict(a: str, b: str) -> tuple[str, str] | None:
    """返回 (winner, rule) 或 None（交 T3）。"""
    ca, cb = cn(a), cn(b)
    if len(ca) == 1 and len(cb) == 1 and ca != cb:
        # 形近字对：OCR 更可能误认字形 → 采纳 ASR
        if frozenset((ca, cb)) in SHAPE_NEAR:
            return "A", "T2 形近字对(OCR字形误认)"
    return None


# ---------------------------------------------------------------- 对齐与分歧抽取
def collect_diffs(segs: list[dict], ocr_lines: list[dict], pad: float = 6.0) -> tuple[list[dict], list[dict]]:
    """
    以 OCR 字幕行做锚点，在对应时间窗的 ASR 段内做**局部**字符级对齐。

    关键设计：ASR 一段常达 30 秒/150 字，OCR 一行只有一句/10 字。
    若把整个时间窗的 OCR 行拼接后与整段 ASR 做全局 SequenceMatcher，
    会把时间上不相关的长片段错配成「分歧」（实测一次产生 205 条噪声）。
    改为每条 OCR 行先用 find_longest_match 定位它在 ASR 段内的锚点，
    再只对锚点附近的短窗口比对，保证每对比较都是「短对短」。
    """
    diffs, equals = [], []
    seg_index = [
        (float(s.get("start", 0)), float(s.get("end", 0)), cn(s.get("text", "")))
        for s in segs
    ]
    for row in ocr_lines:
        t = float(row.get("t", -1))
        b = row.get("cn", "")
        if len(b) < 2:
            continue
        candidates = [x for x in seg_index if x[0] - pad <= t <= x[1] + pad and x[2]]
        if not candidates:
            continue

        # 候选段默认取时间就近；仅当就近段锚点不足 3 字时，才按锚点强度重选。
        # 全局改成「锚点最强」会让正常视频的对齐窗口漂移（实测误删整段），
        # 而 OCR 行跨段边界时需要它：实测 t=228.0 就近段不含「剪映」，
        # 换到锚点 9 字的下一段才拿到正确写法。
        nearest = min(candidates, key=lambda x: abs((x[0] + x[1]) / 2 - t))
        anchor = difflib.SequenceMatcher(None, nearest[2], b, autojunk=False) \
            .find_longest_match(0, len(nearest[2]), 0, len(b))
        start, end, a_full = nearest
        if anchor.size < 3 and len(candidates) > 1:
            best = None
            for st, en, cand_text in candidates:
                anc = difflib.SequenceMatcher(None, cand_text, b, autojunk=False) \
                    .find_longest_match(0, len(cand_text), 0, len(b))
                score = anc.size * 1000 - abs((st + en) / 2 - t)
                if best is None or score > best[0]:
                    best = (score, st, en, cand_text, anc)
            if best[4].size > anchor.size:
                _score, start, end, a_full, anchor = best

        # 关键词云剥离：OCR 常把「口播字幕 + 画面关键词云」拼成一行。尾部与口播
        # 无关，若整行判噪声会连带丢掉真实口播与其中的正确写法（实测「剪映」因此丢失）。
        if len(b) > 24 and anchor.b + anchor.size < len(b):
            cut = anchor.b + anchor.size
            tail = b[cut:]
            if len(tail) >= 8:
                tail_anc = difflib.SequenceMatcher(None, a_full, tail, autojunk=False) \
                    .find_longest_match(0, len(a_full), 0, len(tail))
                if tail_anc.size < 3:
                    b = b[:cut]

        if anchor.size < 3:
            # 完全无锚点：ASR 整句听错，或 OCR 噪声 → 单独标注，交人工/LLM
            diffs.append({
                "t": round(t, 2), "tag": "unmatched", "a": "", "b": b,
                "ctx": "", "ctx_after": "", "seg_start": start,
                "seg_end": end, "seg_a": a_full,
            })
            continue

        equals.append({"text": a_full[anchor.a:anchor.a + anchor.size], "source": "anchor"})
        lo = max(0, anchor.a - 3)
        hi = min(len(a_full), anchor.a + len(b) + 6)
        a_win = a_full[lo:hi]
        sm = difflib.SequenceMatcher(None, a_win, b, autojunk=False)
        for tag, i1, i2, j1, j2 in sm.get_opcodes():
            if tag == "equal":
                if i2 - i1 >= 2:
                    equals.append({"text": a_win[i1:i2], "source": "agree"})
                continue
            diffs.append({
                "t": round(t, 2), "tag": tag,
                "a": a_win[i1:i2], "b": b[j1:j2],
                "ctx": a_win[max(0, i1 - 12):i1],
                "ctx_after": a_win[i2:i2 + 12],
                "seg_start": start, "seg_end": end, "seg_a": a_full,
            })
    return diffs, equals


def adjudicate_locally(diffs: list[dict], lex: list[str]) -> tuple[list[dict], list[dict], list[dict]]:
    """T1/T2/T4 本地裁决；返回 (resolved, doubtful, evasion_flags)。"""
    resolved, doubtful, flags = [], [], []
    for d in diffs:
        a, b, tag = d["a"], d["b"], d["tag"]

        # OCR 行在 ASR 段内完全无锚点：可能是 ASR 整句听错，也可能是 OCR 噪声。
        # 交 LLM 判断，不自动采纳任何一路。
        if tag == "unmatched":
            doubtful.append(d)
            continue

        # 先剔除对齐错位噪声：保留 ASR 连贯骨架，不进 LLM
        if is_align_noise(a, b, tag):
            d.update(win="A", conf="mid", rule="T0 对齐错位噪声，保留 ASR 骨架")
            resolved.append(d)
            continue

        # 单字对单字是错别字最典型形态，但本地规则无法可靠判断同音字取舍
        # （实测会出现「依据巧合、结论碰巧对」），一律交 T3 由 LLM 语义裁决。
        if tag == "replace" and len(cn(a)) == 1 and len(cn(b)) == 1:
            doubtful.append(d)
            continue

        ha, hb = authority_hit(a, lex), authority_hit(b, lex)

        if tag in ("insert", "delete"):
            # 单路独有：不构成"错别字分歧"，默认保留较完整的一路
            winner = "B" if tag == "delete" else "A"
            d.update(win=winner, conf="mid",
                     rule="T2 单路独有(ASR口语/OCR补字)，保留较完整一路")
            resolved.append(d)
            continue

        # replace：真正的分歧
        # 长度一致性护栏：T1 只处理「同音字替换」这类长度基本相等的分歧。
        # 实测 10 字片段 vs 3 字片段也会因权威词子串命中被 T1 采纳，把画面
        # 关键词云（"做视频"）写进正文；单字对多字同理（"动"→"视频"）。
        len_ok = abs(len(cn(a)) - len(cn(b))) <= 2
        if ha and not hb and len_ok:
            d.update(win="A", conf="high", rule=f"T1 权威词命中 A（{ha}）")
        elif hb and not ha and len_ok:
            d.update(win="B", conf="high", rule=f"T1 权威词命中 B（{hb}）")
        elif ha and hb and len_ok:
            d.update(win="B", conf="mid", rule="T1 双命中，字幕字形优先 B")
        else:
            t2 = t2_verdict(a, b)
            if t2:
                d.update(win=t2[0], conf="mid", rule=t2[1])
            else:
                doubtful.append(d)
                continue
        resolved.append(d)

        # T4：疑似平台规避写法（作者故意写谐音字）
        # 保守触发：OCR 与 ASR 都是单字、且 OCR 字在常见规避替代表里
        if is_evasion_candidate(a, b):
            flags.append({"a": a, "b": b, "t": d["t"], "ctx": d["ctx"]})

    return resolved, doubtful, flags


EVASION_SUBSTITUTES = {
    "米": "钱", "马内": "money", "V": "微信", "薇": "微", "醉": "最",
    "丝": "死", "四": "死", "鲨": "杀", "挣": "赚", "某": "某", "啵": "播",
    "某音": "抖音", "抖某": "抖音", "小某书": "小红书",
}


def is_evasion_candidate(a: str, b: str) -> bool:
    ca, cb = cn(a), cn(b)
    return bool(cb) and cb in EVASION_SUBSTITUTES and ca != cb


# ---------------------------------------------------------------- 产物写出
def build_doubt_payload(doubtful: list[dict], meta: dict, lex: list[str]) -> dict:
    """最小 LLM 输入：只带分歧片段 + 上下文 + 相关权威词，不灌全文。

    segStart 是所属 ASR 段起点（回填定位用）；noiseHint 标记疑似画面文字的超长 OCR 行。
    """
    items = []
    for i, d in enumerate(doubtful):
        # 只附与该分歧相关的权威词，避免整份词表重复占用 token。
        # 必须先排除空串：'' in w 恒真，会把整份词表全部关联上。
        ca, cb = cn(d["a"]), cn(d["b"])
        related = []
        if ca or cb:
            related = [
                w for w in lex
                if (ca and ca in w) or (cb and cb in w)
            ][:4]
        # 上下文拼词命中只作为参考线索，不构成本地裁决依据
        ctx_hint_a = authority_with_context(d["a"], lex, d["ctx"], d["ctx_after"])
        ctx_hint_b = authority_with_context(d["b"], lex, d["ctx"], d["ctx_after"])
        hints = list(dict.fromkeys([*related, *([ctx_hint_a] if ctx_hint_a else []),
                                    *([ctx_hint_b] if ctx_hint_b else [])]))[:4]
        row = {
            "id": i,
            "t": d["t"],
            # 所属 ASR 段的精确起点：回填时用它定位，避免用 OCR 行时间 t 猜段
            "segStart": round(float(d.get("seg_start", d["t"])), 2),
            "asr": d["a"][:40],
            "ocr": d["b"][:40],
            # 上下文各留 10 字足够语义判断，过长的上下文只是重复占用 token
            "before": d["ctx"][-10:],
            "after": d["ctx_after"][:10],
        }
        # 画面关键词云/网页文字常被 OCR 拼成超长一行，不是口播字幕；
        # 给模型一个显式信号，避免把整串当成 OCR 正字判 takeB。
        if not d["a"] and len(cn(d["b"])) > 24:
            row["noiseHint"] = "疑似画面文字（超长 OCR 行），非口播，建议 keep_both"
        # ASR 缺失型条目必须带所属段原文，否则裁决者看不到「这段已经有内容」，
        # 会把同一句的另一版本当漏读补回，造成重复（实测「龙虾三月开源的火遍至网」）。
        if not d["a"]:
            row["segText"] = (d.get("seg_a") or "")[:60]
        if hints:
            row["hints"] = hints
        ctx_pair = {"a": ctx_hint_a, "b": ctx_hint_b}
        if ctx_hint_a or ctx_hint_b:
            row["ctxHint"] = {k: v for k, v in ctx_pair.items() if v}
        items.append(row)
    return {
        "videoId": meta.get("awemeId"),
        "title": (meta.get("title") or "")[:60],
        "instruction": "对每条分歧判定 takeA / takeB / concat / evasion / keep_both，见 adjudicate_prompt.md",
        "count": len(items),
        "items": items,
    }


def apply_adjudication(doubtful: list[dict], adj: list[dict]) -> list[dict]:
    """把 LLM 裁决结果回填；缺失或非法值一律保持存疑，不猜测。"""
    by_id = {int(x.get("id", -1)): x for x in adj if isinstance(x, dict)}
    out = []
    for i, d in enumerate(doubtful):
        r = by_id.get(i)
        if not r:
            out.append({**d, "win": "?", "conf": "doubt", "rule": "T3 未裁决（存疑）"})
            continue
        verdict = str(r.get("verdict", "keep_both")).lower()
        note = str(r.get("note", ""))[:120]
        if verdict == "takea":
            d.update(win="A", conf="high", rule=f"T3 LLM 裁决 takeA｜{note}")
        elif verdict == "takeb":
            d.update(win="B", conf="high", rule=f"T3 LLM 裁决 takeB｜{note}")
        elif verdict == "concat":
            d.update(win="concat", conf="high", rule=f"T3 LLM 裁决 拼接｜{note}",
                     merged=str(r.get("text", ""))[:200])
        elif verdict == "evasion":
            # 保留作者原字，只标注，不自动改
            d.update(win="B", conf="flagged", rule=f"T4 疑似规避写法，原字保留｜{note}",
                     suspect=str(r.get("text", d["b"]))[:100])
        else:
            d.update(win="?", conf="doubt", rule=f"T3 未能判定，两版并存｜{note}")
        out.append(d)
    return out


def collapse_repeats(text: str) -> str:
    """
    折叠 Whisper 幻听重复，两种形态：

    1) 长段回环：实测 30 秒长段会把已说过的 100+ 字重说一遍并在中途截断
       （首段「一共八刀…第二刀,2023年,AI画图,」后又接回「最后一刀砍在我自己身上。
       第一刀,2022年11月…」）。判据：尾部 ≥20 字与段内前面某处完全重合，
       且一直重合到段尾 —— 正常复沓修辞不会整段字字相同。
    2) 短句连发：连续、等长、整段重复的 3–12 字短语（如「这些东西都没有」×10）。
    """
    n = len(text)
    for length in range(12, 2, -1):
        i = 0
        while i + length * 2 <= len(text):
            unit = text[i:i + length]
            if text[i + length:i + length * 2] != unit:
                i += 1
                continue
            j = i + length * 2
            while j + length <= len(text) and text[j:j + length] == unit:
                j += length
            text = text[:i + length] + text[j:]
            i += 1

    # 长段回环必须放在短句折叠之后：短句重复（如「这些东西都没有,」×10）会先
    # 被细粒度折叠干净，否则长段检测会切在重复块中间，留下两个半截单元。
    n = len(text)
    for offset in range(20, n - 19):
        tail = text[offset:]
        pos = text.find(tail[:20], 0, offset)
        if pos < 0 or offset - pos < 20:
            continue
        if text[pos:pos + len(tail)] == tail:
            text = text[:offset].rstrip("，,。.、；; ")
            break
    return text


def fuzzy_replace(text: str, a_cn: str, chosen: str) -> str:
    """
    把订正落进带标点的 ASR 原文：允许目标字之间夹标点/空格。
    例：a_cn「没有命物所以沉默」能匹配「没有命物,所以沉默成本」。
    """
    if not a_cn or not chosen:
        return text
    gap = r"[，,。.、；;：:！!？?\s]*"
    pattern = gap.join(re.escape(ch) for ch in a_cn)
    try:
        # lambda 返回字面量，避免 chosen 中的反斜杠被 re.sub 当转义序列解析
        return re.sub(pattern, lambda _m: chosen, text, count=1)
    except re.error:
        return text


def write_outputs(out_dir: Path, resolved: list[dict], doubtful: list[dict],
                  equals: list[dict], flags: list[dict], meta: dict, doubt_payload: dict,
                  segs: list[dict], ocr_primary: bool = False,
                  quality: dict | None = None) -> dict:
    # 去重：apply_adjudication 后已裁决的条目会被追加进 resolved，
    # doubtful 里仍保留同一对象，不能两边都输出。
    seen: set[tuple] = set()
    unique_resolved = []
    for d in resolved:
        key = (d.get("t"), d.get("a"), d.get("b"))
        if key in seen:
            continue
        seen.add(key)
        unique_resolved.append(d)
    pending = [d for d in doubtful if d.get("win") == "?"]

    clean_lines, traced_lines = [], []
    for seg in segs:
        t = float(seg.get("start", 0))
        original = collapse_repeats(seg.get("text", "").strip())
        if ocr_primary:
            # ASR 疑似失效（方言/口音）：正文改以 OCR 硬字幕为准。
            # 此时不套用基于 ASR 分歧算出的 resolved —— 那些 a 片段在 OCR 正文里
            # 根本不存在，强行 fuzzy_replace 只会把干净字幕改坏。
            corrected, applied, suggestions = original, [], []
        else:
            rel = [d for d in unique_resolved if abs(d["seg_start"] - t) < 0.01]
            # 正文只自动替换「单字→单字/双字」这类边界明确的分歧。
            # 长片段来自局部对齐，边界可能跨越相邻词，整段替换会产生
            # 「沉没成本谬误成本」「电影票票」这类新错误 —— 降级为建议，不进正文。
            safe = [
                d for d in rel
                if d.get("win") in ("B", "concat") and d.get("a")
                and len(cn(d["a"])) == 1
                and len(cn(d.get("merged") or d.get("b") or "")) <= 2
            ]
            # 只列真正给出替代文本的裁决；T2「单路独有」没有替代内容，不列。
            suggestions = [
                d for d in rel
                if d.get("win") in ("B", "concat") and d.get("a")
                and len(cn(d["a"])) > 1
                and (d.get("merged") or d.get("b"))
                and not d.get("rule", "").startswith("T2 单路独有")
            ]
            corrected = original
            applied = []
            for d in safe:
                chosen = d.get("merged") or d.get("b") or ""
                before = corrected
                corrected = fuzzy_replace(corrected, d["a"], chosen)
                if corrected != before:
                    applied.append((d, chosen))
        stamp = f"[{int(t // 60):02d}:{int(t % 60):02d}] "
        clean_lines.append(stamp + corrected)
        traced_lines.append(stamp + original)
        for d, chosen in applied:
            traced_lines.append(f"    ↳ 订正：{d['a']} → {chosen}（{d['rule']}）")
        for d in suggestions:
            chosen = d.get("merged") or d.get("b") or ""
            traced_lines.append(
                f"    ⚠ 建议订正（需人工确认）：{d['a']} → {chosen}（{d['rule']}）"
            )

    if ocr_primary:
        traced_lines.insert(0, "⚠ 正文已切换为 OCR 画面硬字幕骨架（ASR 疑似方言/口音失效），"
                               "以下不再套用基于 ASR 的订正。")

    (out_dir / "融合稿.txt").write_text("\n".join(clean_lines) + "\n", encoding="utf-8")
    (out_dir / "融合稿_带标注.txt").write_text("\n".join(traced_lines) + "\n", encoding="utf-8")

    # 修正记录表
    md = ["# 修正记录", "", f"- 视频：`{meta.get('awemeId')}` ｜ {meta.get('author', '')}",
          f"- 已裁决：{len(unique_resolved)} 条 ｜ 存疑：{len(pending)} 条 ｜ 疑似规避：{len(flags)} 条", ""]
    q = quality or {}
    if q.get("level") and q["level"] != "ok":
        md += [f"> ⚠ **质量判定：{q['level']}** — {q.get('reason', '')}", ""]
        if ocr_primary:
            md += ["> **正文骨架已切换为 OCR 画面硬字幕**：ASR 疑似方言/口音失效，",
                   "> 融合稿正文直接取 OCR 原文，未套用 ASR 分歧订正；下表仍是 ASR/OCR 分歧审计，",
                   "> 供人工核对，不作用于正文。", ""]
    md += ["| 时间 | ASR(A) | OCR(B) | 采纳 | 依据 |", "|---|---|---|---|---|"]
    for d in unique_resolved:
        md.append(f"| {d['t']}s | {d['a'][:24] or '∅'} | {d['b'][:24] or '∅'} | "
                  f"{d.get('win', '?')} | {d.get('rule', '')} |")
    for d in pending:
        md.append(f"| {d['t']}s | {d['a'][:24] or '∅'} | {d['b'][:24] or '∅'} | "
                  f"存疑 | {d.get('rule', '两版并存，未裁决')} |")
    if flags:
        md += ["", "## 疑似平台规避写法（保留原字，未自动修改）", ""]
        for f in flags:
            md.append(f"- t={f['t']}s：OCR 原字「{f['b']}」，ASR「{f['a']}」，上下文「…{f['ctx']}」")
    (out_dir / "修正记录.md").write_text("\n".join(md) + "\n", encoding="utf-8")

    # 存疑清单（人工复核入口）—— 只列未裁决项，与 doubt.json 的 id 一一对应
    dm = ["# 存疑清单", "",
          f"共 {len(pending)} 条未裁决（另有 {doubt_payload['count'] - len(pending)} 条已由 LLM 裁决）。",
          "", "| # | 时间 | ASR | OCR | 状态 |", "|---|---|---|---|---|"]
    for i, d in enumerate(pending):
        dm.append(f"| {i} | {d['t']}s | {d['a'][:30] or '∅'} | {d['b'][:30] or '∅'} | "
                  f"{d.get('rule', '待裁决')} |")
    (out_dir / "存疑清单.md").write_text("\n".join(dm) + "\n", encoding="utf-8")

    (out_dir / "doubt.json").write_text(
        json.dumps(doubt_payload, ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "fusion.json").write_text(
        json.dumps({
            "videoId": meta.get("awemeId"),
            "agreeBlocks": len(equals),
            "resolved": len(unique_resolved),
            "doubtful": len(pending),
            "evasionFlags": len(flags),
            "doubtBytes": (out_dir / "doubt.json").stat().st_size,
            "ocrMissing": bool(meta.get("_ocrMissing")),
            "primarySource": "OCR" if ocr_primary else "ASR",
            "qualityLevel": (quality or {}).get("level", "ok"),
            "qualityReason": (quality or {}).get("reason", ""),
            "qualityMetrics": (quality or {}).get("metrics", {}),
            "rules": {r: sum(1 for x in unique_resolved if r in x.get("rule", ""))
                      for r in ("T1", "T2", "T3", "T4")},
        }, ensure_ascii=False, indent=2), encoding="utf-8")

    # 质量提示：非 ok 时单独出一份，让使用者第一眼就知道该核对哪里
    if (quality or {}).get("level") not in (None, "ok"):
        q = quality
        lines = ["# 转写质量提示", "",
                 f"- **判定**：`{q['level']}`",
                 f"- **说明**：{q.get('reason', '')}", ""]
        if ocr_primary:
            lines += ["## 已自动处置", "",
                      "- 正文骨架切换为 **OCR 画面硬字幕**（原 ASR 疑似方言/口音失效）。",
                      "- `融合稿.txt` 直接取 OCR 原文；`修正记录.md` 仍保留 ASR/OCR 分歧审计。",
                      "- 建议核对 `融合稿_带标注.txt` 与 `存疑清单.md`。", ""]
        else:
            lines += ["## 建议", "", "- 人工核对关键内容，勿直接引用自动稿。",
                      "- 方言/口音场景可试 `--model small/medium`（需模型已在本机缓存）。", ""]
        m = q.get("metrics", {})
        if m:
            lines += ["## 实测指标", "", "| 指标 | 值 |", "|---|---|"]
            for k, label in (("effChars", "有效汉字"), ("densityPerMin", "密度(字/分)"),
                             ("fillerRatio", "语气词段占比"), ("repeatRatio", "重复幻听占比"),
                             ("ocrChars", "OCR 汉字"), ("ocrLines", "OCR 行数")):
                lines.append(f"| {label} | {m.get(k, '—')} |")
        (out_dir / "质量提示.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {
        "ok": True, "agreeBlocks": len(equals), "resolved": len(unique_resolved),
        "doubtful": len(pending), "evasionFlags": len(flags),
        "doubtBytes": (out_dir / "doubt.json").stat().st_size,
        "ocrMissing": bool(meta.get("_ocrMissing")),
        "primarySource": "OCR" if ocr_primary else "ASR",
        "qualityLevel": (quality or {}).get("level", "ok"),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("out_dir")
    ap.add_argument("--adjudication", default=None, help="LLM 裁决结果 JSON（数组）")
    ap.add_argument("--pad", type=float, default=6.0, help="时间窗容差（秒）")
    ap.add_argument("--no-ocr-primary", action="store_true",
                    help="禁用「ASR 低质时切 OCR 骨架」（回退旧行为，用于对比/排障）")
    args = ap.parse_args()

    out_dir = Path(args.out_dir).resolve()
    try:
        segs, ocr_lines, meta = load_inputs(out_dir)
    except (OSError, json.JSONDecodeError) as e:
        print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False))
        return 1

    # 质量闸门（2026-11-13 真实方言样本实跑新增）：
    # ASR 疑似失效但 OCR 硬字幕完整时，正文改以 OCR 为骨架，避免把乱码当逐字稿交付。
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        from quality_gate import (assess, build_ocr_segments, compute_metrics,
                                  ocr_primary_available, parse_duration)  # noqa: PLC0415
        metrics = compute_metrics(segs, ocr_lines, parse_duration(meta.get("durationText")))
        level, reason = assess(metrics)
        quality = {"level": level, "reason": reason, "metrics": metrics}
        ocr_primary = (level == "asr_degraded" and ocr_primary_available(metrics)
                       and not args.no_ocr_primary)
        body_segs = build_ocr_segments(ocr_lines) if ocr_primary else segs
    except (ImportError, OSError, ValueError, TypeError):
        # 检测本身失败不应中断原有融合链路
        quality, ocr_primary, body_segs = None, False, segs

    lex = build_lexicon(meta)
    diffs, equals = collect_diffs(segs, ocr_lines, pad=args.pad)
    resolved, doubtful, flags = adjudicate_locally(diffs, lex)
    doubt_payload = build_doubt_payload(doubtful, meta, lex)

    if args.adjudication and Path(args.adjudication).exists():
        try:
            adj = json.loads(Path(args.adjudication).read_text(encoding="utf-8"))
            if isinstance(adj, dict):
                adj = adj.get("items") or adj.get("results") or []
            doubtful = apply_adjudication(doubtful, adj)
        except (OSError, json.JSONDecodeError) as e:
            print(json.dumps({"ok": False, "error": f"裁决文件解析失败: {e}"}, ensure_ascii=False))
            return 1
    else:
        doubtful = [{**d, "win": "?", "conf": "doubt", "rule": "T3 待 LLM 裁决"} for d in doubtful]

    for d in doubtful:
        if d.get("win") != "?":
            resolved.append(d)

    summary = write_outputs(out_dir, resolved, doubtful, equals, flags, meta,
                            doubt_payload, body_segs, ocr_primary=ocr_primary,
                            quality=quality)
    summary["doubtPath"] = str(out_dir / "doubt.json")
    summary["fusedPath"] = str(out_dir / "融合稿.txt")
    summary["authorityTerms"] = len(lex)
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
