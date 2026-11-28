#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
通用 T3 裁决回填引擎：把 adjudication.json 的裁决按**显式 id**应用到 融合稿.txt 正文。

与 fuse_transcript.py 的分工：
  fuse 的 融合稿.txt 只自动替换「单字→单/双字」这类边界明确的分歧；长片段
  （concat / 多字 takeB）与 ASR 缺失行只进 融合稿_带标注.txt 的 ⚠ 建议订正。
  本脚本把全部裁决补全，产出可直接排版的「全订正稿」。

设计红线（见 SKILL.md「正文替换边界」）：
  1. 以 融合稿.txt 为底稿，**只写新文件，绝不覆盖它**；带标注版保留，可回滚。
  2. 每条替换写入 回填记录.md 可审计；替换未命中一律跳过，绝不猜测填充。
  3. 视频专属校对规则必须显式 --rules 传入，**默认不加载、不自动应用**。
  4. id 来自 doubt.json 的显式字段，不依赖列表位置顺序。

用法：
  python scripts/finalize_transcript.py <out_dir> [--adjudication <file>]
                                        [--rules <file>] [--out <dir>] [--dry-run]
默认：裁决文件 = <out_dir>/adjudication.json；输出目录 = <out_dir>。

产物（写到 --out 目录）：
  全订正稿_带时间戳.txt / 全订正稿.txt / 回填记录.md
"""
from __future__ import annotations

import argparse
import difflib
import json
import re
import sys
from pathlib import Path

CN_RE = re.compile(r"[\u4e00-\u9fff]")
TS_RE = re.compile(r"^\[(\d{2}):(\d{2})\]\s*(.*)$")


def cn(s: str) -> str:
    return "".join(CN_RE.findall(s or ""))


def fuzzy_replace(text: str, a_cn: str, chosen: str) -> str:
    """允许目标字之间夹标点/空格；只替换第一处。lambda 返回字面量，避免反斜杠被当转义。"""
    if not a_cn or not chosen:
        return text
    gap = r"[，,。.、；;：:！!？?\s]*"
    pattern = gap.join(re.escape(ch) for ch in a_cn)
    try:
        return re.sub(pattern, lambda _m: chosen, text, count=1)
    except re.error:
        return text


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def as_list(obj) -> list[dict]:
    if isinstance(obj, list):
        return obj
    if isinstance(obj, dict):
        return obj.get("items") or obj.get("results") or obj.get("rules") or []
    return []


def chosen_of(rule: dict, doubt: dict) -> str:
    """裁决后的正确文本；空串表示不改正文（takeA / keep_both / evasion / 未裁决）。"""
    verdict = str(rule.get("verdict", "keep_both")).lower()
    if verdict in ("takea", "keep_both", "?", "evasion"):
        return ""
    if verdict == "takeb":
        return str(rule.get("text") or rule.get("merged") or doubt.get("ocr") or "")
    if verdict == "concat":
        return str(rule.get("text") or rule.get("merged") or "")
    return ""


def parse_rules(obj) -> list[tuple[str, str]]:
    out = []
    for item in as_list(obj):
        if isinstance(item, (list, tuple)) and len(item) == 2:
            out.append((str(item[0]), str(item[1])))
        elif isinstance(item, dict):
            bad, good = item.get("bad"), item.get("good")
            if bad and good:
                out.append((str(bad), str(good)))
    return [(a, b) for a, b in out if a and a != b]


def _already_present(needle_cn: str, texts: list[str], threshold: float = 0.75) -> bool:
    """判断 OCR 独有行是否已以近似形式存在于正文。

    前 4 字精确匹配过弱（实测「咱们心自问一下」与「咱们门心自问一下」漏判，
    造成重复句），改为逐段做局部字符相似度匹配。
    """
    needle_cn = cn(needle_cn)  # 幂等：调用方漏做 cn 时也不误判
    if not needle_cn:
        return False
    sn = set(needle_cn)
    for text in texts:
        hay = cn(text)
        if needle_cn in hay:
            return True
        # 剔噪判据：先去掉 needle 中在正文里完全不出现的字（OCR 常把字幕分隔符
        # 识别成「丶」这类汉字部件，会把公共子串截断），再看剩余核心是否已在正文。
        # 保留比例 ≥0.6 是护栏：整句都与正文无关时不会被误判成「已存在」。
        if len(needle_cn) >= 4:
            core = "".join(ch for ch in needle_cn if ch in hay)
            if len(core) >= 3 and len(core) / len(needle_cn) >= 0.6 and core in hay:
                return True
        if len(needle_cn) < 4:
            continue
        # 只比长度相近的窗口，避免长段落把短句稀释
        n = len(needle_cn)
        for i in range(0, max(1, len(hay) - n + 1)):
            window = hay[i:i + n]
            if difflib.SequenceMatcher(None, needle_cn, window, autojunk=False).ratio() >= threshold:
                return True
    return False


def parse_fused(path: Path) -> list[list]:
    """融合稿每行 [MM:SS] 文本 → [段起始秒, 文本]。"""
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        m = TS_RE.match(line.strip())
        if m:
            rows.append([int(m.group(1)) * 60 + int(m.group(2)), m.group(3)])
    return rows


def build_locator(segs: list[dict], pad: float):
    """OCR 行时间 t → 所属 ASR 段起始秒（与 fuse 的 collect_diffs 同一套候选规则）。"""
    intervals = [(float(s.get("start", 0)), float(s.get("end", 0))) for s in segs]

    def locate(t: float) -> int | None:
        cand = [(a, b) for a, b in intervals if a - pad <= t <= b + pad]
        if not cand:
            return None
        a, _b = min(cand, key=lambda x: abs((x[0] + x[1]) / 2 - t))
        return int(a)  # 融合稿时间戳 = int(start)

    return locate


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("out_dir")
    ap.add_argument("--adjudication", default=None, help="裁决 JSON；默认 <out_dir>/adjudication.json")
    ap.add_argument("--rules", default=None, help="可选视频专属校对规则 JSON；默认不加载")
    ap.add_argument("--out", default=None, help="输出目录；默认同 out_dir")
    ap.add_argument("--dry-run", action="store_true", help="只统计不写文件")
    ap.add_argument("--unsafe-concat", action="store_true",
                    help="关闭 concat 的对齐错位保护（可能误伤正文，自担风险）")
    ap.add_argument("--no-concat", action="store_true",
                    help="完全不应用 concat 长片段，只留建议（最保守）")
    ap.add_argument("--no-insert", action="store_true",
                    help="不补回 OCR 独有行（该行可能是屏幕文字而非口播）")
    ap.add_argument("--pad", type=float, default=6.0, help="时间窗容差（秒）")
    args = ap.parse_args()

    src = Path(args.out_dir).resolve()
    dst = Path(args.out).resolve() if args.out else src
    adj_path = Path(args.adjudication).resolve() if args.adjudication else src / "adjudication.json"
    fused_path, doubt_path, seg_path = src / "融合稿.txt", src / "doubt.json", src / "segments.json"

    for p in (fused_path, doubt_path, seg_path, adj_path):
        if not p.exists():
            print(json.dumps({"ok": False, "error": f"缺少 {p}"}, ensure_ascii=False))
            return 1

    try:
        fused = parse_fused(fused_path)
        doubt = as_list(read_json(doubt_path))
        adj = as_list(read_json(adj_path))
        segs = read_json(seg_path).get("segments", [])
    except (OSError, json.JSONDecodeError) as e:
        print(json.dumps({"ok": False, "error": f"输入解析失败: {e}"}, ensure_ascii=False))
        return 1
    if not fused:
        print(json.dumps({"ok": False, "error": "融合稿为空或无有效时间戳行"}, ensure_ascii=False))
        return 1

    rules = []
    if args.rules:
        rp = Path(args.rules).resolve()
        if not rp.exists():
            print(json.dumps({"ok": False, "error": f"缺少规则文件 {rp}"}, ensure_ascii=False))
            return 1
        try:
            rules = parse_rules(read_json(rp))
        except (OSError, json.JSONDecodeError) as e:
            print(json.dumps({"ok": False, "error": f"规则解析失败: {e}"}, ensure_ascii=False))
            return 1

    # 显式 id 映射：doubt.json 的 id 稳定（fuse 在应用裁决前就生成了 payload）
    doubt_by_id = {int(d.get("id", -1)): d for d in doubt}
    adj_by_id = {int(r.get("id", -1)): r for r in adj}
    locate = build_locator(segs, args.pad)
    start_index = {sec: i for i, (sec, _txt) in enumerate(fused)}

    record = []
    applied = missed = inserted = skipped = already = 0
    for rid in sorted(adj_by_id):
        rule, d = adj_by_id[rid], doubt_by_id.get(rid)
        if d is None:
            record.append({"id": rid, "result": "跳过", "detail": "doubt.json 中无此 id"})
            skipped += 1
            continue
        verdict = str(rule.get("verdict", "keep_both")).lower()
        chosen = chosen_of(rule, d)
        if not chosen:
            record.append({"id": rid, "t": d.get("t"), "verdict": verdict,
                           "a": d.get("asr", ""), "chosen": "", "result": "保留原字"})
            skipped += 1
            continue

        # 优先用 payload 里的 segStart（所属 ASR 段精确起点），旧清单无此字段时
        # 才回退到用 OCR 行时间 t 猜段（实测猜段会错配到相邻段）。
        raw_seg = d.get("segStart")
        sec = int(float(raw_seg)) if raw_seg is not None else locate(float(d.get("t", 0)))
        idx = start_index.get(sec) if sec is not None else None
        if idx is None and raw_seg is not None:
            idx = start_index.get(locate(float(d.get("t", 0))))
        if idx is None:
            record.append({"id": rid, "t": d.get("t"), "verdict": verdict,
                           "a": d.get("asr", ""), "chosen": chosen, "result": "未定位段落"})
            missed += 1
            continue

        a_cn = cn(d.get("asr", ""))
        old = fused[idx][1]
        if a_cn:
            # concat 的 a 是「局部对齐窗口」，不一定是错字本身。实测有对齐错位条目
            # （a="这是" + b="大肥鱼支持" → text="大模型"），照着 a 替换会把正确的
            # 「这是」改掉，制造新错字。concat 的语义是「两路各对一半拼成正确词」，
            # 故用 max( a 与正确词的字符 Jaccard, OCR(b) 被正确词覆盖的比例 ) 判定：
            # 实测两条视频里正常 concat 全部 >=0.8，唯一错位条目 =0.20，阈值取 0.5。
            # 低于阈值判为对齐错位 → 跳过、保留原字，交 --rules 显式补正。
            if verdict == "concat" and args.no_concat:
                record.append({"id": rid, "t": d.get("t"), "verdict": verdict,
                               "a": d.get("asr", ""), "chosen": chosen,
                               "result": "按要求不应用 concat（保留原字）"})
                skipped += 1
                continue
            if verdict == "concat" and not args.unsafe_concat:
                c_cn = cn(chosen)
                if c_cn:
                    sa, sc = set(a_cn), set(c_cn)
                    jac_a = len(sa & sc) / max(1, len(sa | sc))
                    sb = set(cn(d.get("ocr", "")))
                    cov_b = len(sb & sc) / max(1, len(sb)) if sb else 0.0
                    if max(jac_a, cov_b) < 0.5:
                        record.append({"id": rid, "t": d.get("t"), "verdict": verdict,
                                       "a": d.get("asr", ""), "chosen": chosen,
                                       "result": "疑似对齐错位（跳过，保留原字）"})
                        skipped += 1
                        continue
            new = fuzzy_replace(old, a_cn, chosen)
            if new != old:
                fused[idx][1] = new
                applied += 1
                result = "已替换"
            elif cn(chosen) and cn(chosen) in cn(old):
                # apply_batch_adjudication.py 已把单字裁决写进融合稿正文，
                # 或本地 T1/T2 已订正。此时 a 不再存在属于正常，不是失败。
                already += 1
                result = "前序步骤已订正（正文已含正确写法）"
            else:
                missed += 1
                result = "未命中（保留原字）"
        elif args.no_insert:
            record.append({"id": rid, "t": d.get("t"), "verdict": verdict,
                           "a": "", "chosen": chosen, "result": "按要求不补回 OCR 独有行"})
            skipped += 1
            continue
        else:
            # ASR 缺失行 / OCR 独有：补到所属段末尾，做去重避免重复。
            # 画面关键词云/网页文字常被 OCR 拼成超长一行，补进正文会污染口播稿。
            c = cn(chosen)
            seg_text = cn(d.get("segText") or "")
            # 同段近似护栏：OCR 独有行常是「该段同一句的另一版本」（两路错法不同，
            # 字符级比对失效）。用字符集覆盖率判断，实测可拦住
            # 「龙虾三月开源的火遍至网」=0.64、「说说你的行业评论」=0.88。
            overlap = len(set(c) & set(seg_text)) / len(set(c)) if c and seg_text else 0.0
            if len(c) > 24:
                result = "疑似画面文字（超长 OCR 行，跳过补回）"
                skipped += 1
            elif len(c) >= 6 and overlap >= 0.6:
                result = f"同段已有近似内容（字符重合 {overlap:.2f}，跳过补回）"
                skipped += 1
            elif _already_present(c, [t for _s, t in fused]):
                result = "已存在（跳过插入）"
                skipped += 1
            else:
                fused[idx][1] = old.rstrip() + " " + chosen
                inserted += 1
                result = "已补回 ASR 缺失行"
        record.append({"id": rid, "t": d.get("t"), "verdict": verdict,
                       "a": d.get("asr", ""), "chosen": chosen, "result": result})

    # 可选规则：显式传入才应用，逐条记入审计
    rule_hits = 0
    for bad, good in rules:
        for i, (sec, txt) in enumerate(fused):
            if bad in txt:
                n = txt.count(bad)
                fused[i][1] = txt.replace(bad, good)
                rule_hits += n
                record.append({"id": "-", "t": sec, "verdict": "rule",
                               "a": bad, "chosen": good, "result": f"规则替换 ×{n}"})

    ts_lines = [f"[{s // 60:02d}:{s % 60:02d}] {t}" for s, t in fused if t.strip()]
    plain = "\n".join(t for _s, t in fused if t.strip()) + "\n"

    # 条数一致性护栏：doubt 的 id 是按顺序分配的，脚本升级/参数变化（如 --pad）
    # 会让分歧集合重排。裁决文件与存疑清单条数不符时几乎必然是拿旧裁决套新清单，
    # 会把 takeB 错配到别的分歧上（静默写错字）。这里只告警不阻断，交由使用者判断。
    warn = None
    if doubt and len(adj_by_id) != len(doubt):
        warn = (f"裁决 {len(adj_by_id)} 条 vs 存疑 {len(doubt)} 条不一致："
                "doubt 可能已重排，请重新裁决后再回填")

    md = ["# 回填记录", "",
          f"- 裁决条目：{len(adj_by_id)} ｜ 已替换：{applied} ｜ 补回：{inserted} ｜ "
          f"前序已订正：{already} ｜ 未命中/未定位：{missed} ｜ 保留原字：{skipped} ｜ 规则替换：{rule_hits}",
          "- 底稿：`融合稿.txt`（未被覆盖）｜ 可回滚依据：`融合稿_带标注.txt`",
          "- 未命中一律保留原字，不猜测填充；替换未做语义改写。", "",
          "| id | 时间 | verdict | 原(A) | 订正为 | 结果 |",
          "|---|---|---|---|---|---|"]
    if warn:
        md.insert(3, f"- ⚠️ **{warn}**")
    for r in record:
        md.append(f"| {r['id']} | {r.get('t', '')} | {r.get('verdict', '')} | "
                  f"{str(r.get('a', '')).replace('|', '／')[:24]} | "
                  f"{str(r.get('chosen', '')).replace('|', '／')[:24]} | {r['result']} |")

    if not args.dry_run:
        dst.mkdir(parents=True, exist_ok=True)
        (dst / "全订正稿_带时间戳.txt").write_text("\n".join(ts_lines) + "\n", encoding="utf-8")
        (dst / "全订正稿.txt").write_text(plain, encoding="utf-8")
        (dst / "回填记录.md").write_text("\n".join(md) + "\n", encoding="utf-8")

    print(json.dumps({
        "ok": True, "adjudications": len(adj_by_id), "applied": applied,
        "inserted": inserted, "missed": missed, "skipped": skipped, "already": already,
        "ruleHits": rule_hits, "segments": len(fused),
        "chars": sum(len(t) for _s, t in fused),
        "dryRun": args.dry_run, "outDir": str(dst),
        **({"warning": warn} if warn else {}),
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
