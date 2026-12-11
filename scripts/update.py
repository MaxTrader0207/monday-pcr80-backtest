# -*- coding: utf-8 -*-
"""每日更新：抓取期交所最新資料 → 更新 data/*.csv → 重算回測 → 輸出 docs/data.json

策略：週一開盤買進台指期、週二收盤賣出；條件為進場前一交易日的
      臺指選擇權未平倉 Put/Call Ratio 在過去 250 個交易日中百分位 >= 80%。
資料來源：臺灣期貨交易所「選擇權／期貨每日交易行情下載」（一般交易時段）。
用法：python scripts/update.py            # 抓新資料並重算
      python scripts/update.py --offline  # 不連網，只用現有 CSV 重算
"""
import argparse, datetime as dt, io, json, os, sys, time
from zoneinfo import ZoneInfo
import numpy as np
import pandas as pd
from scipy import stats

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PCR_CSV = os.path.join(ROOT, "data", "pcr_daily.csv")
TX_CSV = os.path.join(ROOT, "data", "tx_daily.csv")
OUT_JSON = os.path.join(ROOT, "docs", "data.json")
TZ = ZoneInfo("Asia/Taipei")
THRESH, LOOKBACK = 0.80, 250
SLIP_PTS, FEE_PTS, TAX = 2.0, 1.4, 0.00002      # 小台來回：滑價 2 點、手續費 70 元=1.4 點、期交稅十萬分之二（單邊）

# ------------------------------------------------------------------ 下載
def _post(kind, s, e):
    import requests
    url = "https://www.taifex.com.tw/cht/3/" + ("dlOptDataDown" if kind == "opt" else "dlFutDataDown")
    data = {"down_type": "1", "commodity_id": "TXO" if kind == "opt" else "TX",
            "queryStartDate": f"{s:%Y/%m/%d}", "queryEndDate": f"{e:%Y/%m/%d}"}
    for k in range(4):
        try:
            r = requests.post(url, data=data, timeout=180, headers={"User-Agent": "Mozilla/5.0"})
            txt = r.content.decode("cp950", errors="ignore")
            if "交易日期" in txt[:300]:
                return txt
            if len(txt.strip()) < 50:
                return ""                               # 區間內沒有交易日
        except Exception as ex:                          # noqa: BLE001
            print(f"  重試 {kind} {s}~{e}: {str(ex)[:80]}", flush=True)
        time.sleep(5 + 5 * k)
    return None

def _df(txt):
    df = pd.read_csv(io.StringIO(txt), index_col=False, dtype=str, on_bad_lines="skip")
    df.columns = [c.strip() for c in df.columns]
    return df

def _num(s):
    return pd.to_numeric(s.astype(str).str.strip().str.replace(",", ""), errors="coerce")

def fetch_range(start, end):
    """回傳 (pcr_df, tx_df)，index 為日期。分段抓取，每段最多 5 天。"""
    P, F, ok = [], [], True
    a = start
    while a <= end:
        b = min(a + dt.timedelta(days=4), end)
        to, tf = _post("opt", a, b), _post("fut", a, b)
        if to is None or tf is None:
            ok = False
        if to:
            o = _df(to)
            o = o[o["契約"].str.strip() == "TXO"]
            if "交易時段" in o.columns:
                o = o[o["交易時段"].str.strip() == "一般"]
            day = o["交易日期"].str.strip().str.replace("/", "")
            if "契約到期日" in o.columns:                # 與期交所公布值一致：不含當日到期契約
                o = o[o["契約到期日"].astype(str).str.strip() != day]
            g = pd.DataFrame({"date": pd.to_datetime(o["交易日期"].str.strip()),
                              "cp": np.where(o["買賣權"].str.strip().isin(["買權", "Call"]), "C", "P"),
                              "oi": _num(o["未沖銷契約數"]).fillna(0)}).groupby(["date", "cp"])["oi"].sum().unstack()
            if {"C", "P"} <= set(g.columns):
                g = g[(g["C"] > 0) & (g["P"] > 0)]       # 未平倉量尚未公布的日子先不收
                P.append(pd.DataFrame({"put_oi": g["P"].astype(int), "call_oi": g["C"].astype(int),
                                       "pcr": (g["P"] / g["C"] * 100).round(2)}))
        if tf:
            f = _df(tf)
            ecol = [c for c in f.columns if c.startswith("到期月份")][0]
            f = f[f["契約"].str.strip() == "TX"]
            if "交易時段" in f.columns:
                f = f[f["交易時段"].str.strip() == "一般"]
            f = f[f[ecol].str.strip().str.fullmatch(r"\d{6}")]
            t = pd.DataFrame({"date": pd.to_datetime(f["交易日期"].str.strip()), "m": f[ecol].str.strip(),
                              "o": _num(f["開盤價"]), "h": _num(f["最高價"]), "l": _num(f["最低價"]), "c": _num(f["收盤價"])}).dropna()
            if len(t):
                F.append(t.sort_values(["date", "m"]).groupby("date").first()[["o", "h", "l", "c"]].astype(int))
        time.sleep(1.5)
        a = b + dt.timedelta(days=1)
    return (pd.concat(P) if P else pd.DataFrame()), (pd.concat(F) if F else pd.DataFrame()), ok

def upsert(old, new):
    if new is None or not len(new):
        return old, 0
    new.index.name = "date"
    merged = pd.concat([old[~old.index.isin(new.index)], new]).sort_index()
    return merged, len(merged) - len(old)

# ------------------------------------------------------------------ 回測
def p0(x):
    return float(stats.ttest_1samp(x, 0).pvalue) if len(x) >= 8 else None
def pv(a, c):
    return float(stats.ttest_ind(a, c, equal_var=False).pvalue) if min(len(a), len(c)) >= 8 else None
def streak(w):
    best = cur = 0
    for v in w:
        cur = cur + 1 if v else 0
        best = max(best, cur)
    return best

def stat(x):
    if not len(x):
        return None
    eq = x.npts.cumsum(); dd = eq - eq.cummax(); w = x.npts > 0
    yrs = max((x.index.max() - x.index.min()).days / 365.25, 0.5)
    loss = abs(x[~w].npts.sum())
    return dict(n=len(x), net=float(x.net.mean()), med=float(x.net.median()), win=float(w.mean()), p=p0(x.net), pts=float(x.npts.sum()),
                avgpts=float(x.npts.mean()), dd=float(dd.min()), worst=float(x.net.min()), best=float(x.net.max()),
                aw=float(x[w].net.mean()) if w.any() else 0.0, al=float(x[~w].net.mean()) if (~w).any() else 0.0,
                pf=float(x[w].npts.sum() / loss) if loss > 0 else None, sd=float(x.net.std()), ws=streak(w.values), ls=streak((~w).values),
                per_year=len(x) / yrs, ntd=float(x.npts.sum() * 50), ddntd=float(dd.min() * 50),
                mae_med=float(x.mae.median()), mae_p5=float(x.mae.quantile(0.05)), mfe_med=float(x.mfe.median()),
                s1=float(x.s1.mean()), s2=float(x.s2.mean()), s3=float(x.s3.mean()), gross=float((x.pts / x.o * 100).mean()),
                sharpe=float(x.net.mean() / x.net.std() * np.sqrt(len(x) / yrs)) if x.net.std() > 0 else None)

def build(pcr, tx):
    d = tx[["o", "h", "l", "c"]].join(pcr[["pcr"]], how="inner").dropna()
    d["wd"] = d.index.weekday; d["nwd"] = d["wd"].shift(-1)
    for k in ("c", "o", "l", "h"):
        d[k + "1"] = d[k].shift(-1)
    d["xd"] = pd.Series(d.index, index=d.index).shift(-1)
    d["pts"] = d["c1"] - d["o"]; d["cost"] = SLIP_PTS + FEE_PTS + (d["o"] + d["c1"]) * TAX
    d["npts"] = d["pts"] - d["cost"]; d["net"] = d["npts"] / d["o"] * 100
    d["mae"] = (np.minimum(d["l"], d["l1"]) / d["o"] - 1) * 100; d["mfe"] = (np.maximum(d["h"], d["h1"]) / d["o"] - 1) * 100
    d["s1"] = (d["c"] / d["o"] - 1) * 100; d["s2"] = (d["o1"] / d["c"] - 1) * 100; d["s3"] = (d["c1"] / d["o1"] - 1) * 100
    r_ = pcr["pcr"]
    def pctl(n, shift=1):
        s = r_.rolling(n).apply(lambda v: (v <= v[-1]).mean(), raw=True)
        return s.shift(shift) if shift else s
    d["pct"] = pctl(LOOKBACK).reindex(d.index); d["ppcr"] = r_.shift(1).reindex(d.index)
    M = d[(d.wd == 0) & (d.nwd == 1)].dropna(subset=["net"]).copy()
    V = M[M["pct"].notna()]; H = V[V.pct >= THRESH]; L = V[V.pct < THRESH]
    mid = V.index[len(V) // 2] if len(V) else None
    rng = np.random.default_rng(11)
    boot = lambda x: [float(np.percentile(b, q)) for b in [[rng.choice(x.net.values, len(x)).mean() for _ in range(5000)]] for q in (2.5, 97.5)]
    sim = np.array([rng.choice(V.net.values, len(H), replace=False).mean() for _ in range(10000)])
    out = dict(asof=str(pcr.index.max().date()), start=str(M.index.min().date()), end=str(M.index.max().date()), vstart=str(V.index.min().date()),
               mid=str(mid.date()), thresh=THRESH, lookback=LOOKBACK,
               all=stat(M), valid=stat(V), hi=stat(H), lo=stat(L), ci_hi=boot(H), perm_p=float((sim >= H.net.mean()).mean()), p_hi_vs_lo=pv(H.net, L.net),
               ex2026=stat(H[H.index.year != 2026]), ex2020_2026=stat(H[~H.index.year.isin([2020, 2026])]),
               half1=stat(H[H.index < mid]), half2=stat(H[H.index >= mid]))
    Y = []
    for y in sorted(set(M.index.year)):
        a, h = M[M.index.year == y], H[H.index.year == y]
        if len(a) < 5:
            continue
        Y.append(dict(y=int(y), an=len(a), anet=float(a.net.mean()), awin=float((a.npts > 0).mean()), apts=float(a.npts.sum()), hn=len(h),
                      hnet=float(h.net.mean()) if len(h) else None, hwin=float((h.npts > 0).mean()) if len(h) else None,
                      hpts=float(h.npts.sum()) if len(h) else 0.0, hworst=float(h.net.min()) if len(h) else None))
    out["Y"] = Y
    G = []
    for n in (120, 250, 500):
        pc = pctl(n).reindex(M.index)
        for th in (0.5, 0.6, 0.7, 0.75, 0.8, 0.85, 0.9, 0.95):
            x, y = M[pc >= th], M[pc < th]
            G.append(dict(look=n, th=th, n=len(x), net=float(x.net.mean()), win=float((x.npts > 0).mean()), p=p0(x.net), pts=float(x.npts.sum()), pvs=pv(x.net, y.net),
                          h1=float(x[x.index < mid].net.mean()), h2=float(x[x.index >= mid].net.mean())))
    out["G"] = G
    out["Q"] = [dict(b=f"{i*10}–{(i+1)*10}%", n=int(len(x)), net=float(x.net.mean()) if len(x) else 0.0, win=float((x.npts > 0).mean()) if len(x) else 0.0)
                for i in range(10) for x in [V[(V.pct > i / 10) & (V.pct <= (i + 1) / 10)] if i else V[V.pct <= 0.1]]]
    out["A"] = [dict(b=lab, n=int(m.sum()), net=float(V[m].net.mean()) if m.any() else 0.0, win=float((V[m].npts > 0).mean()) if m.any() else 0.0)
                for lab, m in (("低於 100%", V.ppcr < 100), ("100–120%", (V.ppcr >= 100) & (V.ppcr < 120)), ("120–140%", (V.ppcr >= 120) & (V.ppcr < 140)), ("140% 以上", V.ppcr >= 140))]
    out["Mo"] = [dict(m=m, n=int((H.index.month == m).sum()), net=float(H[H.index.month == m].net.mean()) if (H.index.month == m).any() else None) for m in range(1, 13)]
    bins = [-99, -3, -2, -1, -0.5, 0, 0.5, 1, 2, 3, 99]
    out["hist"] = dict(l=["<−3", "−3~−2", "−2~−1", "−1~−0.5", "−0.5~0", "0~0.5", "0.5~1", "1~2", "2~3", ">3"],
                       h=np.histogram(H.net, bins)[0].tolist(), a=np.histogram(M.net, bins)[0].tolist())
    K = []
    for slip in (0, 2, 4, 6, 8, 12):
        n = H.pts - (slip + FEE_PTS + (H.o + H.c1) * TAX)
        K.append(dict(slip=slip, pts=float(n.mean()), pct=float((n / H.o * 100).mean()), win=float((n > 0).mean()), tot=float(n.sum()), p=p0(n / H.o * 100)))
    out["K"] = K
    eqH = M.npts.where(M.pct >= THRESH, 0).cumsum()
    out["eq"] = dict(d=[int(i.strftime("%Y%m%d")) for i in M.index], a=M.npts.cumsum().round(0).tolist(), h=eqH.round(0).tolist(), dd=(eqH - eqH.cummax()).round(0).tolist())
    out["T"] = [dict(d=i.strftime("%Y-%m-%d"), x=pd.Timestamp(r.xd).strftime("%m-%d"), o=int(r.o), c=int(r.c1), p=round(float(r.npts), 1), r=round(float(r.net), 2),
                     q=round(float(r.pct) * 100), k=round(float(r.ppcr), 1), mae=round(float(r.mae), 2)) for i, r in H.iterrows()]
    # ---- 最新條件狀態
    cur = pctl(LOOKBACK, shift=0); last = r_.index[-1]; w = r_.iloc[-LOOKBACK:]
    nxt = last + pd.tseries.offsets.BDay(1)                         # 下一個平日（不含國定假日判斷）
    is_eve = nxt.weekday() == 0                                     # 最新資料日是否為「週一前一個平日」
    q = cur[cur >= THRESH]
    WN = "一二三四五六日"
    ST = dict(d=str(last.date()), wd="週" + WN[last.weekday()], pcr=float(r_.iloc[-1]), pct=float(cur.iloc[-1]), th=float(w.quantile(THRESH)),
              hi=float(w.max()), lo=float(w.min()), ok=bool(cur.iloc[-1] >= THRESH), is_eve=bool(is_eve), next_mon=str((last + pd.offsets.Week(weekday=0)).date()),
              lastq=str(q.index[-1].date()) if len(q) else None,
              hist=[dict(d=str(i.date())[5:], w="週" + WN[i.weekday()], p=round(float(cur[i]) * 100), v=round(float(r_[i]), 1)) for i in r_.index[-10:]])
    # 進行中的交易：最新資料日是週一且符合條件，但週二收盤尚未入帳
    lastM = d[(d.wd == 0)].iloc[-1:] if (d.wd == 0).any() else None
    ST["open_trade"] = None
    if lastM is not None and len(lastM) and pd.isna(lastM["c1"].iloc[0]) and pd.notna(lastM["pct"].iloc[0]) and lastM["pct"].iloc[0] >= THRESH:
        ST["open_trade"] = dict(d=str(lastM.index[0].date()), o=int(lastM["o"].iloc[0]), c=int(lastM["c"].iloc[0]))
    return out, ST

def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--offline", action="store_true"); a = ap.parse_args()
    pcr = pd.read_csv(PCR_CSV, index_col=0, parse_dates=True); tx = pd.read_csv(TX_CSV, index_col=0, parse_dates=True)
    fetch_ok, added = True, (0, 0)
    if not a.offline:
        today = dt.datetime.now(TZ).date()
        start = min(pcr.index.max(), tx.index.max()).date() - dt.timedelta(days=6)     # 回補一週，修正期交所事後更正
        print(f"抓取 {start} ~ {today}", flush=True)
        np_, nt, fetch_ok = fetch_range(start, today)
        pcr, a1 = upsert(pcr, np_); tx, a2 = upsert(tx, nt); added = (a1, a2)
        if not fetch_ok and not len(np_) and not len(nt):
            sys.exit("期交所資料抓取失敗，未更新任何檔案")
        pcr.to_csv(PCR_CSV); tx.to_csv(TX_CSV)
    D, ST = build(pcr, tx)
    meta = dict(generated=dt.datetime.now(TZ).strftime("%Y-%m-%d %H:%M"), fetch_ok=bool(fetch_ok), added_pcr=int(added[0]), added_tx=int(added[1]),
                pcr_last=str(pcr.index.max().date()), tx_last=str(tx.index.max().date()))
    os.makedirs(os.path.dirname(OUT_JSON), exist_ok=True)
    json.dump(dict(meta=meta, ST=ST, D=D), open(OUT_JSON, "w", encoding="utf-8"), ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    print("完成", meta, "| 條件", "符合" if ST["ok"] else "不符合", f"百分位 {ST['pct']:.0%}", "| 交易數", D["hi"]["n"], f"平均 {D['hi']['net']:.3f}%")

if __name__ == "__main__":
    main()
