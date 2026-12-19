# -*- coding: utf-8 -*-
"""雲端版每日產業日報：抓取新聞 → 補翻繁中 → 產生手機網頁（site/index.html）。

由 GitHub Actions 排程執行，不需要開電腦。本倉庫為公開倉庫，不含任何個人持股或金鑰。
"""

from __future__ import annotations

import sys
import time

import build_page
import fetcher
import translator


def _untranslated(row: dict) -> bool:
    reg = str(row.get("region", ""))
    for field in ("title", "summary"):
        txt = str(row.get(field) or "")
        if txt and translator.needs_translation(txt, reg) and translator.get_cached(txt) is None:
            return True
    return False


def main() -> int:
    t0 = time.time()
    store = fetcher.refresh_all_news()
    ok_feeds = sum(1 for s in store.get("feed_status", []) if s.get("state") == "ok")
    total_feeds = len(store.get("feed_status", []))
    print(f"來源：{ok_feeds}/{total_feeds} 正常，保留 {len(store.get('items', []))} 則", flush=True)
    for s in store.get("feed_status", []):
        if s.get("state") != "ok":
            print(f"  失敗：{s.get('name')}｜{s.get('error')}", flush=True)
    if total_feeds and ok_feeds == 0:
        print("所有來源都抓取失敗，本次不更新網頁", flush=True)
        return 1

    # 由新到舊補翻還沒翻譯的標題與摘要（翻譯結果存在 data/translation_cache.json，下次沿用）
    need = [r for r in store.get("items", []) if _untranslated(r)]
    print(f"待翻譯：{len(need)} 則", flush=True)
    if need:
        try:
            translator.translate_batch_news(need, max_items=300)
        except Exception as exc:  # 翻譯失敗不影響出刊，下次再補
            print(f"翻譯中斷：{type(exc).__name__}: {exc}", flush=True)
    translator.save_cache()
    left = sum(1 for r in store.get("items", []) if _untranslated(r))
    print(f"翻譯後仍待翻：{left} 則", flush=True)

    out = build_page.build(fetcher.load_store())
    print(f"網頁已產生：{out}（{out.stat().st_size // 1024} KB），耗時 {time.time() - t0:.0f} 秒", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
