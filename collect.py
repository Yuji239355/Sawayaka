"""さわやか公式「お店の待ち時間」から浜松市周辺19店の表示を記録する。"""
import csv
import datetime as dt
import os
import re
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

URL = os.environ.get("SAWAYAKA_URL", "https://www.genkotsu-hb.com/shop/waittime/")
CSV_PATH = Path(os.environ.get("WAITS_CSV", "data/waits.csv"))
JST = dt.timezone(dt.timedelta(hours=9))
STORES = [
    "菊川本店", "掛川インター店", "掛川本店", "袋井本店", "磐田本店", "豊田店",
    "浜松篠ケ瀬店", "イオンモール浜松市野店", "浜松有玉店", "浜松白羽店",
    "浜松遠鉄店", "浜松和合店", "浜松鴨江店", "浜松富塚店", "浜松西インター店",
    "浜松高塚店", "浜北店", "細江本店", "湖西浜名湖店",
]


def parse(text):
    """表示文 -> (組数, 分, 状態)。読めない表示は unknown とし、原文を残す。"""
    t = re.sub(r"\s+", " ", text).strip()
    if "定休" in t or "休業" in t:
        return None, None, "closed"
    if "停止" in t or "終了" in t or "時間外" in t or "開始前" in t:
        return None, None, "stopped"
    m = re.search(r"(\d+)\s*組", t)
    groups = int(m.group(1)) if m else None
    rest = t[:m.start()] + " " + t[m.end():] if m else t
    h = re.search(r"(\d+)\s*時間", rest)
    minutes = None
    if h:
        minutes = int(h.group(1)) * 60
        rest = rest[:h.start()] + " " + rest[h.end():]
    n = re.search(r"\d+", rest)
    if n and "分" in rest:
        minutes = (minutes or 0) + int(n.group())
    if minutes is None and groups == 0:
        minutes = 0
    return groups, minutes, "open" if minutes is not None else "unknown"


def scrape():
    out = {}
    with sync_playwright() as p:
        browser = p.chromium.launch(channel=os.environ.get("BROWSER_CHANNEL") or None)
        page = browser.new_page(locale="ja-JP", timezone_id="Asia/Tokyo")
        page.route("**/*", lambda r: r.abort()
                   if r.request.resource_type in ("image", "font", "media") else r.continue_())
        page.goto(URL, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_selector("li iframe", state="attached", timeout=30000)
        for li in page.locator("li:has(iframe)").all():
            label = re.sub(r"\s+", "", li.locator("p").first.inner_text())
            store = next((s for s in STORES if label.startswith(s)), None)
            if not store:
                continue
            text = ""
            try:
                el = li.locator("iframe").first
                el.scroll_into_view_if_needed(timeout=5000)
                frame = el.element_handle().content_frame()
                for _ in range(20):
                    text = frame.locator("body").inner_text(timeout=10000).strip()
                    if parse(text)[2] != "unknown":
                        break
                    page.wait_for_timeout(500)
            except Exception as e:  # 1店の失敗で全体を止めない
                print(f"{store}: {type(e).__name__}", file=sys.stderr)
            out[store] = re.sub(r"\s+", " ", text)
        browser.close()
    return out


def main():
    now = dt.datetime.now(JST)
    raw = scrape()
    rows, good = [], 0
    for s in STORES:
        text = raw.get(s, "")
        g, m, st = parse(text)
        good += st != "unknown"
        rows.append([now.strftime("%Y-%m-%d %H:%M"), s,
                     "" if g is None else g, "" if m is None else m, st, text])
    CSV_PATH.parent.mkdir(parents=True, exist_ok=True)
    new = not CSV_PATH.exists()
    with CSV_PATH.open("a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["time_jst", "store", "groups", "wait_min", "status", "raw"])
        w.writerows(rows)
    for r in rows:
        print(*r[1:5], "|", r[5])
    print(f"{good}/{len(STORES)}店を取得")
    if good < len(STORES) // 2:
        sys.exit("半数以上の店が読めません。ページの作りが変わった可能性があります。")


if __name__ == "__main__":
    main()
