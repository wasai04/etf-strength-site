"""發布前檢查：新產生的資料檔和上一版比，有大問題就擋下（結束碼 1），小問題只列出來。

用法：
    python check_data.py --new 新版目錄 [--prev 上一版目錄] --report 報告.md

目錄裡要有 data.json（台股）和 us-data.json（美股）。沒有上一版（第一次）時只做基本檢查。

擋下（任一項）：
    - 資料截止日沒有比上一版新，或晚於今天
    - 檔數比上一版少超過 5%
    - 檔案大小和上一版差超過 30%（資料格式不同時不比）
    - 和上一版截止日相比漲跌異常的檔數超過 2%（一般 ETF 超過 ±40%，槓桿、加密貨幣超過 ±80%）
只列出：
    - 抓不到、被跳過的代號（skipped）；台股在截止日還沒掛牌的（not_listed）另外列，屬正常
    - 漲跌異常的檔（不到 2% 時）
    - 和上一版相比消失或新出現的代號
    - 最近 10 個交易日單日漲跌超過 25%（台股槓桿 45%、美股槓桿與加密貨幣 60%）的：多半是配息或分割還沒調整
      （2026-12-16 加：PDBC 2026-12-03 年底大額配息，Yahoo 晚一週才算進還原價，data-2026-12-04 記成 −25.5%）
    - 第一筆價格的日期比上一版晚的（歷史變短）；台股用官方資料補到上市日的（official_backfill）
      （2026-12-16 加：Yahoo 美國節點對 00420A、009833 只回最新一天，連續四版都沒人發現）
    - 實際最後一筆比截止日早 3 個交易日以上的（之後的價格是沿用，看起來是一條平線；資料檔的 last，2026-12-16 加）
    - 台股截止日沒前進、但證交所休市表顯示上一版截止日到這次之間沒有交易日（例：春節整週休市）：降成只列出，
      不擋美股（2026-12-16 加；休市表抓不到時照舊擋下）
最近跳動也掃美股槓桿耗損頁的 lev_extra（門檻 60%）和原型個股 ref（45%）。
"""
import argparse
import datetime as dt
import json
import os
import sys
import urllib.request

DAY = 86400
UA = {"User-Agent": "personal-portfolio-monitor/1.0 (personal research script)"}


def tw_trading_days(after, until):
    """證交所休市表算 (after, until] 之間的台股交易日數（週一到週五扣掉休市日）。抓不到時回 None。
    休市表裡「開始交易日」「最後交易日」這類是交易日，不扣。"""
    a, b = dt.date.fromisoformat(after), dt.date.fromisoformat(until)
    off = set()
    try:
        for y in range(a.year, b.year + 1):
            url = f"https://www.twse.com.tw/rwd/zh/holidaySchedule/holidaySchedule?date={y}0101&response=json"
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=30) as r:
                js = json.loads(r.read().decode("utf-8"))
            off |= {row[0] for row in js.get("data") or [] if "交易" not in row[1] or "無交易" in row[1]}
    except Exception:  # noqa: BLE001
        return None
    n, d = 0, a + dt.timedelta(days=1)
    while d <= b:
        if d.weekday() < 5 and d.isoformat() not in off:
            n += 1
        d += dt.timedelta(days=1)
    return n


def load(d, name):
    p = os.path.join(d, name)
    if not os.path.exists(p):
        return None, 0
    with open(p, encoding="utf-8") as f:
        data = json.load(f)
    for x in data.get("etfs", []) + data.get("lev_extra", []) + list(data.get("ref", {}).values()):
        decode(x)
    return data, os.path.getsize(p)


def decode(x):
    """價格存成整數差值（enc="d1"，有 pk）的還原成原本的價格；舊格式（沒有 pk）不動。"""
    if x.get("pk") is None:
        return
    sc, acc, out = 10 ** x["pk"], 0, []
    for dl in x["p"]:
        if dl is None:
            out.append(None)
            continue
        acc += dl
        out.append(acc / sc)
    x["p"] = out
    del x["pk"]


def price_at(x, dates, day):
    """這檔在某一天（日數）的價格；那天不在資料裡或還沒上市時回 None。"""
    try:
        i = dates.index(day)
    except ValueError:
        return None
    k = i - x.get("i0", 0)
    p = x["p"]
    return p[k] if 0 <= k < len(p) and p[k] is not None else None


def is_wild(x, market):
    if market == "tw":
        return x.get("t") == "槓桿"
    return bool(x.get("x")) or x.get("z") == "加密貨幣"


def recent_jumps(new, market, n=10):
    """最近 n 個交易日裡，單日漲跌超過門檻的（代號 日期 漲跌）。"""
    dates, out = new["dates"], []
    lo = len(dates) - n
    items = ([(x, 0.45 if market == "tw" else 0.60) if is_wild(x, market) else (x, 0.25) for x in new["etfs"]]
             + [(x, 0.60) for x in new.get("lev_extra", [])]
             + [(dict(x, c=c), 0.45) for c, x in new.get("ref", {}).items() if x])
    for x, lim in items:
        i0, p = x.get("i0", 0), x["p"]
        for k in range(max(1, lo - i0), len(p)):
            a, b = p[k - 1], p[k]
            if a and b and abs(b / a - 1) > lim:
                d = dt.date(1970, 1, 1) + dt.timedelta(days=dates[i0 + k])
                out.append(f"{x['c']} {d.isoformat()[5:]} {(b / a - 1) * 100:+.1f}%")
    return out


def stale(new, n=3):
    """實際最後一筆（last）比截止日早 n 個交易日以上的（代號 最後日期）。舊資料檔沒有 last 的不查。"""
    dates, out = new["dates"], []
    for x in new["etfs"] + new.get("lev_extra", []):
        if not x.get("last"):
            continue
        ld = (dt.date.fromisoformat(x["last"]) - dt.date(1970, 1, 1)).days
        if sum(1 for d in dates if d > ld) >= n:
            out.append(f"{x['c']}（{x['last']}）")
    return out


def check(market, new, nsize, prev, psize, hard, soft, asof=None):
    tag = {"tw": "台股", "us": "美股"}[market]
    if new is None:
        hard.append(f"{tag}：新版資料檔不存在")
        return
    today = dt.date.today().isoformat()
    n_new = len(new["etfs"])
    soft.append(f"{tag}：資料截至 {new['end']}，{n_new} 檔，{nsize / 1e6:.1f} MB")
    if new["end"] > today:
        hard.append(f"{tag}：資料截止日 {new['end']} 晚於今天 {today}")
    waiting = {x["c"]: x["date"] for x in new.get("not_listed", [])}
    if waiting:
        soft.append(f"{tag}：截止日還沒掛牌，正常跳過（掛牌後自動加入）：{'、'.join(f'{c}（{d} 上市）' for c, d in waiting.items())}")
    missing = [c for c in new.get("skipped") or [] if c not in waiting]
    if missing:
        soft.append(f"{tag}：已掛牌但抓不到價格、跳過的代號（要查）：{'、'.join(missing)}")
    if new.get("list_asof"):
        soft.append(f"{tag}：名單更新日 {new['list_asof']}（新上市的要手動加入）")
    if new.get("list_gone"):
        soft.append(f"{tag}：名單裡的代號已經不在交易所代號檔，這次剔除（可能下市、合併或改代號；改代號的要手動加回新代號）："
                    f"{'、'.join(new['list_gone'])}")
    if new.get("list_note"):
        soft.append(f"{tag}：{new['list_note']}")
    if new.get("official_backfill"):
        soft.append(f"{tag}：Yahoo 歷史不完整、用官方資料處理的：{'；'.join(new['official_backfill'])}")
    jumps = recent_jumps(new, market)
    if jumps:
        soft.append(f"{tag}：最近 10 個交易日單日漲跌過大（常是配息或分割還沒調整，要查）：{'、'.join(jumps[:30])}"
                    + ("…" if len(jumps) > 30 else ""))
    old = stale(new)
    if old:
        soft.append(f"{tag}：實際最後一筆比截止日早 3 個交易日以上（之後是沿用前一筆）：{'、'.join(old[:30])}"
                    + ("…" if len(old) > 30 else ""))
    if prev is None:
        return
    pf = {x["c"]: x.get("first") for x in prev["etfs"]}
    later = [f"{x['c']}（{pf[x['c']]} → {x['first']}）" for x in new["etfs"]
             if pf.get(x["c"]) and x.get("first") and x["first"] > pf[x["c"]]]
    if later:
        soft.append(f"{tag}：第一筆價格的日期比上一版晚（歷史變短）：{'、'.join(later[:30])}" + ("…" if len(later) > 30 else ""))
    if new["end"] <= prev["end"]:
        msg = f"{tag}：資料截止日 {new['end']} 沒有比上一版 {prev['end']} 新"
        n = tw_trading_days(prev["end"], asof) if market == "tw" and asof and asof > prev["end"] else None
        if n == 0:
            soft.append(msg + f"；證交所休市表顯示 {prev['end']} 之後到 {asof} 沒有交易日，不擋")
        else:
            hard.append(msg + ("" if n is None else f"（證交所休市表：這段期間有 {n} 個交易日）"))
    n_prev = len(prev["etfs"])
    if n_new < n_prev * 0.95:
        hard.append(f"{tag}：檔數 {n_new} 比上一版 {n_prev} 少超過 5%")
    if new.get("enc") != prev.get("enc"):   # 資料格式改了（例如 2026-11-17 價格改存整數差值，檔案小約三成），這次不比大小
        soft.append(f"{tag}：資料格式和上一版不同（{prev.get('enc') or '舊格式'} → {new.get('enc') or '舊格式'}），這次不比檔案大小")
    elif psize and abs(nsize / psize - 1) > 0.30:
        hard.append(f"{tag}：檔案大小 {nsize / 1e6:.1f} MB，上一版 {psize / 1e6:.1f} MB，差超過 30%")
    pc, nc = {x["c"] for x in prev["etfs"]}, {x["c"] for x in new["etfs"]}
    if pc - nc:
        soft.append(f"{tag}：這版少了：{'、'.join(sorted(pc - nc))}")
    if nc - pc:
        soft.append(f"{tag}：這版新出現：{'、'.join(sorted(nc - pc))}")
    # 從上一版的截止日到這一版的截止日，漲跌異常的檔
    pend = (dt.date.fromisoformat(prev["end"]) - dt.date(1970, 1, 1)).days
    nend = new["dates"][-1]
    wild = []
    for x in new["etfs"]:
        a, b = price_at(x, new["dates"], pend), price_at(x, new["dates"], nend)
        if a is None or b is None or a <= 0:
            continue
        r = b / a - 1
        if abs(r) > (0.80 if is_wild(x, market) else 0.40):
            wild.append(f"{x['c']} {r * 100:+.1f}%")
    if wild:
        msg = f"{tag}：上一版截止日到這一版漲跌異常的有 {len(wild)} 檔：{'、'.join(wild[:30])}" + ("…" if len(wild) > 30 else "")
        (hard if len(wild) > n_new * 0.02 else soft).append(msg)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--new", required=True)
    ap.add_argument("--prev")
    ap.add_argument("--report", required=True)
    a = ap.parse_args()
    hard, soft = [], []
    sets = {}
    for market, name in [("tw", "data.json"), ("us", "us-data.json")]:
        sets[market] = load(a.new, name) + (load(a.prev, name) if a.prev else (None, 0))
    # 這次的資料日期：兩個市場截止日較晚的那個（台股整週休市時，用美股的判斷台股這段有沒有交易日）
    asof = max((s[0]["end"] for s in sets.values() if s[0]), default=None)
    for market, (new, ns, prev, ps) in sets.items():
        check(market, new, ns, prev, ps, hard, soft, asof)
    lines = ["## 結果：" + ("擋下，網站維持上一版" if hard else "通過"), ""]
    if hard:
        lines += ["### 擋下的原因", ""] + [f"- {h}" for h in hard] + [""]
    lines += ["### 紀錄", ""] + [f"- {s}" for s in soft]
    with open(a.report, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print("\n".join(lines))
    sys.exit(1 if hard else 0)


if __name__ == "__main__":
    main()
