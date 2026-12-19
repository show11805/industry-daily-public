# -*- coding: utf-8 -*-
"""產生手機與電腦都適用的深色日報網頁（版型比照 PCB 產業日報）。"""

from __future__ import annotations

import datetime as dt
import html
import json
import pathlib
from collections import Counter
from typing import Any

import fetcher
import translator

ROOT = pathlib.Path(__file__).resolve().parent
OUT_DIR = ROOT / "site"
DAYS = 3  # 頁面保留最近幾天的報導
SUMMARY_LIMIT = 110

REGION_LABELS = {"TW": "台灣", "Global": "全球", "JP": "日本", "KR": "韓國", "CN": "中國"}


def _zh(text: str, region: str) -> tuple[str, bool]:
    """回傳（顯示文字, 是否仍為原文）。"""
    text = str(text or "")
    if not text:
        return "", False
    if translator.needs_translation(text, region):
        zh = translator.get_cached(text)
        if zh:
            return zh, False
        return text, True
    return text, False


def _prepare(store: dict[str, Any], now_utc: dt.datetime) -> list[dict[str, Any]]:
    cutoff = now_utc - dt.timedelta(days=DAYS)
    rows = []
    for raw in store.get("items", []):
        pdt = fetcher.parse_date(raw.get("published_utc"))
        if pdt is None or pdt < cutoff:
            continue
        r = dict(raw)
        title_zh, title_raw = _zh(r.get("title", ""), r.get("region", ""))
        r["title_zh"] = title_zh
        r["_title_raw"] = title_raw
        rows.append(r)
    # 用最新翻譯再做一次跨語言去重
    rows, _ = fetcher.smart_deduplicate_items(rows)
    rows = fetcher.sort_content_first(rows)

    out = []
    for r in rows:
        region = str(r.get("region", ""))
        summary, summary_raw = _zh(r.get("summary", ""), region)
        has = fetcher.has_content(r) and not summary_raw
        out.append(
            {
                "t": r["title_zh"],
                "raw": 1 if r.get("_title_raw") else 0,
                "s": fetcher.short_summary(summary, SUMMARY_LIMIT) if has else "",
                "u": r.get("url", ""),
                "src": r.get("source", ""),
                "rg": region,
                "tm": r.get("published_tpe", ""),
                "tg": [t for t in r.get("tags", []) if t != "other"],
                "d": int(r.get("dup_count", 0) or 0),
            }
        )
    return out


CSS = r"""
:root {
  --bg: #0e1319; --surface: #161d25; --ink: #e7ecf1; --muted: #9ba7b4; --line: #2a3541;
  --accent: #84b3ee; --accent-soft: #1b2a3d; --up: #ff737f; --up-soft: #3a1d23;
  --down: #52c98a; --down-soft: #14302a; --flat: #9ba7b4; --hot: #ff9f43; color-scheme: dark;
  --font-display: "Noto Serif TC", "Songti TC", "PMingLiU", serif;
  --font-body: "Noto Sans TC", "PingFang TC", "Microsoft JhengHei", sans-serif;
  --font-data: "IBM Plex Mono", ui-monospace, "SFMono-Regular", Menlo, monospace;
  --scale: 1;
}
* { box-sizing: border-box; }
html { font-size: calc(22px * var(--scale)); background: var(--bg); }
@media (max-width: 520px) { html { font-size: calc(20px * var(--scale)); } }
body {
  margin: 0; background: var(--bg); color: var(--ink);
  font-family: var(--font-body); font-size: 1rem; line-height: 1.8;
  padding-left: max(16px, env(safe-area-inset-left, 0px));
  padding-right: max(16px, env(safe-area-inset-right, 0px));
  padding-block: 1.5rem 3rem; overflow-wrap: anywhere;
}
main { max-width: 44rem; margin: 0 auto; display: flex; flex-direction: column; gap: 2.2rem; }
a { color: var(--accent); text-underline-offset: 0.18em; }
a:focus-visible, button:focus-visible { outline: 3px solid var(--accent); outline-offset: 2px; border-radius: 4px; }
h1, h2, h3 { text-wrap: balance; margin: 0; }
h2 { font-family: var(--font-display); font-weight: 900; font-size: 1.55rem; line-height: 1.35; display: flex; align-items: baseline; gap: 0.6rem; flex-wrap: wrap; }
h2 .tag { font-family: var(--font-body); font-weight: 500; font-size: 0.78rem; color: var(--muted); letter-spacing: 0.04em; }
p { margin: 0; }
section { display: flex; flex-direction: column; gap: 1.1rem; }
.num { font-family: var(--font-data); font-variant-numeric: tabular-nums; }
.src { font-size: 0.88rem; color: var(--muted); }

.mast { display: flex; flex-direction: column; gap: 0.9rem; padding-bottom: 1.4rem; border-bottom: 3px solid var(--ink); }
.mast-top { display: flex; justify-content: space-between; align-items: center; gap: 1rem; flex-wrap: wrap; }
.edition { font-family: var(--font-data); font-size: 0.88rem; color: var(--muted); letter-spacing: 0.04em; }
.edition b { color: var(--hot); font-weight: 500; }
h1 { font-family: var(--font-display); font-weight: 900; font-size: 2.3rem; line-height: 1.2; }
.scope { color: var(--muted); font-size: 0.97rem; }
.sizer { display: flex; align-items: center; gap: 0.35rem; font-size: 0.8rem; color: var(--muted); }
.sizer button { font: inherit; font-weight: 500; color: var(--ink); background: var(--surface); border: 1px solid var(--line); border-radius: 6px; padding: 0.15rem 0.6rem; cursor: pointer; min-height: 2rem; }
.sizer button[aria-pressed="true"] { background: var(--ink); color: var(--bg); border-color: var(--ink); }

.stats { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 0.8rem; }
@media (max-width: 560px) { .stats { grid-template-columns: 1fr; } }
.stat { background: var(--surface); border: 1px solid var(--line); border-radius: 8px; padding: 0.8rem 1rem; display: flex; flex-direction: column; gap: 0.15rem; }
.stat .k { font-size: 0.9rem; color: var(--muted); }
.stat .v { font-family: var(--font-data); font-size: 1.5rem; line-height: 1.3; font-variant-numeric: tabular-nums; }
.stat .d { font-size: 0.9rem; color: var(--muted); }

.bars { background: var(--surface); border: 1px solid var(--line); border-radius: 8px; padding: 1rem 1.2rem; display: flex; flex-direction: column; gap: 0.75rem; }
.bars h3 { font-size: 1rem; }
.bar-row { display: grid; grid-template-columns: minmax(0, 9rem) 1fr; gap: 0.7rem; align-items: center; }
.bar-row .lbl { font-size: 0.95rem; line-height: 1.4; }
.bar-track { position: relative; height: 1.9rem; }
.bar { height: 100%; min-width: 3.2rem; border-radius: 4px; background: color-mix(in srgb, var(--flat) 35%, transparent); display: flex; align-items: center; justify-content: flex-end; padding-right: 0.45rem; }
.bar.hi { background: var(--hot); }
.bar span { font-family: var(--font-data); font-size: 0.9rem; font-variant-numeric: tabular-nums; color: var(--ink); white-space: nowrap; }
.bar.hi span { color: #1a1206; }
@media (max-width: 520px) { .bar-row { grid-template-columns: 1fr; gap: 0.2rem; } }

.filters { display: flex; flex-direction: column; gap: 0.6rem; background: var(--surface); border: 1px solid var(--line); border-radius: 8px; padding: 0.9rem 1rem; }
.frow { display: flex; flex-wrap: wrap; gap: 0.4rem; align-items: center; }
.frow .fl { font-size: 0.85rem; color: var(--muted); margin-right: 0.2rem; }
.fbtn { font: inherit; font-size: 0.85rem; color: var(--ink); background: transparent; border: 1px solid var(--line); border-radius: 999px; padding: 0.1rem 0.7rem; cursor: pointer; min-height: 1.9rem; }
.fbtn[aria-pressed="true"] { background: var(--accent); color: var(--bg); border-color: var(--accent); font-weight: 700; }
.fbtn .c { font-family: var(--font-data); font-size: 0.78rem; opacity: 0.8; margin-left: 0.25rem; }

.count { font-size: 0.9rem; color: var(--muted); }
.cards { display: flex; flex-direction: column; gap: 0.8rem; }
.card { background: var(--surface); border: 1px solid var(--line); border-radius: 8px; padding: 0.9rem 1.1rem; display: flex; flex-direction: column; gap: 0.35rem; }
.card.has { border-left: 4px solid var(--down); }
.card-meta { display: flex; flex-wrap: wrap; gap: 0.35rem 0.5rem; align-items: center; font-size: 0.82rem; color: var(--muted); }
.chip { display: inline-block; font-size: 0.78rem; font-weight: 700; padding: 0 0.5rem; border-radius: 999px; letter-spacing: 0.02em; line-height: 1.7; }
.chip.rg { background: var(--accent-soft); color: var(--accent); }
.chip.ev { background: var(--down-soft); color: var(--down); }
.chip.hl { background: transparent; border: 1px solid var(--line); color: var(--muted); font-weight: 500; }
.chip.dup { background: var(--up-soft); color: var(--up); }
.chip.raw { background: transparent; border: 1px dashed var(--muted); color: var(--muted); font-weight: 500; }
.chip.new { background: var(--hot); color: #1a1206; }
.card-title { font-weight: 700; font-size: 1.08rem; line-height: 1.55; }
.card-title a { color: var(--ink); text-decoration: none; }
.card-title a:hover { text-decoration: underline; }
.card.hl .card-title { opacity: 0.9; }
.card-sum { font-size: 0.97rem; color: var(--muted); line-height: 1.7; }
.tags { display: flex; flex-wrap: wrap; gap: 0.3rem; }
.tags span { font-size: 0.75rem; color: var(--accent); border: 1px solid var(--accent-soft); border-radius: 4px; padding: 0 0.4rem; }
.more { font: inherit; font-size: 0.95rem; color: var(--ink); background: var(--surface); border: 1px solid var(--line); border-radius: 8px; padding: 0.6rem; cursor: pointer; }
.empty { color: var(--muted); text-align: center; padding: 2rem 0; }
.foot { font-size: 0.9rem; color: var(--muted); border-top: 1px solid var(--line); padding-top: 1rem; display: flex; flex-direction: column; gap: 0.4rem; }
"""

JS = r"""
(function () {
  var DATA = JSON.parse(document.getElementById('data').textContent);
  var CATS = DATA.cats, ITEMS = DATA.items, TODAY = DATA.today;
  var REG = {TW: '台灣', Global: '全球', JP: '日本', KR: '韓國', CN: '中國'};
  var state = { cat: 'all', rg: 'all', days: '1', has: false, shown: 60 };
  try { var s = JSON.parse(localStorage.getItem('industry-daily-filter') || 'null'); if (s) { state.cat = s.cat || 'all'; state.rg = s.rg || 'all'; state.days = s.days || '1'; state.has = !!s.has; } } catch (e) {}
  function esc(t) { return String(t == null ? '' : t).replace(/[&<>"']/g, function (c) { return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]; }); }
  function save() { try { localStorage.setItem('industry-daily-filter', JSON.stringify({cat: state.cat, rg: state.rg, days: state.days, has: state.has})); } catch (e) {} }
  function inDays(it) { return state.days === '3' || it.tm >= DATA.since1; }
  function match(it, ignore) {
    if (ignore !== 'cat' && state.cat !== 'all' && it.tg.indexOf(state.cat) < 0) return false;
    if (ignore !== 'rg' && state.rg !== 'all' && it.rg !== state.rg) return false;
    if (state.has && !it.s) return false;
    return inDays(it);
  }
  function btns(box, list, key, ignore) {
    box.innerHTML = list.map(function (o) {
      var n = ITEMS.filter(function (it) { return match(it, ignore) && (o.id === 'all' || (key === 'cat' ? it.tg.indexOf(o.id) >= 0 : it.rg === o.id)); }).length;
      return '<button type="button" class="fbtn" data-k="' + key + '" data-v="' + esc(o.id) + '" aria-pressed="' + (state[key] === o.id) + '">' + esc(o.label) + '<span class="c">' + n + '</span></button>';
    }).join('');
  }
  function render() {
    btns(document.getElementById('f-cat'), [{id: 'all', label: '全部'}].concat(CATS), 'cat', 'cat');
    btns(document.getElementById('f-rg'), [{id: 'all', label: '全部'}].concat(Object.keys(REG).map(function (k) { return {id: k, label: REG[k]}; })), 'rg', 'rg');
    document.querySelectorAll('[data-k="days"]').forEach(function (b) { b.setAttribute('aria-pressed', String(b.dataset.v === state.days)); });
    document.getElementById('f-has').setAttribute('aria-pressed', String(state.has));
    var rows = ITEMS.filter(function (it) { return match(it); });
    document.getElementById('count').textContent = '共 ' + rows.length + ' 則（同一天內有摘要的排前面）';
    var labels = {}; CATS.forEach(function (c) { labels[c.id] = c.label; });
    var html = rows.slice(0, state.shown).map(function (it) {
      var meta = '<span class="chip rg">' + esc(REG[it.rg] || it.rg) + '</span>' +
        (it.s ? '<span class="chip ev">有摘要</span>' : '<span class="chip hl">僅標題</span>') +
        (it.tm.slice(0, 10) === TODAY ? '<span class="chip new">今日</span>' : '') +
        (it.d > 0 ? '<span class="chip dup">已合併 ' + (it.d + 1) + ' 篇</span>' : '') +
        (it.raw ? '<span class="chip raw">尚未翻譯</span>' : '') +
        '<span>' + esc(it.src) + '</span><span class="num">' + esc(it.tm.slice(5)) + '</span>';
      var tags = it.tg.length ? '<div class="tags">' + it.tg.map(function (t) { return '<span>' + esc(labels[t] || t) + '</span>'; }).join('') + '</div>' : '';
      return '<article class="card ' + (it.s ? 'has' : 'hl') + '"><div class="card-meta">' + meta + '</div>' +
        '<div class="card-title"><a href="' + esc(it.u) + '" target="_blank" rel="noopener">' + esc(it.t) + '</a></div>' +
        (it.s ? '<p class="card-sum">' + esc(it.s) + '</p>' : '') + tags + '</article>';
    }).join('');
    document.getElementById('list').innerHTML = html || '<p class="empty">目前沒有符合條件的報導，可放寬篩選條件。</p>';
    var more = document.getElementById('more');
    more.hidden = rows.length <= state.shown;
    more.textContent = '顯示更多（還有 ' + Math.max(0, rows.length - state.shown) + ' 則）';
  }
  document.addEventListener('click', function (e) {
    var b = e.target.closest('.fbtn');
    if (b && b.dataset.k) { state[b.dataset.k] = b.dataset.v; state.shown = 60; save(); render(); return; }
    if (e.target.id === 'f-has') { state.has = !state.has; state.shown = 60; save(); render(); return; }
    if (e.target.id === 'more') { state.shown += 60; render(); }
  });
  render();

  var root = document.documentElement;
  var buttons = Array.prototype.slice.call(document.querySelectorAll('.sizer button'));
  function apply(scale) {
    root.style.setProperty('--scale', scale);
    buttons.forEach(function (b) { b.setAttribute('aria-pressed', b.dataset.scale === String(scale) ? 'true' : 'false'); });
  }
  var saved = null;
  try { saved = localStorage.getItem('industry-daily-scale'); } catch (e) {}
  if (saved && buttons.some(function (b) { return b.dataset.scale === saved; })) apply(saved);
  buttons.forEach(function (b) {
    b.addEventListener('click', function () {
      apply(b.dataset.scale);
      try { localStorage.setItem('industry-daily-scale', b.dataset.scale); } catch (e) {}
    });
  });
})();
"""


def build(store: dict[str, Any]) -> pathlib.Path:
    cfg = fetcher.load_config()
    now_utc = dt.datetime.now(dt.timezone.utc)
    now_tpe = now_utc.astimezone(fetcher.TAIPEI_TZ)
    today = now_tpe.strftime("%Y-%m-%d")
    cats = [{"id": c["id"], "label": c["label"]} for c in cfg.get("categories", [])]
    label = {c["id"]: c["label"] for c in cats}
    items = _prepare(store, now_utc)

    since1 = (now_tpe - dt.timedelta(hours=24)).strftime("%Y-%m-%d %H:%M")
    recent = [it for it in items if it["tm"] >= since1]
    # 24 小時純產業熱度（不含台股／目標價）
    heat = Counter(t for it in recent for t in it["tg"] if t != "tw_rating")
    ranked = heat.most_common()
    top = ranked[0][1] if ranked else 0
    bars = "".join(
        f'<div class="bar-row"><span class="lbl">{html.escape(label.get(k, k))}</span>'
        f'<div class="bar-track"><div class="bar{" hi" if i == 0 else ""}" style="width:{max(8, round(v / top * 100, 1))}%">'
        f'<span>{v}</span></div></div></div>'
        for i, (k, v) in enumerate(ranked)
    ) or '<p class="src">最近 24 小時沒有分類報導。</p>'

    n_recent = len(recent)
    n_has = sum(1 for it in recent if it["s"])
    n_tw = sum(1 for it in recent if it["rg"] == "TW")
    statuses = store.get("feed_status", [])
    ok = sum(1 for s in statuses if s.get("state") == "ok")
    failed = [s.get("name", "") for s in statuses if s.get("state") != "ok"]
    top_label = html.escape(label.get(ranked[0][0], "")) if ranked else "—"

    data = {"cats": cats, "items": items, "today": today, "since1": since1}
    data_json = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")

    doc = f"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="robots" content="noindex">
<meta name="theme-color" content="#0e1319">
<title>每日產業日報 {now_tpe.strftime("%m/%d %H:%M")}</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Noto+Sans+TC:wght@400;500;700&family=Noto+Serif+TC:wght@700;900&family=IBM+Plex+Mono:wght@500&display=swap">
<style>{CSS}</style>
</head>
<body>
<main>
  <header class="mast">
    <div class="mast-top">
      <span class="edition">更新 <b>{now_tpe.strftime("%Y-%m-%d %H:%M")}</b>（台北）· 每小時自動更新</span>
      <div class="sizer" role="group" aria-label="字級">
        <span>字級</span>
        <button type="button" data-scale="0.9" aria-pressed="false">小</button>
        <button type="button" data-scale="1" aria-pressed="true">中</button>
        <button type="button" data-scale="1.15" aria-pressed="false">大</button>
        <button type="button" data-scale="1.3" aria-pressed="false">特大</button>
      </div>
    </div>
    <h1>每日產業日報</h1>
    <p class="scope">PCB／ABF／CCL、先進封裝、CPO 矽光子、AI 伺服器與液冷、雲端資本支出、原物料航運、機器人。外文新聞已譯為繁體中文，同一事件的多家報導已合併為一則。</p>
  </header>

  <section aria-labelledby="s-heat">
    <h2 id="s-heat">最近 24 小時 <span class="tag">產業熱度</span></h2>
    <div class="stats">
      <div class="stat"><span class="k">報導數</span><span class="v">{n_recent}</span><span class="d">台灣來源 {n_tw} 則</span></div>
      <div class="stat"><span class="k">有摘要</span><span class="v">{n_has}</span><span class="d">其餘僅標題</span></div>
      <div class="stat"><span class="k">最熱門</span><span class="v" style="font-family:var(--font-body);font-size:1.15rem">{top_label}</span><span class="d">不含台股／目標價</span></div>
    </div>
    <div class="bars" role="img" aria-label="最近 24 小時各產業報導數">
      <h3>各產業報導數（則）</h3>
      {bars}
    </div>
  </section>

  <section aria-labelledby="s-news">
    <h2 id="s-news">新聞列表</h2>
    <div class="filters">
      <div class="frow"><span class="fl">產業</span><span id="f-cat" class="frow"></span></div>
      <div class="frow"><span class="fl">地區</span><span id="f-rg" class="frow"></span></div>
      <div class="frow"><span class="fl">時間</span>
        <button type="button" class="fbtn" data-k="days" data-v="1">24 小時</button>
        <button type="button" class="fbtn" data-k="days" data-v="3">3 天</button>
        <button type="button" class="fbtn" id="f-has" aria-pressed="false">只看有摘要</button>
      </div>
    </div>
    <p class="count" id="count"></p>
    <div class="cards" id="list"></div>
    <button type="button" class="more" id="more" hidden></button>
  </section>

  <footer class="foot">
    <p>來源狀態：{ok}／{len(statuses)} 個來源正常{("；暫時失敗：" + html.escape("、".join(failed))) if failed else ""}。</p>
    <p>點標題開啟原始報導。「有摘要」為媒體提供的內容摘要；「僅標題」需開原文閱讀。翻譯為自動翻譯，數字與專有名詞請以原文為準。</p>
    <p>內容為新聞整理，非投資建議。</p>
  </footer>
</main>
<script type="application/json" id="data">{data_json}</script>
<script>{JS}</script>
</body>
</html>
"""
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUT_DIR / "index.html"
    out.write_text(doc, encoding="utf-8")
    (OUT_DIR / ".nojekyll").write_text("", encoding="utf-8")
    return out


if __name__ == "__main__":
    p = build(fetcher.load_store())
    print(f"網頁已產生：{p}")
