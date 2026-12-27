"""蓄積データと事前情報から 2027-01-10 の待ち時間を店舗×発券時刻で予測する。

log(待ち分+15) = 日の混み具合 + 店の傾向 + 時刻の傾向 + 店×時刻のくせ
店・時刻・くせは、データが少ないうちは事前値(PRIOR)に寄せる。
"""
import csv
import datetime as dt
import json
import math
import os
import statistics as stt
import urllib.request
from collections import defaultdict
from pathlib import Path

JST = dt.timezone(dt.timedelta(hours=9))
CSV_PATH = Path(os.environ.get("WAITS_CSV", "data/waits.csv"))
OUT = Path(os.environ.get("FORECAST_MD", "FORECAST.md"))
STATE = Path(os.environ.get("STATE_JSON", "data/state.json"))
TARGET = dt.date(2027, 1, 10)
OPEN = 10 * 60 + 30            # 開店 10:30。開店前の発券は開店から待ちを数える
SEAT_FROM, SEAT_TO = 12 * 60, 14 * 60 + 15   # 着席したい時間帯(15時までに食べ終える)
SEAT_LIMIT = 14 * 60 + 45      # 混雑が上振れしても超えたくない着席時刻
C = 15.0
SLOTS = list(range(9 * 60 + 30, 14 * 60 + 1, 30))       # 予測を出す発券時刻
FIT_SLOTS = list(range(9 * 60 + 30, 15 * 60 + 31, 30))  # 学習に使う記録時刻

# 土日祝の昼・夕の平均待ち(分)。
# 実測平均(2025年1-7月, charihoi.com): 豊田 磐田 和合 篠ケ瀬 白羽 有玉 富塚
# 他は2024年9月の日曜の値と通年平均(note さわやか待ち時間分析)から換算した概算。
PRIOR = {
    "豊田店": 46, "磐田本店": 47, "浜松和合店": 49, "浜松篠ケ瀬店": 50,
    "浜松白羽店": 50, "浜松有玉店": 50, "浜松富塚店": 50, "浜松鴨江店": 51,
    "菊川本店": 52, "細江本店": 54, "浜北店": 63, "袋井本店": 69,
    "浜松高塚店": 70, "掛川本店": 71, "掛川インター店": 78,
    "イオンモール浜松市野店": 95, "浜松西インター店": 100,
    "湖西浜名湖店": 122, "浜松遠鉄店": 180,
}
LATE_START = {"イオンモール浜松市野店", "浜松遠鉄店"}  # 受付開始 10:00(他は9:30)
# 時刻別の平均(同 note)を昼夕平均で割った比
HOUR = {9: .83, 10: .71, 11: .99, 12: 1.09, 13: .93, 14: .67, 15: .46}


def hm(m):
    return f"{int(m) // 60}:{int(m) % 60:02d}"


def slot_ratio(s):
    h, f = s // 60, (s % 60) / 60
    return HOUR[h] * (1 - f) + HOUR.get(h + 1, HOUR[h]) * f


def day_info(d):
    """(店の傾向に使う重み, 1/10の混み具合に使う重み, 補正)"""
    if d.month == 1 and d.day in (2, 3):
        # 年末年始は通常の土日の約2.1倍(134分/63分)なので割り引く
        return 0.6, 0.4, -math.log(2.1)
    if dt.date(2026, 12, 28) <= d <= dt.date(2026, 12, 30):
        return 0.6, 0.0, 0.0
    if d == dt.date(2027, 1, 9):
        return 2.0, 2.0, 0.0
    if d.weekday() >= 5:
        return 1.0, 1.0, 0.0
    return 0.3, 0.0, 0.0


def load():
    cell = defaultdict(list)
    if CSV_PATH.exists():
        with CSV_PATH.open(encoding="utf-8") as f:
            for r in csv.DictReader(f):
                if r["status"] != "open" or r["store"] not in PRIOR:
                    continue
                t = dt.datetime.strptime(r["time_jst"], "%Y-%m-%d %H:%M")
                if t.date() >= TARGET:
                    continue
                s = round((t.hour * 60 + t.minute) / 30) * 30
                if s in FIT_SLOTS:
                    cell[(t.date(), r["store"], s)].append(float(r["wait_min"]))
    return {k: math.log(stt.median(v) + C) for k, v in cell.items()}


def fit(obs):
    base = stt.mean(math.log(v + C) for v in PRIOR.values())
    s0 = {k: math.log(v + C) - base for k, v in PRIOR.items()}
    t0 = {s: math.log(slot_ratio(s)) for s in FIT_SLOTS}
    S, T, X, L = dict(s0), dict(t0), defaultdict(float), {}
    days = sorted({k[0] for k in obs})

    def shrink(key, resid, prior, k):
        num, den = defaultdict(float), defaultdict(float)
        for o, y in obs.items():
            w = day_info(o[0])[0]
            num[key(o)] += w * resid(o, y)
            den[key(o)] += w
        return {q: (num[q] + k * prior(q)) / (den[q] + k) for q in set(den) | set(prior.keys_)}

    class P:
        def __init__(self, d): self.d, self.keys_ = d, list(d)
        def __call__(self, q): return self.d.get(q, 0.0)

    for _ in range(60):
        for d in days:
            L[d] = stt.mean(y - S[o[1]] - T[o[2]] - X[o[1:]] for o, y in obs.items() if o[0] == d)
        S = shrink(lambda o: o[1], lambda o, y: y - L[o[0]] - T[o[2]] - X[o[1:]], P(s0), 8)
        T = shrink(lambda o: o[2], lambda o, y: y - L[o[0]] - S[o[1]] - X[o[1:]], P(t0), 10)
        X = defaultdict(float, shrink(lambda o: o[1:], lambda o, y: y - L[o[0]] - S[o[1]] - T[o[2]], P({}), 3))
    num, den = base, 1.0
    for d in days:
        _, w, adj = day_info(d)
        num, den = num + w * (L[d] + adj), den + w
    res = [y - L[o[0]] - S[o[1]] - T[o[2]] - X[o[1:]] for o, y in obs.items()]
    n = len(res)
    var = (sum(r * r for r in res) + 50 * 0.4 ** 2) / (n + 50)
    sigma = math.sqrt(var + 0.35 ** 2 / den)     # 店ごとのぶれ + 当日の混み具合の不確かさ
    return S, T, X, num / den, sigma, days


def predict(model):
    S, T, X, level, sigma, _ = model
    out = {}
    for st in PRIOR:
        for s in SLOTS:
            if s < (600 if st in LATE_START else 570):
                continue
            mu = level + S[st] + T[s] + X[(st, s)]
            mid = max(0, math.exp(mu) - C)
            hi = max(0, math.exp(mu + 0.84 * sigma) - C)
            start = max(s, OPEN)
            out[(st, s)] = (mid, hi, start + mid, start + hi)
    return out


def best(pred):
    """店ごとに、着席が希望時間帯に入る発券時刻のうち待ちが最短のもの。"""
    rows = []
    for st in PRIOR:
        ok = [(v[0], s, v) for (q, s), v in pred.items()
              if q == st and SEAT_FROM <= v[2] <= SEAT_TO and v[3] <= SEAT_LIMIT]
        if ok:
            rows.append((st, min(ok)[1], min(ok)[2]))
    return sorted(rows, key=lambda r: r[2][0])


def notify(title, body):
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not topic:
        return
    data = json.dumps({"topic": topic, "title": title, "message": body,
                       "click": "https://www.genkotsu-hb.com/shop/waittime/"}).encode()
    try:
        urllib.request.urlopen(urllib.request.Request(
            "https://ntfy.sh/", data, {"Content-Type": "application/json"}), timeout=20)
    except OSError as e:
        print("ntfy送信に失敗:", e)


def live(now):
    """当日: 直近の実測から、今発券した場合の着席目安を並べる。"""
    with CSV_PATH.open(encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    last = rows[-1]["time_jst"]
    m = now.hour * 60 + now.minute
    cur = sorted((float(r["wait_min"]), r["store"]) for r in rows
                 if r["time_jst"] == last and r["status"] == "open")
    return "\n".join(f"{s} {w:.0f}分 → {hm(max(m, OPEN) + w)}頃" for w, s in cur[:6])


def main():
    now = dt.datetime.now(JST)
    if os.environ.get("NOW_JST"):
        now = dt.datetime.fromisoformat(os.environ["NOW_JST"]).replace(tzinfo=JST)
    if now.date() == TARGET:
        body = live(now)
        print(body)
        if body and now.hour < 15:
            notify("さわやか 今発券した場合の案内目安", body)
        return
    obs = load()
    model = fit(obs)
    pred = predict(model)
    rows = best(pred)
    days = model[5]
    md = ["# 2027年1月10日(日) さわやか 待ち時間予測", "",
          f"更新: {now:%Y-%m-%d %H:%M} / 使った実測: {len(days)}日分・{len(obs)}点"
          + ("(まだ実測なし。過去の公開データだけの暫定値)" if not days else ""), "",
          "12:00〜14:15に着席できる発券時刻のうち、待ちが最も短いもの。", "",
          "| 順位 | 店 | 発券時刻 | 予測待ち | 混んだ場合 | 着席目安 |", "|---|---|---|---|---|---|"]
    md += [f"| {i} | {st} | {hm(s)} | {v[0]:.0f}分 | {v[1]:.0f}分 | {hm(v[2])} |"
           for i, (st, s, v) in enumerate(rows, 1)]
    skip = [s for s in PRIOR if s not in {r[0] for r in rows}]
    if skip:
        md += ["", "希望時間帯に収まりにくい店: " + "、".join(skip)]
    md += ["", "## 発券時刻ごとの予測待ち(分)", "",
           "| 店 | " + " | ".join(hm(s) for s in SLOTS) + " |", "|---" * (len(SLOTS) + 1) + "|"]
    for st in sorted(PRIOR, key=lambda q: pred[(q, 720)][0]):
        md.append(f"| {st} | " + " | ".join(
            f"{pred[(st, s)][0]:.0f}" if (st, s) in pred else "-" for s in SLOTS) + " |")
    md += ["", "「混んだ場合」は5回に1回ほど超える水準。開店(10:30)前の発券は、開店時刻から待ちを数える。"]
    OUT.write_text("\n".join(md) + "\n", encoding="utf-8")
    print("\n".join(md))
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    today = now.date().isoformat()
    if now.hour * 60 + now.minute >= 14 * 60 + 50 and state.get("notified") != today and days:
        notify("さわやか 1/10の予測を更新", "\n".join(
            f"{i}. {st} {hm(s)}発券 → 約{v[0]:.0f}分" for i, (st, s, v) in enumerate(rows[:5], 1)))
        STATE.parent.mkdir(parents=True, exist_ok=True)
        STATE.write_text(json.dumps({"notified": today}))


if __name__ == "__main__":
    main()
