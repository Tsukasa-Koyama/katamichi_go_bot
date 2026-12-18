#!/usr/bin/env python3
"""片道GO! (https://cp.toyota.jp/rentacar/) を監視し、条件に合う新着車両を Discord / ntfy に通知する。"""
import json
import os
import re
import sys
import time
import unicodedata
from datetime import date
from pathlib import Path

import requests
from bs4 import BeautifulSoup

URL = "https://cp.toyota.jp/rentacar/"
STATE_FILE = Path(os.environ.get("STATE_FILE", "state.json"))
# ページ取得の連続失敗回数。GitHub のサーバーによってはサイトに弾かれることがあるため、
# 1回の失敗ではジョブを失敗にせず、連続して失敗したときだけ通知する。
HEALTH_FILE = Path(os.environ.get("HEALTH_FILE", "health.json"))
FAIL_ALERT_AT = int(os.environ.get("FAIL_ALERT_AT", "10"))
WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "")
# 先頭に付けるメンション（例: "<@123456789012345678>" や "@everyone"）。
# Discord はメンション付きのメッセージだとスマホにもプッシュ通知を出しやすい。
MENTION = os.environ.get("DISCORD_MENTION", "").strip()
# ntfy (https://ntfy.sh) のトピック名。誰でも購読できるので推測されにくい名前にする。
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
NTFY_SERVER = (os.environ.get("NTFY_SERVER", "").strip() or "https://ntfy.sh").rstrip("/")

# ---- 条件 ----
START_PREF = os.environ.get("START_PREF", "東京都")
DEST_LABEL = os.environ.get("DEST_LABEL", "愛知県")
# 出発期間がこの範囲と1日でも重なる車両を対象にする
TARGET_DATE_FROM = date.fromisoformat(os.environ.get("TARGET_DATE_FROM", os.environ.get("TARGET_DATE", "2026-12-19")))
TARGET_DATE_TO = date.fromisoformat(os.environ.get("TARGET_DATE_TO", os.environ.get("TARGET_DATE", "2026-12-20")))
# 返却先は「〇〇 返却可能店舗（下記参照）」と会社単位でしか出ないため、返却会社名で判定する
# （ページ下部「片道GO!返却可能店舗一覧」より）。愛知県着ならトヨタレンタリース愛知・名古屋。
RETURN_COMPANIES = [
    s.strip()
    for s in os.environ.get(
        "RETURN_COMPANIES", "トヨタレンタリース愛知,トヨタレンタリース名古屋"
    ).split(",")
    if s.strip()
]


def norm(s: str) -> str:
    """全角/半角・空白の揺れを吸収する。"""
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", s)).strip()


def parse_period(text: str):
    """'2026年12月11日 ～ 12月18日' / '2026年12月28日 ～ 2027年1月3日' を (start, end) に。"""
    t = norm(text)
    m = re.search(r"(\d{4})年(\d{1,2})月(\d{1,2})日\s*[~〜～-]\s*(?:(\d{4})年)?(\d{1,2})月(\d{1,2})日", t)
    if not m:
        return None
    y1, m1, d1, y2, m2, d2 = m.groups()
    start = date(int(y1), int(m1), int(d1))
    end = date(int(y2) if y2 else int(y1), int(m2), int(d2))
    if end < start and not y2:  # 年またぎ
        end = date(end.year + 1, end.month, end.day)
    return start, end


def text_of(el, sel):
    found = el.select_one(sel)
    return norm(found.get_text(" ")) if found else ""


def fetch_items():
    # サイト側が一時的に 403 / 5xx を返すことがあるので、少し待って数回やり直す
    for attempt in range(1, 4):
        try:
            res = requests.get(URL, headers={"User-Agent": "Mozilla/5.0 (katamichi-go-watcher)"}, timeout=30)
            res.raise_for_status()
            break
        except requests.RequestException as e:
            if attempt == 3:
                raise
            wait = 10 * attempt
            print(f"ページ取得失敗（{attempt}回目）: {e} → {wait}秒後に再試行", file=sys.stderr)
            time.sleep(wait)
    res.encoding = "utf-8"
    soup = BeautifulSoup(res.text, "lxml")

    items = {}
    # 出発店舗順・返却店舗順の2つのリストに同じ車両が載るので key で重複を除く
    for li in soup.select("li.service-item"):
        start_shop = text_of(li, ".service-item__shop-start p:not(.label-sp)")
        return_shop = text_of(li, ".service-item__shop-return p:not(.label-sp)")
        period_text = text_of(li, ".service-item__date p:not(.label-sp)")
        car = text_of(li, ".service-item__info__car-type p:not(.label-sp)")
        cond = text_of(li, ".service-item__info__condition p:not(.label-sp)")
        tel_shop = text_of(li, ".service-item__reserve-shop")
        tel = text_of(li, ".service-item__reserve-tel")
        body = li.select_one(".service-item__body")
        entry_end = bool(body and "show-entry-end" in (body.get("class") or []))

        key = "|".join([start_shop, return_shop, period_text, car])
        items[key] = dict(
            key=key, start_shop=start_shop, return_shop=return_shop, period=period_text,
            car=car, cond=cond, tel_shop=tel_shop, tel=tel, entry_end=entry_end,
        )
    return list(items.values())


def matches(it) -> bool:
    if norm(START_PREF) not in it["start_shop"]:
        return False
    if not any(norm(c) in it["return_shop"] for c in RETURN_COMPANIES):
        return False
    p = parse_period(it["period"])
    return bool(p and p[0] <= TARGET_DATE_TO and TARGET_DATE_FROM <= p[1])


def send_discord(content: str):
    # Discord の 2000 文字制限に合わせて分割
    chunks, buf = [], ""
    for line in content.split("\n"):
        if len(buf) + len(line) + 1 > 1900:
            chunks.append(buf)
            buf = ""
        buf += line + "\n"
    chunks.append(buf)
    for c in chunks:
        r = requests.post(WEBHOOK_URL, json={"content": c}, timeout=30)
        r.raise_for_status()


def send_ntfy(title: str, message: str, priority: int = 4, tags=("car",)):
    # JSON で送ると日本語のタイトルもそのまま使える
    r = requests.post(
        NTFY_SERVER,
        json={
            "topic": NTFY_TOPIC,
            "title": title,
            "message": message[:3900],
            "priority": priority,
            "tags": list(tags),
            "click": URL,
        },
        timeout=30,
    )
    r.raise_for_status()


def send_all(title: str, body: str, discord_body: str, priority: int = 4, tags=("car",)) -> bool:
    """設定済みの全通知先に送る。1つでも成功すれば True。失敗は標準エラーに出す。"""
    targets = []
    if WEBHOOK_URL:
        targets.append(("Discord", lambda: send_discord(f"{MENTION} {discord_body}".strip())))
    if NTFY_TOPIC:
        targets.append(("ntfy", lambda: send_ntfy(title, body, priority, tags)))
    if not targets:
        print("通知先が未設定です（DISCORD_WEBHOOK_URL / NTFY_TOPIC）", file=sys.stderr)
        return False
    ok = 0
    for name, fn in targets:
        try:
            fn()
            print(f"{name} に送信しました")
            ok += 1
        except Exception as e:
            print(f"{name} への送信に失敗: {e}", file=sys.stderr)
    global SEND_FAILED
    SEND_FAILED = ok < len(targets)
    return ok > 0


SEND_FAILED = False


def date_label() -> str:
    if TARGET_DATE_FROM == TARGET_DATE_TO:
        return f"{TARGET_DATE_FROM:%m/%d}出発可"
    return f"{TARGET_DATE_FROM:%m/%d}〜{TARGET_DATE_TO:%m/%d}出発可"


def notify(new_items) -> bool:
    title = f"片道GO! 新着 {START_PREF}発→{DEST_LABEL}着 {date_label()} ({len(new_items)}件)"
    blocks = []
    for it in new_items:
        flag = "（※ページ上で受付終了表示の可能性あり）" if it["entry_end"] else ""
        blocks.append(
            f"{it['car']}{flag}\n"
            f"出発: {it['start_shop']}\n返却: {it['return_shop']}\n"
            f"期間: {it['period']}\n条件: {it['cond']}\n"
            f"予約: {it['tel_shop']} {it['tel']}"
        )
    body = "\n\n".join(blocks)
    discord_body = f"🚗 **{title}**\n\n" + "\n\n".join(
        "**" + b.replace("\n", "**\n", 1) for b in blocks
    ) + f"\n\n{URL}"
    return send_all(title, body, discord_body, priority=5, tags=("car", "rotating_light"))


def send_test():
    """通知先の疎通確認用。ページも取得して現在の一致件数を添える。state は更新しない。"""
    try:
        items = fetch_items()
        status = f"ページ取得OK: 全{len(items)}件中 条件一致 {sum(matches(it) for it in items)}件"
    except Exception as e:  # ページ側の不調でもテスト通知自体は送る
        status = f"ページ取得失敗: {e}"
    title = "片道GO! 監視のテスト通知です"
    body = f"条件: {START_PREF}発 → {DEST_LABEL}着 / {date_label()}\n{status}"
    send_all(title, body, f"✅ **{title}**\n{body}", priority=3, tags=("white_check_mark",))
    if SEND_FAILED or not (WEBHOOK_URL or NTFY_TOPIC):
        sys.exit(1)
    print("テスト通知を送信しました:", status)


def main():
    if os.environ.get("TEST_NOTIFY", "").lower() in ("1", "true", "yes"):
        send_test()
        return
    health = json.loads(HEALTH_FILE.read_text()) if HEALTH_FILE.exists() else {"fail_count": 0}
    try:
        items = fetch_items()
        if not items:
            raise RuntimeError("車両が1件も取れませんでした（ページ構造が変わった可能性）")
    except Exception as e:
        health["fail_count"] = health.get("fail_count", 0) + 1
        HEALTH_FILE.write_text(json.dumps(health) + "\n")
        print(f"::warning::ページ取得失敗（{health['fail_count']}回連続）: {e}")
        if health["fail_count"] == FAIL_ALERT_AT:
            msg = f"ページの取得に{FAIL_ALERT_AT}回連続で失敗しています．監視が止まっている可能性があるので，片道GO!のページを自分でも確認してください．\n最後のエラー: {e}"
            send_all("片道GO! 監視エラー", msg, f"⚠️ **片道GO! 監視エラー**\n{msg}\n{URL}", priority=4, tags=("warning",))
            sys.exit(1)  # このときだけジョブを失敗にする
        return
    if health.get("fail_count"):
        health["fail_count"] = 0
        HEALTH_FILE.write_text(json.dumps(health) + "\n")
    hits = [it for it in items if matches(it)]
    print(f"全{len(items)}件中 条件一致 {len(hits)}件")

    seen = set(json.loads(STATE_FILE.read_text())) if STATE_FILE.exists() else set()
    new = [it for it in hits if it["key"] not in seen]
    for it in new:
        print("NEW:", it["key"])

    if new and not notify(new):
        # どこにも送れなかったときは state を更新せず、次回また通知を試みる
        sys.exit(1)
    # 今回一致したものだけを保存（一度消えて再掲載された場合も再通知される）
    STATE_FILE.write_text(json.dumps(sorted(it["key"] for it in hits), ensure_ascii=False, indent=1) + "\n")
    if SEND_FAILED:
        sys.exit(1)  # 一部の通知先だけ失敗した場合もジョブを失敗にして気づけるようにする


if __name__ == "__main__":
    main()
