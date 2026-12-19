# -*- coding: utf-8 -*-
"""繁體中文自動翻譯引擎（支援英／日／韓／簡中 → zh-TW，批次合併 + 多端點備援 + 本地快取）。"""

from __future__ import annotations

import hashlib
import json
import pathlib
import re
import threading
import time
import urllib.parse
import urllib.request
from typing import Any

import fetcher

DATA_DIR = pathlib.Path(__file__).resolve().parent / "data"
CACHE_PATH = DATA_DIR / "translation_cache.json"

_lock = threading.Lock()
_cache: dict[str, str] | None = None
_dirty = False

_JP_RE = re.compile(r"[\u3040-\u30ff\u31f0-\u31ff]")
_KR_RE = re.compile(r"[\uac00-\ud7af\u1100-\u11ff\u3130-\u318f]")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_LATIN_RE = re.compile(r"[A-Za-z]")
_SIMP_RE = re.compile(
    r"[这为国发经产时电车长关门开见实动线机种进数高体说现样学点对过问题"
    r"业电路体报导资务备据优创亿万张达转计设该续环层广应联达总压单处质图"
    r"块线级测规导晶载圆板铜蚀光冷热服器云盘网链价跌涨营收利润亏增减产]"
)


def _load_cache() -> dict[str, str]:
    global _cache, _dirty
    if _cache is not None:
        return _cache
    if CACHE_PATH.exists():
        try:
            _cache = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
        except Exception:
            _cache = {}
    else:
        _cache = {}
    # 清掉以前翻壞的結果（譯文裡還留著日文假名或韓文），之後會自動重新翻譯
    bad = [k for k, v in _cache.items() if _foreign_ratio(v) > 0.15]
    for k in bad:
        _cache.pop(k, None)
    if bad:
        _dirty = True
    return _cache


_HIRA_RE = re.compile(r"[\u3040-\u309f]")
_KATA_RE = re.compile(r"[\u30a0-\u30ff\u31f0-\u31ff]")


def _foreign_ratio(text: str) -> float:
    """譯文「還是外文」的程度：0 代表已是中文，1 代表完全沒翻。

    平假名（で、の、を…）或韓文出現 2 個以上就視為沒翻好；
    片假名可能是公司名（例如イビデン），占 25% 以上才算沒翻好。
    """
    s = re.sub(r"\s+", "", text or "")
    if not s:
        return 0.0
    if len(_HIRA_RE.findall(s)) >= 2 or len(_KR_RE.findall(s)) >= 2:
        return 1.0
    return len(_KATA_RE.findall(s)) / len(s) / 0.25 * 0.15


def _source_lang(text: str, region: str = "") -> str:
    if _JP_RE.search(text):
        return "ja"
    if _KR_RE.search(text):
        return "ko"
    if region.upper() in ("CN", "CN-CNINFO") or _CJK_RE.search(text):
        return "zh-CN"
    return "en"


def _is_good_translation(src: str, result: str) -> bool:
    """譯文是否真的變成中文：不能跟原文一樣，也不能還留著日文假名或韓文。"""
    r = (result or "").strip()
    if not r:
        return False
    # 公司名等少量片假名保留可接受；超過 15% 代表沒翻好
    if _foreign_ratio(r) > 0.15:
        return False
    if r == (src or "").strip() and needs_translation(src):
        return False
    return True


def save_cache() -> None:
    global _dirty
    with _lock:
        if not _dirty or _cache is None:
            return
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        tmp = CACHE_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(_cache, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(CACHE_PATH)
        _dirty = False


def _key(text: str) -> str:
    return hashlib.sha1(text.strip().encode("utf-8", "ignore")).hexdigest()[:20]


def needs_translation(text: str, region: str = "") -> bool:
    s = (text or "").strip()
    if len(s) < 2:
        return False
    if _JP_RE.search(s) or _KR_RE.search(s):
        return True
    if region.upper() in ("CN", "CN-CNINFO"):
        return True
    cjk_count = len(_CJK_RE.findall(s))
    latin_count = len(_LATIN_RE.findall(s))
    if cjk_count == 0 and latin_count >= 4:
        return True
    if latin_count > cjk_count * 2 and latin_count >= 12:
        return True
    if region.upper() != "TW" and cjk_count >= 4:
        if len(_SIMP_RE.findall(s)) >= 2:
            return True
    return False


def get_cached(text: str) -> str | None:
    if not text:
        return None
    return _load_cache().get(_key(text))


def _call_clients5(text: str, sl: str = "auto") -> str:
    params = urllib.parse.urlencode(
        {"client": "dict-chrome-ex", "sl": sl, "tl": "zh-TW", "q": text}
    )
    url = f"https://clients5.google.com/translate_a/t?{params}"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=12, context=fetcher._ssl_context()) as resp:
        data = json.loads(resp.read().decode("utf-8", "replace"))
    if isinstance(data, list) and data:
        first = data[0]
        if isinstance(first, list) and first:
            return str(first[0])
        if isinstance(first, str):
            return first
    return ""


def _call_gtx(text: str, sl: str = "auto") -> str:
    params = urllib.parse.urlencode(
        {"client": "gtx", "sl": sl, "tl": "zh-TW", "dt": "t", "q": text}
    )
    url = f"https://translate.googleapis.com/translate_a/single?{params}"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=12, context=fetcher._ssl_context()) as resp:
        data = json.loads(resp.read().decode("utf-8", "replace"))
    if isinstance(data, list) and data and isinstance(data[0], list):
        return "".join(seg[0] for seg in data[0] if isinstance(seg, list) and seg and seg[0])
    return ""


def _call_mymemory(text: str, sl: str = "auto") -> str:
    src = sl if sl != "auto" else ("ja" if _JP_RE.search(text) else ("ko" if _KR_RE.search(text) else ("zh-CN" if len(_CJK_RE.findall(text)) > 2 else "en")))
    params = urllib.parse.urlencode({"q": text[:450], "langpair": f"{src}|zh-TW"})
    url = f"https://api.mymemory.translated.net/get?{params}"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=10, context=fetcher._ssl_context()) as resp:
        data = json.loads(resp.read().decode("utf-8", "replace"))
    tr = (data.get("responseData") or {}).get("translatedText") or ""
    return str(tr) if tr else ""


def _translate_raw(text: str, sl: str = "auto") -> str:
    """依序嘗試多端點翻譯，回傳空字串代表全部失敗。"""
    for fn in (_call_clients5, _call_gtx):
        try:
            res = fn(text, sl)
            if res:
                return res
        except Exception:
            continue
    if len(text) <= 450 and "\n" not in text:
        try:
            res = _call_mymemory(text, sl)
            if res:
                return res
        except Exception:
            pass
    return ""


def translate_text(text: str, region: str = "", force: bool = False) -> str:
    """翻譯單段文字為繁體中文（zh-TW），優先命中本地快取。"""
    global _dirty
    s = (text or "").strip()
    if not s:
        return ""
    if not force and not needs_translation(s, region):
        return s

    k = _key(s)
    cache = _load_cache()
    if k in cache:
        return cache[k]

    sl = "zh-CN" if region.upper() in ("CN", "CN-CNINFO") else "auto"
    chunks = [s[i : i + 1200] for i in range(0, len(s), 1200)]
    out_parts: list[str] = []
    any_ok = False

    for chunk in chunks:
        tr = _translate_raw(chunk, sl)
        if not _is_good_translation(chunk, tr):
            # 自動偵測失敗時，明確指定原文語言再試一次
            tr = _translate_raw(chunk, _source_lang(chunk, region))
        if _is_good_translation(chunk, tr):
            out_parts.append(tr)
            any_ok = True
        else:
            out_parts.append(chunk)

    result = "".join(out_parts).strip()
    if any_ok and result:
        with _lock:
            cache[k] = result
            _dirty = True
    return result or s


def _batch_translate_list(pairs: list[tuple[str, str]]) -> dict[str, str]:
    """批次合併翻譯多個字串（大幅降低 HTTP 次數避免 429）。

    pairs: [(text, region), ...] -> {cache_key: translated_text}
    """
    global _dirty
    cache = _load_cache()
    pending: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for text, region in pairs:
        s = (text or "").strip()
        if not s or not needs_translation(s, region):
            continue
        k = _key(s)
        if k in cache or k in seen:
            continue
        seen.add(k)
        sl = "zh-CN" if region.upper() in ("CN", "CN-CNINFO") else "auto"
        pending.append((k, s, sl))

    # 依語系分組，每批用特殊換行分隔符號合併
    sep = "\n@@@\n"
    by_sl: dict[str, list[tuple[str, str]]] = {}
    for k, s, sl in pending:
        # 單一字串內避免含分隔符號
        clean = s.replace("\n", " ").replace("@@@", " ")
        by_sl.setdefault(sl, []).append((k, clean))

    for sl, items in by_sl.items():
        batch: list[tuple[str, str]] = []
        batch_len = 0
        groups: list[list[tuple[str, str]]] = []
        for k, s in items:
            if batch and (len(batch) >= 12 or batch_len + len(s) > 1400):
                groups.append(batch)
                batch, batch_len = [], 0
            batch.append((k, s))
            batch_len += len(s) + len(sep)
        if batch:
            groups.append(batch)

        for grp in groups:
            joined = sep.join(s for _, s in grp)
            tr_joined = _translate_raw(joined, sl)
            parts = [p.strip() for p in re.split(r"\s*@@@\s*", tr_joined)] if tr_joined else []
            if len(parts) == len(grp):
                retry: list[tuple[str, str]] = []
                with _lock:
                    for (k, src), t_val in zip(grp, parts):
                        if _is_good_translation(src, t_val):
                            cache[k] = t_val
                            _dirty = True
                        else:
                            retry.append((k, src))
            else:
                retry = list(grp)
            # 合併翻譯失敗或翻壞的，逐筆並明確指定原文語言重翻；仍失敗就不存，下次再試
            for k, s in retry:
                single = _translate_raw(s, _source_lang(s))
                if not _is_good_translation(s, single):
                    single = _translate_raw(s, sl)
                if _is_good_translation(s, single):
                    with _lock:
                        cache[k] = single.strip()
                        _dirty = True
                time.sleep(0.08)
            time.sleep(0.12)

    save_cache()
    return cache


def enrich_item_from_cache(item: dict[str, Any]) -> dict[str, Any]:
    region = str(item.get("region", ""))
    out = dict(item)
    title = str(item.get("title", ""))
    summary = str(item.get("summary", ""))
    excerpt = str(item.get("excerpt", ""))

    if needs_translation(title, region):
        out["title_zh"] = get_cached(title) or None
        out["needs_translate"] = out["title_zh"] is None
    else:
        out["title_zh"] = title
        out["needs_translate"] = False

    if summary:
        if needs_translation(summary, region):
            out["summary_zh"] = get_cached(summary) or None
            if out["summary_zh"] is None:
                out["needs_translate"] = True
        else:
            out["summary_zh"] = summary

    if excerpt:
        if needs_translation(excerpt, region):
            out["excerpt_zh"] = get_cached(excerpt) or None
        else:
            out["excerpt_zh"] = excerpt

    return out


def translate_batch_news(items: list[dict[str, Any]], max_items: int = 40) -> dict[str, dict[str, str]]:
    targets = items[:max_items]
    pairs: list[tuple[str, str]] = []
    for it in targets:
        reg = str(it.get("region", ""))
        if it.get("title"):
            pairs.append((str(it["title"]), reg))
        if it.get("summary"):
            pairs.append((str(it["summary"]), reg))
        if it.get("excerpt"):
            pairs.append((str(it["excerpt"]), reg))

    cache = _batch_translate_list(pairs)
    results: dict[str, dict[str, str]] = {}
    for it in targets:
        iid = str(it.get("id", ""))
        if not iid:
            continue
        reg = str(it.get("region", ""))
        row: dict[str, str] = {}
        t = str(it.get("title", ""))
        s = str(it.get("summary", ""))
        e = str(it.get("excerpt", ""))
        if t:
            row["title_zh"] = cache.get(_key(t), t) if needs_translation(t, reg) else t
        if s:
            row["summary_zh"] = cache.get(_key(s), s) if needs_translation(s, reg) else s
        if e:
            row["excerpt_zh"] = cache.get(_key(e), e) if needs_translation(e, reg) else e
        results[iid] = row
    return results


def translate_primary_items(items: list[dict[str, Any]], max_items: int = 60) -> list[dict[str, Any]]:
    targets = items[:max_items]
    pairs: list[tuple[str, str]] = []
    for it in targets:
        src = str(it.get("source", ""))
        reg = "CN" if "CN" in src.upper() else ("JP" if "JP" in src.upper() else ("KR" if "KR" in src.upper() else "Global"))
        if it.get("issuer"):
            pairs.append((str(it["issuer"]), reg))
        if it.get("title"):
            pairs.append((str(it["title"]), reg))
    cache = _batch_translate_list(pairs)
    out: list[dict[str, Any]] = []
    for it in targets:
        src = str(it.get("source", ""))
        reg = "CN" if "CN" in src.upper() else ("JP" if "JP" in src.upper() else ("KR" if "KR" in src.upper() else "Global"))
        row = dict(it)
        iss = str(it.get("issuer", ""))
        tit = str(it.get("title", ""))
        row["issuer_zh"] = cache.get(_key(iss), iss) if needs_translation(iss, reg) else iss
        row["title_zh"] = cache.get(_key(tit), tit) if needs_translation(tit, reg) else tit
        out.append(row)
    return out
