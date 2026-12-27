"""1回起動すれば、その日の 15:45 まで20分おきに記録し続ける。"""
import csv
import datetime as dt
import os
import subprocess
import sys
import time
from pathlib import Path

import forecast

JST = dt.timezone(dt.timedelta(hours=9))
BEGIN, END = dt.time(9, 32), dt.time(15, 45)
STEP = 20 * 60
MAX_RUN = dt.timedelta(hours=5, minutes=35)   # GitHubの上限6時間より手前で次の起動に引き継ぐ
CSV_PATH = Path("data/waits.csv")


def now():
    return dt.datetime.now(JST)


def git(*args):
    return subprocess.run(["git", *args]).returncode == 0


def save():
    git("add", "-A", "data")
    if Path("FORECAST.md").exists():
        git("add", "FORECAST.md")
    if not git("diff", "--cached", "--quiet"):
        git("commit", "-qm", "待ち時間を記録")
    for _ in range(3):
        if git("pull", "-q", "--rebase", "--autostash") and git("push", "-q"):
            return
        time.sleep(5)
    print("保存(push)に失敗。次の記録のときにもう一度送ります。", flush=True)


def rows_today():
    if not CSV_PATH.exists():
        return []
    day = now().strftime("%Y-%m-%d")
    with CSV_PATH.open(encoding="utf-8") as f:
        return [r for r in csv.DictReader(f) if r["time_jst"].startswith(day)]


def sample():
    first = not rows_today()
    ok = subprocess.run([sys.executable, "collect.py"]).returncode == 0
    if ok:
        subprocess.run([sys.executable, "forecast.py"])
        if first:
            forecast.notify("さわやか 今日の記録を開始", f"{now():%H:%M} に1回目を取得しました。")
    save()
    return ok


def hand_over():
    repo = os.environ.get("GITHUB_REPOSITORY")
    if repo and subprocess.run(["gh", "workflow", "run", "sawayaka.yml", "-R", repo]).returncode == 0:
        print("続きの記録を起動しました。")


def main():
    start = now()
    if start.date() > forecast.TARGET:
        print("対象日を過ぎたので何もしません。")
        return
    begin = dt.datetime.combine(start.date(), BEGIN, JST)
    end = dt.datetime.combine(start.date(), END, JST)
    if start >= end:
        print("今日の記録時間は終わっています。")
        return
    limit = min(end, start + MAX_RUN)
    if limit <= begin:
        print("早すぎる起動なので、次の起動に任せます。")
        return
    if start < begin:
        print(f"{BEGIN:%H:%M} まで待ちます。", flush=True)
        time.sleep((begin - start).total_seconds())
    good = 0
    while True:
        tick = now()
        good += sample()
        latest = rows_today()[-19:]
        if latest and sum(r["status"] == "closed" for r in latest) >= 15:
            print("ほとんどの店が休みなので、今日はここで終わります。")
            break
        nxt = tick + dt.timedelta(seconds=STEP)
        if nxt >= limit:
            if nxt < end:      # 上限時間で切れるときは、続きを自分で起動する
                hand_over()
            break
        time.sleep(max(0, (nxt - now()).total_seconds()))
    if not good:
        sys.exit("一度も取得できませんでした。")


if __name__ == "__main__":
    main()
