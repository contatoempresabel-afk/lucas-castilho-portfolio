#!/usr/bin/env python3
"""PROJECT VORTEX v8.0 — Padroes Profundos (somente leitura).

Microestrutura (fluxo taker), basis/premium, lead-lag, cascata, multi-timeframe,
ML ridge walk-forward purgado e posicionamento (OI/long-short), validados com
descoberta <=2022, walk-forward 2023/2024 e cofre 2025-2026 aberto uma vez.
PnL aditivo em bps inteiros, long/flat spot, 15 bps/mudanca de posicao.
Sem ordem, sem assinatura, sem chave: apenas arquivos publicos do Binance Vision.
"""
import csv, io, json, math, os, sys, zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from urllib.request import urlopen, Request
from urllib.error import HTTPError, URLError

import numpy as np

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(ROOT, "data")
OUT = os.path.join(ROOT, "output")
BASE = "https://data.binance.vision"
ASSETS = ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
COST_BPS = 15
DISC_END = "2022-12-31"
VAULT_START = "2025-01-01"
MONTHS = []
_y, _m = 2017, 8
while (_y, _m) <= (2026, 11):
    MONTHS.append(f"{_y:04d}-{_m:02d}")
    _m += 1
    if _m > 12:
        _y, _m = _y + 1, 1

download_stats = {"ok": 0, "cached": 0, "http_404": 0, "errors": []}


def fetch(relpath):
    """Baixa com cache em data/; retorna caminho local ou None (404 declarado)."""
    name = relpath.replace("/", "__")
    local = os.path.join(DATA, name)
    if os.path.exists(local) and os.path.getsize(local) > 0:
        download_stats["cached"] += 1
        return local
    try:
        req = Request(f"{BASE}/{relpath}", headers={"User-Agent": "vortex-v8-readonly"})
        with urlopen(req, timeout=60) as r:
            blob = r.read()
        with open(local, "wb") as f:
            f.write(blob)
        download_stats["ok"] += 1
        return local
    except HTTPError as e:
        if e.code == 404:
            download_stats["http_404"] += 1
        else:
            download_stats["errors"].append(f"{relpath} HTTP {e.code}")
        return None
    except (URLError, TimeoutError, OSError) as e:
        download_stats["errors"].append(f"{relpath} {type(e).__name__}")
        return None


def read_zip_csv(path):
    with zipfile.ZipFile(path) as z:
        name = z.namelist()[0]
        text = z.read(name).decode("utf-8", "replace")
    rows = list(csv.reader(io.StringIO(text)))
    if rows and not rows[0][0].strip().lstrip("-").replace(".", "").isdigit():
        rows = rows[1:]  # cabecalho
    return rows


def download_all():
    jobs = []
    for a in ASSETS:
        for mo in MONTHS:
            jobs.append(f"data/spot/monthly/klines/{a}/1h/{a}-1h-{mo}.zip")
            if mo >= "2019-09":
                jobs.append(f"data/futures/um/monthly/premiumIndexKlines/{a}/1h/{a}-1h-{mo}.zip")
                jobs.append(f"data/futures/um/monthly/fundingRate/{a}/{a}-fundingRate-{mo}.zip")
    d = date(2021, 1, 1)
    while d <= date(2026, 11, 30):
        for a in ASSETS:
            jobs.append(f"data/futures/um/daily/metrics/{a}/{a}-metrics-{d.isoformat()}.zip")
        d += timedelta(days=1)
    print(f"[download] {len(jobs)} arquivos candidatos (cache reaproveitado)")
    with ThreadPoolExecutor(max_workers=32) as ex:
        list(ex.map(fetch, jobs))
    print(f"[download] ok={download_stats['ok']} cache={download_stats['cached']} "
          f"404={download_stats['http_404']} erros={len(download_stats['errors'])}")
    for e in download_stats["errors"][:10]:
        print("  erro:", e)


# ---------------------------------------------------------------- dados
def load_asset(a):
    """Series horarias alinhadas: ts(ms), close, volume, taker_buy, premium_bps,
    funding (ultimo conhecido), ls_ratio, oi. NaN onde a fonte nao cobre."""
    kl = {}
    for mo in MONTHS:
        p = os.path.join(DATA, f"data__spot__monthly__klines__{a}__1h__{a}-1h-{mo}.zip")
        if not os.path.exists(p):
            continue
        for r in read_zip_csv(p):
            try:
                ts = int(float(r[0]))
                if ts > 10**15:
                    ts //= 1000
                kl[ts] = (float(r[4]), float(r[5]), float(r[9]))
            except (ValueError, IndexError):
                continue
    ts_sorted = sorted(kl)
    ts = np.array(ts_sorted, dtype=np.int64)
    close = np.array([kl[t][0] for t in ts_sorted])
    vol = np.array([kl[t][1] for t in ts_sorted])
    tbuy = np.array([kl[t][2] for t in ts_sorted])
    idx = {int(t): i for i, t in enumerate(ts)}
    premium = np.full(len(ts), np.nan)
    for mo in MONTHS:
        if mo < "2019-09":
            continue
        p = os.path.join(DATA, f"data__futures__um__monthly__premiumIndexKlines__{a}__1h__{a}-1h-{mo}.zip")
        if not os.path.exists(p):
            continue
        for r in read_zip_csv(p):
            try:
                t = int(float(r[0]))
                if t > 10**15:
                    t //= 1000
                if t in idx:
                    premium[idx[t]] = float(r[4]) * 10000.0  # premium em bps
            except (ValueError, IndexError):
                continue
    funding_events = []
    for mo in MONTHS:
        if mo < "2019-09":
            continue
        p = os.path.join(DATA, f"data__futures__um__monthly__fundingRate__{a}__{a}-fundingRate-{mo}.zip")
        if not os.path.exists(p):
            continue
        for r in read_zip_csv(p):
            try:
                t = int(float(r[0]))
                if t > 10**15:
                    t //= 1000
                funding_events.append((t, float(r[2])))
            except (ValueError, IndexError):
                continue
    funding = np.full(len(ts), np.nan)
    funding_events.sort()
    j = 0
    last = np.nan
    for i, t in enumerate(ts):
        while j < len(funding_events) and funding_events[j][0] <= t:
            last = funding_events[j][1]
            j += 1
        funding[i] = last
    ls = np.full(len(ts), np.nan)
    oi = np.full(len(ts), np.nan)
    d = date(2021, 1, 1)
    while d <= date(2026, 11, 30):
        p = os.path.join(DATA, f"data__futures__um__daily__metrics__{a}__{a}-metrics-{d.isoformat()}.zip")
        if os.path.exists(p):
            try:
                for r in read_zip_csv(p):
                    # create_time,symbol,sum_open_interest,sum_open_interest_value,
                    # count_toptrader_long_short_ratio,sum_toptrader_long_short_ratio,
                    # count_long_short_ratio,sum_taker_long_short_vol_ratio
                    t = int(datetime.strptime(r[0].strip(), "%Y-%m-%d %H:%M:%S")
                            .replace(tzinfo=timezone.utc).timestamp() * 1000)
                    hour = (t // 3600000) * 3600000
                    if hour in idx:
                        oi[idx[hour]] = float(r[2])
                        ls[idx[hour]] = float(r[6])
            except Exception:
                pass
        d += timedelta(days=1)
    # forward-fill curto (<=24h) para ls/oi/premium
    for arr in (premium, ls, oi):
        lastv, gap = np.nan, 10**9
        for i in range(len(arr)):
            if np.isnan(arr[i]):
                gap += 1
                if gap <= 24 and not np.isnan(lastv):
                    arr[i] = lastv
            else:
                lastv, gap = arr[i], 0
    return {"asset": a, "ts": ts, "close": close, "vol": vol, "tbuy": tbuy,
            "premium": premium, "funding": funding, "ls": ls, "oi": oi}


def iso(ts_ms):
    return datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")


_dates_cache = {}


def dates_of(ts):
    key = (len(ts), int(ts[0]), int(ts[-1]))
    if key not in _dates_cache:
        _dates_cache[key] = np.array([iso(t) for t in ts])
    return _dates_cache[key]


def ret_bps(close):
    r = np.zeros(len(close), dtype=np.int64)
    r[:-1] = np.round((close[1:] / close[:-1] - 1.0) * 10000).astype(np.int64)
    return r  # r[t] = retorno close[t]->close[t+1], capturado pela posicao decidida em t


def sma(x, n):
    y = np.full(len(x), np.nan)
    c = np.nancumsum(np.where(np.isnan(x), 0.0, x))
    cnt = np.cumsum(~np.isnan(x))
    for i in range(len(x)):
        lo = max(0, i - n + 1)
        k = cnt[i] - (cnt[lo - 1] if lo > 0 else 0)
        if k >= max(1, n // 2):
            y[i] = (c[i] - (c[lo - 1] if lo > 0 else 0.0)) / k
    return y


def rolling(x, n, fn):
    y = np.full(len(x), np.nan)
    for i in range(len(x)):
        lo = max(0, i - n + 1)
        seg = x[lo:i + 1]
        seg = seg[~np.isnan(seg)]
        if len(seg) >= max(2, n // 2):
            y[i] = fn(seg)
    return y


def hold_positions(trigger, H):
    """Long por H horas apos gatilho em t (posicao vale de t+1 em diante no vetor
    de posicoes indexado por hora de decisao t). Novo gatilho reinicia."""
    pos = np.zeros(len(trigger))
    remain = 0
    for t in range(len(trigger)):
        if trigger[t]:
            remain = H
        if remain > 0:
            pos[t] = 1.0
            remain -= 1
    return pos


# ---------------------------------------------------------------- avaliacao
def evaluate(pos, r_bps, ts, start, end, cost=COST_BPS):
    """pos[t] decidida em t captura r_bps[t]. Custo em |delta pos| (entrada no
    periodo cobra a mudanca em relacao a posicao anterior ao periodo)."""
    dt = dates_of(ts)
    mask = (dt >= start) & (dt <= end)
    idxs = np.where(mask)[0]
    if len(idxs) == 0:
        return None
    gross = 0
    costs = 0
    prev = pos[idxs[0] - 1] if idxs[0] > 0 else 0.0
    daily = {}
    seg_pnl, in_seg, seg_start_prev = [], False, 0.0
    cur_seg = 0
    exposure = 0
    for i in idxs:
        d = abs(pos[i] - prev)
        c = int(round(cost * d))
        g = int(round(pos[i] * int(r_bps[i])))
        gross += g
        costs += c
        day = dt[i]
        daily[day] = daily.get(day, 0) + g - c
        if pos[i] > 0:
            exposure += 1
            if not in_seg:
                in_seg, cur_seg = True, 0
            cur_seg += g - c
        elif in_seg:
            seg_pnl.append(cur_seg - c)
            in_seg = False
        prev = pos[i]
    if in_seg:
        seg_pnl.append(cur_seg)
    net = gross - costs
    days = sorted(daily)
    dvals = np.array([daily[d] for d in days], dtype=float)
    cum = np.cumsum(dvals)
    dd = int((cum - np.maximum.accumulate(cum)).min()) if len(cum) else 0
    sharpe = float(dvals.mean() / dvals.std() * math.sqrt(365)) if len(dvals) > 2 and dvals.std() > 0 else 0.0
    wins = sum(1 for s in seg_pnl if s > 0)
    return {"gross_bps": int(gross), "cost_bps": int(costs), "net_bps": int(net),
            "trades": len(seg_pnl), "win_rate": round(100 * wins / len(seg_pnl), 1) if seg_pnl else None,
            "net_per_trade_bps": int(round(net / len(seg_pnl))) if seg_pnl else None,
            "max_dd_bps": dd, "sharpe_daily_ann": round(sharpe, 2),
            "exposure_pct": round(100 * exposure / len(idxs), 1),
            "daily": {d: int(daily[d]) for d in days}}


PERIODS = {"descoberta": ("2017-01-01", DISC_END),
           "wf2023": ("2023-01-01", "2023-12-31"),
           "wf2024": ("2024-01-01", "2024-12-31"),
           "cofre": (VAULT_START, "2026-11-30")}


def eval_all_periods(pos, r, ts, cost=COST_BPS):
    return {k: evaluate(pos, r, ts, s, e, cost) for k, (s, e) in PERIODS.items()}


def strip(res):
    if res is None:
        return None
    return {k: v for k, v in res.items() if k != "daily"}


# ---------------------------------------------------------------- sinais
def signals_for(d, btc):
    """Retorna dict familia -> lista de (params, pos, is_central)."""
    close, vol, tbuy = d["close"], d["vol"], d["tbuy"]
    n = len(close)
    out = {}
    # A fluxo
    with np.errstate(invalid="ignore", divide="ignore"):
        imb = np.where(vol > 0, (2 * tbuy - vol) / np.where(vol > 0, vol, 1), np.nan)
    lst = []
    for S in (1, 4, 12):
        sm = sma(imb, S)
        for thr in (0.0, 0.05, 0.10):
            for H in (1, 4, 12):
                for direction in ("cont", "rev"):
                    trig = (sm > thr) if direction == "cont" else (sm < -thr)
                    trig = np.where(np.isnan(sm), False, trig)
                    lst.append(({"S": S, "thr": thr, "H": H, "dir": direction},
                                hold_positions(trig, H),
                                S == 4 and thr == 0.05 and H == 4 and direction == "cont"))
    out["A_fluxo"] = lst
    # B basis
    lst = []
    for X in (2, 5, 10):
        for H in (4, 24, 72):
            trig = np.where(np.isnan(d["premium"]), False, d["premium"] < -X)
            lst.append(({"X_bps": X, "H": H}, hold_positions(trig, H), X == 5 and H == 24))
    out["B_basis"] = lst
    # C lead-lag (ETH/SOL)
    if d["asset"] != "BTCUSDT":
        btc_ret = {}
        bclose = btc["close"]
        bts = {int(t): i for i, t in enumerate(btc["ts"])}
        lst = []
        for L in (1, 4, 12):
            br = np.full(n, np.nan)
            for i, t in enumerate(d["ts"]):
                j = bts.get(int(t))
                if j is not None and j >= L:
                    br[i] = (bclose[j] / bclose[j - L] - 1) * 10000
            for H in (1, 4, 12):
                for thr in (0, 50):
                    trig = np.where(np.isnan(br), False, br > thr)
                    lst.append(({"L": L, "H": H, "thr_bps": thr}, hold_positions(trig, H),
                                L == 4 and H == 4 and thr == 0))
        out["C_leadlag"] = lst
    # D cascata
    reth = np.full(n, np.nan)
    reth[1:] = (close[1:] / close[:-1] - 1) * 10000
    sigma = rolling(reth, 24, lambda s: s.std())
    medvol = rolling(vol, 24, lambda s: np.median(s))
    lst = []
    for k in (2.5, 3.0, 4.0):
        for m in (1.5, 2.0, 3.0):
            for H in (4, 24, 72):
                trig = (reth < -k * sigma) & (vol > m * medvol)
                trig = np.where(np.isnan(sigma) | np.isnan(medvol) | np.isnan(reth), False, trig)
                lst.append(({"k": k, "m": m, "H": H}, hold_positions(trig, H),
                            k == 3.0 and m == 2.0 and H == 24))
    out["D_cascata"] = lst
    # E multi-timeframe
    mom30 = np.full(n, np.nan)
    mom30[720:] = close[720:] / close[:-720] - 1
    ret24 = np.full(n, np.nan)
    ret24[24:] = close[24:] / close[:-24] - 1
    lst = []
    for x in (1, 2, 3):
        for H in (24, 72, 168):
            trig = (mom30 > 0) & (ret24 < -x / 100)
            trig = np.where(np.isnan(mom30) | np.isnan(ret24), False, trig)
            lst.append(({"x_pct": x, "H": H}, hold_positions(trig, H), x == 2 and H == 72))
    out["E_multitf"] = lst
    # G posicionamento
    if np.sum(~np.isnan(d["ls"])) > 24 * 120:
        lst = []
        for P in (5, 10, 20):
            # percentil calculado 1x/dia sobre 90 dias e propagado (declarado)
            thr_series = np.full(n, np.nan)
            last_thr = np.nan
            for i in range(n):
                if i % 24 == 0:
                    seg = d["ls"][max(0, i - 24 * 90):i + 1]
                    seg = seg[~np.isnan(seg)]
                    if len(seg) >= 24 * 30:
                        last_thr = np.percentile(seg, P)
                thr_series[i] = last_thr
            for H in (24, 72, 168):
                trig = d["ls"] < thr_series
                trig = np.where(np.isnan(d["ls"]) | np.isnan(thr_series), False, trig)
                lst.append(({"P": P, "H": H}, hold_positions(trig, H), P == 10 and H == 72))
        out["G_posicionamento"] = lst
    return out


# ---------------------------------------------------------------- ML ridge
def ml_positions(d, btc):
    """Decisao diaria 00UTC, ridge lambda=10, purge 24h + embargo 7d por fold.
    Retorna pos horaria e info dos folds. Treino expansivo; cofre usa treino
    ate 2024-12-24 (embargo) — nunca ve o cofre."""
    close, vol = d["close"], d["vol"]
    n = len(close)
    with np.errstate(invalid="ignore", divide="ignore"):
        imb = np.where(vol > 0, (2 * d["tbuy"] - vol) / np.where(vol > 0, vol, 1), np.nan)
    reth = np.full(n, np.nan)
    reth[1:] = (close[1:] / close[:-1] - 1) * 10000

    def lag_ret(h):
        x = np.full(n, np.nan)
        x[h:] = (close[h:] / close[:-h] - 1) * 10000
        return x

    vol24 = rolling(reth, 24, lambda s: s.std())
    vol168 = rolling(reth, 168, lambda s: s.std())
    medvol = rolling(vol, 24, lambda s: np.median(s))
    bts = {int(t): i for i, t in enumerate(btc["ts"])}
    bret4 = np.full(n, np.nan)
    for i, t in enumerate(d["ts"]):
        j = bts.get(int(t))
        if j is not None and j >= 4:
            bret4[i] = (btc["close"][j] / btc["close"][j - 4] - 1) * 10000
    oi_chg = np.full(n, np.nan)
    if np.sum(~np.isnan(d["oi"])) > 24 * 120:
        oi_chg[24:] = (d["oi"][24:] / np.where(d["oi"][:-24] > 0, d["oi"][:-24], np.nan) - 1) * 10000
    feats = np.column_stack([
        lag_ret(1), lag_ret(4), lag_ret(24), lag_ret(168),
        sma(imb, 4), sma(imb, 24), d["premium"], sma(d["premium"], 24),
        d["funding"] * 10000, vol24, vol168,
        np.where(medvol > 0, vol / np.where(medvol > 0, medvol, 1), np.nan),
        bret4, oi_chg, d["ls"]])
    # amostras diarias 00UTC; rotulo = retorno das proximas 24h em bps
    days = [i for i, t in enumerate(d["ts"])
            if datetime.fromtimestamp(t / 1000, tz=timezone.utc).hour == 0 and i + 24 < n]
    X, y, didx = [], [], []
    for i in days:
        if np.isnan(feats[i]).any():
            continue
        X.append(feats[i])
        y.append((close[i + 24] / close[i] - 1) * 10000)
        didx.append(i)
    X, y, didx = np.array(X), np.array(y), np.array(didx)
    dates = np.array([iso(d["ts"][i]) for i in didx])
    pos = np.zeros(n)
    folds = [("wf2023", "2023-01-01", "2023-12-31"),
             ("wf2024", "2024-01-01", "2024-12-31"),
             ("cofre", VAULT_START, "2026-11-30")]
    info = {}
    # descoberta: treino <=2019..2021, teste 2022 (para a linha 'descoberta' ser OOS)
    folds_all = [("descoberta", "2022-01-01", DISC_END)] + folds
    for name, start, end in folds_all:
        embargo_end = (datetime.strptime(start, "%Y-%m-%d") - timedelta(days=8)).strftime("%Y-%m-%d")
        tr = dates <= embargo_end
        te = (dates >= start) & (dates <= end)
        if tr.sum() < 200 or te.sum() == 0:
            info[name] = {"train": int(tr.sum()), "test": int(te.sum()), "skipped": True}
            continue
        mu, sd = X[tr].mean(0), X[tr].std(0)
        sd[sd == 0] = 1.0
        Xtr = (X[tr] - mu) / sd
        Xte = (X[te] - mu) / sd
        lam = 10.0
        A = Xtr.T @ Xtr + lam * np.eye(X.shape[1])
        w = np.linalg.solve(A, Xtr.T @ (y[tr] - y[tr].mean()))
        pred = Xte @ w + y[tr].mean()
        info[name] = {"train": int(tr.sum()), "test": int(te.sum()),
                      "embargo_train_end": embargo_end,
                      "pred_corr": round(float(np.corrcoef(pred, y[te])[0, 1]), 3) if te.sum() > 2 else None}
        for k, i in enumerate(didx[te]):
            if pred[k] > 15:
                pos[i:i + 24] = 1.0
    return pos, info, X.shape[1]


def baseline_h1(d, vol_target=None):
    """H1 v7: momentum diario 30d, posicao horaria constante dentro do dia.
    Com vol_target (anual), escala por min(1, alvo/vol30d)."""
    close = d["close"]
    n = len(close)
    mom = np.full(n, np.nan)
    mom[720:] = close[720:] / close[:-720] - 1
    pos = np.where(np.isnan(mom), 0.0, (mom > 0).astype(float))
    if vol_target:
        reth = np.full(n, np.nan)
        reth[1:] = close[1:] / close[:-1] - 1
        sd = rolling(reth, 720, lambda s: s.std())
        ann = sd * math.sqrt(24 * 365)
        scale = np.where(np.isnan(ann) | (ann <= 0), 0.0, np.minimum(1.0, vol_target / np.where(ann > 0, ann, 1)))
        pos = pos * scale
    return pos


def permutation_pvalue(pos, r, ts, start, end, reps=500, seed=42):
    dt = dates_of(ts)
    mask = (dt >= start) & (dt <= end)
    idxs = np.where(mask)[0]
    p, rr = pos[idxs], r[idxs].astype(float)
    obs = float(np.sum(p * rr) - COST_BPS * np.sum(np.abs(np.diff(np.concatenate([[0.0], p])))))
    rng = np.random.default_rng(seed)
    count = 0
    L = len(p)
    for _ in range(reps):
        shift = int(rng.integers(24 * 30, L - 24 * 30)) if L > 24 * 60 else int(rng.integers(1, L))
        q = np.roll(p, shift)
        val = float(np.sum(q * rr) - COST_BPS * np.sum(np.abs(np.diff(np.concatenate([[0.0], q])))))
        if val >= obs:
            count += 1
    return round((count + 1) / (reps + 1), 3), int(round(obs))


def main():
    os.makedirs(DATA, exist_ok=True)
    os.makedirs(OUT, exist_ok=True)
    if "--no-download" not in sys.argv:
        download_all()
    data = {a: load_asset(a) for a in ASSETS}
    btc = data["BTCUSDT"]
    report = {"download": {k: v for k, v in download_stats.items() if k != "errors"},
              "download_errors_sample": download_stats["errors"][:20],
              "assets": {}, "families": {}, "trials": 0}
    for a, d in data.items():
        report["assets"][a] = {
            "hourly_candles": int(len(d["ts"])),
            "period": [iso(d["ts"][0]), iso(d["ts"][-1])],
            "premium_hours": int(np.sum(~np.isnan(d["premium"]))),
            "funding_hours": int(np.sum(~np.isnan(d["funding"]))),
            "metrics_hours_ls": int(np.sum(~np.isnan(d["ls"]))),
            "metrics_hours_oi": int(np.sum(~np.isnan(d["oi"])))}
        print(f"[dados] {a}: {report['assets'][a]}")
    central_pos = {}   # (familia, ativo) -> pos
    family_wf_net = {}
    for a, d in data.items():
        r = ret_bps(d["close"])
        sigs = signals_for(d, btc)
        # ML como familia F (1 configuracao declarada)
        ml_pos, ml_info, nfeat = ml_positions(d, btc)
        sigs["F_ml_ridge"] = [({"lambda": 10, "features": int(nfeat)}, ml_pos, True)]
        report.setdefault("ml_info", {})[a] = ml_info
        for fam, lst in sigs.items():
            report["trials"] += len(lst)
            variants = []
            for params, pos, is_central in lst:
                res = eval_all_periods(pos, r, d["ts"])
                variants.append({"params": params, "central": is_central,
                                 **{k: strip(v) for k, v in res.items()}})
                if is_central:
                    central_pos[(fam, a)] = pos
                    wf = (res["wf2023"]["net_bps"] if res["wf2023"] else 0) + \
                         (res["wf2024"]["net_bps"] if res["wf2024"] else 0)
                    family_wf_net.setdefault(fam, []).append(wf)
                    pval, _ = permutation_pvalue(pos, r, d["ts"], VAULT_START, "2026-11-30")
                    variants[-1]["permutation_p_cofre"] = pval
                    res2 = evaluate(pos, r, d["ts"], VAULT_START, "2026-11-30", cost=30)
                    variants[-1]["cofre_custo30"] = strip(res2)
                    # por ano e regime no cofre
                    daily = res["cofre"]["daily"] if res["cofre"] else {}
                    by_year = {}
                    for day, v in daily.items():
                        by_year[day[:4]] = by_year.get(day[:4], 0) + v
                    variants[-1]["cofre_por_ano_bps"] = by_year
            report["families"].setdefault(fam, {})[a] = variants
            cent = [v for v in variants if v["central"]][0]
            print(f"[{fam}] {a} central: desc {cent['descoberta']['net_bps']/100:+.1f}% "
                  f"wf23 {cent['wf2023']['net_bps']/100:+.1f}% wf24 {cent['wf2024']['net_bps']/100:+.1f}% "
                  f"cofre {cent['cofre']['net_bps']/100:+.1f}% trades_cofre={cent['cofre']['trades']} "
                  f"p_perm={cent.get('permutation_p_cofre')}")
    # baseline H1 e overlay H
    report["baseline"] = {}
    for a, d in data.items():
        r = ret_bps(d["close"])
        for name, pos in (("H1_momentum30d", baseline_h1(d)),
                          ("H1_voltarget40", baseline_h1(d, 0.40))):
            res = eval_all_periods(pos, r, d["ts"])
            report["baseline"].setdefault(name, {})[a] = {k: strip(v) for k, v in res.items()}
            print(f"[baseline {name}] {a} cofre {res['cofre']['net_bps']/100:+.1f}% "
                  f"DD {res['cofre']['max_dd_bps']/100:.1f}% sharpe {res['cofre']['sharpe_daily_ann']}")
    # carteira: familias com WF medio (entre ativos) positivo — regra pre-declarada
    included = [f for f, v in family_wf_net.items() if sum(v) > 0]
    report["portfolio"] = {"families_included_by_wf_rule": included,
                           "family_wf_net_bps_by_asset": family_wf_net}
    print(f"[carteira] familias incluidas pela regra WF>0: {included}")
    for a, d in data.items():
        r = ret_bps(d["close"])
        poss = [central_pos[(f, a)] for f in included if (f, a) in central_pos]
        if not poss:
            continue
        pos = np.mean(poss, axis=0)
        res = eval_all_periods(pos, r, d["ts"])
        report["portfolio"][a] = {k: strip(v) for k, v in res.items()}
        pval, _ = permutation_pvalue(pos, r, d["ts"], VAULT_START, "2026-11-30")
        report["portfolio"][a]["permutation_p_cofre"] = pval
        print(f"[carteira] {a} cofre {res['cofre']['net_bps']/100:+.1f}% "
              f"DD {res['cofre']['max_dd_bps']/100:.1f}% sharpe {res['cofre']['sharpe_daily_ann']} p={pval}")
    # correlacao entre sinais centrais (PnL diario no cofre, media entre ativos)
    fam_daily = {}
    for fam in sorted({f for f, _ in central_pos}):
        agg = {}
        for a, d in data.items():
            if (fam, a) not in central_pos:
                continue
            res = evaluate(central_pos[(fam, a)], ret_bps(d["close"]), d["ts"], VAULT_START, "2026-11-30")
            for day, v in res["daily"].items():
                agg[day] = agg.get(day, 0) + v
        fam_daily[fam] = agg
    fams = sorted(fam_daily)
    days = sorted(set().union(*[set(fam_daily[f]) for f in fams])) if fams else []
    corr = {}
    for f1 in fams:
        corr[f1] = {}
        for f2 in fams:
            x = np.array([fam_daily[f1].get(dy, 0) for dy in days], dtype=float)
            y = np.array([fam_daily[f2].get(dy, 0) for dy in days], dtype=float)
            corr[f1][f2] = round(float(np.corrcoef(x, y)[0, 1]), 2) if x.std() > 0 and y.std() > 0 else None
    report["correlation_cofre"] = corr
    # deflated: Sharpe maximo esperado sob nulo com N tentativas
    T = 700  # dias aprox do cofre
    report["deflated"] = {"trials": report["trials"],
                          "expected_max_sharpe_ann_under_null_approx":
                              round(math.sqrt(2 * math.log(max(report["trials"], 2))) / math.sqrt(T / 365), 2)}
    with open(os.path.join(OUT, "deep_patterns_report.json"), "w") as f:
        json.dump(report, f, indent=1, ensure_ascii=False)
    print(f"[fim] tentativas={report['trials']} relatorio JSON gravado")
    return report


if __name__ == "__main__":
    main()
