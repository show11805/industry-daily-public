# -*- coding: utf-8 -*-
"""產業報導抓取引擎（純 Python 標準庫，無第三方依賴）。"""

from __future__ import annotations

import concurrent.futures as cf
import datetime as dt
import email.utils
import hashlib
import html
import json
import pathlib
import re
import sqlite3
import ssl
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter
from html.parser import HTMLParser
from typing import Any
from urllib.robotparser import RobotFileParser

TAIPEI_TZ = dt.timezone(dt.timedelta(hours=8), name="Asia/Taipei")
USER_AGENT = "IndustryNewsDesktop/1.0 (+local-desktop-reader)"
APP_DIR = pathlib.Path(__file__).resolve().parent
CONFIG_PATH = APP_DIR / "config.json"
DATA_DIR = APP_DIR / "data"
STORE_PATH = DATA_DIR / "news_store.json"  # 舊版存檔，第一次啟動時自動搬進資料庫
DB_PATH = DATA_DIR / "news_store.db"
META_PATH = DATA_DIR / "user_meta.json"

NOISE_RE = re.compile(
    r"subscribe|cookie|click here|appeared first|read more|javascript|sign in|"
    r"all rights reserved|privacy policy|terms of service|newsletter",
    re.I,
)


def _ssl_context() -> ssl.SSLContext:
    return ssl.create_default_context()


class _TextExtractor(HTMLParser):
    """將 HTML 轉為純文字，略過 script/style/nav/aside/footer 等非內文標籤。"""

    SKIP_TAGS = {"script", "style", "noscript", "nav", "aside", "footer", "form", "iframe", "svg"}

    def __init__(self, only_paragraphs: bool = False) -> None:
        super().__init__(convert_charrefs=True)
        self.only_paragraphs = only_paragraphs
        self._skip_depth = 0
        self._in_article = False
        self._article_depth = 0
        self._p_depth = 0
        self.chunks: list[str] = []
        self.article_chunks: list[str] = []
        self.paywalled = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if attr_map.get("itemprop") == "isAccessibleForFree" and attr_map.get("content", "").lower() == "false":
            self.paywalled = True
        if t in self.SKIP_TAGS:
            self._skip_depth += 1
            return
        if t == "article" or attr_map.get("itemprop") == "articleBody":
            self._in_article = True
            self._article_depth += 1
        if t == "p" and self._skip_depth == 0:
            self._p_depth += 1

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self.SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
            return
        if t == "article" and self._article_depth > 0:
            self._article_depth -= 1
            if self._article_depth == 0:
                self._in_article = False
        if t == "p" and self._p_depth > 0:
            self._p_depth -= 1
            if self.chunks and self.chunks[-1] != "\n":
                self.chunks.append("\n")
            if self._in_article and self.article_chunks and self.article_chunks[-1] != "\n":
                self.article_chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        txt = " ".join(data.split())
        if not txt:
            return
        if self.only_paragraphs:
            if self._p_depth > 0:
                self.chunks.append(txt)
                if self._in_article:
                    self.article_chunks.append(txt)
        else:
            self.chunks.append(txt)

    def get_text(self) -> str:
        source = self.article_chunks if self.only_paragraphs and len("".join(self.article_chunks)) > 200 else self.chunks
        raw = " ".join(source)
        lines = [" ".join(part.split()) for part in raw.split("\n")]
        return "\n".join(x for x in lines if x)


def strip_html(raw: str) -> str:
    if not raw:
        return ""
    parser = _TextExtractor(only_paragraphs=False)
    try:
        parser.feed(raw)
        return " ".join(parser.get_text().split())
    except Exception:
        return " ".join(re.sub(r"<[^>]+>", " ", html.unescape(raw)).split())


def make_id(url: str, title: str) -> str:
    clean_url = re.sub(r"[?&]utm_[^&]*", "", url or "").strip()
    base = clean_url or title
    return hashlib.sha1(base.encode("utf-8", "ignore")).hexdigest()[:16]


def normalize_title_key(title: str) -> str:
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", title or "").casefold())


def parse_date(value: str | None) -> dt.datetime | None:
    if not value:
        return None
    s = value.strip()
    try:
        d = email.utils.parsedate_to_datetime(s)
    except Exception:
        try:
            d = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
        except Exception:
            return None
    if d.tzinfo is None:
        return d.replace(tzinfo=dt.timezone.utc)
    return d.astimezone(dt.timezone.utc).replace(microsecond=0)


def short_summary(text: str, limit: int = 220) -> str:
    text = " ".join((text or "").split())
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "…"


def load_config() -> dict[str, Any]:
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def save_config(cfg: dict[str, Any]) -> None:
    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(CONFIG_PATH)


def config_version() -> str:
    """設定檔內容的指紋，用來偵測設定檔是否在頁面載入後被其他地方修改。"""
    try:
        return hashlib.sha1(CONFIG_PATH.read_bytes()).hexdigest()[:16]
    except OSError:
        return ""


_EMPTY_STORE: dict[str, Any] = {"version": 1, "collected_utc": None, "collected_tpe": None, "feed_status": [], "items": []}
_STORE_LOCK = threading.RLock()
# 使用者點開原文、請 Gemini 整理後才有的欄位；背景更新寫回時不能被蓋掉
_PRESERVE_FIELDS = ("excerpt", "gemini_summary")


def _db_connect() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=15)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS items ("
        " id TEXT PRIMARY KEY, pos INTEGER NOT NULL, published_utc TEXT, data TEXT NOT NULL)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_items_pos ON items(pos)")
    return conn


def _load_json_store() -> dict[str, Any]:
    if not STORE_PATH.exists():
        return json.loads(json.dumps(_EMPTY_STORE))
    try:
        return json.loads(STORE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return json.loads(json.dumps(_EMPTY_STORE))


def _migrate_json_to_db() -> None:
    """第一次使用資料庫時，把舊的 news_store.json 搬進資料庫，舊檔改名保留備份。"""
    if DB_PATH.exists() or not STORE_PATH.exists():
        return
    old = _load_json_store()
    _write_db(old)
    backup = STORE_PATH.with_name("news_store.before_db.json")
    try:
        if backup.exists():
            backup.unlink()
        STORE_PATH.replace(backup)
    except OSError:
        pass


def _write_db(store: dict[str, Any]) -> None:
    items = list(store.get("items") or [])
    meta = {k: v for k, v in store.items() if k != "items"}
    conn = _db_connect()
    try:
        with conn:
            # 保留使用者已抓過的原文節錄／Gemini 整理（避免與背景更新同時寫入時被蓋掉）
            existing: dict[str, dict[str, Any]] = {}
            for iid, data in conn.execute("SELECT id, data FROM items"):
                try:
                    row = json.loads(data)
                except Exception:
                    continue
                if row.get("evidence_type") == "article_excerpt" or row.get("gemini_summary"):
                    existing[iid] = row
            seen: set[str] = set()
            rows_out = []
            for pos, it in enumerate(items):
                iid = str(it.get("id") or "")
                if not iid or iid in seen:
                    continue
                seen.add(iid)
                old = existing.get(iid)
                if old:
                    if old.get("evidence_type") == "article_excerpt" and it.get("evidence_type") != "article_excerpt" and old.get("summary"):
                        it = dict(it)
                        it["evidence_type"] = "article_excerpt"
                        it["summary"] = old["summary"]
                        it["summary_checked_utc"] = old.get("summary_checked_utc")
                    for f in _PRESERVE_FIELDS:
                        if old.get(f) and not it.get(f):
                            it = dict(it)
                            it[f] = old[f]
                rows_out.append((iid, pos, str(it.get("published_utc") or ""), json.dumps(it, ensure_ascii=False)))
            conn.execute("DELETE FROM items")
            conn.executemany("INSERT INTO items (id, pos, published_utc, data) VALUES (?, ?, ?, ?)", rows_out)
            conn.execute(
                "INSERT INTO meta (key, value) VALUES ('store_meta', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (json.dumps(meta, ensure_ascii=False),),
            )
    finally:
        conn.close()


def load_store() -> dict[str, Any]:
    """讀取新聞資料（存在 data/news_store.db 小型資料庫）。"""
    with _STORE_LOCK:
        try:
            _migrate_json_to_db()
            if not DB_PATH.exists():
                return json.loads(json.dumps(_EMPTY_STORE))
            conn = _db_connect()
            try:
                row = conn.execute("SELECT value FROM meta WHERE key = 'store_meta'").fetchone()
                store = json.loads(row[0]) if row else json.loads(json.dumps(_EMPTY_STORE))
                store["items"] = [json.loads(d) for (d,) in conn.execute("SELECT data FROM items ORDER BY pos")]
            finally:
                conn.close()
            return store
        except Exception:
            # 資料庫異常時退回讀舊檔，確保頁面仍可使用
            return _load_json_store()


def save_store(store: dict[str, Any]) -> None:
    """寫入新聞資料；整批寫入在同一個交易內完成，不會寫到一半。"""
    with _STORE_LOCK:
        _write_db(store)


def load_user_meta() -> dict[str, Any]:
    if not META_PATH.exists():
        return {"bookmarks": [], "read_ids": []}
    try:
        data = json.loads(META_PATH.read_text(encoding="utf-8"))
        data.setdefault("bookmarks", [])
        data.setdefault("read_ids", [])
        return data
    except Exception:
        return {"bookmarks": [], "read_ids": []}


def save_user_meta(meta: dict[str, Any]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = META_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(META_PATH)


_ASCII_TERM_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 .&+\-]*$")


def _bounded_pattern(pattern: str) -> str:
    """英文／數字關鍵字自動加上「完整單字」限制。

    例如 Meta 不會再比對到 metadata、Intel 不會比對到 intelligence、MW 不會比對到其他字串；
    允許英文複數（chip → chips）與型號數字（HBM → HBM4E）。中日韓文字關鍵字維持原本的部分比對。
    關鍵字結尾加 * 代表刻意要前綴比對（例如 hyperscal* 可比對 hyperscaler / hyperscale）。
    含括號等進階正規式語法的分類維持原樣不處理。
    """
    if "(" in pattern or "[" in pattern:
        return pattern
    out = []
    for alt in pattern.split("|"):
        term = alt.strip()
        if not term:
            continue
        # 設定頁以逗號輸入的關鍵字會被跳脫（例如 Cignal\ AI、hyperscal\*），先還原成原字
        if re.fullmatch(r"(?:[^\\]|\\[ .&+\-*])+", term):
            term = re.sub(r"\\([ .&+\-*])", r"\1", term)
        prefix = term.endswith("*")
        core = term[:-1] if prefix else term
        if _ASCII_TERM_RE.match(core):
            esc = re.escape(core).replace(r"\ ", r"\s+")
            # 結尾允許英文複數，或型號數字（HBM → HBM4E、DDR → DDR5、GB → GB300）
            tail = "" if prefix else r"(?:s|es|\d[A-Za-z0-9]*)?(?![A-Za-z0-9])"
            out.append(rf"(?<![A-Za-z0-9]){esc}{tail}")
        else:
            out.append(term)
    return "|".join(out)


def compile_categories(cfg: dict[str, Any]) -> list[tuple[str, re.Pattern[str]]]:
    compiled = []
    for cat in cfg.get("categories", []):
        try:
            compiled.append((cat["id"], re.compile(_bounded_pattern(cat["pattern"]), re.I)))
        except re.error:
            try:
                compiled.append((cat["id"], re.compile(cat["pattern"], re.I)))
            except re.error:
                continue
    return compiled


def classify_text(text: str, compiled_cats: list[tuple[str, re.Pattern[str]]]) -> list[str]:
    tags = [cid for cid, pat in compiled_cats if pat.search(text or "")]
    return tags or ["other"]


def _safe_url(url: str) -> str:
    """將 URL 中的非 ASCII 字元安全進行 percent-encoding，避免 urllib 編碼錯誤。"""
    parts = urllib.parse.urlsplit(url)
    path = urllib.parse.quote(parts.path, safe="/:%:@&=+$,;~-._")
    query = urllib.parse.quote(parts.query, safe="=&+%:,-._()~*!$'\"/")
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, path, query, parts.fragment))


def _http_get_bytes(url: str, timeout: int = 15, max_bytes: int = 4_000_000) -> tuple[bytes, str]:
    req = urllib.request.Request(
        _safe_url(url),
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, text/html;q=0.9, */*;q=0.8",
            "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8,ja;q=0.7,ko;q=0.7",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout, context=_ssl_context()) as resp:
        ctype = resp.headers.get("Content-Type", "")
        data = resp.read(max_bytes)
        return data, ctype


def _local_tag(tag: str) -> str:
    if "}" in tag:
        return tag.split("}", 1)[1]
    return tag


def _parse_rss_or_atom(data: bytes) -> list[dict[str, str]]:
    if b"<!ENTITY" in data.upper():
        raise ValueError("blocked XML entity")
    root = ET.fromstring(data)
    root_name = _local_tag(root.tag).lower()
    entries: list[dict[str, str]] = []

    if root_name == "rss":
        for item in root.findall("./channel/item"):
            title = item.findtext("title") or ""
            link = item.findtext("link") or ""
            pub = item.findtext("pubDate") or item.findtext("{http://purl.org/dc/elements/1.1/}date") or ""
            source = item.findtext("source") or ""
            desc = item.findtext("description") or ""
            content = item.findtext("{http://purl.org/rss/1.0/modules/content/}encoded") or ""
            entries.append({"title": title, "link": link, "pub": pub, "source": source, "desc": desc, "content": content})
    elif root_name == "feed":
        for entry in root.findall(".//{http://www.w3.org/2005/Atom}entry") or root.findall("./entry"):
            title = entry.findtext("{http://www.w3.org/2005/Atom}title") or entry.findtext("title") or ""
            link = ""
            for ln in entry.findall("{http://www.w3.org/2005/Atom}link") or entry.findall("link"):
                rel = ln.attrib.get("rel", "alternate")
                href = ln.attrib.get("href", "")
                if rel == "alternate" and href:
                    link = href
                    break
                if not link and href:
                    link = href
            pub = (
                entry.findtext("{http://www.w3.org/2005/Atom}published")
                or entry.findtext("{http://www.w3.org/2005/Atom}updated")
                or entry.findtext("published")
                or entry.findtext("updated")
                or ""
            )
            desc = entry.findtext("{http://www.w3.org/2005/Atom}summary") or entry.findtext("summary") or ""
            content = entry.findtext("{http://www.w3.org/2005/Atom}content") or entry.findtext("content") or ""
            entries.append({"title": title, "link": link, "pub": pub, "source": "", "desc": desc, "content": content})
    else:
        raise ValueError(f"unsupported feed format: {root_name}")
    return entries


def _fetch_single_feed(
    feed: dict[str, Any],
    compiled_cats: list[tuple[str, re.Pattern[str]]],
    now_utc: dt.datetime,
    max_age_days: int,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    url = feed["url"]
    name = feed["name"]
    region = feed["region"]
    kind = feed.get("kind", "redirect")
    filter_relevant = bool(feed.get("filter_relevant", False))
    last_err = ""
    raw_entries: list[dict[str, str]] = []

    for attempt in range(2):
        try:
            data, _ = _http_get_bytes(url, timeout=14, max_bytes=4_000_000)
            raw_entries = _parse_rss_or_atom(data)
            last_err = ""
            break
        except Exception as exc:
            last_err = f"{type(exc).__name__}: {exc}"
            if attempt == 0:
                time.sleep(0.8)

    if last_err:
        return (
            {
                "id": feed["id"],
                "name": name,
                "region": region,
                "state": "error",
                "error": last_err[:160],
                "matched": 0,
            },
            [],
        )

    rows: list[dict[str, Any]] = []
    cutoff = dt.timedelta(days=max_age_days)
    for entry in raw_entries:
        pub_dt = parse_date(entry["pub"])
        if pub_dt is None:
            continue
        age = now_utc - pub_dt
        if age < dt.timedelta(hours=-6) or age > cutoff:
            continue
        if pub_dt > now_utc:
            pub_dt = now_utc

        link = (entry["link"] or "").strip().split("#")[0]
        if not link.startswith(("https://", "http://")) or len(link) > 1800:
            continue

        src = (entry["source"] or "").strip() if kind == "redirect" else name
        if not src:
            src = name
        title = " ".join(html.unescape(entry["title"] or "").split())
        if kind == "redirect" and src and title.endswith(f" - {src}"):
            title = title[: -(len(src) + 3)].strip()
        if not title:
            continue

        summary = ""
        evidence_type = "headline_only"
        if kind == "publisher":
            body_text = strip_html(entry["content"])
            if len(body_text) >= 120 and not NOISE_RE.search(body_text[:100]):
                summary = short_summary(body_text, 240)
                evidence_type = "publisher_feed_content"
            else:
                desc_text = strip_html(entry["desc"])
                if len(desc_text) >= 35 and desc_text.casefold() != title.casefold():
                    summary = short_summary(desc_text, 240)
                    evidence_type = "publisher_abstract"

        tags = classify_text(f"{title} {summary}", compiled_cats)
        if filter_relevant and tags == ["other"]:
            continue

        pub_tpe = pub_dt.astimezone(TAIPEI_TZ)
        rows.append(
            {
                "id": make_id(link, title),
                "region": region,
                "feed_id": feed["id"],
                "source": src[:100],
                "title": title[:320],
                "url": link,
                "published_utc": pub_dt.isoformat(),
                "published_tpe": pub_tpe.strftime("%Y-%m-%d %H:%M"),
                "tags": tags,
                "kind": kind,
                "evidence_type": evidence_type,
                "summary": summary,
                "summary_checked_utc": now_utc.isoformat() if summary else None,
            }
        )

    rows.sort(key=lambda x: x["published_utc"], reverse=True)
    rows = rows[:25]
    return (
        {
            "id": feed["id"],
            "name": name,
            "region": region,
            "state": "ok",
            "error": "",
            "matched": len(rows),
        },
        rows,
    )


# 公司／關鍵名詞跨語言別名：同一實體在繁中、簡中、日文、韓文、英文的寫法
ENTITY_ALIASES = {
    "tsmc": ["台積電", "台积电", "TSMC", "台湾積体電路", "TSMC", "台灣積體電路"],
    "nvidia": ["輝達", "英偉達", "英伟达", "NVIDIA", "Nvidia", "エヌビディア", "엔비디아"],
    "samsung": ["三星", "Samsung", "サムスン", "삼성"],
    "skhynix": ["SK海力士", "SK 海力士", "海力士", "SK hynix", "SK Hynix", "SKハイニックス", "SK하이닉스", "하이닉스"],
    "micron": ["美光", "Micron", "マイクロン", "마이크론"],
    "microsoft": ["微軟", "微软", "Microsoft", "マイクロソフト", "마이크로소프트"],
    "amazon": ["亞馬遜", "亚马逊", "Amazon", "AWS", "アマゾン", "아마존"],
    "google": ["谷歌", "Google", "Alphabet", "グーグル", "구글"],
    "meta": ["Meta", "メタ", "메타"],
    "apple": ["蘋果", "苹果", "Apple", "アップル", "애플"],
    "intel": ["英特爾", "英特尔", "Intel", "インテル", "인텔"],
    "amd": ["超微", "AMD"],
    "broadcom": ["博通", "Broadcom", "ブロードコム", "브로드컴"],
    "oracle": ["甲骨文", "Oracle", "オラクル", "오라클"],
    "openai": ["OpenAI"],
    "anthropic": ["Anthropic", "アンソロピック", "앤트로픽"],
    "tesla": ["特斯拉", "Tesla", "テスラ", "테슬라"],
    "spacex": ["SpaceX", "スペースX"],
    "huawei": ["華為", "华为", "Huawei", "ファーウェイ", "화웨이"],
    "xiaomi": ["小米", "Xiaomi", "シャオミ", "샤오미"],
    "foxconn": ["鴻海", "鸿海", "富士康", "Foxconn", "Hon Hai", "ホンハイ", "폭스콘"],
    "quanta": ["廣達", "广达", "Quanta"],
    "mediatek": ["聯發科", "联发科", "MediaTek", "メディアテック", "미디어텍"],
    "ase": ["日月光", "ASE"],
    "unimicron": ["欣興", "欣兴", "Unimicron"],
    "ibiden": ["揖斐電", "イビデン", "Ibiden", "IBIDEN"],
    "nittobo": ["日東紡", "日东纺", "Nittobo"],
    "semco": ["三星電機", "三星电机", "Samsung Electro-Mechanics", "삼성전기"],
    "lginnotek": ["LG Innotek", "LG이노텍"],
    "asml": ["艾司摩爾", "阿斯麦", "ASML"],
    "smic": ["中芯", "SMIC"],
    "cxmt": ["長鑫", "长鑫", "CXMT"],
    "kioxia": ["鎧俠", "铠侠", "Kioxia", "キオクシア", "키옥시아"],
    "softbank": ["軟銀", "软银", "SoftBank", "ソフトバンク", "소프트뱅크"],
    "rapidus": ["Rapidus", "ラピダス"],
    "unitree": ["宇樹", "宇树", "Unitree"],
    "fanuc": ["發那科", "发那科", "Fanuc", "FANUC", "ファナック"],
    "yaskawa": ["安川", "Yaskawa"],
    "coreweave": ["CoreWeave"],
    "xai": ["xAI"],
    "hbm": ["HBM"],
    "cowos": ["CoWoS"],
    "cpo": ["CPO", "共同封裝光學", "共封装光学", "co-packaged optics"],
    "datacenter": ["資料中心", "数据中心", "數據中心", "data center", "data centre", "データセンター", "데이터센터"],
    "humanoid": ["人形機器人", "人形机器人", "humanoid", "ヒューマノイド", "휴머노이드"],
}


def _compile_alias_patterns() -> list[tuple[str, re.Pattern[str]]]:
    out = []
    for canon, names in ENTITY_ALIASES.items():
        parts = []
        for n in sorted(set(names), key=len, reverse=True):
            esc = re.escape(n).replace(r"\ ", r"\s*")
            if re.fullmatch(r"[A-Za-z0-9 .\-]+", n):
                parts.append(rf"(?<![A-Za-z0-9]){esc}(?![A-Za-z])")
            else:
                parts.append(esc)
        out.append((canon, re.compile("|".join(parts), re.I)))
    return out


_ALIAS_PATTERNS = _compile_alias_patterns()
_NUM_RE = re.compile(
    r"(?<![\d./])(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)(?![\d/])\s*"
    r"(%|％|nm|奈米|纳米|ナノ|나노|GB|TB|T|W|MW|GW|조|억|兆|億|亿|万|萬|원|달러|美元|ドル|円|billion|million|bn|月|日|年)?",
    re.I,
)
_BIG_UNITS = {"nm", "gb", "tb", "t", "w", "mw", "gw", "조", "억", "兆", "億", "亿", "万", "萬", "원", "달러", "美元", "ドル", "円", "billion", "million", "bn"}


def _title_entities(text: str) -> set[str]:
    """標題中出現的公司／關鍵名詞（跨語言統一成同一個代號）。"""
    s = unicodedata.normalize("NFKC", text or "")
    return {canon for canon, pat in _ALIAS_PATTERNS if pat.search(s)}


def _title_numbers(text: str) -> set[str]:
    """標題中具辨識度的數字，例如 35%、366%、1.6T、2.3、10조、450。

    排除日期（12月17日、12/18）、年份、個位數，以及小於 10% 的百分比這類太常見的數字。
    """
    s = unicodedata.normalize("NFKC", text or "")
    nums = set()
    for m in _NUM_RE.finditer(s):
        raw = m.group(1).replace(",", "")
        unit = (m.group(2) or "").lower()
        if unit in ("月", "日", "年"):
            continue
        unit = {"％": "%", "奈米": "nm", "纳米": "nm", "ナノ": "nm", "나노": "nm"}.get(unit, unit)
        try:
            val = float(raw)
        except ValueError:
            continue
        is_decimal = "." in raw
        if not unit and not is_decimal and 2000 <= val <= 2035:
            continue
        distinctive = (
            is_decimal
            or unit in _BIG_UNITS
            or (unit == "%" and val >= 10)
            or (not unit and val >= 100)
        )
        if distinctive:
            nums.add(f"{val:g}{unit}")
    return nums


def _title_tokens(text: str) -> set[str]:
    """萃取用於相似新聞去重的字元雙元組（CJK/日韓）與英文單字集合。"""
    s = unicodedata.normalize("NFKC", text or "").casefold()
    # 移除常見媒體後綴與括號標籤
    s = re.sub(r"[\[\(【（][^\]\)】）]{1,14}[\]\)】）]", " ", s)
    s = re.sub(r"\s*[-–—|｜]\s*[^-–—|｜]{1,20}$", "", s)
    words = {w for w in re.findall(r"[a-z0-9]{2,}", s)}
    cjk_only = re.sub(r"[^\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]", "", s)
    bigrams = {cjk_only[i : i + 2] for i in range(len(cjk_only) - 1)} if len(cjk_only) >= 2 else set()
    return words | bigrams


def _title_similarity(tok_a: set[str], tok_b: set[str]) -> float:
    if not tok_a or not tok_b:
        return 0.0
    inter = len(tok_a & tok_b)
    if inter < 2:
        return 0.0
    union = len(tok_a | tok_b)
    jaccard = inter / union
    overlap = inter / min(len(tok_a), len(tok_b))
    # 兼顧長度差異（轉載改寫常加副標）
    return max(jaccard, overlap * 0.78)


def smart_deduplicate_items(rows: list[dict[str, Any]], threshold: float = 0.58) -> tuple[list[dict[str, Any]], int]:
    """智慧去重：過濾相同 URL、相同正規化標題，以及 72 小時內高度相似的同事件轉載新聞。

    保留證據層級最高 / 有摘要 / 發布商來源的報導作為主項目，其餘收進 dup_sources 供查證。
    """
    ordered = sorted(
        rows,
        key=lambda x: (
            x.get("evidence_type") == "article_excerpt",
            x.get("evidence_type") == "publisher_feed_content",
            x.get("kind") == "publisher",
            bool(x.get("summary")),
            x.get("published_utc", ""),
        ),
        reverse=True,
    )

    kept: list[dict[str, Any]] = []
    kept_meta: list[tuple[float | None, set[str], str, set[str], set[str]]] = []
    seen_urls: set[str] = set()
    seen_keys: set[str] = set()
    removed = 0

    for row in ordered:
        title_for_match = row.get("title_zh") or row.get("title") or ""
        tkey = normalize_title_key(row.get("title", ""))
        zkey = normalize_title_key(title_for_match)
        ukey = re.sub(r"[?&]utm_[^&]*", "", row.get("url", ""))
        pdt = parse_date(row.get("published_utc"))

        # 完全重複（URL 或標題完全一致）
        if (ukey and ukey in seen_urls) or (tkey and tkey in seen_keys) or (zkey and zkey in seen_keys):
            removed += 1
            continue

        toks = _title_tokens(title_for_match)
        ents = _title_entities(title_for_match) | _title_entities(row.get("title", ""))
        nums = _title_numbers(title_for_match) | _title_numbers(row.get("title", ""))
        ts = pdt.timestamp() if pdt else None
        can_entity_match = len(ents) >= 2 and bool(nums)
        dup_target_idx: int | None = None
        if len(toks) >= 3:
            for idx, (kts, ktoks, kregion, kents, knums) in enumerate(kept_meta):
                gap = abs(ts - kts) if ts is not None and kts is not None else None
                # 72 小時內的跨來源同題新聞才合併
                if gap is not None and gap > 72 * 3600:
                    continue
                sim = _title_similarity(toks, ktoks)
                # 若同語言/同區且相似度高，或跨區譯後高度相似
                if sim >= threshold:
                    dup_target_idx = idx
                    break
                # 跨語言或譯法不同：48 小時內、至少 2 個相同公司／名詞（台積電＝TSMC），
                # 且有相同的具體數字（例如 35%、1.6T、366%），才視為同一事件
                if can_entity_match and gap is not None and gap <= 48 * 3600 and nums & knums:
                    shared = ents & kents
                    if len(shared) >= 2 and len(shared) / len(ents | kents) >= 0.5:
                        dup_target_idx = idx
                        break

        if dup_target_idx is not None:
            target = kept[dup_target_idx]
            dups = list(target.get("dup_sources") or [])
            if len(dups) < 8:
                dups.append(
                    {
                        "source": row.get("source", ""),
                        "region": row.get("region", ""),
                        "title": title_for_match,
                        "url": row.get("url", ""),
                        "published_tpe": row.get("published_tpe", ""),
                    }
                )
            target["dup_sources"] = dups
            target["dup_count"] = int(target.get("dup_count", 0)) + 1
            removed += 1
            continue

        if ukey:
            seen_urls.add(ukey)
        if tkey:
            seen_keys.add(tkey)
        if zkey:
            seen_keys.add(zkey)

        item = dict(row)
        item["dup_count"] = int(item.get("dup_count", 0))
        item["dup_sources"] = list(item.get("dup_sources") or [])
        kept.append(item)
        kept_meta.append((ts, toks, str(row.get("region", "")), ents, nums))

    kept.sort(key=lambda x: x.get("published_utc", ""), reverse=True)
    return kept, removed


def has_content(row: dict[str, Any]) -> bool:
    """是否有可閱讀的內容（摘要或原文節錄），而不是只有標題。"""
    return row.get("evidence_type", "headline_only") != "headline_only" and bool(row.get("summary"))


def sort_content_first(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """依台北日期新到舊；同一天內有內容的排前面，再依時間新到舊。"""
    by_time = sorted(rows, key=lambda x: x.get("published_utc", ""), reverse=True)
    return sorted(by_time, key=lambda x: (str(x.get("published_tpe", ""))[:10], has_content(x)), reverse=True)


def _deduplicate(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    kept, _ = smart_deduplicate_items(rows)
    return kept


def _attach_cached_translations(rows: list[dict[str, Any]]) -> None:
    """把已翻譯過的繁中標題附到外文報導上，讓去重時可以跨語言比對。"""
    try:
        import translator  # 延後載入，避免互相引用
    except Exception:
        return
    for r in rows:
        if r.get("title_zh"):
            continue
        title = str(r.get("title", ""))
        if translator.needs_translation(title, str(r.get("region", ""))):
            zh = translator.get_cached(title)
            if zh:
                r["title_zh"] = zh


def refresh_all_news() -> dict[str, Any]:
    """並發抓取所有啟用中的來源，合併並去重後寫入 news_store.json。"""
    cfg = load_config()
    old_store = load_store()
    compiled_cats = compile_categories(cfg)
    now_utc = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    retention_days = int(cfg.get("retention_days", 14))
    feeds = [f for f in cfg.get("feeds", []) if f.get("enabled", True)]

    statuses: list[dict[str, Any]] = []
    fresh_rows: list[dict[str, Any]] = []

    with cf.ThreadPoolExecutor(max_workers=6) as pool:
        futures = [pool.submit(_fetch_single_feed, f, compiled_cats, now_utc, 8) for f in feeds]
        for fut in cf.as_completed(futures):
            st, rows = fut.result()
            statuses.append(st)
            fresh_rows.extend(rows)

    statuses.sort(key=lambda x: (x["state"] != "ok", x["region"], x["name"]))

    # 保留舊資料中有抓過原文摘要的紀錄
    prior_map = {r.get("id"): r for r in old_store.get("items", [])}
    for row in fresh_rows:
        old = prior_map.get(row["id"])
        if old and old.get("evidence_type") == "article_excerpt" and old.get("summary"):
            row["summary"] = old["summary"]
            row["evidence_type"] = "article_excerpt"
            row["summary_checked_utc"] = old.get("summary_checked_utc")
            if old.get("excerpt"):
                row["excerpt"] = old["excerpt"]

    # 保留尚未過期的舊資料
    cutoff = dt.timedelta(days=retention_days)
    kept_old: list[dict[str, Any]] = []
    for r in old_store.get("items", []):
        pdt = parse_date(r.get("published_utc"))
        if pdt and now_utc - pdt <= cutoff:
            # 重新依最新分類規則分類
            r["tags"] = classify_text(f"{r.get('title', '')} {r.get('summary', '')}", compiled_cats)
            kept_old.append(r)

    _attach_cached_translations(fresh_rows + kept_old)
    merged, dup_removed = smart_deduplicate_items(fresh_rows + kept_old)
    region_counts = dict(Counter(r["region"] for r in merged))
    evidence_counts = dict(Counter(r["evidence_type"] for r in merged))

    store = {
        "version": 1,
        "collected_utc": now_utc.isoformat(),
        "collected_tpe": now_utc.astimezone(TAIPEI_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "fresh_count": len(fresh_rows),
        "retained_count": len(merged),
        "dup_removed_count": dup_removed,
        "region_counts": region_counts,
        "evidence_counts": evidence_counts,
        "feed_status": statuses,
        "items": merged,
    }
    save_store(store)
    return store


def fetch_article_preview(item_id: str, url: str) -> dict[str, Any]:
    """禮貌性開啟單篇報導網址，擷取真實內文節錄供桌面版右側面板預覽。"""
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("https", "http") or not parsed.hostname:
        return {"ok": False, "error": "無效的報導網址"}

    # 基本 robots.txt 檢查（失敗則保守允許單次使用者主動點擊）
    try:
        robots_url = f"{parsed.scheme}://{parsed.hostname}/robots.txt"
        req = urllib.request.Request(robots_url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=4, context=_ssl_context()) as rr:
            if rr.status == 200:
                rp = RobotFileParser()
                rp.parse(rr.read(100_000).decode("utf-8", "ignore").splitlines())
                if not rp.can_fetch(USER_AGENT, url):
                    return {"ok": False, "error": "該網站 robots.txt 不允許程式抓取，請直接點擊「開啟原始網頁」。"}
    except Exception:
        pass

    try:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8,ja;q=0.7,ko;q=0.7",
            },
        )
        with urllib.request.urlopen(req, timeout=10, context=_ssl_context()) as resp:
            final_url = resp.geturl()
            ctype = resp.headers.get("Content-Type", "")
            if "html" not in ctype.lower():
                return {"ok": False, "error": f"非網頁格式 ({ctype})，請直接開啟原始連結。"}
            raw_bytes = resp.read(1_800_000)
            charset = "utf-8"
            m = re.search(r"charset=([a-zA-Z0-9_-]+)", ctype, re.I)
            if m:
                charset = m.group(1)
            page_html = raw_bytes.decode(charset, errors="replace")
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403, 451):
            return {"ok": False, "error": f"來源網站限制存取 (HTTP {exc.code})，請直接點擊「開啟原始網頁」閱讀。"}
        return {"ok": False, "error": f"讀取失敗 (HTTP {exc.code})，請直接開啟原始網頁。"}
    except Exception as exc:
        return {"ok": False, "error": f"無法連線至來源網站 ({type(exc).__name__})"}

    # Google News 導向頁常無正文
    if "news.google.com" in (urllib.parse.urlsplit(final_url).hostname or ""):
        return {
            "ok": False,
            "error": "此連結為 Google News 轉址頁，無法直接取得正文，請點擊「開啟原始網頁」檢視全文。",
            "final_url": final_url,
        }

    extractor = _TextExtractor(only_paragraphs=True)
    try:
        extractor.feed(page_html)
    except Exception:
        return {"ok": False, "error": "網頁解析失敗，請直接開啟原始網頁。"}

    if extractor.paywalled:
        return {"ok": False, "error": "此報導為付費牆內容，無法預覽全文，請直接開啟原始網頁。"}

    paragraphs = []
    for line in extractor.get_text().split("\n"):
        s = line.strip()
        if len(s) < 28 or NOISE_RE.search(s):
            continue
        paragraphs.append(s)
        if len(paragraphs) >= 6:
            break

    if not paragraphs:
        return {"ok": False, "error": "未能擷取到足夠的正文段落（可能需 JavaScript 渲染），請直接開啟原始網頁。"}

    excerpt = "\n\n".join(paragraphs)[:1600]
    summary = short_summary(paragraphs[0], 240)
    checked_utc = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()

    # 回寫快取
    store = load_store()
    updated = False
    for row in store.get("items", []):
        if row.get("id") == item_id:
            row["evidence_type"] = "article_excerpt"
            row["summary"] = summary
            row["excerpt"] = excerpt
            row["summary_checked_utc"] = checked_utc
            updated = True
            break
    if updated:
        save_store(store)

    return {
        "ok": True,
        "summary": summary,
        "excerpt": excerpt,
        "checked_utc": checked_utc,
        "final_url": final_url,
        "evidence_type": "article_excerpt",
    }


def export_markdown(items: list[dict[str, Any]], title: str, collected_tpe: str | None) -> str:
    lines = [
        f"# {title}",
        "",
        f"- 匯出時間：{dt.datetime.now(TAIPEI_TZ).strftime('%Y-%m-%d %H:%M')} (Asia/Taipei)",
        f"- 最後抓取時間：{collected_tpe or '尚未抓取'}",
        f"- 收錄筆數：{len(items)}",
        "- 原則：僅收錄真實來源報導，依證據層級標示 `原文節錄` / `RSS摘要` / `僅標題`。",
        "",
    ]
    ev_label = {
        "article_excerpt": "原文節錄",
        "publisher_feed_content": "RSS全文摘要",
        "publisher_abstract": "RSS摘要",
        "headline_only": "僅標題",
    }
    for idx, r in enumerate(items, 1):
        ev = ev_label.get(r.get("evidence_type", ""), "僅標題")
        tags = " / ".join(r.get("tags", []))
        lines.append(f"### {idx}. {r.get('title', '')}")
        lines.append(f"- 來源：{r.get('source', '')} ({r.get('region', '')})｜時間：{r.get('published_tpe', '')}｜分類：`{tags}`｜證據：`{ev}`")
        if r.get("summary"):
            lines.append(f"- 摘要：{r['summary']}")
        lines.append(f"- 連結：{r.get('url', '')}")
        lines.append("")
    return "\n".join(lines)
