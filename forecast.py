"""2027-01-10 の待ち時間を、年末年始を「疑似週末」として予測する。

1. 混雑指数A = その日の 11:00-13:00 発券の19店平均待ち(分)
2. 混み方の形(時刻の山、店ごとの長短)は、昼を通して取れた日すべてから学ぶ
3. 1月10日のAは、週末の実測と公開統計の目安から別に見積もる
4. Aが近い日ほど重く見て、時刻ごとの待ちをAに合わせて補間する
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
OPEN = 10 * 60 + 30            # 開店前の発券は開店(10:30)から待ちを数える
SEAT_FROM, SEAT_TO = 12 * 60, 14 * 60 + 15   # 着席したい時間帯(15時までに食べ終える)
C = 15.0
SLOTS = list(range(9 * 60 + 30, 14 * 60 + 1, 30))        # 予測を出す発券時刻
FIT_SLOTS = list(range(9 * 60 + 30, 15 * 60 + 31, 30))   # 学習に使う記録時刻
CORE = [660, 690, 720, 750, 780]                         # 混雑指数Aを測る時間帯
LATE_START = {"イオンモール浜松市野店", "浜松遠鉄店"}     # 受付開始 10:00(他は9:30)

# 土日祝の平均待ち(分)。店の長短の初期値にだけ使う。出典は charihoi.com と
# note「さわやか待ち時間分析」。実測平均のない店は換算した概算。
PRIOR = {
    "豊田店": 46, "磐田本店": 47, "浜松和合店": 49, "浜松篠ケ瀬店": 50,
    "浜松白羽店": 50, "浜松有玉店": 50, "浜松富塚店": 50, "浜松鴨江店": 51,
    "菊川本店": 52, "細江本店": 54, "浜北店": 63, "袋井本店": 69,
    "浜松高塚店": 70, "掛川本店": 71, "掛川インター店": 78,
    "イオンモール浜松市野店": 95, "浜松西インター店": 100,
    "湖西浜名湖店": 122, "浜松遠鉄店": 180,
}
# 公開統計(note, 御殿場アウトレット除く全店)
PUB_HOLIDAY_NOON = 88          # 休日12時台の平均
PUB_SUNDAY, PUB_NEWYEAR = 79, 134.4
SUN_PER_SAT = 1.15             # 日曜は土曜より混む(仮定)
LONG_WEEKEND = 1.10            # 3連休中日の上乗せ(仮定)
SIGMA_A = 0.25                 # 1月10日のAの不確かさ(対数)


def hm(m):
    return f"{int(m) // 60}:{int(m) % 60:02d}"


def load(path=None):
    """{日: {(店, 時刻枠): 待ち分}}"""
    path = path or CSV_PATH
    cell = defaultdict(lambda: defaultdict(list))
    if not path.exists():
        return {}
    with path.open(encoding="utf-8") as f:
        for r in csv.DictReader(f):
            if r["status"] != "open" or r["store"] not in PRIOR:
                continue
            t = dt.datetime.strptime(r["time_jst"], "%Y-%m-%d %H:%M")
            m = t.hour * 60 + t.minute
            if t.date() >= TARGET or (r["store"] in LATE_START and m < 600):
                continue       # 受付開始前の「0分」は使わない
            s = round(m / 30) * 30
            if s in FIT_SLOTS:
                cell[t.date()][(r["store"], s)].append(float(r["wait_min"]))
    return {d: {k: stt.mean(v) for k, v in c.items()} for d, c in cell.items()}


def slot_means(day):
    out = {}
    for s in FIT_SLOTS:
        v = [w for (_, q), w in day.items() if q == s]
        if len(v) >= 12:
            out[s] = stt.mean(v)
    return out


class Model:
    def __init__(self, data):
        self.curve, self.A, self.part = {}, {}, {}
        for d, day in sorted(data.items()):
            m = slot_means(day)
            core = [m[s] for s in CORE if s in m]
            if len(core) >= 4:
                self.curve[d], self.A[d] = m, stt.mean(core)
            elif m:
                self.part[d] = m
        # 店の長短: 各日の同時刻の平均との比。店×時刻のくせも控えめに足す
        base = stt.mean(math.log(v + C) for v in PRIOR.values())
        dev = defaultdict(list)
        for d in self.curve:
            if self.A[d] < 40:
                continue       # すいている平日は店の差が出にくい
            for (st, s), w in data[d].items():
                if s in self.curve[d]:
                    dev[st].append((d, s, math.log(w + C) - math.log(self.curve[d][s] + C)))
        self.store, self.cell, res = {}, {}, []
        for st, v in PRIOR.items():
            p, x = math.log(v + C) - base, dev[st]
            self.store[st] = (sum(e for *_, e in x) + 5 * p) / (len(x) + 5)
            for s in FIT_SLOTS:
                e = [e - self.store[st] for _, q, e in x if q == s]
                self.cell[(st, s)] = sum(e) / (len(e) + 3)
                res += [i - self.cell[(st, s)] for i in e]
        self.noise = math.sqrt(stt.mean(r * r for r in res)) if res else 0.3

    def area(self, s, A, skip=None):
        """混雑指数Aの日の、時刻sの19店平均。Aが近い日を重く見た直線補間。"""
        pts = [(math.log(self.A[d] / A), math.log(m[s] + C), d)
               for d, m in self.curve.items() if s in m and d != skip]
        if not pts:
            return None
        w = [math.exp(-(x / 0.35) ** 2 / 2) + 1e-6 for x, *_ in pts]
        W = sum(w)
        mx = sum(a * p[0] for a, p in zip(w, pts)) / W
        my = sum(a * p[1] for a, p in zip(w, pts)) / W
        sxx = sum(a * (p[0] - mx) ** 2 for a, p in zip(w, pts))
        sxy = sum(a * (p[0] - mx) * (p[1] - my) for a, p in zip(w, pts))
        k = 0.01               # 日数が少ないうちは「Aに比例」に寄せる
        return max(0, math.exp(my - mx * (sxy + k) / (sxx + k)) - C)

    def infer_A(self, part):
        """昼が欠けた日のAを、取れた時刻の平均から逆算する。"""
        if not self.curve:
            return None
        grid = [20 * 1.02 ** i for i in range(150)]
        return min(grid, key=lambda A: sum(
            (math.log(self.area(s, A) + C) - math.log(w + C)) ** 2
            for s, w in part.items() if self.area(s, A) is not None))

    def target(self):
        """1月10日のA。[(根拠, 分, 重み)] と加重(幾何)平均。"""
        ev = [("公開統計: 休日12時台の平均", PUB_HOLIDAY_NOON * LONG_WEEKEND, 1.0)]
        ny = [a for d, a in self.A.items()
              if dt.date(2026, 12, 29) <= d <= dt.date(2027, 1, 3)]
        if ny:
            ev.append(("年末年始の実測 × 公開統計の比(日曜/年末年始)",
                       stt.mean(ny) * PUB_SUNDAY / PUB_NEWYEAR * LONG_WEEKEND, 1.5))
        for d in sorted({**self.A, **self.part}):
            if d.weekday() < 5 or d in (dt.date(2027, 1, 2), dt.date(2027, 1, 3)):
                continue
            a = self.A.get(d) or self.infer_A(self.part[d])
            if not a:
                continue
            up = SUN_PER_SAT if d.weekday() == 5 else 1.0
            jan9 = d == dt.date(2027, 1, 9)
            w = (4.0 if jan9 else 1.0) if d in self.A else 0.7
            name = f"{d.month}/{d.day}({'土日'[d.weekday() - 5]})の実測" + ("" if d in self.A else "(一部の時刻から逆算)")
            ev.append((name, a * up * (1 if jan9 else LONG_WEEKEND), w))
        A = math.exp(sum(w * math.log(a) for _, a, w in ev) / sum(w for *_, w in ev))
        return A, ev

    def wait(self, st, s, A):
        m = self.area(s, A)
        return max(0, (m + C) * math.exp(self.store[st] + self.cell[(st, s)]) - C)

    def predict(self, A):
        hi = A * math.exp(0.84 * math.hypot(SIGMA_A, self.noise))
        out = {}
        for st in PRIOR:
            for s in SLOTS:
                if (st in LATE_START and s < 600) or self.area(s, A) is None:
                    continue
                a, b = self.wait(st, s, A), self.wait(st, s, hi)
                start = max(s, OPEN)
                out[(st, s)] = (a, max(a, b), start + a, start + max(a, b))
        return out


def best(pred, latest_hi):
    rows = []
    for st in PRIOR:
        ok = [(v[0], s, v) for (q, s), v in pred.items()
              if q == st and SEAT_FROM <= v[2] <= SEAT_TO and v[3] <= latest_hi]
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


def table(rows, n):
    md = ["| 順位 | 店 | 発券時刻 | 予測待ち | 案内の目安 | 混んだ場合 |", "|---|---|---|---|---|---|"]
    return md + [f"| {i} | {st} | {hm(s)} | {v[0]:.0f}分 | {hm(v[2])} | {v[1]:.0f}分({hm(v[3])}) |"
                 for i, (st, s, v) in enumerate(rows[:n], 1)]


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
    data = load()
    # 記録途中の日は昼の指数が決まらないので、15時までは使わない
    if now.hour < 15:
        data.pop(now.date(), None)
    model = Model(data)
    if not model.curve:
        print("昼を通して取れた日がまだないため、予測しません。")
        return
    A, ev = model.target()
    pred = model.predict(A)
    safe, quick = best(pred, 14 * 60 + 15), best(pred, 14 * 60 + 45)
    near = min(model.A, key=lambda d: abs(math.log(model.A[d] / A)))
    md = ["# 2027年1月10日(日) さわやか 待ち時間予測", "",
          f"更新: {now:%Y-%m-%d %H:%M} / 昼を通して取れた日: "
          + "、".join(f"{d.month}/{d.day}" for d in model.A), "",
          f"1月10日の混雑指数: **{A:.0f}分**(11〜13時に発券した場合の19店平均)。"
          f"実測で最も近い日は{near.month}/{near.day}({model.A[near]:.0f}分)。", "",
          "## 混んでも14:15までに座れる発券", ""]
    md += table(safe, 10) + ["", "## 待ちが最短になる発券(遅め。混むと14:45近くになる)", ""] + table(quick, 10)
    md += ["", "## 発券時刻ごとの予測待ち(分)", "",
           "| 店 | " + " | ".join(hm(s) for s in SLOTS) + " |", "|---" * (len(SLOTS) + 1) + "|"]
    for st in sorted(PRIOR, key=lambda q: sum(pred[(q, s)][0] for s in CORE)):
        md.append(f"| {st} | " + " | ".join(
            f"{pred[(st, s)][0]:.0f}" if (st, s) in pred else "-" for s in SLOTS) + " |")
    md += ["", "## 混雑指数の根拠", "", "| 実測した日 | 混雑指数 |", "|---|---|"]
    md += [f"| {d.month}/{d.day} | {a:.0f}分 |" for d, a in model.A.items()]
    md += ["", "| 1月10日の見積もり | 指数 | 重み |", "|---|---|---|"]
    md += [f"| {n} | {a:.0f}分 | {w} |" for n, a, w in ev]
    md += ["", f"3連休中日の上乗せ{(LONG_WEEKEND - 1) * 100:.0f}%と、日曜が土曜より{(SUN_PER_SAT - 1) * 100:.0f}%混むという比は仮定。"
           "「混んだ場合」は5回に1回ほど超える水準。開店(10:30)前の発券は開店から待ちを数える。"]
    OUT.write_text("\n".join(md) + "\n", encoding="utf-8")
    print("\n".join(md))
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    today = now.date().isoformat()
    if now.hour >= 15 and state.get("notified") != today:
        notify("さわやか 1/10の予測を更新", "\n".join(
            f"{i}. {st} {hm(s)}発券 → 約{v[0]:.0f}分、{hm(v[2])}頃"
            for i, (st, s, v) in enumerate(safe[:5], 1)))
        STATE.parent.mkdir(parents=True, exist_ok=True)
        STATE.write_text(json.dumps({"notified": today}))


if __name__ == "__main__":
    main()
