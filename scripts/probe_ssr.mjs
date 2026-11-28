#!/usr/bin/env node
// 移动端分享页 SSR 健康探测：确认 _ROUTER_DATA 里到底还有没有 videoInfoRes
//
// 背景：早期一条 HTTP GET 就能从 iesdouyin.com 的 window._ROUTER_DATA 读到
// videoInfoRes.item_list[0]（播放地址 / 图片列表 / 互动数据）。2026-11-12 复测
// 该字段已整体消失，只能回退浏览器 CDP 截获。本脚本用于日后复查是否恢复。
//
// 用法：
//   node scripts/probe_ssr.mjs                     # 跑内置视频 id 的 4 种组合
//   node scripts/probe_ssr.mjs 7705365804020584319 # 指定作品 id
//   node scripts/probe_ssr.mjs --kind note 7665691739247676706
//
// 退出码：0 = 至少一种组合拿到了 item_list；2 = 全部拿不到（SSR 仍失效）

const MOBILE_UA = "Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/119.0.0.0 Mobile Safari/537.36";
const IOS_UA = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1";
const DESKTOP_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36";

const argv = process.argv.slice(2);
let kind = "video";
const rest = [];
for (let i = 0; i < argv.length; i += 1) {
  if (argv[i] === "--kind") { kind = argv[i + 1]; i += 1; }
  else rest.push(argv[i]);
}
const id = rest[0] || "7705365804020584319";

const cases = [
  ["移动端 UA + from_ssr=1", MOBILE_UA, true],
  ["移动端 UA 无参数", MOBILE_UA, false],
  ["iOS UA + from_ssr=1", IOS_UA, true],
  ["桌面 UA + from_ssr=1", DESKTOP_UA, true],
];

let anyHit = false;

for (const [name, ua, ssr] of cases) {
  const url = `https://www.iesdouyin.com/share/${kind}/${id}/${ssr ? "?from_ssr=1" : ""}`;
  try {
    const res = await fetch(url, {
      headers: { "user-agent": ua, accept: "text/html,application/xhtml+xml,*/*;q=0.8" },
      redirect: "follow",
    });
    const html = await res.text();
    const marker = "window._ROUTER_DATA = ";
    const at = html.indexOf(marker);

    if (at === -1) {
      console.log(`[${name}] HTTP ${res.status} ${html.length}B  ✗ 无 _ROUTER_DATA（多半是桌面版页面）`);
      continue;
    }
    const tail = html.slice(at + marker.length);
    const end = tail.indexOf("</script>");
    let data;
    try {
      data = JSON.parse(tail.slice(0, end).trim());
    } catch (e) {
      console.log(`[${name}] HTTP ${res.status} ${html.length}B  ✗ _ROUTER_DATA 解析失败：${e.message}`);
      continue;
    }
    const loader = data?.loaderData || {};
    const pageKey = Object.keys(loader).find((k) => k.includes("_(id)/page")) || "video_(id)/page";
    const page = loader[pageKey] || {};
    const vif = page.videoInfoRes;
    const items = vif?.item_list;

    if (Array.isArray(items) && items.length > 0) {
      anyHit = true;
      console.log(`[${name}] HTTP ${res.status} ${html.length}B  ✓ item_list=${items.length} 条（SSR 已恢复）`);
    } else if (vif === undefined) {
      console.log(`[${name}] HTTP ${res.status} ${html.length}B  ✗ videoInfoRes 字段缺失（SSR 仍失效）`);
    } else if (vif === null) {
      console.log(`[${name}] HTTP ${res.status} ${html.length}B  ✗ videoInfoRes=null（SSR 仍失效）`);
    } else {
      console.log(`[${name}] HTTP ${res.status} ${html.length}B  ✗ videoInfoRes 无 item_list（filter_list=${vif?.filter_list?.length ?? "-"}）`);
    }
  } catch (e) {
    console.log(`[${name}] 请求失败：${e.message}`);
  }
}

console.log(anyHit
  ? "\n结论：SSR 快路径可用，L0 可以省掉浏览器启动。"
  : "\n结论：SSR 仍失效，继续走浏览器 CDP 截获（当前代码已是该降级链，无需改动）。");
process.exit(anyHit ? 0 : 2);
