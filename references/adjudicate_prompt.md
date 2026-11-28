# T3 存疑裁决 · LLM Prompt 模板

本文件定义融合层 T3 的裁决契约。**只把 `doubt.json` 灌给模型，绝不灌全文**——
典型一条 18 分钟视频约 5–8KB，批量时用 `_批次存疑清单.json` 攒批一次调用。

## 给模型的指令（复制使用）

```
你是中文口播字幕校对员。下面是一批「ASR 听音」与「OCR 看字」在同一时间片上的分歧。
两路错误来源互不相关：ASR 多为同音/近音字（方言、吐字不清），OCR 多为形近字或漏字。
字段说明：`asr`/`ocr` 是两版分歧文本，`before`/`after` 是前后各 10 字上下文，
`hints` 来自视频接口自带的文字原稿（章节标题、搜索词、话题标签），是零误差的裁决依据，
`ctxHint` 是「上下文拼词」命中的权威词，仅供参考，**不构成自动裁决依据**。

对每条返回一个 verdict：
- takeA   取 ASR 写法（例：ASR「沉没」对、OCR「沉默」错）
- takeB   取 OCR 写法（例：OCR「谬误」对、ASR「没有命误」错）
- concat  两路各对一半，拼成正确词；此时必须在 text 字段给出拼接结果
          （例：ASR「沉没成本,没有命误」+ OCR「沉默成本谬误」→「沉没成本谬误」）
- evasion 判定为作者故意打错字规避平台审核（谐音/形近替代）；
          **不要改字**，在 note 里写出推测原词，text 填 OCR 原字
- keep_both 证据不足，无法判定；两版并存交人工，note 写明疑点

判定原则（按优先级）：
1. `hints` 命中的写法优先；
2. 优先选能构成真实中文词/固定术语的写法（同音字错误最常见）；
3. 结合 `before` / `after` 的语义通顺度；
4. 无法确信时一律 keep_both，禁止猜测；
5. 严禁改写、润色、补充原文没有的内容。

只返回 JSON 数组，不要任何解释文字。每项格式：
{"id": 0, "verdict": "concat", "text": "沉没成本谬误", "note": "行为经济学固定术语，元数据含沉没成本"}

待裁决数据：
<粘贴 doubt.json 的 items 数组，或 _批次存疑清单.json 的 items>
```

## 回填

把模型返回的数组保存为 `adjudication.json`，然后：

```bash
python scripts/fuse_transcript.py <out_dir> --adjudication adjudication.json
```

脚本会重新生成 `融合稿.txt` / `修正记录.md` / `存疑清单.md`（并刷新 `融合稿_带标注.txt`）。
**非法或缺失的 id 一律保持存疑，不会猜测填充。**

> ⚠️ **「重新生成」不等于「裁决写进正文」**：正文只自动应用「单字→单字/双字」的
> 本地订正，长片段 / 多字裁决仅作为 `⚠ 建议订正` 留在 `融合稿_带标注.txt` 与
> `修正记录.md`，`融合稿.txt` 正文里的旧字仍在。要得到成品，接着跑内置命令：
>
> ```bash
> python scripts/finalize_transcript.py <out_dir>   # 回填 → 全订正稿 + 回填记录.md
> python scripts/typeset.py <out_dir>               # 排版 → 干净稿_排版.md
> ```
>
> 回填默认保护 concat 对齐错位、不覆盖融合稿、未命中一律跳过；视频专属校对规则
> 需显式 `--rules` 传入。详见 `SKILL.md` 的「正文替换边界」与「回填与排版」。

## 批量场景

`batch.py` 会把全批 `doubt.json` 合并为 `_批次存疑清单.json`（每条带 `videoId` / `videoDir`）。
**清单里的 `id` 是全局唯一裁决 id**（各视频原始 id 都从 0 开始，直接合并会重复），
`localId` 保留该视频内的原始 id。**裁决数组必须按这个全局 `id` 返回**，不要用
`localId`、不要自己重新编号。一次调用裁决全批，再按 `videoDir` 拆分回填：

```bash
python scripts/apply_batch_adjudication.py <out_dir> <adjudication.json>
python scripts/finalize_batch.py <out_dir>          # 批量回填 + 排版 → 干净稿_排版.md
```

> `apply_batch_adjudication.py` 会按 `localId` 把裁决写回各目录，保证与本地
> `doubt.json` 对应；旧清单（无 `localId`）按组内顺序兼容。
> `finalize_batch.py` 只处理已回填裁决的目录，未裁决项会跳过并提示。

## Token 预算参考

| 场景 | 灌给模型的内容 | 约 token |
|---|---|---|
| 单条 18 分钟视频 | 53 条存疑 × 上下文，约 7.5KB | ~2–3K |
| 20 条批量 | 攒批一次，约 150KB | ~40–50K |
| 对照：灌全文 | 8800 字 × 2 路 | ~12K/条，批量 240K+ |

结论：分层裁决把绝大部分分歧在**本地零 token** 处理掉，模型只看真正需要语义判断的部分。
