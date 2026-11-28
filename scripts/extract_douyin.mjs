#!/usr/bin/env node
/**
 * douyin-content-reader · 入口脚本（免登录 / 不复用 cookie）
 *
 * 自包含实现：仅依赖 Node 内置能力（fetch / WebSocket / child_process / stream）。
 * 不依赖任何 npm 包、不需要 playwright、不读用户任何浏览器 cookie、不做模拟登录。
 *
 * 原理：启动一个「临时空白 profile」的 Chrome（mkdtemp），以游客身份打开视频页，
 *       截获页面自己发出的 aweme/v1/web/aweme/detail 接口响应，拿到完整视频数据后下载。
 *
 * 三步产出：
 *   1) 视频元数据 + 全量互动统计（赞/评/藏/转/分享）
 *   2) 视频 MP4（渐进式单文件，带音轨，首选通道）
 *   3) 逐字稿：优先 API 字幕（subtitle_infos 里的 VTT，零误差）；若无则留空，
 *      由配套的 ocr_transcript.py 走「烧录字幕 OCR」兜底。
 *
 * 输出契约：stdout 一定是一段 JSON。进度一律走 stderr。
 * 退出码：0 成功；2 解析成功但没写出 MP4；1 执行失败。
 *
 * 用法：
 *   node scripts/extract_douyin.mjs "<抖音分享文本或链接>"
 *   node scripts/extract_douyin.mjs --out-dir <目录> "<分享文本>"
 */
import { spawn } from "node:child_process";
import { createWriteStream, existsSync, statSync, writeFileSync } from "node:fs";
import { mkdir, mkdtemp, rm, unlink } from "node:fs/promises";
import { tmpdir } from "node:os";
import { basename, join, resolve } from "node:path";
import { Readable } from "node:stream";
import { pipeline } from "node:stream/promises";

// ---------------------------------------------------------------- 常量
const DEFAULT_USER_AGENT =
  "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 " +
  "(KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36";
const MOBILE_USER_AGENT =
  "Mozilla/5.0 (iPhone; CPU iPhone OS 18_3 like Mac OS X) AppleWebKit/605.1.15 " +
  "(KHTML, like Gecko) Version/18.3 Mobile/15E148 Safari/604.1";

const DOUYIN_HOST_PATTERN = /(^|\.)(douyin|iesdouyin)\.com$/i;
const DEFAULT_OUT_DIR = "douyin_out";

const HELP = [
  "用法：node scripts/extract_douyin.mjs [--mode l0|l2] [--out-dir <目录>] \"<抖音分享文本或链接>\"",
  "",
  "模式：",
  "  --mode l0   默认。仅截获接口，产出 meta.json（互动数据+章节摘要+权威词），不下载视频",
  "  --mode l2   追加下载 MP4，供 ASR/OCR 融合兜底",
  "",
  "参数：",
  "  --out-dir <目录>   输出根目录，默认 ./douyin_out/<videoId>/",
  "  --headed           有头模式启动浏览器（排查用）",
  "  --timeout <毫秒>   浏览器抓取等待上限，默认 45000",
  "  -h, --help         显示本帮助",
].join("\n");

// ---------------------------------------------------------------- 小工具
function log(message) {
  process.stderr.write(`[douyin] ${message}\n`);
}
function emit(payload, exitCode) {
  process.stdout.write(`${JSON.stringify(payload, null, 2)}\n`);
  if (exitCode) process.exitCode = exitCode;
}
function shorten(value, maxLength) {
  const compact = String(value ?? "").replace(/\s+/g, " ").trim();
  return compact.length <= maxLength ? compact : `${compact.slice(0, maxLength)}...`;
}
function sanitizeName(input) {
  const cleaned = String(input ?? "")
    .replace(/[<>:"/\\|?*\u0000-\u001F]/g, " ")
    .replace(/\s+/g, " ")
    .trim()
    .slice(0, 120);
  return cleaned || "douyin-video";
}
function recordValue(value) {
  return value && typeof value === "object" && !Array.isArray(value) ? value : null;
}
function stringValue(value) {
  return typeof value === "string" ? value.trim() : "";
}
function numberValue(value) {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}
function getPath(record, path) {
  let current = record;
  for (const segment of path) {
    const currentRecord = recordValue(current);
    if (!currentRecord) return undefined;
    current = currentRecord[segment];
  }
  return current;
}
function firstUrl(value) {
  if (typeof value === "string" && value.startsWith("http")) return value;
  if (Array.isArray(value)) {
    return value.find((item) => typeof item === "string" && item.startsWith("http")) ?? null;
  }
  return null;
}
function findUrlByPattern(node, pattern, seen = new WeakSet()) {
  if (!node) return null;
  if (typeof node === "string") return pattern.test(node) ? node : null;
  if (typeof node !== "object") return null;
  if (seen.has(node)) return null;
  seen.add(node);
  const values = Array.isArray(node) ? node : Object.values(node);
  for (const value of values) {
    const match = findUrlByPattern(value, pattern, seen);
    if (match) return match;
  }
  return null;
}
function extractDouyinUrl(input) {
  const text = String(input ?? "").trim();
  if (!text) return null;
  const matches = text.match(/https?:\/\/[^\s，。！？、；：）】》”’]+/gi) ?? [];
  for (const match of matches) {
    const cleaned = match.replace(/[)\]}>,'"!?:;，。！？、；：）】》”’]+$/g, "");
    try {
      const parsed = new URL(cleaned);
      if (parsed.protocol.startsWith("http") && DOUYIN_HOST_PATTERN.test(parsed.hostname)) {
        return parsed.toString();
      }
    } catch {
      // 继续扫描下一段候选链接。
    }
  }
  return null;
}
function parseDouyinShareText(rawInput) {
  const withoutUrl = String(rawInput ?? "")
    .replace(/https?:\/\/[^\s，。！？、；：）】》”’]+/gi, " ")
    .replace(/\s+/g, " ")
    .trim();
  const bracketTitle = withoutUrl.match(/【([^】]{2,80})】/)?.[1]?.trim();
  const normalized = withoutUrl
    .replace(/^\S+\s*/, "")
    .replace(/复制打开抖音[，,]?\s*/, "")
    .replace(/看看【([^】]+)】/, "")
    .replace(/\d{1,2}\/\d{1,2}.*$/g, "")
    .replace(/\s+/g, " ")
    .trim();
  return {
    title: bracketTitle || normalized.split(/[#。！？!?]/)[0]?.trim() || "抖音分享视频",
    description: normalized || bracketTitle || "",
  };
}
function extractVideoIdFromUrl(url) {
  // 视频：纯数字 ID；图文笔记：字母+数字混排 ID（如 /note/PvNUsjuueZM）
  return url.match(/\/video\/(\d+)/)?.[1]
    ?? url.match(/\/share\/video\/(\d+)/)?.[1]
    ?? url.match(/\/note\/([A-Za-z0-9]+)/i)?.[1]
    ?? url.match(/\/share\/note\/([A-Za-z0-9]+)/i)?.[1]
    ?? null;
}

// ---------------------------------------------------------------- HTTP 解析
async function resolveRedirectChain(inputUrl, maxHops = 10) {
  let currentUrl = inputUrl;
  const chain = [];
  for (let index = 0; index < maxHops; index += 1) {
    const response = await fetch(currentUrl, {
      headers: { accept: "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8", "user-agent": MOBILE_USER_AGENT },
      method: "GET",
      redirect: "manual",
    });
    const location = response.headers.get("location");
    chain.push({ location, status: response.status, url: currentUrl });
    if (![301, 302, 303, 307, 308].includes(response.status)) return { finalUrl: currentUrl, chain };
    if (!location) throw new Error(`抖音短链跳转缺少 location：${currentUrl}`);
    currentUrl = new URL(location, currentUrl).toString();
  }
  throw new Error(`抖音短链跳转次数过多：${inputUrl}`);
}
async function fetchMobileText(url) {
  const response = await fetch(url, {
    headers: { accept: "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8", "user-agent": MOBILE_USER_AGENT },
    redirect: "follow",
  });
  if (!response.ok) throw new Error(`移动端分享页请求失败：${response.status}`);
  return response.text();
}
function extractRouterData(html) {
  const marker = "window._ROUTER_DATA = ";
  const start = html.indexOf(marker);
  if (start === -1) throw new Error("移动端分享页没有 window._ROUTER_DATA。");
  const afterMarker = html.slice(start + marker.length);
  const end = afterMarker.indexOf("</script>");
  if (end === -1) throw new Error("移动端分享页 _ROUTER_DATA 脚本不完整。");
  return JSON.parse(afterMarker.slice(0, end).trim());
}
function pickVideoPageData(routerData) {
  const loaderData = recordValue(recordValue(routerData)?.loaderData);
  return loaderData?.["video_(id)/page"] ?? loaderData?.video_page ?? loaderData?.video ?? null;
}
async function parseMobileShareVideo(inputUrl) {
  const redirectInfo = await resolveRedirectChain(inputUrl);
  const videoId =
    extractVideoIdFromUrl(redirectInfo.finalUrl) ||
    redirectInfo.chain.map((e) => extractVideoIdFromUrl(e.location ?? "")).find(Boolean);
  if (!videoId) throw new Error("未能从抖音短链解析出视频 ID。");
  const shareUrl = `https://www.iesdouyin.com/share/video/${videoId}/?from_ssr=1`;
  const routerData = extractRouterData(await fetchMobileText(shareUrl));
  const pageData = pickVideoPageData(routerData);
  const itemList = getPath(recordValue(pageData) ?? {}, ["videoInfoRes", "item_list"]);
  const firstItem = Array.isArray(itemList) ? recordValue(itemList[0]) : null;
  const videoUri = stringValue(recordValue(recordValue(firstItem?.video)?.play_addr)?.uri);
  // 图文笔记没有 video 轨，videoUri 必然为空：不能在这里直接判失败，
  // 否则整条解析链在拿到 aweme 数据前就被挡掉（isImageNote 分支永远走不到）。
  const imageCount = Array.isArray(firstItem?.images) ? firstItem.images.length : 0;
  if (!firstItem || (!videoUri && imageCount === 0)) {
    throw new Error("移动端分享页没有返回可用的视频播放地址。");
  }
  return { aweme: firstItem, videoId, finalUrl: shareUrl, videoUri };
}

// ---------------------------------------------------------------- 浏览器回退（CDP，零依赖，空白 profile）
const CHROME_CANDIDATES = [
  "C:/Program Files/Google/Chrome/Application/chrome.exe",
  "C:/Program Files (x86)/Google/Chrome/Application/chrome.exe",
  "C:/Program Files/Microsoft/Edge/Application/msedge.exe",
  "C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe",
  "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
  "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
  "/usr/bin/google-chrome",
  "/usr/bin/chromium",
  "/usr/bin/chromium-browser",
];
function findBrowserExecutable() {
  const fromEnv = process.env.DOUYIN_CHROME_PATH?.trim();
  if (fromEnv && existsSync(fromEnv)) return fromEnv;
  return CHROME_CANDIDATES.find((c) => existsSync(c)) ?? null;
}
class CdpSession {
  constructor(webSocketUrl) {
    this.ws = new WebSocket(webSocketUrl);
    this.nextId = 0;
    this.pending = new Map();
    this.listeners = new Set();
    this.ready = new Promise((resolveReady, rejectReady) => {
      this.ws.addEventListener("open", () => resolveReady());
      this.ws.addEventListener("error", () => rejectReady(new Error("CDP WebSocket 连接失败。")));
    });
    this.ws.addEventListener("message", (event) => {
      let message;
      try {
        message = JSON.parse(typeof event.data === "string" ? event.data : String(event.data));
      } catch {
        return;
      }
      if (message.id && this.pending.has(message.id)) {
        const { resolvePromise, rejectPromise } = this.pending.get(message.id);
        this.pending.delete(message.id);
        if (message.error) rejectPromise(new Error(JSON.stringify(message.error)));
        else resolvePromise(message.result);
        return;
      }
      for (const listener of this.listeners) listener(message);
    });
  }
  send(method, params = {}, sessionId) {
    const id = ++this.nextId;
    const payload = { id, method, params };
    if (sessionId) payload.sessionId = sessionId;
    this.ws.send(JSON.stringify(payload));
    return new Promise((resolvePromise, rejectPromise) => {
      this.pending.set(id, { resolvePromise, rejectPromise });
    });
  }
  onEvent(listener) { this.listeners.add(listener); }
  close() { try { this.ws.close(); } catch { /* 已关闭 */ } }
}
async function waitForDebuggerEndpoint(port, timeoutMs) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const response = await fetch(`http://127.0.0.1:${port}/json/version`);
      if (response.ok) return await response.json();
    } catch { /* 端口未就绪，继续等 */ }
    await new Promise((r) => setTimeout(r, 250));
  }
  throw new Error("浏览器调试端口未就绪。");
}
// ---------------------------------------------------------------- 图文笔记（DOM 提取）
// 图文页（/note/）不发 /aweme/v1/web/aweme/detail/ 请求，作品主体只存在于渲染后的
// DOM 里；videoInfoRes / SSR_RENDER_DATA 都不含 aweme 数据。因此单独走 DOM 抽取，
// 再把结果合成为 aweme 形状的对象，让下游 extractMeta / isImageNote 全部复用。
const NOTE_DOM_EXPR = `(() => {
  const clean = (s) => (s || "").replace(/\\u200b/g, "").trim();
  const toNum = (s) => {
    const t = clean(s).replace(/[^\\d.万亿]/g, "");
    if (!t) return 0;
    if (t.includes("万")) return Math.round(parseFloat(t) * 10000);
    if (t.includes("亿")) return Math.round(parseFloat(t) * 100000000);
    return Math.round(parseFloat(t) || 0);
  };
  const pickE2E = (k) => { const el = document.querySelector('[data-e2e="' + k + '"]'); return el ? clean(el.innerText) : ""; };
  const images = [...new Set([...document.querySelectorAll("img")]
    .map((i) => i.currentSrc || i.src)
    .filter((s) => /douyinpic\\.com/.test(s) && /aweme[-_]images/.test(s)))];
  const lines = (document.body.innerText || "").split("\\n").map(clean);
  let author = "", fansDigg = "", publishTime = "", desc = "";
  for (let i = 0; i < lines.length; i += 1) {
    const flat = lines[i].replace(/\\s/g, "");
    if (!fansDigg && /^粉丝[\\d.万亿]+获赞[\\d.万亿]+/.test(flat)) {
      fansDigg = flat;
      for (let j = i - 1; j >= 0; j -= 1) { if (lines[j]) { author = lines[j]; break; } }
      const STOP = /^(展开|收起|发布时间[:：]|相关推荐|评论\\()/;
      const SKIP = /^(关注|已关注|\\+ ?关注|私信|分享|收藏|举报|转发)$/;
      const buf = [];
      for (let j = i + 1; j < lines.length; j += 1) {
        const cur = lines[j];
        if (STOP.test(cur)) break;
        if (SKIP.test(cur)) continue;
        if (cur) buf.push(cur);
      }
      desc = buf.join("\\n");
    }
    const m = lines[i].match(/发布时间[:：]\\s*(\\d{4}-\\d{2}-\\d{2} \\d{2}:\\d{2}:\\d{2})/);
    if (m) publishTime = m[1];
  }
  const idMatch = location.href.match(/\\/(?:note|video)\\/([A-Za-z0-9]+)/i);
  const totalMatch = (document.body.innerText || "").match(/\\b(\\d+)\\/(\\d+)\\b/);
  return JSON.stringify({
    awemeId: idMatch ? idMatch[1] : "",
    author, fansDigg, desc, publishTime,
    images: images.slice(0, 60),
    totalHint: totalMatch ? Number(totalMatch[2]) : images.length,
    stats: {
      digg: toNum(pickE2E("video-player-digg")),
      comment: toNum(pickE2E("feed-comment-icon")),
      collect: toNum(pickE2E("video-player-collect")),
      share: toNum(pickE2E("video-player-share")),
    },
  });
})()`;

function noteToAweme(note) {
  const fansMatch = String(note.fansDigg || "").match(/粉丝([\d.万亿]+)获赞([\d.万亿]+)/);
  const parseCn = (raw) => {
    const t = String(raw || "").replace(/[^\d.万亿]/g, "");
    if (!t) return 0;
    const num = parseFloat(t);
    if (!Number.isFinite(num)) return 0;
    if (t.includes("万")) return Math.round(num * 10000);
    if (t.includes("亿")) return Math.round(num * 100000000);
    return Math.round(num);
  };
  const createTime = note.publishTime
    ? Math.floor(new Date(String(note.publishTime).replace(" ", "T") + "+08:00").getTime() / 1000)
    : null;
  // item_title 当显示标题用：取文案首个句子，限 60 字（图文笔记的 desc 往往是
  // 上千字长文案，整段塞进 title 会让下游标题栏、文件名全部失控）。
  const firstSentence = String(note.desc || "").split("\n").map((s) => s.trim()).filter(Boolean)[0] || "";
  const shortTitle = (firstSentence.split(/[。！？!?]/)[0] || firstSentence).slice(0, 60);
  return {
    aweme_id: note.awemeId,
    desc: note.desc,
    item_title: shortTitle,
    create_time: Number.isFinite(createTime) ? createTime : null,
    aweme_type: 68, // 图文笔记
    author: {
      nickname: note.author,
      follower_count: fansMatch ? parseCn(fansMatch[1]) : 0,
      total_favorited: fansMatch ? parseCn(fansMatch[2]) : 0,
    },
    statistics: {
      digg_count: note.stats?.digg ?? 0,
      comment_count: note.stats?.comment ?? 0,
      collect_count: note.stats?.collect ?? 0,
      share_count: note.stats?.share ?? 0,
    },
    images: (note.images || []).map((url) => ({ url_list: [url] })),
  };
}

async function captureAwemeViaBrowser(inputUrl, options) {
  const executable = findBrowserExecutable();
  if (!executable) throw new Error("没有找到 Chrome 或 Edge。请安装其中一个，或用 DOUYIN_CHROME_PATH 指定。");

  // 关键：临时空白 profile，不读任何用户 cookie，以游客身份访问（不登录）。
  const userDataDir = await mkdtemp(join(tmpdir(), "douyin-nl-"));
  const port = 9000 + Math.floor(Math.random() * 900);
  const child = spawn(
    executable,
    [
      options.headed ? "--headless=false" : "--headless=new",
      `--remote-debugging-port=${port}`,
      `--user-data-dir=${userDataDir}`,
      "--remote-allow-origins=*",
      "--no-first-run",
      "--no-default-browser-check",
      "--disable-gpu",
      "--disable-background-networking",
      "--disable-component-update",
      "--disable-sync",
      "--mute-audio",
      "--window-size=1280,720",
      "about:blank",
    ],
    { stdio: ["ignore", "ignore", "ignore"], windowsHide: true },
  );

  const captured = { aweme: null, videoUrls: [], audioUrls: [] };
  let cdp = null, sessionId = null, targetId = null;
  try {
    const version = await waitForDebuggerEndpoint(port, 30_000);
    cdp = new CdpSession(version.webSocketDebuggerUrl);
    await cdp.ready;
    ({ targetId } = await cdp.send("Target.createTarget", { url: "about:blank" }));
    const attached = await cdp.send("Target.attachToTarget", { targetId, flatten: true });
    sessionId = attached.sessionId;
    cdp.onEvent(async (message) => {
      if (message.method !== "Network.responseReceived" || message.sessionId !== sessionId) return;
      const responseUrl = message.params.response.url;
      const requestId = message.params.requestId;
      if (responseUrl.includes("/aweme/v1/web/aweme/detail/")) {
        try {
          const body = await cdp.send("Network.getResponseBody", { requestId }, sessionId);
          const json = JSON.parse(body.body);
          const detail = recordValue(json.aweme_detail);
          // 图文笔记没有 video 字段，不能以此判空：只要有 aweme_id 就是有效作品数据。
          if (detail?.aweme_id && !captured.aweme) {
            captured.aweme = detail;
            log("已截获视频详情接口（游客态）。");
          }
        } catch { /* 抖音会重试或中断详情请求，单次失败直接忽略 */ }
      }
      if (/douyinvod\.com\/.+media-video/i.test(responseUrl)) captured.videoUrls.push(responseUrl);
      if (/douyinvod\.com\/.+media-audio/i.test(responseUrl)) captured.audioUrls.push(responseUrl);
    });
    await cdp.send("Network.enable", { maxResourceBufferSize: 256 * 1024 * 1024, maxTotalBufferSize: 512 * 1024 * 1024 }, sessionId);
    await cdp.send("Page.enable", {}, sessionId);
    await cdp.send("Page.navigate", { url: inputUrl }, sessionId);
    const deadline = Date.now() + options.timeoutMs;
    while (Date.now() < deadline && !captured.aweme) {
      await new Promise((r) => setTimeout(r, 400));
    }
    if (!captured.aweme) {
      try {
        const evaluated = await cdp.send("Runtime.evaluate", {
          expression: "JSON.stringify((window.SSR_RENDER_DATA && window.SSR_RENDER_DATA.app) || null)",
          returnByValue: true,
        }, sessionId);
        const raw = evaluated.result?.value;
        if (raw && raw !== "null") {
          const app = JSON.parse(raw);
          const found = findAwemeDetail(app);
          if (found) captured.aweme = found;
        }
      } catch { /* 拿不到就算了 */ }
    }
    // 图文笔记没有 aweme/detail 请求，SSR 容器也不含作品数据 → 从渲染后的 DOM 抽
    let note = null;
    if (!captured.aweme) {
      try {
        const evaluated = await cdp.send("Runtime.evaluate", {
          expression: NOTE_DOM_EXPR, returnByValue: true,
        }, sessionId);
        const raw = evaluated.result?.value;
        if (raw && raw !== "null") {
          const parsedNote = JSON.parse(raw);
          if (parsedNote?.images?.length) note = parsedNote;
        }
      } catch { /* DOM 提取失败按通用错误处理 */ }
    }
    if (!captured.aweme && !note) {
      throw new Error("未能从抖音页面解析到视频数据，可能是链接失效、页面结构变化或触发了访问限制。");
    }
    let finalUrl = inputUrl;
    try {
      const urlResult = await cdp.send("Runtime.evaluate", { expression: "location.href", returnByValue: true }, sessionId);
      finalUrl = urlResult.result?.value || inputUrl;
    } catch { /* 保留原始链接 */ }
    if (!captured.aweme && note) {
      captured.aweme = noteToAweme(note);
      captured.note = note;
      log(`已从 DOM 提取图文笔记（${note.images.length} 张图）。`);
    }
    return { aweme: captured.aweme, finalUrl, captured };
  } finally {
    if (cdp && targetId) { try { await cdp.send("Target.closeTarget", { targetId }); } catch { /* 已关 */ } }
    cdp?.close();
    child.kill();
    await rm(userDataDir, { recursive: true, force: true }).catch(() => {});
  }
}
function findAwemeDetail(node, seen = new WeakSet()) {
  if (!node || typeof node !== "object") return null;
  if (seen.has(node)) return null;
  seen.add(node);
  const record = node;
  // 图文笔记 aweme 没有 video 字段，判据放宽到「有 aweme_id 且带 media 信息」。
  const hasMedia = Boolean(recordValue(record.video)) || Array.isArray(record.images);
  if (record.aweme_id && hasMedia) return record;
  for (const key of ["aweme_detail", "awemeDetail"]) {
    const candidate = recordValue(record[key]);
    const media = candidate && (recordValue(candidate.video) || Array.isArray(candidate.images));
    if (candidate?.aweme_id && media) return candidate;
  }
  for (const value of Object.values(record)) {
    const match = findAwemeDetail(value, seen);
    if (match) return match;
  }
  return null;
}

// ---------------------------------------------------------------- 下载
function buildProgressivePlayUrl(videoUri, ratio = "720p") {
  const url = new URL("https://aweme.snssdk.com/aweme/v1/play/");
  url.searchParams.set("video_id", videoUri);
  url.searchParams.set("ratio", ratio);
  url.searchParams.set("line", "0");
  return url.toString();
}
async function resolveMediaRedirect(playUrl) {
  const response = await fetch(playUrl, {
    headers: { accept: "*/*", range: "bytes=0-0", referer: "https://www.iesdouyin.com/", "user-agent": MOBILE_USER_AGENT },
    method: "GET",
    redirect: "manual",
  });
  const location = response.headers.get("location");
  if (!location) throw new Error("未能解析视频媒体跳转地址。");
  return new URL(location, playUrl).toString();
}
async function downloadFile(url, outputPath, referer) {
  const response = await fetch(url, {
    headers: { accept: "*/*", referer: referer ?? "https://www.douyin.com/", "user-agent": DEFAULT_USER_AGENT },
    redirect: "follow",
  });
  if (!response.ok || !response.body) throw new Error(`视频下载失败：${response.status} ${response.statusText}`);
  await pipeline(Readable.fromWeb(response.body), createWriteStream(outputPath));
}
function resolveFfmpegBinary() {
  const fromEnv = process.env.DOUYIN_FFMPEG_PATH?.trim();
  if (fromEnv && existsSync(fromEnv)) return fromEnv;
  return null;
}
async function mergeMediaTracks(videoPath, audioPath, outputPath) {
  const ffmpegBinary = resolveFfmpegBinary() ?? "ffmpeg";
  await new Promise((resolvePromise, rejectPromise) => {
    const child = spawn(ffmpegBinary, ["-y", "-i", videoPath, "-i", audioPath, "-c", "copy", outputPath], { stdio: "ignore", windowsHide: true });
    child.on("exit", (code) => (code === 0 ? resolvePromise() : rejectPromise(new Error(`ffmpeg 退出码 ${code}`))));
    child.on("error", (error) => rejectPromise(error));
  });
}
function extractMediaUrls(aweme, captured) {
  const video = recordValue(aweme.video) ?? {};
  return {
    dashAudio:
      findUrlByPattern(video.bit_rate, /(media-audio|audio-und-mp4a|mime_type=audio)/i) ||
      (captured?.audioUrls?.length ? captured.audioUrls.at(-1) : null),
    dashVideo:
      firstUrl(getPath(video, ["play_addr_h264", "url_list"])) ||
      firstUrl(getPath(video, ["play_addr", "url_list"])) ||
      firstUrl(getPath(video, ["play_addr_265", "url_list"])) ||
      (captured?.videoUrls?.length ? captured.videoUrls.at(-1) : null),
    progressive:
      firstUrl(getPath(video, ["download_addr", "url_list"])) ||
      firstUrl(getPath(video, ["download_suffix_logo_addr", "url_list"])) ||
      findUrlByPattern(video, /watermark=1/i),
  };
}
async function saveNoteImages(aweme, outputDir) {
  // 图文笔记没有 MP4，产出的是 N 张图；命名固定 01..NN 保证与页码顺序一致，
  // 下游 OCR 与排版都按文件名排序，不依赖接口返回顺序。
  const dir = join(outputDir, "images");
  await mkdir(dir, { recursive: true });
  const saved = [];
  const images = Array.isArray(aweme.images) ? aweme.images : [];
  for (const [i, img] of images.entries()) {
    const url = firstUrl(img?.url_list) || firstUrl(img?.url) || stringValue(img?.uri);
    if (!url) { saved.push({ page: i + 1, ok: false, error: "无可用图片地址" }); continue; }
    try {
      const response = await fetch(url, {
        headers: { accept: "image/avif,image/webp,image/*,*/*;q=0.8", referer: "https://www.douyin.com/", "user-agent": DEFAULT_USER_AGENT },
        redirect: "follow",
      });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const buf = Buffer.from(await response.arrayBuffer());
      if (!buf.length) throw new Error("空响应");
      const name = `${String(i + 1).padStart(2, "0")}.${sniffImageExt(buf)}`;
      writeFileSync(join(dir, name), buf);
      saved.push({ page: i + 1, ok: true, file: `images/${name}`, bytes: buf.length, url });
    } catch (error) {
      saved.push({ page: i + 1, ok: false, error: shorten(error.message, 120), url });
    }
  }
  return saved;
}
function sniffImageExt(buf) {
  if (buf[0] === 0xff && buf[1] === 0xd8) return "jpg";
  if (buf.subarray(0, 4).toString("latin1") === "RIFF") return "webp";
  if (buf[0] === 0x89 && buf[1] === 0x50) return "png";
  if (buf[0] === 0x47 && buf[1] === 0x49) return "gif";
  return "jpg";
}
async function saveMedia({ aweme, captured, outputDir, videoUri }) {
  // 固定短文件名：抖音标题常达 120+ 字，中文长路径会让 ffmpeg / bash 处理失败。
  const outputBase = join(outputDir, "video");
  const target = join(outputDir, "video.mp4");
  const uri = videoUri || stringValue(getPath(recordValue(aweme.video) ?? {}, ["play_addr", "uri"]));
  if (uri) {
    try {
      const mediaUrl = await resolveMediaRedirect(buildProgressivePlayUrl(uri));
      await downloadFile(mediaUrl, target, "https://www.iesdouyin.com/");
      return { savedPath: target, strategy: "progressive-single-file" };
    } catch (error) {
      log(`单文件通道失败，继续尝试其他通道：${shorten(error.message, 120)}`);
    }
  }
  const media = extractMediaUrls(aweme, captured);
  if (media.progressive) {
    try {
      await downloadFile(media.progressive, target);
      return { savedPath: target, strategy: "download-addr" };
    } catch (error) { log(`download_addr 通道失败：${shorten(error.message, 120)}`); }
  }
  if (media.dashVideo && media.dashAudio) {
    const videoPart = `${outputBase}.video.mp4`;
    const audioPart = `${outputBase}.audio.m4a`;
    await downloadFile(media.dashVideo, videoPart);
    await downloadFile(media.dashAudio, audioPart);
    try {
      await mergeMediaTracks(videoPart, audioPart, target);
      await Promise.allSettled([unlink(videoPart), unlink(audioPart)]);
      return { savedPath: target, strategy: "dash-merged" };
    } catch { return { savedPath: null, strategy: "dash-parts-only" }; }
  }
  if (media.dashVideo || media.dashAudio) {
    if (media.dashVideo) await downloadFile(media.dashVideo, `${outputBase}.video.mp4`);
    if (media.dashAudio) await downloadFile(media.dashAudio, `${outputBase}.audio.m4a`);
    return { savedPath: null, strategy: "dash-parts-only" };
  }
  return { savedPath: null, strategy: null };
}

// ---------------------------------------------------------------- 逐字稿：API 字幕层（优先）
function parseVtt(content) {
  const lines = content.split(/\r?\n/);
  const out = [];
  for (let line of lines) {
    line = line.trim();
    if (!line) continue;
    if (line.startsWith("WEBVTT")) continue;
    if (line.startsWith("NOTE")) continue;
    if (/^\d{2}:\d{2}:\d{2}[\.,]\d{3}\s*-->\s*\d{2}:\d{2}:\d{2}/.test(line)) continue;
    if (/^\d+$/.test(line)) continue;
    if (line.startsWith("<") && !/[\u4e00-\u9fff]/.test(line)) continue;
    const clean = line.replace(/<[^>]+>/g, "").trim();
    if (clean && clean.length > 1) out.push(clean);
  }
  return out.join("\n");
}
async function fetchApiSubtitle(aweme) {
  const subtitleInfos = Array.isArray(aweme.subtitle_infos) ? aweme.subtitle_infos : [];
  if (!subtitleInfos.length) return { text: "", url: null };
  let target = null;
  for (const info of subtitleInfos) {
    const url = info.Url || info.url;
    const lang = (info.LanguageCodeName || info.languageCodeName || "").toLowerCase();
    if (!url) continue;
    if (lang.includes("zh") || lang.includes("cn") || lang.includes("chinese")) { target = url; break; }
    if (!target) target = url;
  }
  if (!target) return { text: "", url: null };
  try {
    const resp = await fetch(target, { headers: { "user-agent": DEFAULT_USER_AGENT, referer: "https://www.douyin.com/" }, redirect: "follow" });
    if (!resp.ok) return { text: "", url: null };
    const content = await resp.text();
    const text = parseVtt(content);
    return { text: text && text.length > 10 ? text : "", url: target };
  } catch { return { text: "", url: null }; }
}

// ---------------------------------------------------------------- 元数据抽取
/**
 * 权威文本：接口自带的「文字原稿」，非识别产物，零误差。
 * 只保留完整中文词组（>=2 字），不做 2-gram 泛化——实测 2-gram 词典过宽
 * 会把「没有命」误判为命中，反而污染融合裁决。
 */
function buildAuthority(aweme) {
  const chapters = [];
  const terms = new Set();

  // 只收「完整短语」：章节标题、章节摘要、搜索词、话题标签、按标点切出的短句。
  // 中文无空格，绝不能用定长正则切词——会把长句剁成无意义碎片。
  const addPhrase = (raw) => {
    const s = stringValue(raw);
    if (!s) return;
    for (const part of s.split(/[^\u4e00-\u9fff]+/)) {
      if (part.length >= 2 && part.length <= 12) terms.add(part);
    }
    // 长句按中文标点再切一次，保留短分句
    for (const part of s.split(/[，。！？；、\n\r,.!?;]/)) {
      const cn = part.replace(/[^\u4e00-\u9fff]/g, "");
      if (cn.length >= 2 && cn.length <= 12) terms.add(cn);
    }
  };

  addPhrase(aweme.desc);
  addPhrase(aweme.caption);
  for (const c of (Array.isArray(aweme.chapter_list) ? aweme.chapter_list : [])) {
    const row = recordValue(c) ?? {};
    const item = {
      desc: stringValue(row.desc),
      detail: stringValue(row.detail),
      timestamp: numberValue(row.timestamp),
    };
    chapters.push(item);
    addPhrase(item.desc);
    addPhrase(item.detail);
  }
  const suggestWords = [];
  for (const sg of (Array.isArray(aweme.suggest_words?.suggest_words) ? aweme.suggest_words.suggest_words : [])) {
    for (const w of (Array.isArray(recordValue(sg)?.words) ? recordValue(sg).words : [])) {
      const word = stringValue(recordValue(w)?.word);
      if (word) { suggestWords.push(word); addPhrase(word); }
    }
  }
  const hashtags = [];
  for (const t of (Array.isArray(aweme.text_extra) ? aweme.text_extra : [])) {
    const h = stringValue(recordValue(t)?.hashtag_name);
    if (h) { hashtags.push(h); addPhrase(h); }
  }
  return { terms: [...terms].slice(0, 300), chapters, suggestWords, hashtags };
}
function extractMeta(aweme, share) {
  const stats = recordValue(aweme.statistics) ?? {};
  const author = recordValue(aweme.author) ?? {};
  const video = recordValue(aweme.video) ?? {};
  const authority = buildAuthority(aweme);
  return {
    title: stringValue(aweme.item_title) || stringValue(aweme.desc) || share.title || "",
    author: stringValue(author.nickname) || stringValue(author.uid) || "未知作者",
    awemeId: stringValue(aweme.aweme_id) || "",
    description: stringValue(aweme.desc) || share.description,
    createTime: numberValue(aweme.create_time) ?? null,
    durationMs: numberValue(video.duration) ?? null,
    stats: {
      digg: numberValue(stats.digg_count) ?? 0,
      comment: numberValue(stats.comment_count) ?? 0,
      collect: numberValue(stats.collect_count) ?? 0,
      share: numberValue(stats.share_count) ?? 0,
    },
    hasApiSubtitle: Array.isArray(aweme.subtitle_infos) && aweme.subtitle_infos.length > 0,
    subtitleTrackCount: Array.isArray(aweme.subtitle_infos) ? aweme.subtitle_infos.length : 0,
    authority,
  };
}

// ---------------------------------------------------------------- 入口
function parseArgs(argv) {
  let outDir, mode = "l0", headed = false, timeoutMs = 45_000;
  const rest = [];
  for (let i = 0; i < argv.length; i += 1) {
    const token = argv[i];
    if (token === "-h" || token === "--help") return null;
    if (token === "--headed") { headed = true; continue; }
    if (token === "--mode") {
      const value = argv[i + 1];
      if (!["l0", "l2"].includes(value)) throw new Error("--mode 只接受 l0 或 l2。");
      mode = value; i += 1; continue;
    }
    if (token.startsWith("--mode=")) {
      const value = token.slice("--mode=".length);
      if (!["l0", "l2"].includes(value)) throw new Error("--mode 只接受 l0 或 l2。");
      mode = value; continue;
    }
    if (token === "--out-dir") {
      const value = argv[i + 1];
      if (!value) throw new Error("--out-dir 后面需要跟一个目录路径。");
      outDir = value; i += 1; continue;
    }
    if (token.startsWith("--out-dir=")) { outDir = token.slice("--out-dir=".length); continue; }
    if (token === "--timeout") {
      const value = Number(argv[i + 1]);
      if (!Number.isFinite(value) || value <= 0) throw new Error("--timeout 需要跟一个正整数毫秒值。");
      timeoutMs = value; i += 1; continue;
    }
    rest.push(token);
  }
  return { outDir, mode, headed, timeoutMs, input: rest.join(" ").trim() };
}
function durationText(durationMs) {
  if (typeof durationMs !== "number") return null;
  const totalSec = Math.round(durationMs / 1000);
  return `${Math.floor(totalSec / 60)}分${totalSec % 60}秒`;
}
async function main() {
  if (typeof WebSocket !== "function") {
    emit({ ok: false, error: "当前 Node 版本过低（缺少内置 WebSocket）。请使用 Node.js 22 或更高版本。" }, 1);
    return;
  }
  let args;
  try { args = parseArgs(process.argv.slice(2)); }
  catch (error) { emit({ ok: false, error: error.message }, 1); return; }
  if (!args) { process.stdout.write(`${HELP}\n`); return; }
  if (!args.input) { process.stderr.write(`${HELP}\n`); process.exitCode = 1; return; }

  const inputUrl = extractDouyinUrl(args.input);
  if (!inputUrl) { emit({ ok: false, error: "请输入有效的抖音链接，或包含抖音链接的分享文本。", warnings: [] }, 1); return; }

  const rootDir = resolve(process.cwd(), args.outDir ?? DEFAULT_OUT_DIR);
  await mkdir(rootDir, { recursive: true });

  const warnings = [];
  const share = parseDouyinShareText(args.input);
  let parsed = null, videoUri = null;

  // 图文笔记链接（含 /note/）移动端 SSR 不含作品数据，走移动端视频解析必然在
  // 「拿不到数字视频 ID」处失败后才回退浏览器，多一次无效请求 + 一条误导 warning。
  // 因此显式分流：图文直接走浏览器游客态 DOM 抽取；其余先试移动端、失败再回退。
  const isNoteLink = /\/note\//i.test(inputUrl);
  if (isNoteLink) {
    try {
      const browser = await captureAwemeViaBrowser(inputUrl, args);
      parsed = { aweme: browser.aweme, finalUrl: browser.finalUrl, source: "browser" };
      warnings.push("图文笔记：已通过浏览器游客态 DOM 抽取完成解析（不登录、不复用 cookie）。");
      parsed.captured = browser.captured;
      log("图文笔记：浏览器 DOM 抽取完成。");
    } catch (browserError) {
      emit({
        ok: false,
        error: `图文笔记解析失败。浏览器回退原因：${shorten(browserError.message, 200)}`,
        warnings,
      }, 1);
      return;
    }
  } else {
    try {
      const mobile = await parseMobileShareVideo(inputUrl);
      parsed = { aweme: mobile.aweme, finalUrl: mobile.finalUrl, source: "mobile" };
      videoUri = mobile.videoUri;
      log("移动端分享页解析成功。");
    } catch (mobileError) {
      warnings.push(`移动端分享页静默解析失败。原因：${shorten(mobileError.message, 160)}`);
      log(`移动端路径失败：${shorten(mobileError.message, 120)}`);
      try {
        const browser = await captureAwemeViaBrowser(inputUrl, args);
        parsed = { aweme: browser.aweme, finalUrl: browser.finalUrl, source: "browser" };
        warnings.push("已回退到浏览器游客态抓取完成解析（不登录、不复用 cookie）。");
        parsed.captured = browser.captured;
      } catch (browserError) {
        emit({
          ok: false,
          error: `抖音页面解析失败。移动端原因：${shorten(mobileError.message, 160)}；浏览器回退原因：${shorten(browserError.message, 200)}`,
          warnings,
        }, 1);
        return;
      }
    }
  }

  const aweme = parsed.aweme;
  const meta = extractMeta(aweme, share);
  const durationMs = meta.durationMs;
  // 用 videoId 做目录名：短、稳定、批量不撞车（标题可能上百字）
  const outputDir = join(rootDir, meta.awemeId || `unknown-${Date.now()}`);
  await mkdir(outputDir, { recursive: true });

  // 逐字稿：L1 API 字幕轨优先（免下载、零误差）
  let transcript = "", transcriptSource = "none";
  const apiSub = await fetchApiSubtitle(aweme);
  if (apiSub.text) {
    transcript = apiSub.text;
    transcriptSource = "API字幕";
    log(`API 字幕提取成功（${transcript.length} 字）。`);
  } else if (args.mode === "l0") {
    warnings.push("无官方字幕轨：完整逐字稿需 --mode l2 下载视频后做 ASR+OCR 融合。");
  }

  const transcriptFile = transcript ? join(outputDir, "transcript_api.txt") : null;
  if (transcriptFile) writeFileSync(transcriptFile, transcript, "utf-8");

  // L2：视频下载 MP4 / 图文笔记下载 N 张图
  let savedPath = null, strategy = null, savedImages = [];
  // 图文笔记（aweme.images）没有 video 轨，三条下载通道都必然失败。
  // 提前识别给出结论，别让用户面对「未写出可用 MP4（策略：无）」这种无从下手的报错。
  const imageCount = Array.isArray(aweme.images) ? aweme.images.length : 0;
  const videoTrack = recordValue(aweme.video) ?? {};
  const hasVideoTrack = Boolean(
    stringValue(getPath(videoTrack, ["play_addr", "uri"])) ||
    firstUrl(getPath(videoTrack, ["play_addr", "url_list"])) ||
    firstUrl(getPath(videoTrack, ["download_addr", "url_list"]))
  );
  const isImageNote = imageCount > 0 && !hasVideoTrack;
  if (isImageNote) {
    if (args.mode === "l2") {
      try {
        savedImages = await saveNoteImages(aweme, outputDir);
        strategy = "note-images";
        const okCount = savedImages.filter((x) => x.ok).length;
        if (okCount < imageCount) {
          warnings.push(`图片下载 ${okCount}/${imageCount} 张成功，失败页见 meta.json 的 imageFiles。`);
        }
        warnings.push(`图文笔记：没有音轨，ASR 不适用。逐页文字请用 ocr_note_images.py（对 images/ 全图 OCR）。`);
      } catch (error) {
        warnings.push(`图片下载失败：${shorten(error.message, 200)}`);
      }
    } else {
      warnings.push(`这是图文笔记（${imageCount} 张图）：互动数据与正文已拿到；要下载图片请用 --mode l2。`);
    }
  } else if (args.mode === "l2") {
    try {
      const result = await saveMedia({ aweme, captured: parsed.captured ?? null, outputDir, videoUri });
      savedPath = result.savedPath;
      strategy = result.strategy;
    } catch (error) {
      warnings.push(`下载失败：${shorten(error.message, 200)}`);
    }
    if (!savedPath) warnings.push(`未写出可用 MP4（策略：${strategy ?? "无"}）。`);
  }

  // meta.json：融合层的权威词来源，单条与批量都读它
  const metaPath = join(outputDir, "meta.json");
  writeFileSync(metaPath, JSON.stringify({
    ...meta,
    durationText: durationText(durationMs),
    mode: args.mode,
    source: parsed.source,
    finalUrl: parsed.finalUrl,
    transcriptSource,
    transcriptChars: transcript.length,
    transcriptFile,
    savedPath,
    strategy,
    isImageNote,
    imageCount,
    imagesDir: savedImages.some((x) => x.ok) ? join(outputDir, "images") : null,
    imageFiles: savedImages,
    capturedAt: new Date().toISOString(),
    warnings,
  }, null, 2), "utf-8");

  const fileSizeBytes = savedPath && existsSync(savedPath) ? statSync(savedPath).size : null;
  const savedImageCount = savedImages.filter((x) => x.ok).length;
  // 低 token 契约：逐字稿全文不进 stdout，只给字数与文件路径。
  const okResult = args.mode === "l0"
    ? true
    : isImageNote ? savedImageCount > 0 : Boolean(savedPath);
  emit({
    ok: okResult,
    mode: args.mode,
    awemeId: meta.awemeId,
    title: meta.title,
    author: meta.author,
    durationText: durationText(durationMs),
    stats: meta.stats,
    chapters: meta.authority.chapters.map((c) => c.desc),
    authorityTermCount: meta.authority.terms.length,
    hasApiSubtitle: meta.hasApiSubtitle,
    transcriptSource,
    transcriptChars: transcript.length,
    transcriptFile,
    needsDownload: args.mode === "l0" && transcriptSource === "none" && !isImageNote,
    needsFusion: transcriptSource === "none" && Boolean(savedPath),
    outDir: outputDir,
    metaPath,
    savedPath,
    fileSizeMB: typeof fileSizeBytes === "number" ? Number((fileSizeBytes / 1024 / 1024).toFixed(2)) : null,
    strategy,
    isImageNote,
    imageCount,
    savedImageCount,
    imagesDir: savedImages.some((x) => x.ok) ? join(outputDir, "images") : null,
    warnings,
  }, args.mode === "l2" && !okResult ? 2 : 0);
}
main().catch((error) => {
  emit({ ok: false, error: error instanceof Error ? error.message : String(error), warnings: [] }, 1);
});
