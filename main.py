import os
import re
import glob
import json
import html
import smtplib
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.application import MIMEApplication

import pandas as pd
import requests
import FinanceDataReader as fdr

# 한국 표준시 (KST)
KST = timezone(timedelta(hours=9))
NOW_KST = datetime.now(KST)
TODAY_STR = NOW_KST.strftime("%Y-%m-%d")
RUN_TIME_STR = NOW_KST.strftime("%Y-%m-%d %H:%M KST")

# GitHub Pages 기본 사이트 주소
SITE_BASE_URL = "https://kjbaek.github.io/Korea-stock-daily-report/"
HISTORY_CSV_PATH = "docs/history/sector_history.csv"

# 업종 순위 추이(범프 차트) OHLCV 역산 거래일 수 (약 3개월 = 65거래일)
HISTORY_BACKFILL_DAYS = 65

# 골든크로스 판별 구간 (단기MA, 장기MA, 라벨) 및 최근 탐색 거래일 수
GOLDEN_CROSS_PAIRS = [
    (5, 20, "5-20일"),
    (20, 60, "20-60일"),
    (50, 200, "50-200일"),
]
GC_LOOKBACK_DAYS = 5  # 당일 포함 최근 5거래일 내 발생 종목 표시

# 주요 지수 정의
MAJOR_INDICES = [
    {
        "name": "코스피 (KOSPI)",
        "region": "한국",
        "fdr_symbols": ["KS11", "^KS11"],
        "yahoo_symbol": "^KS11",
        "url": "https://finance.naver.com/sise/sise_index.naver?code=KOSPI",
    },
    {
        "name": "코스닥 (KOSDAQ)",
        "region": "한국",
        "fdr_symbols": ["KQ11", "^KQ11"],
        "yahoo_symbol": "^KQ11",
        "url": "https://finance.naver.com/sise/sise_index.naver?code=KOSDAQ",
    },
    {
        "name": "다우존스 (DJI)",
        "region": "미국(전일)",
        "fdr_symbols": ["DJI", "^DJI"],
        "yahoo_symbol": "^DJI",
        "url": "https://finance.yahoo.com/quote/%5EDJI/",
    },
    {
        "name": "S&P 500 (SPX)",
        "region": "미국(전일)",
        "fdr_symbols": ["US500", "^GSPC", "S&P500"],
        "yahoo_symbol": "^GSPC",
        "url": "https://finance.yahoo.com/quote/%5EGSPC/",
    },
    {
        "name": "나스닥 (IXIC)",
        "region": "미국(전일)",
        "fdr_symbols": ["IXIC", "^IXIC"],
        "yahoo_symbol": "^IXIC",
        "url": "https://finance.yahoo.com/quote/%5EIXIC/",
    },
    {
        "name": "필라델피아반도체 (SOX)",
        "region": "미국(전일)",
        "fdr_symbols": ["^SOX", "SOX"],
        "yahoo_symbol": "^SOX",
        "url": "https://finance.yahoo.com/quote/%5ESOX/",
    },
]

# 사명 변경·영문 표기·사업부 표기 등 특수 종목명 수동 매핑
NAME_OVERRIDES = {
    "삼성전기 (기판부문)": "009150",
    "LG이노텍 (기판부문)": "011070",
    "LS일렉트릭": "010120",
    "LIG디펜스": "079550",
    "LIG디펜스앤에어로스페이스": "079550",
    "엔키AX(탑코미디어)": "134580",
    "엔키AX": "134580",
    "달바글로벌": "483650",
    "알지노믹스": "476830",
    "고스트스튜디오": "950190",
    "에이치엠넥스": "036170",
}


def normalize_market(market_raw) -> str:
    s = str(market_raw or "").upper().strip()
    if "KOSPI" in s or "유가" in s:
        return "KOSPI"
    if "KOSDAQ" in s or "코스닥" in s:
        return "KOSDAQ"
    if "KONEX" in s or "코넥스" in s:
        return "KONEX"
    return "기타"


def parse_signed_int(val) -> int | None:
    if val is None or pd.isna(val):
        return None
    s = str(val).replace(",", "").replace("+", "").replace(" ", "").strip()
    if not s or s in ("-", "N/A", "nan"):
        return None
    try:
        return int(float(s))
    except Exception:
        return None


def load_krx_meta() -> tuple[dict, dict]:
    """KRX 전체 상장 종목명->코드, 코드->시장구분/시가총액(억) 조회"""
    name_map = {}
    code_meta = {}

    def ingest_df(df: pd.DataFrame, default_market: str = ""):
        if df is None or df.empty:
            return
        code_col = "Code" if "Code" in df.columns else ("Symbol" if "Symbol" in df.columns else None)
        name_col = "Name" if "Name" in df.columns else ("회사명" if "회사명" in df.columns else None)
        if not (code_col and name_col):
            return
        for _, r in df.iterrows():
            code = str(r[code_col]).strip().split(".")[0].zfill(6)
            name = str(r[name_col]).strip()
            if name and code.isdigit():
                name_map[name] = code
            mkt = normalize_market(r.get("Market", default_market))
            marcap_raw = r.get("Marcap")
            marcap_eok = None
            if pd.notna(marcap_raw):
                try:
                    val = float(marcap_raw)
                    marcap_eok = round(val / 1e8, 1) if val > 1e7 else round(val, 1)
                except Exception:
                    marcap_eok = None
            prev = code_meta.get(code, {})
            code_meta[code] = {
                "market": mkt if mkt != "기타" else prev.get("market", "기타"),
                "marcap_eok": marcap_eok if marcap_eok is not None else prev.get("marcap_eok"),
            }

    try:
        ingest_df(fdr.StockListing("KRX"))
    except Exception as e:
        print(f"[WARN] FDR StockListing(KRX) 실패: {e}")

    if not code_meta:
        for mkt_name in ("KOSPI", "KOSDAQ"):
            try:
                ingest_df(fdr.StockListing(mkt_name), default_market=mkt_name)
            except Exception as e:
                print(f"[WARN] FDR StockListing({mkt_name}) 실패: {e}")

    if not name_map:
        try:
            url = "https://kind.krx.co.kr/corpgeneral/corpList.do?method=download&searchType=13"
            resp = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=20)
            tables = pd.read_html(resp.content.decode("euc-kr", errors="ignore"))
            if tables:
                df = tables[0]
                for _, r in df.iterrows():
                    code = str(r["종목코드"]).strip().zfill(6)
                    name_map[str(r["회사명"]).strip()] = code
        except Exception as e:
            print(f"[WARN] KIND 목록 조회 실패: {e}")

    return name_map, code_meta


def lookup_naver_code(name: str) -> str:
    clean_name = re.sub(r"\(.*?\)", "", name).strip()
    try:
        url = "https://ac.stock.naver.com/ac"
        params = {"q": clean_name, "target": "stock"}
        r = requests.get(url, params=params, headers={"User-Agent": "Mozilla/5.0"}, timeout=10)
        items = r.json().get("items", [])
        for it in items:
            if it.get("nationCode") == "KOR" and str(it.get("code", "")).isdigit():
                return str(it["code"]).zfill(6)
    except Exception:
        pass
    return ""


def fetch_naver_basic_meta(code: str) -> dict:
    meta = {"market": "기타", "marcap_eok": None}
    try:
        url = f"https://m.stock.naver.com/api/stock/{code}/basic"
        r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=10)
        if r.status_code != 200:
            return meta
        data = r.json()
        ex_name = data.get("stockExchangeType", {}).get("name", "") or data.get("marketName", "")
        meta["market"] = normalize_market(ex_name)

        url_int = f"https://m.stock.naver.com/api/stock/{code}/integration"
        r2 = requests.get(url_int, headers={"User-Agent": "Mozilla/5.0"}, timeout=10)
        if r2.status_code == 200:
            infos = r2.json().get("totalInfos", [])
            for info in infos:
                if info.get("code") == "marketValue" or "시가총액" in str(info.get("key", "")):
                    val_str = str(info.get("value", "")).replace(",", "").strip()
                    jo_m = re.search(r"([\d.]+)\s*조", val_str)
                    eok_m = re.search(r"([\d.]+)\s*억", val_str)
                    total_eok = 0.0
                    if jo_m:
                        total_eok += float(jo_m.group(1)) * 10000.0
                    if eok_m:
                        total_eok += float(eok_m.group(1))
                    if total_eok > 0:
                        meta["marcap_eok"] = round(total_eok, 1)
                    break
    except Exception:
        pass
    return meta


def fetch_investor_flow(code: str, fallback_close: float | None = None) -> dict:
    """네이버 모바일 API(1차) 및 PC 수급 페이지(2차 폴백)로 외국인·기관 순매수 조회"""
    empty = {
        "외국인_주": None,
        "기관_주": None,
        "외국인_억": None,
        "기관_억": None,
        "외국인_5D_억": None,
        "기관_5D_억": None,
    }
    headers = {"User-Agent": "Mozilla/5.0"}

    try:
        url = f"https://m.stock.naver.com/api/stock/{code}/trend"
        r = requests.get(url, params={"pageSize": 5, "page": 1}, headers=headers, timeout=10)
        if r.status_code == 200:
            rows = r.json()
            if isinstance(rows, list) and rows:
                first = rows[0]
                f_qty = parse_signed_int(first.get("foreignerPureBuyQuant"))
                o_qty = parse_signed_int(first.get("organPureBuyQuant"))
                c_price = parse_signed_int(first.get("closePrice")) or fallback_close

                f_eok = round((f_qty * float(c_price)) / 1e8, 1) if (f_qty is not None and c_price) else None
                o_eok = round((o_qty * float(c_price)) / 1e8, 1) if (o_qty is not None and c_price) else None

                f_5d_eok = 0.0
                o_5d_eok = 0.0
                f_valid = o_valid = False
                for row in rows[:5]:
                    cp = parse_signed_int(row.get("closePrice")) or fallback_close
                    fq = parse_signed_int(row.get("foreignerPureBuyQuant"))
                    oq = parse_signed_int(row.get("organPureBuyQuant"))
                    if fq is not None and cp:
                        f_5d_eok += (fq * float(cp)) / 1e8
                        f_valid = True
                    if oq is not None and cp:
                        o_5d_eok += (oq * float(cp)) / 1e8
                        o_valid = True

                return {
                    "외국인_주": f_qty,
                    "기관_주": o_qty,
                    "외국인_억": f_eok,
                    "기관_억": o_eok,
                    "외국인_5D_억": round(f_5d_eok, 1) if f_valid else None,
                    "기관_5D_억": round(o_5d_eok, 1) if o_valid else None,
                }
    except Exception:
        pass

    try:
        url_pc = f"https://finance.naver.com/item/frgn.naver?code={code}"
        r = requests.get(url_pc, headers=headers, timeout=10)
        if r.status_code == 200:
            tables = pd.read_html(r.content.decode("euc-kr", errors="ignore"))
            for t in tables:
                if t.shape[1] >= 7 and len(t) >= 2:
                    t_clean = t.dropna(how="all")
                    for _, row in t_clean.iterrows():
                        dt_val = str(row.iloc[0]).strip()
                        if re.match(r"^\d{4}\.\d{2}\.\d{2}$", dt_val):
                            cp = parse_signed_int(row.iloc[1]) or fallback_close
                            o_qty = parse_signed_int(row.iloc[5])
                            f_qty = parse_signed_int(row.iloc[6])
                            return {
                                "외국인_주": f_qty,
                                "기관_주": o_qty,
                                "외국인_억": round((f_qty * float(cp)) / 1e8, 1) if (f_qty is not None and cp) else None,
                                "기관_억": round((o_qty * float(cp)) / 1e8, 1) if (o_qty is not None and cp) else None,
                                "외국인_5D_억": None,
                                "기관_5D_억": None,
                            }
    except Exception:
        pass

    return empty


def fetch_all_investor_flows(codes: list[str], metrics_cache: dict) -> dict:
    flow_map = {}
    with ThreadPoolExecutor(max_workers=8) as ex:
        fut_to_code = {
            ex.submit(fetch_investor_flow, code, metrics_cache.get(code, {}).get("종가")): code
            for code in codes
        }
        for fut in as_completed(fut_to_code):
            code = fut_to_code[fut]
            try:
                flow_map[code] = fut.result()
            except Exception:
                flow_map[code] = {}
    return flow_map


def resolve_ticker(name: str, existing_code, name_map: dict) -> str:
    if pd.notna(existing_code):
        code_str = str(existing_code).strip().split(".")[0]
        if code_str.isdigit():
            return code_str.zfill(6)
    name_clean = str(name).strip()
    if name_clean in NAME_OVERRIDES:
        return NAME_OVERRIDES[name_clean]
    if name_clean in name_map:
        return name_map[name_clean]
    base_name = re.sub(r"\(.*?\)", "", name_clean).strip()
    if base_name in name_map:
        return name_map[base_name]
    return lookup_naver_code(name_clean)


def detect_golden_crosses(close_series: pd.Series) -> list[dict]:
    """단기/장기 이평선(5-20일, 20-60일, 50-200일) 골든크로스 감지"""
    hits = []
    n = len(close_series)
    for short_w, long_w, label in GOLDEN_CROSS_PAIRS:
        if n < long_w + 2:
            continue
        ma_s = close_series.rolling(short_w).mean()
        ma_l = close_series.rolling(long_w).mean()

        if pd.isna(ma_s.iloc[-1]) or pd.isna(ma_l.iloc[-1]) or ma_s.iloc[-1] <= ma_l.iloc[-1]:
            continue

        max_back = min(GC_LOOKBACK_DAYS, n - long_w)
        for days_ago in range(0, max_back):
            idx = n - 1 - days_ago
            prev_idx = idx - 1
            if prev_idx < 0:
                break
            s_prev, l_prev = ma_s.iloc[prev_idx], ma_l.iloc[prev_idx]
            s_curr, l_curr = ma_s.iloc[idx], ma_l.iloc[idx]
            if pd.notna(s_prev) and pd.notna(l_prev) and pd.notna(s_curr) and pd.notna(l_curr):
                if s_prev <= l_prev and s_curr > l_curr:
                    hits.append({
                        "유형": label,
                        "경과일": days_ago,
                        "발생일": close_series.index[idx].strftime("%Y-%m-%d"),
                        "단기MA": round(float(ma_s.iloc[-1]), 1),
                        "장기MA": round(float(ma_l.iloc[-1]), 1),
                    })
                    break
    return hits


def calc_returns_from_series(df: pd.DataFrame, is_index: bool = False) -> dict | None:
    """OHLCV DataFrame에서 수익률(1D/1W/1M/3M/6M), 거래대금, 기술적 지표, 골든크로스, 최근 65거래일 이력 계산"""
    if df is None or len(df) < 2:
        return None
    df = df.dropna(subset=["Close"]).sort_index()
    if len(df) < 2:
        return None

    last_date = df.index[-1].strftime("%Y-%m-%d")
    close = float(df["Close"].iloc[-1])
    prev_close = float(df["Close"].iloc[-2])

    def calc_ret(lookback: int):
        if len(df) > lookback:
            base = float(df["Close"].iloc[-(lookback + 1)])
            if base > 0:
                return round((close / base - 1.0) * 100.0, 2)
        return None

    ret_1d = round((close / prev_close - 1.0) * 100.0, 2) if prev_close else 0.0
    ret_1w = calc_ret(5)
    ret_1m = calc_ret(20)
    ret_3m = calc_ret(60)
    ret_6m = calc_ret(120)

    if is_index:
        return {
            "기준일": last_date,
            "종가": round(close, 2),
            "1D%": ret_1d,
            "1W%": ret_1w,
            "1M%": ret_1m,
            "3M%": ret_3m,
            "6M%": ret_6m,
        }

    ma20 = float(df["Close"].tail(20).mean()) if len(df) >= 20 else None
    disp_ma20 = round((close / ma20 - 1.0) * 100.0, 2) if ma20 else None

    high_52w = (
        float(df["High"].tail(250).max())
        if "High" in df.columns
        else float(df["Close"].tail(250).max())
    )
    from_52w_high = round((close / high_52w - 1.0) * 100.0, 2) if high_52w else None

    vol_today = float(df["Volume"].iloc[-1]) if "Volume" in df.columns else 0.0
    vol_ma20 = (
        float(df["Volume"].iloc[-21:-1].mean())
        if ("Volume" in df.columns and len(df) >= 21)
        else 0.0
    )
    vol_ratio = round(vol_today / vol_ma20, 2) if vol_ma20 > 0 else None

    # 거래대금(억원) 벡터화 계산
    if "Volume" in df.columns:
        tv_series = (df["Close"] * df["Volume"]) / 1e8
        tv_today = round(float(tv_series.iloc[-1]), 1)
        tv_ma20_series = tv_series.rolling(20, min_periods=1).mean().shift(1).fillna(tv_series.mean())
        tv_ma20 = round(float(tv_ma20_series.iloc[-1]), 1)
    else:
        tv_series = pd.Series(0.0, index=df.index)
        tv_ma20_series = pd.Series(0.0, index=df.index)
        tv_today = 0.0
        tv_ma20 = 0.0

    # 골든크로스 감지 (5-20일, 20-60일, 50-200일)
    golden_crosses = detect_golden_crosses(df["Close"])

    # 최근 HISTORY_BACKFILL_DAYS(65거래일, 약 3개월) 업종 순위 추이 역산용 스냅샷 (벡터화)
    r1_s = (df["Close"].pct_change(1) * 100.0).fillna(0.0)
    r5_s = (df["Close"].pct_change(5) * 100.0).fillna(r1_s)
    r20_s = (df["Close"].pct_change(20) * 100.0).fillna(r5_s)

    hist_slice = pd.DataFrame({
        "1D%": r1_s,
        "1W%": r5_s,
        "1M%": r20_s,
        "tv": tv_series,
        "tv_avg": tv_ma20_series,
    }).tail(HISTORY_BACKFILL_DAYS)

    daily_history = {
        idx.strftime("%Y-%m-%d"): {
            "1D%": float(row["1D%"]),
            "1W%": float(row["1W%"]),
            "1M%": float(row["1M%"]),
            "tv": float(row["tv"]),
            "tv_avg": float(row["tv_avg"]),
        }
        for idx, row in hist_slice.iterrows()
    }

    return {
        "기준일": last_date,
        "종가": int(round(close)),
        "1D%": ret_1d,
        "1W%": ret_1w,
        "1M%": ret_1m,
        "3M%": ret_3m,
        "6M%": ret_6m,
        "MA20이격%": disp_ma20,
        "52주고점대비%": from_52w_high,
        "거래량배수": vol_ratio,
        "거래대금_억": tv_today,
        "평균거래대금_억": tv_ma20,
        "golden_crosses": golden_crosses,
        "daily_history": daily_history,
    }


def fetch_yahoo_chart_df(yahoo_symbol: str) -> pd.DataFrame | None:
    try:
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{yahoo_symbol}"
        params = {"range": "1y", "interval": "1d"}
        r = requests.get(url, params=params, headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
        if r.status_code != 200:
            return None
        res = r.json().get("chart", {}).get("result", [])
        if not res:
            return None
        timestamps = res[0].get("timestamp", [])
        closes = res[0].get("indicators", {}).get("quote", [{}])[0].get("close", [])
        if not timestamps or not closes:
            return None
        dates = pd.to_datetime(timestamps, unit="s", utc=True).tz_convert("Asia/Seoul").tz_localize(None)
        df = pd.DataFrame({"Close": closes}, index=dates).dropna()
        df.index = df.index.normalize()
        df = df[~df.index.duplicated(keep="last")].sort_index()
        return df
    except Exception as e:
        print(f"[WARN] Yahoo API 조회 실패 ({yahoo_symbol}): {e}")
        return None


def fetch_major_indices(start_date: str) -> list[dict]:
    results = []
    for item in MAJOR_INDICES:
        metrics = None
        for sym in item["fdr_symbols"]:
            try:
                df = fdr.DataReader(sym, start_date)
                metrics = calc_returns_from_series(df, is_index=True)
                if metrics:
                    break
            except Exception:
                continue

        if not metrics:
            df_yf = fetch_yahoo_chart_df(item["yahoo_symbol"])
            metrics = calc_returns_from_series(df_yf, is_index=True)

        results.append({
            "지수명": item["name"],
            "구분": item["region"],
            "url": item["url"],
            "기준일": metrics["기준일"] if metrics else "-",
            "종가": metrics["종가"] if metrics else None,
            "1D%": metrics["1D%"] if metrics else None,
            "1W%": metrics["1W%"] if metrics else None,
            "1M%": metrics["1M%"] if metrics else None,
            "3M%": metrics["3M%"] if metrics else None,
            "6M%": metrics["6M%"] if metrics else None,
        })
    return results


def fetch_stock_metrics(code: str, start_date: str):
    try:
        df = fdr.DataReader(code, start_date)
        return calc_returns_from_series(df, is_index=False)
    except Exception as e:
        print(f"[WARN] 시세 조회 실패 ({code}): {e}")
        return None


def weighted_return(grp: pd.DataFrame, col: str) -> float | None:
    sub = grp.dropna(subset=[col])
    if sub.empty:
        return None
    w = sub["시가총액_억"].fillna(0.0)
    if w.sum() > 0:
        return round(float((sub[col] * w).sum() / w.sum()), 2)
    return round(float(sub[col].mean()), 2)


def equal_return(grp: pd.DataFrame, col: str) -> float | None:
    sub = grp.dropna(subset=[col])
    if sub.empty:
        return None
    return round(float(sub[col].mean()), 2)


def calc_marcap_delta(grp: pd.DataFrame, ret_col: str) -> float:
    total_delta = 0.0
    for _, r in grp.iterrows():
        m = r.get("시가총액_억")
        ret = r.get(ret_col)
        if pd.notna(m) and m > 0 and pd.notna(ret):
            denom = 1.0 + float(ret) / 100.0
            if denom > 0.05:
                total_delta += float(m) - (float(m) / denom)
    return round(total_delta, 1)


def calc_momentum_score(r1d, r1w, r1m, tv_ratio) -> float:
    v1d = float(r1d) if pd.notna(r1d) else 0.0
    v1w = float(r1w) if pd.notna(r1w) else 0.0
    v1m = float(r1m) if pd.notna(r1m) else 0.0
    tvr = float(tv_ratio) if pd.notna(tv_ratio) and tv_ratio > 0 else 1.0
    tv_bonus = 2.0 * (min(tvr, 3.0) - 1.0)
    return round(0.25 * v1d + 0.40 * v1w + 0.35 * v1m + tv_bonus, 2)


def classify_quadrant(r1m, r1w) -> str:
    v1m = float(r1m) if pd.notna(r1m) else 0.0
    v1w = float(r1w) if pd.notna(r1w) else 0.0
    if v1m >= 0 and v1w >= 0:
        return "주도강세"
    if v1m < 0 and v1w >= 0:
        return "순환매초기"
    if v1m >= 0 and v1w < 0:
        return "눌림목"
    return "약세소외"


def build_and_update_sector_history(
    df: pd.DataFrame,
    metrics_cache: dict,
    sector_df: pd.DataFrame,
    market_date: str,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """최근 65거래일(약 3개월) 업종 순위 역산 + sector_history.csv 장기 누적 (최대 180거래일)"""
    date_counts = {}
    for m in metrics_cache.values():
        for d_str in m.get("daily_history", {}).keys():
            date_counts[d_str] = date_counts.get(d_str, 0) + 1
    valid_dates = sorted([
        d for d, cnt in date_counts.items()
        if cnt >= max(3, len(metrics_cache) // 3) and d <= market_date
    ])
    recent_dates = valid_dates[-HISTORY_BACKFILL_DAYS:]

    backfill_rows = []
    for d_str in recent_dates:
        if d_str == market_date:
            continue
        day_records = []
        for sec, grp in df.groupby("업종구분", sort=False):
            w_sum = 0.0
            s1d = s1w = s1m = 0.0
            cnt = 0
            tv_sum = tv_avg_sum = 0.0
            for _, r in grp.iterrows():
                code = r["종목코드"]
                h = metrics_cache.get(code, {}).get("daily_history", {}).get(d_str)
                if not h:
                    continue
                w = float(r["시가총액_억"]) if pd.notna(r.get("시가총액_억")) and r.get("시가총액_억") > 0 else 1.0
                w_sum += w
                s1d += h["1D%"] * w
                s1w += h["1W%"] * w
                s1m += h["1M%"] * w
                tv_sum += h["tv"]
                tv_avg_sum += h["tv_avg"]
                cnt += 1
            if cnt == 0:
                continue
            r1d = s1d / w_sum
            r1w = s1w / w_sum
            r1m = s1m / w_sum
            tv_ratio = (tv_sum / tv_avg_sum) if tv_avg_sum > 0 else 1.0
            score = calc_momentum_score(r1d, r1w, r1m, tv_ratio)
            day_records.append({
                "날짜": d_str,
                "업종구분": sec,
                "주도점수": score,
                "시총가중_1D%": round(r1d, 2),
                "시총가중_1W%": round(r1w, 2),
                "시총가중_1M%": round(r1m, 2),
                "합산시총_억": round(float(grp["시가총액_억"].fillna(0).sum()), 1),
                "거래대금_억": round(tv_sum, 1),
                "거래대금배수": round(tv_ratio, 2),
            })
        if day_records:
            ddf = pd.DataFrame(day_records).sort_values("주도점수", ascending=False).reset_index(drop=True)
            ddf["순위"] = ddf.index + 1
            backfill_rows.append(ddf)

    today_snap = sector_df[[
        "업종구분", "주도순위", "주도점수", "시총가중_1D%", "시총가중_1W%",
        "시총가중_1M%", "합산시총_억", "거래대금_억", "거래대금배수",
    ]].copy()
    today_snap.rename(columns={"주도순위": "순위"}, inplace=True)
    today_snap["날짜"] = market_date

    frames = []
    if os.path.exists(HISTORY_CSV_PATH):
        try:
            old_hist = pd.read_csv(HISTORY_CSV_PATH, encoding="utf-8-sig")
            frames.append(old_hist)
        except Exception as e:
            print(f"[WARN] 기존 히스토리 읽기 실패: {e}")

    if backfill_rows:
        frames.append(pd.concat(backfill_rows, ignore_index=True))
    frames.append(today_snap)

    hist_df = pd.concat(frames, ignore_index=True)
    hist_df["날짜"] = pd.to_datetime(hist_df["날짜"], errors="coerce").dt.strftime("%Y-%m-%d")
    hist_df = hist_df.dropna(subset=["날짜"])
    hist_df = hist_df[hist_df["날짜"] <= market_date].copy()
    hist_df = hist_df.drop_duplicates(subset=["날짜", "업종구분"], keep="last")
    hist_df = hist_df.sort_values(["날짜", "순위"]).reset_index(drop=True)

    keep_dates = sorted(hist_df["날짜"].unique())[-180:]
    hist_df = hist_df[hist_df["날짜"].isin(keep_dates)].copy()
    os.makedirs(os.path.dirname(HISTORY_CSV_PATH), exist_ok=True)
    hist_df.to_csv(HISTORY_CSV_PATH, index=False, encoding="utf-8-sig")

    all_dates = sorted(hist_df["날짜"].unique())
    prev_1d_map = {}
    prev_1w_map = {}
    if market_date in all_dates:
        idx_today = all_dates.index(market_date)
        if idx_today >= 1:
            d_prev = all_dates[idx_today - 1]
            sub_prev = hist_df[hist_df["날짜"] == d_prev]
            prev_1d_map = dict(zip(sub_prev["업종구분"], sub_prev["순위"]))
        if idx_today >= 5:
            d_5d = all_dates[idx_today - 5]
            sub_5d = hist_df[hist_df["날짜"] == d_5d]
            prev_1w_map = dict(zip(sub_5d["업종구분"], sub_5d["순위"]))

    sector_df = sector_df.copy()
    sector_df["전일순위변동"] = sector_df.apply(
        lambda r: (int(prev_1d_map[r["업종구분"]]) - int(r["주도순위"])) if r["업종구분"] in prev_1d_map else None,
        axis=1,
    )
    sector_df["주간순위변동"] = sector_df.apply(
        lambda r: (int(prev_1w_map[r["업종구분"]]) - int(r["주도순위"])) if r["업종구분"] in prev_1w_map else None,
        axis=1,
    )
    return sector_df, hist_df


def fmt_pct(val) -> str:
    if pd.isna(val) or val is None:
        return "-"
    sign = "+" if val > 0 else ""
    return f"{sign}{val:.2f}%"


def fmt_vol(val) -> str:
    if pd.isna(val) or val is None:
        return "-"
    return f"{val:.1f}x"


def fmt_num(val, suffix: str = "") -> str:
    if pd.isna(val) or val is None:
        return "-"
    return f"{int(round(val)):,}{suffix}"


def fmt_index_val(val) -> str:
    if pd.isna(val) or val is None:
        return "-"
    return f"{float(val):,.2f}"


def fmt_marcap(eok_val) -> str:
    if pd.isna(eok_val) or eok_val is None or eok_val <= 0:
        return "-"
    val = float(eok_val)
    if val >= 10000.0:
        return f"{val / 10000.0:,.1f}조"
    return f"{int(round(val)):,}억"


def fmt_marcap_delta(eok_val) -> str:
    if pd.isna(eok_val) or eok_val is None:
        return "-"
    val = float(eok_val)
    sign = "+" if val > 0 else ("-" if val < 0 else "")
    aval = abs(val)
    if aval >= 10000.0:
        return f"{sign}{aval / 10000.0:,.2f}조"
    return f"{sign}{int(round(aval)):,}억"


def fmt_flow_eok(val) -> str:
    if pd.isna(val) or val is None:
        return "-"
    v = float(val)
    if abs(v) < 0.05:
        return "0.0"
    sign = "+" if v > 0 else ""
    if abs(v) >= 100.0:
        return f"{sign}{v:,.0f}"
    return f"{sign}{v:,.1f}"


def fmt_rank_delta(delta) -> str:
    if pd.isna(delta) or delta is None:
        return '<span style="color:#94a3b8;">-</span>'
    d = int(delta)
    if d > 0:
        return f'<span style="color:#dc2626;font-weight:700;">▲{d}</span>'
    if d < 0:
        return f'<span style="color:#2563eb;font-weight:700;">▼{abs(d)}</span>'
    return '<span style="color:#64748b;">-</span>'


def pct_color(val) -> str:
    if pd.isna(val) or val is None:
        return "#6b7280"
    if val > 0:
        return "#dc2626"
    if val < 0:
        return "#2563eb"
    return "#374151"


def quad_badge_html(q: str) -> str:
    styles = {
        "주도강세": "background:#fee2e2;color:#b91c1c;",
        "순환매초기": "background:#fef3c7;color:#b45309;",
        "눌림목": "background:#e0e7ff;color:#3730a3;",
        "약세소외": "background:#f1f5f9;color:#475569;",
    }
    st = styles.get(q, "background:#f1f5f9;color:#475569;")
    return f'<span style="display:inline-block;font-size:11px;font-weight:700;padding:2px 6px;border-radius:4px;{st}">{html.escape(q)}</span>'


def gc_type_badge(gc_type: str) -> str:
    styles = {
        "5-20일": "background:#fef3c7;color:#92400e;",
        "20-60일": "background:#dbeafe;color:#1e40af;",
        "50-200일": "background:#fee2e2;color:#991b1b;",
    }
    st = styles.get(gc_type, "background:#f1f5f9;color:#334155;")
    return f'<span style="display:inline-block;font-size:11px;font-weight:700;padding:2px 6px;border-radius:4px;{st}">{html.escape(gc_type)}</span>'


def gc_timing_badge(days_ago: int) -> str:
    if days_ago == 0:
        return '<span style="display:inline-block;font-size:11px;font-weight:700;padding:2px 6px;border-radius:4px;background:#dc2626;color:#ffffff;">당일</span>'
    return f'<span style="display:inline-block;font-size:11px;font-weight:600;padding:2px 6px;border-radius:4px;background:#e2e8f0;color:#334155;">{days_ago}일전</span>'


def safe_data_val(val, fallback: float = -999999.0) -> str:
    if pd.isna(val) or val is None:
        return str(fallback)
    return str(val)


def collect_golden_cross_rows(df: pd.DataFrame, metrics_cache: dict) -> list[dict]:
    unique_df = df.drop_duplicates(subset=["종목코드"])
    type_order = {"50-200일": 0, "20-60일": 1, "5-20일": 2}
    rows = []
    for _, r in unique_df.iterrows():
        code = str(r.get("종목코드", "")).strip()
        hits = metrics_cache.get(code, {}).get("golden_crosses", [])
        for h in hits:
            rows.append({
                "유형": h["유형"],
                "유형순서": type_order.get(h["유형"], 9),
                "경과일": h["경과일"],
                "발생일": h["발생일"],
                "업종구분": r["업종구분"],
                "기업명": r["기업명"],
                "종목코드": code,
                "종가": r.get("종가"),
                "1D%": r.get("1D%"),
                "외국인_억": r.get("외국인_억"),
                "기관_억": r.get("기관_억"),
            })
    rows.sort(key=lambda x: (x["경과일"], x["유형순서"], -(x["1D%"] if pd.notna(x["1D%"]) else -999)))
    return rows


def compute_summary_datasets(df: pd.DataFrame, sector_df: pd.DataFrame, metrics_cache: dict) -> dict:
    leading_sectors = sector_df.sort_values("주도순위", ascending=True).head(6)
    rank_climbers = sector_df.dropna(subset=["전일순위변동"]).sort_values("전일순위변동", ascending=False).head(5)
    top_sectors = sector_df.sort_values("시총가중_1D%", ascending=False).head(7)
    bot_sectors = sector_df.sort_values("시총가중_1D%", ascending=True).head(7)
    top_sectors_eq = sector_df.sort_values("산술평균_1D%", ascending=False).head(7)
    bot_sectors_eq = sector_df.sort_values("산술평균_1D%", ascending=True).head(7)
    unique_df = df.drop_duplicates(subset=["종목코드"]).dropna(subset=["1D%"])
    top_movers = unique_df.sort_values("1D%", ascending=False).head(7)
    vol_surge = unique_df.dropna(subset=["거래량배수"]).sort_values("거래량배수", ascending=False).head(5)
    golden_crosses = collect_golden_cross_rows(df, metrics_cache)
    return {
        "unique_count": len(unique_df),
        "leading_sectors": leading_sectors,
        "rank_climbers": rank_climbers,
        "top_sectors": top_sectors,
        "bot_sectors": bot_sectors,
        "top_sectors_eq": top_sectors_eq,
        "bot_sectors_eq": bot_sectors_eq,
        "top_movers": top_movers,
        "vol_surge": vol_surge,
        "golden_crosses": golden_crosses,
    }


def build_plotly_payloads(df: pd.DataFrame, sector_df: pd.DataFrame, hist_df: pd.DataFrame) -> dict:
    # 1) 시총 히트맵 (Treemap)
    tm_ids = ["전체시장"]
    tm_labels = ["추적 종목 전체"]
    tm_parents = [""]
    tm_values = [0.0]
    tm_1d = [0.0]
    tm_1w = [0.0]
    tm_1m = [0.0]
    tm_text_1d = [""]
    tm_text_1w = [""]
    tm_text_1m = [""]

    for _, sr in sector_df.iterrows():
        sec = str(sr["업종구분"])
        tm_ids.append(f"SEC::{sec}")
        tm_labels.append(sec)
        tm_parents.append("전체시장")
        tm_values.append(0.0)
        s1d = float(sr["시총가중_1D%"]) if pd.notna(sr["시총가중_1D%"]) else 0.0
        s1w = float(sr["시총가중_1W%"]) if pd.notna(sr["시총가중_1W%"]) else 0.0
        s1m = float(sr["시총가중_1M%"]) if pd.notna(sr["시총가중_1M%"]) else 0.0
        tm_1d.append(s1d)
        tm_1w.append(s1w)
        tm_1m.append(s1m)
        tm_text_1d.append(f"{fmt_marcap(sr['합산시총_억'])} | {fmt_pct(s1d)}")
        tm_text_1w.append(f"{fmt_marcap(sr['합산시총_억'])} | {fmt_pct(s1w)}")
        tm_text_1m.append(f"{fmt_marcap(sr['합산시총_억'])} | {fmt_pct(s1m)}")

    for _, r in df.iterrows():
        sec = str(r["업종구분"])
        comp = str(r["기업명"])
        mc = float(r["시가총액_억"]) if pd.notna(r.get("시가총액_억")) and r.get("시가총액_억") > 0 else 100.0
        v1d = float(r["1D%"]) if pd.notna(r.get("1D%")) else 0.0
        v1w = float(r["1W%"]) if pd.notna(r.get("1W%")) else 0.0
        v1m = float(r["1M%"]) if pd.notna(r.get("1M%")) else 0.0
        tm_ids.append(f"STK::{sec}::{comp}")
        tm_labels.append(comp)
        tm_parents.append(f"SEC::{sec}")
        tm_values.append(round(mc, 1))
        tm_1d.append(v1d)
        tm_1w.append(v1w)
        tm_1m.append(v1m)
        tm_text_1d.append(f"{fmt_marcap(mc)}<br>1D: {fmt_pct(v1d)}")
        tm_text_1w.append(f"{fmt_marcap(mc)}<br>1W: {fmt_pct(v1w)}")
        tm_text_1m.append(f"{fmt_marcap(mc)}<br>1M: {fmt_pct(v1m)}")

    treemap_data = {
        "ids": tm_ids,
        "labels": tm_labels,
        "parents": tm_parents,
        "values": tm_values,
        "c_1d": tm_1d,
        "c_1w": tm_1w,
        "c_1m": tm_1m,
        "t_1d": tm_text_1d,
        "t_1w": tm_text_1w,
        "t_1m": tm_text_1m,
    }

    # 2) 업종 순위 추이 범프 차트 — 전체 기간·전체 업종 매트릭스 전달
    all_dates = sorted(hist_df["날짜"].unique().tolist())
    all_sectors_ordered = sector_df.sort_values("주도순위")["업종구분"].tolist()
    pivot_rank = hist_df.pivot_table(index="업종구분", columns="날짜", values="순위", aggfunc="last")

    ranks_by_sector = {}
    for sec in all_sectors_ordered:
        if sec in pivot_rank.index:
            ranks_by_sector[sec] = [
                int(pivot_rank.loc[sec, d]) if (d in pivot_rank.columns and pd.notna(pivot_rank.loc[sec, d])) else None
                for d in all_dates
            ]
        else:
            ranks_by_sector[sec] = [None] * len(all_dates)

    bump_data = {
        "dates": all_dates,
        "sectors": all_sectors_ordered,
        "ranks": ranks_by_sector,
        "latest_top10": all_sectors_ordered[:10],
    }

    sector_meta = {}
    for _, r in sector_df.iterrows():
        sector_meta[str(r["업종구분"])] = {
            "rank": int(r["주도순위"]),
            "quad": str(r["국면"]),
            "marcap": fmt_marcap(r["합산시총_억"]),
            "d1": fmt_pct(r["시총가중_1D%"]),
            "w1": fmt_pct(r["시총가중_1W%"]),
            "tv_ratio": fmt_vol(r["거래대금배수"]),
            "breadth": f"{int(r['상승종목수'])}/{int(r['종목수'])}",
        }

    return {
        "treemap": treemap_data,
        "bump": bump_data,
        "sector_meta": sector_meta,
    }


def render_indices_table_html(indices_list: list[dict], for_email: bool = False) -> str:
    rows = []
    for idx in indices_list:
        name_html = (
            f"<strong>{html.escape(idx['지수명'])}</strong>"
            if for_email
            else f'<a href="{idx["url"]}" target="_blank" rel="noopener">{html.escape(idx["지수명"])}</a>'
        )
        rows.append(
            f"<tr>"
            f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;'>{name_html}</td>"
            f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;text-align:center;color:#64748b;font-size:12px;'>{html.escape(idx['구분'])}</td>"
            f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;text-align:center;color:#64748b;font-size:12px;'>{html.escape(str(idx['기준일']))}</td>"
            f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;text-align:right;font-weight:700;'>{fmt_index_val(idx['종가'])}</td>"
            f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;text-align:right;font-weight:700;color:{pct_color(idx['1D%'])};'>{fmt_pct(idx['1D%'])}</td>"
            f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;text-align:right;color:{pct_color(idx['1W%'])};'>{fmt_pct(idx['1W%'])}</td>"
            f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;text-align:right;color:{pct_color(idx['1M%'])};'>{fmt_pct(idx['1M%'])}</td>"
            f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;text-align:right;color:{pct_color(idx['3M%'])};'>{fmt_pct(idx['3M%'])}</td>"
            f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;text-align:right;color:{pct_color(idx['6M%'])};'>{fmt_pct(idx['6M%'])}</td>"
            f"</tr>"
        )

    return f"""
    <table style="width:100%;border-collapse:collapse;font-size:13px;">
      <thead>
        <tr style="background:#e8eef5;color:#1b365d;">
          <th style="padding:8px;text-align:left;">지수명</th>
          <th style="padding:8px;text-align:center;">구분</th>
          <th style="padding:8px;text-align:center;">기준일</th>
          <th style="padding:8px;text-align:right;">종가</th>
          <th style="padding:8px;text-align:right;">1D</th>
          <th style="padding:8px;text-align:right;">1W</th>
          <th style="padding:8px;text-align:right;">1M</th>
          <th style="padding:8px;text-align:right;">3M</th>
          <th style="padding:8px;text-align:right;">6M</th>
        </tr>
      </thead>
      <tbody>{"".join(rows)}</tbody>
    </table>
    """


def render_sector_trigger(sec_name: str, for_email: bool = False, bold: bool = True) -> str:
    esc = html.escape(str(sec_name), quote=True)
    inner = f"<strong>{esc}</strong>" if bold else esc
    if for_email:
        return inner
    return f'<button type="button" class="sector-link-btn" data-sector-trigger="{esc}" onclick="openSectorModal(this.dataset.sectorTrigger)" title="클릭하여 업종 소속 종목 상세 보기">{inner}</button>'


def render_leading_block_html(summary: dict, for_email: bool = False) -> str:
    rows = []
    max_tv_ratio = max([float(r["거래대금배수"]) for _, r in summary["leading_sectors"].iterrows() if pd.notna(r["거래대금배수"])] + [1.5])
    for _, r in summary["leading_sectors"].iterrows():
        tvr = float(r["거래대금배수"]) if pd.notna(r["거래대금배수"]) else 1.0
        bar_w = int(min(100, max(12, (tvr / max_tv_ratio) * 100)))
        bar_color = "#dc2626" if tvr >= 1.3 else ("#f59e0b" if tvr >= 1.0 else "#94a3b8")
        bar_html = (
            f'<div style="display:flex;align-items:center;justify-content:flex-end;gap:6px;">'
            f'<div style="width:54px;height:7px;background:#e2e8f0;border-radius:4px;overflow:hidden;">'
            f'<div style="width:{bar_w}%;height:100%;background:{bar_color};"></div></div>'
            f'<span style="font-weight:700;min-width:34px;text-align:right;">{fmt_vol(tvr)}</span></div>'
        )
        rows.append(
            f"<tr>"
            f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;text-align:center;font-weight:700;'>{int(r['주도순위'])}</td>"
            f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;text-align:center;'>{fmt_rank_delta(r.get('전일순위변동'))}</td>"
            f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;'>{render_sector_trigger(r['업종구분'], for_email=for_email, bold=True)} {quad_badge_html(str(r['국면']))}</td>"
            f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;text-align:right;font-weight:700;color:{pct_color(r['시총가중_1D%'])};'>{fmt_pct(r['시총가중_1D%'])}</td>"
            f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;text-align:right;color:{pct_color(r['시총가중_1W%'])};'>{fmt_pct(r['시총가중_1W%'])}</td>"
            f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;text-align:right;color:{pct_color(r['시총증감_1D_억'])};'>{fmt_marcap_delta(r['시총증감_1D_억'])}</td>"
            f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;text-align:right;'>{bar_html}</td>"
            f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;text-align:center;'>{int(r['상승종목수'])}/{int(r['종목수'])}</td>"
            f"</tr>"
        )

    return f"""
    <div style="margin-bottom:16px;overflow-x:auto;">
      <table style="width:100%;border-collapse:collapse;font-size:13px;">
        <thead>
          <tr style="background:#e8eef5;color:#1b365d;">
            <th style="padding:8px;text-align:center;">순위</th>
            <th style="padding:8px;text-align:center;">전일비</th>
            <th style="padding:8px;text-align:left;">주도 업종 / 국면</th>
            <th style="padding:8px;text-align:right;">시총가중 1D</th>
            <th style="padding:8px;text-align:right;">시총가중 1W</th>
            <th style="padding:8px;text-align:right;">시총증감(1D)</th>
            <th style="padding:8px;text-align:right;">거래대금 유입</th>
            <th style="padding:8px;text-align:center;">상승확산</th>
          </tr>
        </thead>
        <tbody>{"".join(rows)}</tbody>
      </table>
    </div>
    """


def render_golden_cross_block_html(gc_rows: list[dict], for_email: bool = False) -> str:
    if not gc_rows:
        return """
        <div class="summary-box" style="margin-bottom:16px;background:#fffbeb;border:1px solid #fde68a;border-radius:10px;padding:14px;">
          <h3 style="color:#b45309;margin:0 0 6px 0;font-size:15px;">✨ 골든크로스 발생 종목 (5-20일 · 20-60일 · 50-200일 / 최근 5거래일)</h3>
          <p style="margin:0;font-size:13px;color:#78716c;">최근 5거래일 내 골든크로스 발생(유지) 종목이 없습니다.</p>
        </div>"""

    cnt_5_20 = sum(1 for x in gc_rows if x["유형"] == "5-20일")
    cnt_20_60 = sum(1 for x in gc_rows if x["유형"] == "20-60일")
    cnt_50_200 = sum(1 for x in gc_rows if x["유형"] == "50-200일")

    tr_list = []
    for r in gc_rows:
        code = html.escape(str(r.get("종목코드", "")))
        naver_url = f"https://finance.naver.com/item/main.naver?code={code}" if code else "#"
        name_html = (
            f"<strong>{html.escape(str(r['기업명']))}</strong>"
            if for_email
            else f'<a href="{naver_url}" target="_blank" rel="noopener">{html.escape(str(r["기업명"]))}</a>'
        )
        tr_list.append(
            f"<tr>"
            f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;text-align:center;'>{gc_type_badge(r['유형'])}</td>"
            f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;text-align:center;'>{gc_timing_badge(r['경과일'])}</td>"
            f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;'>{html.escape(str(r['업종구분']))}</td>"
            f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;'>{name_html}</td>"
            f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;text-align:right;'>{fmt_num(r.get('종가'), '원')}</td>"
            f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;text-align:right;font-weight:700;color:{pct_color(r.get('1D%'))};'>{fmt_pct(r.get('1D%'))}</td>"
            f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;text-align:right;color:{pct_color(r.get('외국인_억'))};'>{fmt_flow_eok(r.get('외국인_억'))}</td>"
            f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;text-align:right;color:{pct_color(r.get('기관_억'))};'>{fmt_flow_eok(r.get('기관_억'))}</td>"
            f"</tr>"
        )

    return f"""
    <div class="summary-box" style="margin-bottom:16px;background:#fffbeb;border:1px solid #fde68a;border-radius:10px;padding:14px;overflow-x:auto;">
      <h3 style="color:#b45309;margin:0 0 8px 0;font-size:15px;">
        ✨ 골든크로스 발생 종목 (최근 5거래일 · 총 {len(gc_rows)}건 | 5-20일: {cnt_5_20}, 20-60일: {cnt_20_60}, 50-200일: {cnt_50_200})
      </h3>
      <table style="width:100%;border-collapse:collapse;font-size:13px;background:#ffffff;">
        <thead>
          <tr style="background:#fef3c7;color:#78350f;">
            <th style="padding:7px 8px;text-align:center;">구간</th>
            <th style="padding:7px 8px;text-align:center;">시점</th>
            <th style="padding:7px 8px;text-align:left;">업종</th>
            <th style="padding:7px 8px;text-align:left;">종목명</th>
            <th style="padding:7px 8px;text-align:right;">종가</th>
            <th style="padding:7px 8px;text-align:right;">1D</th>
            <th style="padding:7px 8px;text-align:right;">외국인(억)</th>
            <th style="padding:7px 8px;text-align:right;">기관(억)</th>
          </tr>
        </thead>
        <tbody>{"".join(tr_list)}</tbody>
      </table>
    </div>"""


def render_summary_tables_html(summary: dict, for_email: bool = False) -> str:
    def make_sec_rows(sub, col_1d: str = "시총가중_1D%", col_1w: str = "시총가중_1W%"):
        return "".join(
            f"<tr>"
            f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;'>{render_sector_trigger(r['업종구분'], for_email=for_email, bold=True)}</td>"
            f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;'>{html.escape(str(r['대장주']))}</td>"
            f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;text-align:right;font-weight:700;color:{pct_color(r[col_1d])};'>{fmt_pct(r[col_1d])}</td>"
            f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;text-align:right;color:{pct_color(r[col_1w])};'>{fmt_pct(r[col_1w])}</td>"
            f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;text-align:right;color:{pct_color(r['시총증감_1D_억'])};'>{fmt_marcap_delta(r['시총증감_1D_억'])}</td>"
            f"</tr>"
            for _, r in sub.iterrows()
        )

    mover_rows = "".join(
        f"<tr>"
        f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;'>{html.escape(str(r['업종구분']))}</td>"
        f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;'><strong>{html.escape(str(r['기업명']))}</strong></td>"
        f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;text-align:right;'>{fmt_num(r.get('종가'), '원')}</td>"
        f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;text-align:right;font-weight:700;color:{pct_color(r['1D%'])};'>{fmt_pct(r['1D%'])}</td>"
        f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;text-align:right;'>{fmt_vol(r.get('거래량배수'))}</td>"
        f"</tr>"
        for _, r in summary["top_movers"].iterrows()
    )

    vol_rows = "".join(
        f"<tr>"
        f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;'>{html.escape(str(r['업종구분']))}</td>"
        f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;'><strong>{html.escape(str(r['기업명']))}</strong></td>"
        f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;text-align:right;font-weight:700;color:{pct_color(r['1D%'])};'>{fmt_pct(r['1D%'])}</td>"
        f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;text-align:right;font-weight:700;color:#b45309;'>{r['거래량배수']:.1f}배</td>"
        f"</tr>"
        for _, r in summary["vol_surge"].iterrows()
    )

    if for_email:
        sec_top_box = f"""
        <div class="summary-box">
          <h3 style="color:#dc2626;margin:0 0 10px 0;font-size:15px;">▲ 강세 업종 TOP 7 (시총가중 1D 기준)</h3>
          <table style="width:100%;border-collapse:collapse;font-size:13px;">
            <thead><tr style="background:#f1f5f9;"><th style="padding:7px 8px;text-align:left;">업종</th><th style="padding:7px 8px;text-align:left;">대장주</th><th style="padding:7px 8px;text-align:right;">가중 1D</th><th style="padding:7px 8px;text-align:right;">가중 1W</th><th style="padding:7px 8px;text-align:right;">시총증감</th></tr></thead>
            <tbody>{make_sec_rows(summary["top_sectors"])}</tbody>
          </table>
        </div>"""

        sec_bot_box = f"""
        <div class="summary-box">
          <h3 style="color:#2563eb;margin:0 0 10px 0;font-size:15px;">▼ 약세 업종 TOP 7 (시총가중 1D 기준)</h3>
          <table style="width:100%;border-collapse:collapse;font-size:13px;">
            <thead><tr style="background:#f1f5f9;"><th style="padding:7px 8px;text-align:left;">업종</th><th style="padding:7px 8px;text-align:left;">대장주</th><th style="padding:7px 8px;text-align:right;">가중 1D</th><th style="padding:7px 8px;text-align:right;">가중 1W</th><th style="padding:7px 8px;text-align:right;">시총증감</th></tr></thead>
            <tbody>{make_sec_rows(summary["bot_sectors"])}</tbody>
          </table>
        </div>"""
    else:
        sec_top_box = f"""
        <div class="summary-box">
          <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;gap:8px;flex-wrap:wrap;">
            <h3 id="topSecTitle" style="color:#dc2626;margin:0;font-size:15px;">▲ 강세 업종 TOP 7 (시총가중 1D)</h3>
            <div class="mkt-tabs sum-sec-tabs">
              <button type="button" class="mkt-btn active" data-mode="w" onclick="setSummarySectorMode('w')">시총가중</button>
              <button type="button" class="mkt-btn" data-mode="eq" onclick="setSummarySectorMode('eq')">산술평균</button>
            </div>
          </div>
          <table style="width:100%;border-collapse:collapse;font-size:13px;">
            <thead><tr style="background:#f1f5f9;"><th style="padding:7px 8px;text-align:left;">업종</th><th style="padding:7px 8px;text-align:left;">대장주</th><th class="sum-col-1d" style="padding:7px 8px;text-align:right;">가중 1D</th><th class="sum-col-1w" style="padding:7px 8px;text-align:right;">가중 1W</th><th style="padding:7px 8px;text-align:right;">시총증감</th></tr></thead>
            <tbody id="topSecBodyW">{make_sec_rows(summary["top_sectors"], "시총가중_1D%", "시총가중_1W%")}</tbody>
            <tbody id="topSecBodyEq" style="display:none;">{make_sec_rows(summary["top_sectors_eq"], "산술평균_1D%", "산술평균_1W%")}</tbody>
          </table>
        </div>"""

        sec_bot_box = f"""
        <div class="summary-box">
          <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;gap:8px;flex-wrap:wrap;">
            <h3 id="botSecTitle" style="color:#2563eb;margin:0;font-size:15px;">▼ 약세 업종 TOP 7 (시총가중 1D)</h3>
            <div class="mkt-tabs sum-sec-tabs">
              <button type="button" class="mkt-btn active" data-mode="w" onclick="setSummarySectorMode('w')">시총가중</button>
              <button type="button" class="mkt-btn" data-mode="eq" onclick="setSummarySectorMode('eq')">산술평균</button>
            </div>
          </div>
          <table style="width:100%;border-collapse:collapse;font-size:13px;">
            <thead><tr style="background:#f1f5f9;"><th style="padding:7px 8px;text-align:left;">업종</th><th style="padding:7px 8px;text-align:left;">대장주</th><th class="sum-col-1d" style="padding:7px 8px;text-align:right;">가중 1D</th><th class="sum-col-1w" style="padding:7px 8px;text-align:right;">가중 1W</th><th style="padding:7px 8px;text-align:right;">시총증감</th></tr></thead>
            <tbody id="botSecBodyW">{make_sec_rows(summary["bot_sectors"], "시총가중_1D%", "시총가중_1W%")}</tbody>
            <tbody id="botSecBodyEq" style="display:none;">{make_sec_rows(summary["bot_sectors_eq"], "산술평균_1D%", "산술평균_1W%")}</tbody>
          </table>
        </div>"""

    mover_box = f"""
    <div class="summary-box">
      <h3 style="color:#1b365d;margin:0 0 10px 0;font-size:15px;">★ 당일 상승률 상위 종목 TOP 7</h3>
      <table style="width:100%;border-collapse:collapse;font-size:13px;">
        <thead><tr style="background:#f1f5f9;"><th style="padding:7px 8px;text-align:left;">업종</th><th style="padding:7px 8px;text-align:left;">종목명</th><th style="padding:7px 8px;text-align:right;">종가</th><th style="padding:7px 8px;text-align:right;">1D</th><th style="padding:7px 8px;text-align:right;">거래량</th></tr></thead>
        <tbody>{mover_rows}</tbody>
      </table>
    </div>"""

    vol_box = f"""
    <div class="summary-box">
      <h3 style="color:#1b365d;margin:0 0 10px 0;font-size:15px;">⚡ 거래량 급증 TOP 5 (20일 평균 대비)</h3>
      <table style="width:100%;border-collapse:collapse;font-size:13px;">
        <thead><tr style="background:#f1f5f9;"><th style="padding:7px 8px;text-align:left;">업종</th><th style="padding:7px 8px;text-align:left;">종목명</th><th style="padding:7px 8px;text-align:right;">1D</th><th style="padding:7px 8px;text-align:right;">거래량 배수</th></tr></thead>
        <tbody>{vol_rows}</tbody>
      </table>
    </div>"""

    if for_email:
        return f"""
        <div style="margin-top:20px;">{sec_top_box}</div>
        <div style="margin-top:20px;">{sec_bot_box}</div>
        <div style="margin-top:20px;">{mover_box}</div>
        <div style="margin-top:20px;">{vol_box}</div>
        """

    return f"""
    <div class="summary-grid">
      {sec_top_box}
      {sec_bot_box}
      {mover_box}
      {vol_box}
    </div>
    """


def build_full_html(
    df: pd.DataFrame,
    sector_df: pd.DataFrame,
    summary: dict,
    indices_list: list[dict],
    plotly_payloads: dict,
    market_date: str,
) -> str:
    sectors = sorted(df["업종구분"].unique().tolist())
    sector_options = "\n".join(
        f'<option value="{html.escape(s)}">{html.escape(s)}</option>' for s in sectors
    )

    def make_sector_table_rows(sdf: pd.DataFrame, mode: str) -> list[str]:
        rows_out = []
        is_eq = (mode == "eq")
        rank_col = "산술순위" if is_eq else "주도순위"
        quad_col = "산술국면" if is_eq else "국면"
        c_1d = "산술평균_1D%" if is_eq else "시총가중_1D%"
        c_1w = "산술평균_1W%" if is_eq else "시총가중_1W%"
        c_1m = "산술평균_1M%" if is_eq else "시총가중_1M%"
        c_3m = "산술평균_3M%" if is_eq else "시총가중_3M%"
        c_6m = "산술평균_6M%" if is_eq else "시총가중_6M%"
        c_rs = "산술_RS_1M%" if is_eq else "RS_1M%"

        for _, r in sdf.sort_values(rank_col, ascending=True).iterrows():
            rows_out.append(
                f"""<tr>
                    <td style="text-align:center;font-weight:700;" data-val="{int(r[rank_col])}">{int(r[rank_col])}</td>
                    <td style="text-align:center;" data-val="{safe_data_val(r.get('전일순위변동'), 0)}">{fmt_rank_delta(r.get('전일순위변동'))}</td>
                    <td style="text-align:center;" data-val="{safe_data_val(r.get('주간순위변동'), 0)}">{fmt_rank_delta(r.get('주간순위변동'))}</td>
                    <td data-str="{html.escape(str(r['업종구분']))}">{render_sector_trigger(r['업종구분'], for_email=False, bold=True)} {quad_badge_html(str(r[quad_col]))}</td>
                    <td data-str="{html.escape(str(r['대장주']))}">{html.escape(str(r['대장주']))}</td>
                    <td style="text-align:right;" data-val="{safe_data_val(r['합산시총_억'], 0)}">{fmt_marcap(r['합산시총_억'])}</td>
                    <td style="text-align:right;color:{pct_color(r['시총증감_1D_억'])}" data-val="{safe_data_val(r['시총증감_1D_억'], 0)}">{fmt_marcap_delta(r['시총증감_1D_억'])}</td>
                    <td style="text-align:right;font-weight:700;color:{pct_color(r[c_1d])}" data-val="{safe_data_val(r[c_1d])}">{fmt_pct(r[c_1d])}</td>
                    <td style="text-align:right;font-weight:600;color:{pct_color(r[c_1w])}" data-val="{safe_data_val(r[c_1w])}">{fmt_pct(r[c_1w])}</td>
                    <td style="text-align:right;color:{pct_color(r[c_1m])}" data-val="{safe_data_val(r[c_1m])}">{fmt_pct(r[c_1m])}</td>
                    <td style="text-align:right;color:{pct_color(r[c_3m])}" data-val="{safe_data_val(r[c_3m])}">{fmt_pct(r[c_3m])}</td>
                    <td style="text-align:right;color:{pct_color(r[c_6m])}" data-val="{safe_data_val(r[c_6m])}">{fmt_pct(r[c_6m])}</td>
                    <td style="text-align:right;color:{pct_color(r.get(c_rs))}" data-val="{safe_data_val(r.get(c_rs))}">{fmt_pct(r.get(c_rs))}</td>
                    <td style="text-align:right;" data-val="{safe_data_val(r['거래대금비중%'], 0)}">{r['거래대금비중%']:.1f}%</td>
                    <td style="text-align:right;font-weight:700;" data-val="{safe_data_val(r['거래대금배수'], 0)}">{fmt_vol(r['거래대금배수'])}</td>
                    <td style="text-align:center;" data-val="{safe_data_val(r['상승비율%'], 0)}">{int(r['상승종목수'])}/{int(r['종목수'])} ({r['상승비율%']:.0f}%)</td>
                </tr>"""
            )
        return rows_out

    sector_rows_w = make_sector_table_rows(sector_df, "w")
    sector_rows_eq = make_sector_table_rows(sector_df, "eq")

    stock_rows = []
    for _, r in df.iterrows():
        is_leader = str(r.get("대장주여부", "")).strip() == "대장"
        badge = '<span class="badge">대장</span>' if is_leader else ""
        tr_cls = "leader-row" if is_leader else ""
        code = html.escape(str(r.get("종목코드", "")).strip())
        naver_url = f"https://finance.naver.com/item/main.naver?code={code}" if code else "#"
        mkt = str(r.get("시장구분", "기타"))
        mkt_cls = "mkt-kospi" if mkt == "KOSPI" else ("mkt-kosdaq" if mkt == "KOSDAQ" else "mkt-etc")

        f_eok = r.get("외국인_억")
        o_eok = r.get("기관_억")
        f_tip = f"당일: {fmt_num(r.get('외국인_주'), '주')} | 5일누적: {fmt_flow_eok(r.get('외국인_5D_억'))}억"
        o_tip = f"당일: {fmt_num(r.get('기관_주'), '주')} | 5일누적: {fmt_flow_eok(r.get('기관_5D_억'))}억"

        stock_rows.append(
            f"""<tr class="{tr_cls}" data-sector="{html.escape(str(r['업종구분']))}" data-market="{html.escape(mkt)}" data-leader="{'1' if is_leader else '0'}">
                <td>{html.escape(str(r['업종구분']))}</td>
                <td style="text-align:center;"><span class="mkt-badge {mkt_cls}">{html.escape(mkt)}</span></td>
                <td><a href="{naver_url}" target="_blank" rel="noopener">{html.escape(str(r['기업명']))}</a> {badge}</td>
                <td style="text-align:right;" data-val="{safe_data_val(r.get('시가총액_억'), -1.0)}">{fmt_marcap(r.get('시가총액_억'))}</td>
                <td style="text-align:right;" data-val="{safe_data_val(r.get('종가'), -1.0)}">{fmt_num(r.get('종가'))}</td>
                <td style="text-align:right;font-weight:700;color:{pct_color(r.get('1D%'))}" data-val="{safe_data_val(r.get('1D%'))}">{fmt_pct(r.get('1D%'))}</td>
                <td style="text-align:right;color:{pct_color(r.get('1W%'))}" data-val="{safe_data_val(r.get('1W%'))}">{fmt_pct(r.get('1W%'))}</td>
                <td style="text-align:right;color:{pct_color(r.get('1M%'))}" data-val="{safe_data_val(r.get('1M%'))}">{fmt_pct(r.get('1M%'))}</td>
                <td style="text-align:right;color:{pct_color(r.get('3M%'))}" data-val="{safe_data_val(r.get('3M%'))}">{fmt_pct(r.get('3M%'))}</td>
                <td style="text-align:right;color:{pct_color(r.get('6M%'))}" data-val="{safe_data_val(r.get('6M%'))}">{fmt_pct(r.get('6M%'))}</td>
                <td style="text-align:right;font-weight:600;color:{pct_color(f_eok)}" title="{html.escape(f_tip)}" data-val="{safe_data_val(f_eok)}">{fmt_flow_eok(f_eok)}</td>
                <td style="text-align:right;font-weight:600;color:{pct_color(o_eok)}" title="{html.escape(o_tip)}" data-val="{safe_data_val(o_eok)}">{fmt_flow_eok(o_eok)}</td>
                <td style="text-align:right;color:{pct_color(r.get('MA20이격%'))}" data-val="{safe_data_val(r.get('MA20이격%'))}">{fmt_pct(r.get('MA20이격%'))}</td>
                <td style="text-align:right;color:{pct_color(r.get('52주고점대비%'))}" data-val="{safe_data_val(r.get('52주고점대비%'))}">{fmt_pct(r.get('52주고점대비%'))}</td>
                <td style="text-align:right;" data-val="{safe_data_val(r.get('거래량배수'), -1.0)}">{fmt_vol(r.get('거래량배수'))}</td>
            </tr>"""
        )

    indices_html_block = render_indices_table_html(indices_list, for_email=False)
    leading_html_block = render_leading_block_html(summary, for_email=False)
    gc_html_block = render_golden_cross_block_html(summary["golden_crosses"], for_email=False)
    summary_html_block = render_summary_tables_html(summary, for_email=False)
    kospi_cnt = int((df["시장구분"] == "KOSPI").sum())
    kosdaq_cnt = int((df["시장구분"] == "KOSDAQ").sum())
    payload_json = json.dumps(plotly_payloads, ensure_ascii=False)

    return f"""<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>한국 주식 업종별 일일 리포트 ({market_date})</title>
<script src="https://cdn.plot.ly/plotly-2.32.0.min.js"></script>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Malgun Gothic", sans-serif; margin: 0; background: #f3f6fa; color: #1f2937; }}
  .container {{ max-width: 1420px; margin: 0 auto; padding: 20px; }}
  .header {{ background: #1b365d; color: #fff; padding: 24px; border-radius: 12px; margin-bottom: 20px; }}
  .header h1 {{ margin: 0 0 8px 0; font-size: 22px; }}
  .header p {{ margin: 0; font-size: 13px; color: #cbd5e1; }}
  .site-bar {{ margin-top: 10px; font-size: 13px; color: #e2e8f0; }}
  .site-bar a {{ color: #93c5fd; font-weight: 600; text-decoration: underline; }}
  .card {{ background: #fff; border-radius: 12px; padding: 18px; margin-bottom: 20px; box-shadow: 0 2px 8px rgba(0,0,0,0.05); overflow-x: auto; }}
  h2 {{ margin: 0 0 14px 0; font-size: 17px; color: #1b365d; border-left: 4px solid #1b365d; padding-left: 10px; }}
  .sub-note {{ font-size: 12px; color: #64748b; margin: -8px 0 14px 14px; }}
  .summary-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(460px, 1fr)); gap: 18px; }}
  .summary-box {{ background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 10px; padding: 14px; overflow-x: auto; }}
  .chart-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(560px, 1fr)); gap: 18px; margin-top: 16px; }}
  .chart-panel {{ background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 10px; padding: 14px; }}
  .chart-header {{ display: flex; justify-content: space-between; align-items: center; margin-bottom: 8px; flex-wrap: wrap; gap: 8px; }}
  .chart-title {{ font-size: 15px; font-weight: 700; color: #1b365d; }}
  .bump-toolbar {{ display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-bottom: 10px; padding: 8px 10px; background: #ffffff; border: 1px solid #e2e8f0; border-radius: 8px; }}
  .bump-date-range {{ display: inline-flex; align-items: center; gap: 4px; font-size: 12px; color: #475569; }}
  .bump-date-range input[type="date"] {{ padding: 4px 6px; border: 1px solid #cbd5e1; border-radius: 6px; font-size: 12px; }}
  .btn-sm {{ border: 1px solid #cbd5e1; background: #fff; color: #334155; padding: 5px 10px; border-radius: 6px; font-size: 12px; font-weight: 600; cursor: pointer; }}
  .btn-sm:hover:not(:disabled) {{ background: #e8eef5; color: #1b365d; }}
  .btn-sm:disabled {{ opacity: 0.4; cursor: not-allowed; }}
  .btn-sm.primary {{ background: #1b365d; color: #fff; border-color: #1b365d; }}
  .bump-info {{ font-size: 12px; color: #475569; font-weight: 600; margin-left: auto; }}
  .controls {{ display: flex; flex-wrap: wrap; gap: 10px; margin-bottom: 14px; align-items: center; }}
  .mkt-tabs {{ display: inline-flex; border: 1px solid #cbd5e1; border-radius: 8px; overflow: hidden; }}
  .mkt-btn {{ border: none; background: #fff; color: #334155; padding: 6px 11px; font-size: 12px; font-weight: 600; cursor: pointer; }}
  .mkt-btn + .mkt-btn {{ border-left: 1px solid #cbd5e1; }}
  .mkt-btn.active {{ background: #1b365d; color: #fff; }}
  select, input[type="text"] {{ padding: 8px 12px; border: 1px solid #d1d5db; border-radius: 8px; font-size: 14px; }}
  .select-sm {{ padding: 5px 8px; border: 1px solid #cbd5e1; border-radius: 6px; font-size: 12px; background: #fff; }}
  label {{ font-size: 14px; cursor: pointer; display: flex; align-items: center; gap: 6px; }}
  .count-info {{ margin-left: auto; font-size: 13px; color: #64748b; font-weight: 600; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 13px; white-space: nowrap; }}
  th {{ background: #e8eef5; color: #1b365d; padding: 10px 8px; border-bottom: 2px solid #cbd5e1; text-align: center; cursor: pointer; user-select: none; }}
  th:hover {{ background: #dce6f2; }}
  td {{ padding: 9px 8px; border-bottom: 1px solid #e5e7eb; }}
  tr.leader-row {{ background: #fef9e7; }}
  tr:hover {{ background: #f1f5f9; }}
  a {{ color: #1d4ed8; text-decoration: none; font-weight: 600; }}
  a:hover {{ text-decoration: underline; }}
  .badge {{ background: #f59e0b; color: #fff; font-size: 11px; padding: 2px 6px; border-radius: 4px; margin-left: 4px; }}
  .mkt-badge {{ display: inline-block; font-size: 11px; font-weight: 700; padding: 2px 6px; border-radius: 4px; }}
  .mkt-kospi {{ background: #dbeafe; color: #1d4ed8; }}
  .mkt-kosdaq {{ background: #dcfce7; color: #15803d; }}
  .mkt-etc {{ background: #e5e7eb; color: #4b5563; }}
  .nav-link {{ display: inline-block; margin-top: 10px; color: #93c5fd; font-size: 13px; }}
  .sector-link-btn {{ background: none; border: none; padding: 0; font: inherit; color: #1d4ed8; cursor: pointer; text-align: left; text-decoration: underline; text-underline-offset: 2px; }}
  .sector-link-btn:hover {{ color: #1e3a8a; }}
  .guide-details {{ margin-top: 10px; background: #ffffff; border: 1px solid #cbd5e1; border-radius: 8px; padding: 10px 14px; font-size: 12.5px; line-height: 1.6; color: #334155; }}
  .guide-details summary {{ cursor: pointer; font-weight: 700; color: #1b365d; font-size: 13px; list-style: none; display: flex; align-items: center; justify-content: space-between; }}
  .guide-details summary::-webkit-details-marker {{ display: none; }}
  .guide-details summary::after {{ content: "펼치기 ▾"; font-size: 11px; color: #64748b; font-weight: 600; }}
  .guide-details[open] summary::after {{ content: "접기 ▴"; }}
  .guide-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 10px; margin-top: 10px; }}
  .guide-item {{ background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 6px; padding: 9px 11px; }}
  .guide-item h4 {{ margin: 0 0 4px 0; font-size: 12.5px; color: #1b365d; }}
  .guide-item ul {{ margin: 4px 0 0 0; padding-left: 16px; }}
  .guide-item li {{ margin-bottom: 3px; }}
  .modal-backdrop {{ display: none; position: fixed; inset: 0; background: rgba(15, 23, 42, 0.58); z-index: 9999; align-items: center; justify-content: center; padding: 18px; }}
  .modal-backdrop.open {{ display: flex; }}
  .modal-box {{ background: #ffffff; border-radius: 12px; width: 100%; max-width: 1320px; max-height: 86vh; display: flex; flex-direction: column; box-shadow: 0 20px 50px rgba(0,0,0,0.25); overflow: hidden; }}
  .modal-header {{ background: #1b365d; color: #ffffff; padding: 14px 18px; display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; }}
  .modal-title-wrap h3 {{ margin: 0; font-size: 17px; }}
  .modal-meta {{ font-size: 12px; color: #cbd5e1; margin-top: 4px; }}
  .modal-close {{ background: rgba(255,255,255,0.15); border: none; color: #ffffff; width: 32px; height: 32px; border-radius: 8px; font-size: 18px; cursor: pointer; display: inline-flex; align-items: center; justify-content: center; }}
  .modal-close:hover {{ background: rgba(255,255,255,0.28); }}
  .modal-body {{ padding: 16px; overflow: auto; }}
</style>
</head>
<body>
<div class="container">
  <div class="header">
    <h1>한국 주식 업종별·대장주 일일 시황 리포트</h1>
    <p>종가 기준일: {market_date} | 생성 시각: {RUN_TIME_STR} | 분석 종목(중복 제외): {summary['unique_count']}개</p>
    <div class="site-bar">리포트 아카이브 사이트: <a href="{SITE_BASE_URL}" target="_blank" rel="noopener">{SITE_BASE_URL}</a></div>
    <a class="nav-link" href="{SITE_BASE_URL}">← 전체 날짜별 리포트 목록 보기</a>
  </div>

  <div class="card">
    <h2>1. 주요 증시 지수 현황 (국내 당일 / 미국 전일 종가)</h2>
    {indices_html_block}
  </div>

  <div class="card">
    <h2>2. 오늘의 주도 업종 · 골든크로스 & 시황 핵심 요약</h2>
    <div class="sub-note">주도 순위 = 시총가중 수익률(1D·1W·1M) + 거래대금 유입 배수 | 골든크로스 = 최근 5거래일 내 상향 돌파(현재 유지 중) | <strong>업종명 클릭 시 소속 종목 상세 팝업 표시</strong></div>
    {leading_html_block}
    {gc_html_block}
    {summary_html_block}
  </div>

  <div class="card">
    <h2>3. 시장 그래픽 대시보드 (시총 히트맵 · 주도 업종 순위 추이)</h2>
    <div class="chart-panel">
      <div class="chart-header">
        <span class="chart-title">① 업종·종목 시가총액 히트맵 (크기: 시가총액 / 색상: 등락률)</span>
        <div class="mkt-tabs" id="tmTabs">
          <button type="button" class="mkt-btn active" onclick="updateTreemap('1d', this)">1D 기준</button>
          <button type="button" class="mkt-btn" onclick="updateTreemap('1w', this)">1W 기준</button>
          <button type="button" class="mkt-btn" onclick="updateTreemap('1m', this)">1M 기준</button>
        </div>
      </div>
      <div id="treemapChart" style="width:100%;height:500px;"></div>
    </div>

    <div class="chart-panel" style="margin-top:16px;">
      <div class="chart-header">
        <span class="chart-title">② 주도 업종 순위 추이</span>
        <span class="bump-info" id="bumpRangeInfo"></span>
      </div>
      <div class="bump-toolbar">
        <div class="mkt-tabs" id="bumpPresetTabs">
          <button type="button" class="mkt-btn" onclick="setBumpPreset(5, this)">1주</button>
          <button type="button" class="mkt-btn active" onclick="setBumpPreset(10, this)">2주(10일)</button>
          <button type="button" class="mkt-btn" onclick="setBumpPreset(22, this)">1개월</button>
          <button type="button" class="mkt-btn" onclick="setBumpPreset(65, this)">3개월</button>
          <button type="button" class="mkt-btn" onclick="setBumpPreset(0, this)">전체</button>
        </div>
        <button type="button" class="btn-sm" id="bumpPrevBtn" onclick="shiftBumpWindow(-1)">◀ 이전</button>
        <button type="button" class="btn-sm" id="bumpNextBtn" onclick="shiftBumpWindow(1)">다음 ▶</button>
        <select id="bumpSectorMode" class="select-sm" onchange="renderBumpCurrent()">
          <option value="end_top10">선택기간 종료일 TOP 10</option>
          <option value="latest_top10">최신일 TOP 10 고정</option>
        </select>
        <div class="bump-date-range">
          <input type="date" id="bumpStartDate">
          <span>~</span>
          <input type="date" id="bumpEndDate">
          <button type="button" class="btn-sm primary" onclick="applyBumpCustomRange()">적용</button>
        </div>
      </div>
      <div id="bumpChart" style="width:100%;height:420px;"></div>
    </div>
  </div>

  <div class="card">
    <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px;margin-bottom:10px;">
      <h2 style="margin:0;">4. 전체 업종별 주도력·시총·관심도 분석 (헤더 클릭 시 정렬)</h2>
      <div class="mkt-tabs" id="sectorWeightTabs">
        <button type="button" class="mkt-btn active" onclick="setSectorTableMode('w', this)">시총가중 (대형자금 기준)</button>
        <button type="button" class="mkt-btn" onclick="setSectorTableMode('eq', this)">산술평균 (종목 동일가중)</button>
      </div>
    </div>
    <div class="sub-note" id="sectorModeNote" style="margin-top:0;">현재 보기: <strong>시총가중</strong> — 대형주·실제 자금 유입 반영 (산술평균 전환 시 중소형주 포함 업종 체감 수익률 확인 가능)</div>

    <table id="sectorTableW">
      <thead>
        <tr>
          <th onclick="sortTableById('sectorTableW', 0, false)">순위 ⇅</th>
          <th onclick="sortTableById('sectorTableW', 1, false)">전일비 ⇅</th>
          <th onclick="sortTableById('sectorTableW', 2, false)">주간비 ⇅</th>
          <th onclick="sortTableById('sectorTableW', 3, true)">업종 / 국면 ⇅</th>
          <th onclick="sortTableById('sectorTableW', 4, true)">대장주 ⇅</th>
          <th onclick="sortTableById('sectorTableW', 5, false)">합산시총 ⇅</th>
          <th onclick="sortTableById('sectorTableW', 6, false)">시총증감(1D) ⇅</th>
          <th onclick="sortTableById('sectorTableW', 7, false)">가중 1D ⇅</th>
          <th onclick="sortTableById('sectorTableW', 8, false)">가중 1W ⇅</th>
          <th onclick="sortTableById('sectorTableW', 9, false)">가중 1M ⇅</th>
          <th onclick="sortTableById('sectorTableW', 10, false)">가중 3M ⇅</th>
          <th onclick="sortTableById('sectorTableW', 11, false)">가중 6M ⇅</th>
          <th onclick="sortTableById('sectorTableW', 12, false)">RS(1M) ⇅</th>
          <th onclick="sortTableById('sectorTableW', 13, false)">거래대금비중 ⇅</th>
          <th onclick="sortTableById('sectorTableW', 14, false)">유입배수 ⇅</th>
          <th onclick="sortTableById('sectorTableW', 15, false)">상승확산 ⇅</th>
        </tr>
      </thead>
      <tbody>
        {"".join(sector_rows_w)}
      </tbody>
    </table>

    <table id="sectorTableEq" style="display:none;">
      <thead>
        <tr>
          <th onclick="sortTableById('sectorTableEq', 0, false)">산술순위 ⇅</th>
          <th onclick="sortTableById('sectorTableEq', 1, false)">전일비 ⇅</th>
          <th onclick="sortTableById('sectorTableEq', 2, false)">주간비 ⇅</th>
          <th onclick="sortTableById('sectorTableEq', 3, true)">업종 / 국면 ⇅</th>
          <th onclick="sortTableById('sectorTableEq', 4, true)">대장주 ⇅</th>
          <th onclick="sortTableById('sectorTableEq', 5, false)">합산시총 ⇅</th>
          <th onclick="sortTableById('sectorTableEq', 6, false)">시총증감(1D) ⇅</th>
          <th onclick="sortTableById('sectorTableEq', 7, false)">평균 1D ⇅</th>
          <th onclick="sortTableById('sectorTableEq', 8, false)">평균 1W ⇅</th>
          <th onclick="sortTableById('sectorTableEq', 9, false)">평균 1M ⇅</th>
          <th onclick="sortTableById('sectorTableEq', 10, false)">평균 3M ⇅</th>
          <th onclick="sortTableById('sectorTableEq', 11, false)">평균 6M ⇅</th>
          <th onclick="sortTableById('sectorTableEq', 12, false)">평균RS(1M) ⇅</th>
          <th onclick="sortTableById('sectorTableEq', 13, false)">거래대금비중 ⇅</th>
          <th onclick="sortTableById('sectorTableEq', 14, false)">유입배수 ⇅</th>
          <th onclick="sortTableById('sectorTableEq', 15, false)">상승확산 ⇅</th>
        </tr>
      </thead>
      <tbody>
        {"".join(sector_rows_eq)}
      </tbody>
    </table>
    <details class="guide-details" open>
      <summary>📘 업종 국면 해설 &amp; 표 지표 기반 실전 투자 가이드</summary>
      <div class="guide-grid">
        <div class="guide-item">
          <h4>1. 4가지 국면 판별 기준 (가중 1M · 1W)</h4>
          <ul>
            <li><span style="display:inline-block;font-size:11px;font-weight:700;padding:1px 5px;border-radius:4px;background:#fee2e2;color:#b91c1c;">주도강세</span> <strong>1M ≥ 0% &amp; 1W ≥ 0%</strong>: 중기 상승 추세와 단기 탄력이 모두 살아있는 시장 주도 구간</li>
            <li><span style="display:inline-block;font-size:11px;font-weight:700;padding:1px 5px;border-radius:4px;background:#fef3c7;color:#b45309;">순환매초기</span> <strong>1M &lt; 0% &amp; 1W ≥ 0%</strong>: 중기 소외 후 최근 1주일간 자금이 유입되며 반등이 시작되는 전환 구간</li>
            <li><span style="display:inline-block;font-size:11px;font-weight:700;padding:1px 5px;border-radius:4px;background:#e0e7ff;color:#3730a3;">눌림목</span> <strong>1M ≥ 0% &amp; 1W &lt; 0%</strong>: 중기 강세 추세는 유지되나 단기 차익실현·숨고르기가 진행 중인 구간</li>
            <li><span style="display:inline-block;font-size:11px;font-weight:700;padding:1px 5px;border-radius:4px;background:#f1f5f9;color:#475569;">약세소외</span> <strong>1M &lt; 0% &amp; 1W &lt; 0%</strong>: 중·단기 추세가 모두 약세권으로 시장 관심에서 벗어난 구간</li>
          </ul>
        </div>
        <div class="guide-item">
          <h4>2. 국면별 실전 투자 가이드</h4>
          <ul>
            <li><strong style="color:#b91c1c;">주도강세</strong>: <strong>RS(1M) &gt; 0% + 상승확산 60%+</strong>면 건강한 주도주 → 업종 클릭 후 <strong>대장주·외인/기관 동반 순매수</strong> 종목 중심 대응 (유입배수 2.5x+ 과열·확산 둔화 시 분할 익절)</li>
            <li><strong style="color:#3730a3;">눌림목</strong>: <strong>유입배수 1.0x 이하</strong>(거래 감소 조정) + <strong>RS(1M) 플러스</strong> 유지 시 재진입 기회 → 업종 팝업에서 <strong>MA20 이격 0~5% + 수급 방어 종목</strong> 선별 (대량 거래 하락은 이탈 주의)</li>
            <li><strong style="color:#b45309;">순환매초기</strong>: <strong>전일비/주간비 ▲5+</strong> 급등과 <strong>유입배수 1.3x+ · 상승확산 50%+</strong>가 동시 출현하면 자금 이동 신호 → <strong>5-20일 골든크로스</strong> 종목 위주 탐색 매수</li>
            <li><strong style="color:#475569;">약세소외</strong>: <strong>RS(1M) &lt; 0% · 상승확산 30% 미만</strong> 지속 시 신규 진입 보류, 반등 시 주도·순환매 업종으로 교체 검토</li>
          </ul>
        </div>
        <div class="guide-item">
          <h4>3. 표 핵심 보조 지표 활용법</h4>
          <ul>
            <li><strong>RS(1M)</strong>: 업종 1M 수익률 − 코스피 1M 수익률. <strong>플러스(+)</strong>일수록 지수를 이기는 강한 업종</li>
            <li><strong>유입배수</strong>: 최근 20일 평균 거래대금 대비 당일 배수. <strong>1.3x 이상</strong>이면 시장 관심 집중</li>
            <li><strong>상승확산</strong>: 업종 내 상승 종목 비율. <strong>60% 이상</strong>이면 대장주 단독 상승이 아닌 업종 전반 동반 강세</li>
            <li><strong>시총증감(1D)</strong>: 업종 전체 시가총액 순증감. 실제 대형 자금의 유입·이탈 규모 확인</li>
          </ul>
        </div>
      </div>
    </details>
  </div>

  <div class="card">
    <h2>5. 전체 업종·종목 상세 데이터 (헤더 클릭 시 정렬 · 외국인/기관은 당일 순매수 추정액 억원)</h2>
    <div class="sub-note">외국인·기관 수급 수치에 마우스를 올리면 당일 순매수 주수 및 최근 5거래일 누적 추정액(억원)을 확인할 수 있습니다.</div>
    <div class="controls">
      <div class="mkt-tabs" id="marketTabs">
        <button type="button" class="mkt-btn active" onclick="setMarketFilter('ALL', this)">전체 ({len(df)})</button>
        <button type="button" class="mkt-btn" onclick="setMarketFilter('KOSPI', this)">KOSPI ({kospi_cnt})</button>
        <button type="button" class="mkt-btn" onclick="setMarketFilter('KOSDAQ', this)">KOSDAQ ({kosdaq_cnt})</button>
      </div>
      <select id="sectorFilter" onchange="filterTable()">
        <option value="">전체 업종 보기</option>
        {sector_options}
      </select>
      <input type="text" id="searchInput" placeholder="종목명 검색..." onkeyup="filterTable()">
      <label><input type="checkbox" id="leaderOnly" onchange="filterTable()"> 대장주만 보기</label>
      <span class="count-info" id="visibleCount">표시: {len(df)}개</span>
    </div>
    <table id="stockTable">
      <thead>
        <tr>
          <th>업종</th>
          <th>시장</th>
          <th>기업명</th>
          <th onclick="sortTableById('stockTable', 3, false)">시가총액 ⇅</th>
          <th onclick="sortTableById('stockTable', 4, false)">종가 ⇅</th>
          <th onclick="sortTableById('stockTable', 5, false)">1D ⇅</th>
          <th onclick="sortTableById('stockTable', 6, false)">1W ⇅</th>
          <th onclick="sortTableById('stockTable', 7, false)">1M ⇅</th>
          <th onclick="sortTableById('stockTable', 8, false)">3M ⇅</th>
          <th onclick="sortTableById('stockTable', 9, false)">6M ⇅</th>
          <th onclick="sortTableById('stockTable', 10, false)">외국인(억) ⇅</th>
          <th onclick="sortTableById('stockTable', 11, false)">기관(억) ⇅</th>
          <th onclick="sortTableById('stockTable', 12, false)">MA20이격 ⇅</th>
          <th onclick="sortTableById('stockTable', 13, false)">52주고점 ⇅</th>
          <th onclick="sortTableById('stockTable', 14, false)">거래량배수 ⇅</th>
        </tr>
      </thead>
      <tbody>
        {"".join(stock_rows)}
      </tbody>
    </table>
  </div>
</div>

<!-- 업종 소속 종목 상세 팝업 (Modal) -->
<div id="sectorModal" class="modal-backdrop" onclick="if(event.target===this) closeSectorModal()">
  <div class="modal-box" role="dialog" aria-modal="true" aria-labelledby="modalSectorTitle">
    <div class="modal-header">
      <div class="modal-title-wrap">
        <h3 id="modalSectorTitle">업종 상세 종목</h3>
        <div class="modal-meta" id="modalSectorMeta"></div>
      </div>
      <button type="button" class="modal-close" onclick="closeSectorModal()" aria-label="닫기">✕</button>
    </div>
    <div class="modal-body">
      <table id="modalStockTable">
        <thead>
          <tr>
            <th>업종</th>
            <th>시장</th>
            <th>기업명</th>
            <th onclick="sortTableById('modalStockTable', 3, false)">시가총액 ⇅</th>
            <th onclick="sortTableById('modalStockTable', 4, false)">종가 ⇅</th>
            <th onclick="sortTableById('modalStockTable', 5, false)">1D ⇅</th>
            <th onclick="sortTableById('modalStockTable', 6, false)">1W ⇅</th>
            <th onclick="sortTableById('modalStockTable', 7, false)">1M ⇅</th>
            <th onclick="sortTableById('modalStockTable', 8, false)">3M ⇅</th>
            <th onclick="sortTableById('modalStockTable', 9, false)">6M ⇅</th>
            <th onclick="sortTableById('modalStockTable', 10, false)">외국인(억) ⇅</th>
            <th onclick="sortTableById('modalStockTable', 11, false)">기관(억) ⇅</th>
            <th onclick="sortTableById('modalStockTable', 12, false)">MA20이격 ⇅</th>
            <th onclick="sortTableById('modalStockTable', 13, false)">52주고점 ⇅</th>
            <th onclick="sortTableById('modalStockTable', 14, false)">거래량배수 ⇅</th>
          </tr>
        </thead>
        <tbody></tbody>
      </table>
    </div>
  </div>
</div>

<script>
const CHART_DATA = {payload_json};

function renderTreemap(mode) {{
  const tm = CHART_DATA.treemap;
  const colorArr = mode === "1w" ? tm.c_1w : (mode === "1m" ? tm.c_1m : tm.c_1d);
  const textArr = mode === "1w" ? tm.t_1w : (mode === "1m" ? tm.t_1m : tm.t_1d);
  const cRange = mode === "1m" ? 20 : (mode === "1w" ? 10 : 5);
  const trace = {{
    type: "treemap",
    ids: tm.ids,
    labels: tm.labels,
    parents: tm.parents,
    values: tm.values,
    text: textArr,
    textinfo: "label+text",
    hovertemplate: "<b>%{{label}}</b><br>%{{text}}<extra></extra>",
    marker: {{
      colors: colorArr,
      colorscale: [[0, "#1d4ed8"], [0.5, "#f1f5f9"], [1, "#dc2626"]],
      cmid: 0,
      cmin: -cRange,
      cmax: cRange,
      line: {{ width: 1, color: "#ffffff" }}
    }}
  }};
  Plotly.react("treemapChart", [trace], {{
    margin: {{ t: 10, l: 6, r: 6, b: 6 }}
  }}, {{ responsive: true, displayModeBar: false }});
}}

function updateTreemap(mode, btn) {{
  document.querySelectorAll("#tmTabs .mkt-btn").forEach(b => b.classList.remove("active"));
  btn.classList.add("active");
  renderTreemap(mode);
}}

// ② 주도 업종 순위 추이 (기간 프리셋 · 이전/다음 이동 · 직접 기간 지정 + 최근 일자 X축 보장)
const BUMP_ALL_DATES = CHART_DATA.bump.dates || [];
let bumpStartIdx = Math.max(0, BUMP_ALL_DATES.length - 10);
let bumpEndIdx = Math.max(0, BUMP_ALL_DATES.length - 1);
let bumpWindowSize = 10;

function initBumpControls() {{
  if (BUMP_ALL_DATES.length === 0) return;
  const minD = BUMP_ALL_DATES[0];
  const maxD = BUMP_ALL_DATES[BUMP_ALL_DATES.length - 1];
  const sEl = document.getElementById("bumpStartDate");
  const eEl = document.getElementById("bumpEndDate");
  sEl.min = minD; sEl.max = maxD;
  eEl.min = minD; eEl.max = maxD;
  renderBumpCurrent();
}}

function setBumpPreset(days, btn) {{
  document.querySelectorAll("#bumpPresetTabs .mkt-btn").forEach(b => b.classList.remove("active"));
  if (btn) btn.classList.add("active");
  const total = BUMP_ALL_DATES.length;
  if (total === 0) return;
  bumpEndIdx = total - 1;
  if (days <= 0 || days >= total) {{
    bumpStartIdx = 0;
    bumpWindowSize = total;
  }} else {{
    bumpWindowSize = days;
    bumpStartIdx = Math.max(0, total - days);
  }}
  renderBumpCurrent();
}}

function shiftBumpWindow(dir) {{
  const total = BUMP_ALL_DATES.length;
  if (total === 0) return;
  const span = bumpEndIdx - bumpStartIdx + 1;
  const step = Math.max(1, span);
  let newEnd = bumpEndIdx + dir * step;
  let newStart = newEnd - span + 1;
  if (newStart < 0) {{
    newStart = 0;
    newEnd = Math.min(total - 1, span - 1);
  }}
  if (newEnd >= total) {{
    newEnd = total - 1;
    newStart = Math.max(0, total - span);
  }}
  bumpStartIdx = newStart;
  bumpEndIdx = newEnd;
  renderBumpCurrent();
}}

function applyBumpCustomRange() {{
  const total = BUMP_ALL_DATES.length;
  if (total === 0) return;
  const sVal = document.getElementById("bumpStartDate").value;
  const eVal = document.getElementById("bumpEndDate").value;
  if (!sVal || !eVal || sVal > eVal) {{
    alert("시작일이 종료일보다 앞서야 합니다.");
    return;
  }}
  let sIdx = BUMP_ALL_DATES.findIndex(d => d >= sVal);
  if (sIdx === -1) sIdx = total - 1;
  let eIdx = total - 1;
  for (let i = total - 1; i >= 0; i--) {{
    if (BUMP_ALL_DATES[i] <= eVal) {{
      eIdx = i;
      break;
    }}
  }}
  if (eIdx < sIdx) eIdx = sIdx;
  bumpStartIdx = sIdx;
  bumpEndIdx = eIdx;
  bumpWindowSize = eIdx - sIdx + 1;
  document.querySelectorAll("#bumpPresetTabs .mkt-btn").forEach(b => b.classList.remove("active"));
  renderBumpCurrent();
}}

function renderBumpCurrent() {{
  const total = BUMP_ALL_DATES.length;
  if (total === 0) return;
  const sliceDates = BUMP_ALL_DATES.slice(bumpStartIdx, bumpEndIdx + 1);
  const xLabels = sliceDates.map(d => d.slice(5)); // MM-DD (문자열 카테고리)

  // 시작/종료 날짜 입력창 및 버튼 상태 동기화
  document.getElementById("bumpStartDate").value = sliceDates[0];
  document.getElementById("bumpEndDate").value = sliceDates[sliceDates.length - 1];
  document.getElementById("bumpRangeInfo").innerText =
    sliceDates[0] + " ~ " + sliceDates[sliceDates.length - 1] + " (" + sliceDates.length + "거래일)";
  document.getElementById("bumpPrevBtn").disabled = (bumpStartIdx <= 0);
  document.getElementById("bumpNextBtn").disabled = (bumpEndIdx >= total - 1);

  // 표시 대상 TOP 10 업종 선정
  const mode = document.getElementById("bumpSectorMode").value;
  let targetSectors = CHART_DATA.bump.latest_top10 || [];
  if (mode === "end_top10") {{
    const scored = (CHART_DATA.bump.sectors || []).map(sec => {{
      const arr = CHART_DATA.bump.ranks[sec] || [];
      const rk = arr[bumpEndIdx];
      return {{ sec, rk: (rk == null ? 999 : rk) }};
    }});
    scored.sort((a, b) => a.rk - b.rk);
    targetSectors = scored.slice(0, 10).map(o => o.sec);
  }}

  const showMarkers = sliceDates.length <= 25;
  const traces = targetSectors.map(sec => {{
    const fullArr = CHART_DATA.bump.ranks[sec] || [];
    const ySlice = fullArr.slice(bumpStartIdx, bumpEndIdx + 1);
    return {{
      type: "scatter",
      mode: showMarkers ? "lines+markers" : "lines",
      name: sec,
      x: xLabels,
      y: ySlice,
      customdata: sliceDates,
      line: {{ width: 2.3, shape: "spline" }},
      marker: {{ size: 6 }},
      hovertemplate: "<b>" + sec + "</b><br>%{{customdata}}: %{{y}}위<extra></extra>"
    }};
  }});

  // X축 눈금 계산: 15거래일 이하는 모든 날짜 표시, 초과는 시작일과 마지막(최근) 일자를 반드시 포함
  let tickVals = xLabels;
  if (xLabels.length > 15) {{
    const step = Math.ceil((xLabels.length - 1) / 9);
    const idxs = new Set([0, xLabels.length - 1]);
    for (let i = 0; i < xLabels.length; i += step) {{
      if (xLabels.length - 1 - i >= Math.ceil(step / 2)) idxs.add(i);
    }}
    tickVals = Array.from(idxs).sort((a, b) => a - b).map(i => xLabels[i]);
  }}

  Plotly.react("bumpChart", traces, {{
    margin: {{ t: 18, l: 45, r: 28, b: 48 }},
    yaxis: {{ title: "주도 순위", autorange: "reversed", dtick: 2 }},
    xaxis: {{
      title: "거래일",
      type: "category",
      categoryorder: "array",
      categoryarray: xLabels,
      tickmode: "array",
      tickvals: tickVals,
      ticktext: tickVals,
      tickangle: xLabels.length > 10 ? -30 : 0,
      range: [-0.35, xLabels.length - 0.5]
    }},
    legend: {{ orientation: "h", y: -0.28, font: {{ size: 11 }} }}
  }}, {{ responsive: true, displayModeBar: false }});
}}

renderTreemap("1d");
initBumpControls();

function setSummarySectorMode(mode) {{
  const isEq = (mode === "eq");
  document.getElementById("topSecBodyW").style.display = isEq ? "none" : "";
  document.getElementById("topSecBodyEq").style.display = isEq ? "" : "none";
  document.getElementById("botSecBodyW").style.display = isEq ? "none" : "";
  document.getElementById("botSecBodyEq").style.display = isEq ? "" : "none";
  document.getElementById("topSecTitle").innerText = isEq ? "▲ 강세 업종 TOP 7 (산술평균 1D)" : "▲ 강세 업종 TOP 7 (시총가중 1D)";
  document.getElementById("botSecTitle").innerText = isEq ? "▼ 약세 업종 TOP 7 (산술평균 1D)" : "▼ 약세 업종 TOP 7 (시총가중 1D)";
  document.querySelectorAll(".sum-col-1d").forEach(el => el.innerText = isEq ? "평균 1D" : "가중 1D");
  document.querySelectorAll(".sum-col-1w").forEach(el => el.innerText = isEq ? "평균 1W" : "가중 1W");
  document.querySelectorAll(".sum-sec-tabs .mkt-btn").forEach(b => {{
    b.classList.toggle("active", b.dataset.mode === mode);
  }});
}}

function setSectorTableMode(mode, btn) {{
  const isEq = (mode === "eq");
  document.querySelectorAll("#sectorWeightTabs .mkt-btn").forEach(b => b.classList.remove("active"));
  if (btn) btn.classList.add("active");
  document.getElementById("sectorTableW").style.display = isEq ? "none" : "";
  document.getElementById("sectorTableEq").style.display = isEq ? "" : "none";
  document.getElementById("sectorModeNote").innerHTML = isEq
    ? "현재 보기: <strong>산술평균 (종목 동일가중)</strong> — 업종 내 중소형주까지 동일 비중으로 반영한 체감 수익률"
    : "현재 보기: <strong>시총가중</strong> — 대형주·실제 자금 유입 반영 (산술평균 전환 시 중소형주 포함 업종 체감 수익률 확인 가능)";
}}

let currentMarket = "ALL";

function setMarketFilter(mkt, btn) {{
  currentMarket = mkt;
  document.querySelectorAll("#marketTabs .mkt-btn").forEach(b => b.classList.remove("active"));
  btn.classList.add("active");
  filterTable();
}}

function filterTable() {{
  const sec = document.getElementById("sectorFilter").value;
  const q = document.getElementById("searchInput").value.toLowerCase();
  const leaderOnly = document.getElementById("leaderOnly").checked;
  const rows = document.querySelectorAll("#stockTable tbody tr");
  let visible = 0;
  rows.forEach(tr => {{
    const matchMkt = currentMarket === "ALL" || tr.dataset.market === currentMarket;
    const matchSec = !sec || tr.dataset.sector === sec;
    const matchLeader = !leaderOnly || tr.dataset.leader === "1";
    const matchQ = !q || tr.innerText.toLowerCase().includes(q);
    const show = matchMkt && matchSec && matchLeader && matchQ;
    tr.style.display = show ? "" : "none";
    if (show) visible += 1;
  }});
  document.getElementById("visibleCount").innerText = "표시: " + visible + "개";
}}

let sortState = {{}};
function sortTableById(tableId, colIdx, isText) {{
  const key = tableId + "_" + colIdx;
  sortState[key] = !sortState[key];
  const asc = sortState[key];
  const tbody = document.querySelector("#" + tableId + " tbody");
  const rows = Array.from(tbody.querySelectorAll("tr"));
  rows.sort((a, b) => {{
    if (isText) {{
      const sa = (a.children[colIdx].dataset.str || a.children[colIdx].innerText).trim();
      const sb = (b.children[colIdx].dataset.str || b.children[colIdx].innerText).trim();
      return asc ? sa.localeCompare(sb, "ko") : sb.localeCompare(sa, "ko");
    }}
    const va = parseFloat(a.children[colIdx].dataset.val ?? -999999);
    const vb = parseFloat(b.children[colIdx].dataset.val ?? -999999);
    return asc ? va - vb : vb - va;
  }});
  rows.forEach(r => tbody.appendChild(r));
}}

function openSectorModal(sectorName) {{
  const modal = document.getElementById("sectorModal");
  const titleEl = document.getElementById("modalSectorTitle");
  const metaEl = document.getElementById("modalSectorMeta");
  const modalTbody = document.querySelector("#modalStockTable tbody");
  modalTbody.innerHTML = "";

  const srcRows = document.querySelectorAll("#stockTable tbody tr");
  let matched = 0;
  srcRows.forEach(tr => {{
    if (tr.dataset.sector === sectorName) {{
      const clone = tr.cloneNode(true);
      clone.style.display = "";
      modalTbody.appendChild(clone);
      matched += 1;
    }}
  }});

  titleEl.innerText = sectorName + " — 소속 종목 상세 (" + matched + "개)";
  const sm = (CHART_DATA.sector_meta || {{}})[sectorName];
  if (sm) {{
    metaEl.innerText =
      "주도 " + sm.rank + "위 (" + sm.quad + ") | 합산시총 " + sm.marcap +
      " | 가중 1D " + sm.d1 + " | 가중 1W " + sm.w1 +
      " | 거래대금 유입 " + sm.tv_ratio + " | 상승확산 " + sm.breadth;
  }} else {{
    metaEl.innerText = "총 " + matched + "개 종목 (헤더 클릭 시 정렬 가능)";
  }}

  modal.classList.add("open");
  document.body.style.overflow = "hidden";
}}

function closeSectorModal() {{
  document.getElementById("sectorModal").classList.remove("open");
  document.body.style.overflow = "";
}}

document.addEventListener("keydown", function(e) {{
  if (e.key === "Escape") closeSectorModal();
}});
</script>
</body>
</html>"""


def update_archive_index(latest_date: str):
    """docs/index.html에 일일 / 주간 / 월간 리포트 목록을 통합 갱신"""
    daily_files = sorted(glob.glob("docs/reports/*.html"), reverse=True)
    weekly_files = sorted(glob.glob("docs/weekly/*.html"), reverse=True)
    monthly_files = sorted(glob.glob("docs/monthly/*.html"), reverse=True)

    def make_items(files, prefix, suffix_label):
        if not files:
            return "<li style='color:#94a3b8;'>아직 생성된 리포트가 없습니다.</li>"
        return "".join(
            f'<li><a href="{prefix}/{os.path.basename(f)}"><strong>{os.path.basename(f).replace(".html", "")}</strong> {suffix_label}</a></li>'
            for f in files[:60]
        )

    btns = [f'<a class="latest-btn" href="latest.html">최신 일일 리포트 ({latest_date})</a>']
    if os.path.exists("docs/weekly_latest.html"):
        btns.append('<a class="latest-btn weekly" href="weekly_latest.html">최신 주간 리포트</a>')
    if os.path.exists("docs/monthly_latest.html"):
        btns.append('<a class="latest-btn monthly" href="monthly_latest.html">최신 월간 리포트</a>')

    index_html = f"""<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>한국 주식 업종별 리포트 아카이브</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Malgun Gothic", sans-serif; max-width: 860px; margin: 36px auto; padding: 0 20px; background: #f8fafc; color: #1e293b; }}
  h1 {{ color: #1b365d; border-bottom: 3px solid #1b365d; padding-bottom: 12px; }}
  .btn-row {{ display: flex; flex-wrap: wrap; gap: 10px; margin: 14px 0 22px; }}
  .latest-btn {{ display: inline-block; background: #1b365d; color: #fff; padding: 11px 18px; border-radius: 8px; text-decoration: none; font-weight: 700; font-size: 14px; }}
  .latest-btn.weekly {{ background: #0f766e; }}
  .latest-btn.monthly {{ background: #4338ca; }}
  .tabs {{ display: flex; gap: 8px; margin-bottom: 14px; }}
  .tab-btn {{ border: 1px solid #cbd5e1; background: #fff; color: #334155; padding: 8px 16px; border-radius: 8px; font-weight: 700; cursor: pointer; }}
  .tab-btn.active {{ background: #1b365d; color: #fff; border-color: #1b365d; }}
  .tab-panel {{ display: none; }}
  .tab-panel.active {{ display: block; }}
  ul {{ list-style: none; padding: 0; }}
  li {{ background: #fff; margin-bottom: 8px; padding: 12px 16px; border-radius: 8px; box-shadow: 0 1px 4px rgba(0,0,0,0.06); }}
  a {{ color: #1d4ed8; text-decoration: none; }}
</style>
</head>
<body>
  <h1>한국 주식 업종별 시황 리포트 아카이브</h1>
  <div class="btn-row">{"".join(btns)}</div>
  <div class="tabs">
    <button type="button" class="tab-btn active" onclick="showTab('daily', this)">일일 리포트 ({len(daily_files)})</button>
    <button type="button" class="tab-btn" onclick="showTab('weekly', this)">주간 리포트 ({len(weekly_files)})</button>
    <button type="button" class="tab-btn" onclick="showTab('monthly', this)">월간 리포트 ({len(monthly_files)})</button>
  </div>
  <div id="tab-daily" class="tab-panel active"><ul>{make_items(daily_files, "reports", "일일 시황 리포트")}</ul></div>
  <div id="tab-weekly" class="tab-panel"><ul>{make_items(weekly_files, "weekly", "주간 분석 리포트")}</ul></div>
  <div id="tab-monthly" class="tab-panel"><ul>{make_items(monthly_files, "monthly", "월간 분석 리포트")}</ul></div>
  <script>
    function showTab(id, btn) {{
      document.querySelectorAll('.tab-panel').forEach(p => p.classList.remove('active'));
      document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
      document.getElementById('tab-' + id).classList.add('active');
      btn.classList.add('active');
    }}
  </script>
</body>
</html>"""
    with open("docs/index.html", "w", encoding="utf-8") as fp:
        fp.write(index_html)


def build_email_html(summary: dict, indices_list: list[dict], market_date: str, page_url: str) -> str:
    link_block = f"""<div style="margin:18px 0;padding:14px;background:#f8fafc;border:1px solid #cbd5e1;border-radius:8px;">
      <div style="margin-bottom:10px;">
        <a href="{page_url}" style="display:inline-block;background:#1b365d;color:#ffffff;padding:10px 18px;border-radius:6px;text-decoration:none;font-weight:bold;">오늘자 웹 리포트(그래픽 대시보드) 보기 →</a>
      </div>
      <div style="font-size:13px;color:#334155;">
        전체 아카이브 사이트: <a href="{SITE_BASE_URL}" style="color:#1d4ed8;font-weight:600;">{SITE_BASE_URL}</a>
      </div>
    </div>"""

    indices_email_block = render_indices_table_html(indices_list, for_email=True)
    leading_email_block = render_leading_block_html(summary, for_email=True)
    gc_email_block = render_golden_cross_block_html(summary["golden_crosses"], for_email=True)
    summary_email_block = render_summary_tables_html(summary, for_email=True)

    return f"""<html><body style="font-family:'Malgun Gothic',sans-serif;color:#1f2937;line-height:1.5;">
    <div style="max-width:740px;margin:0 auto;padding:16px;">
      <h2 style="color:#1b365d;border-bottom:2px solid #1b365d;padding-bottom:8px;">한국 주식 업종별 일일 요약 ({market_date})</h2>
      <p style="font-size:13px;color:#6b7280;">생성 시각: {RUN_TIME_STR} | 전체 분석 종목(중복 제외): {summary['unique_count']}개</p>
      {link_block}
      <h3 style="color:#1b365d;margin-top:20px;margin-bottom:8px;">■ 주요 증시 지수 (국내 당일 / 미국 전일)</h3>
      {indices_email_block}
      <h3 style="color:#1b365d;margin-top:22px;margin-bottom:8px;">■ 오늘의 주도 업종 TOP 6 (순위 등락 · 시총 증감 · 거래대금 유입)</h3>
      {leading_email_block}
      {gc_email_block}
      {summary_email_block}
      <p style="font-size:12px;color:#9ca3af;margin-top:24px;">※ 첨부된 HTML 파일 또는 상단 링크({SITE_BASE_URL})에서 시총 히트맵, 순위 추이(기간 선택), 시총가중/산술평균 전환 분석과 외국인/기관 수급 정렬을 이용할 수 있습니다.</p>
    </div></body></html>"""


def send_gmail(subject: str, html_body: str, attachment_path: str):
    gmail_user = os.environ.get("GMAIL_USER", "").strip()
    gmail_pw = os.environ.get("GMAIL_APP_PASSWORD", "").strip()
    mail_to = os.environ.get("MAIL_TO", "").strip()

    if not (gmail_user and gmail_pw and mail_to):
        print("[WARN] Gmail 환경변수가 없어 이메일 발송을 건너뜁니다.")
        return

    recipients = [addr.strip() for addr in mail_to.split(",") if addr.strip()]
    msg = MIMEMultipart("mixed")
    msg["Subject"] = subject
    msg["From"] = gmail_user
    msg["To"] = ", ".join(recipients)
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    with open(attachment_path, "rb") as f:
        part = MIMEApplication(f.read(), Name=os.path.basename(attachment_path))
        part["Content-Disposition"] = f'attachment; filename="{os.path.basename(attachment_path)}"'
        msg.attach(part)

    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as smtp:
        smtp.login(gmail_user, gmail_pw)
        smtp.sendmail(gmail_user, recipients, msg.as_string())
    print(f"[OK] 이메일 발송 완료 -> {recipients}")


def main():
    df = pd.read_csv("stocks.csv", dtype={"종목코드": str}, encoding="utf-8-sig")

    if "업종구분" in df.columns:
        df = df[df["업종구분"].astype(str).str.strip() != "지수"].copy()

    name_map, code_meta = load_krx_meta()

    if "종목코드" not in df.columns:
        df["종목코드"] = ""

    df["종목코드"] = [
        resolve_ticker(row["기업명"], row.get("종목코드", ""), name_map)
        for _, row in df.iterrows()
    ]

    # 200일 이동평균(MA200) 및 3개월 순위 역산용으로 420일치 조회
    start_date = (NOW_KST - timedelta(days=420)).strftime("%Y-%m-%d")
    unique_codes = [c for c in df["종목코드"].unique() if c]

    # 주요 지수 6종 조회
    indices_list = fetch_major_indices(start_date)
    kospi_1m = next((x["1M%"] for x in indices_list if "코스피" in x["지수명"]), None)

    # 개별 종목 시세 + 시장구분/시가총액 보완
    metrics_cache = {}
    for code in unique_codes:
        m = fetch_stock_metrics(code, start_date)
        if m:
            metrics_cache[code] = m
        meta = code_meta.get(code, {})
        if not meta.get("market") or meta.get("market") == "기타" or meta.get("marcap_eok") is None:
            fallback_meta = fetch_naver_basic_meta(code)
            code_meta[code] = {
                "market": meta.get("market") if meta.get("market") not in (None, "", "기타") else fallback_meta["market"],
                "marcap_eok": meta.get("marcap_eok") if meta.get("marcap_eok") is not None else fallback_meta["marcap_eok"],
            }

    # 외국인·기관 순매수 데이터 병렬 조회
    investor_flows = fetch_all_investor_flows(unique_codes, metrics_cache)

    for col in [
        "기준일", "종가", "1D%", "1W%", "1M%", "3M%", "6M%",
        "MA20이격%", "52주고점대비%", "거래량배수", "거래대금_억", "평균거래대금_억",
    ]:
        df[col] = df["종목코드"].map(lambda c: metrics_cache.get(c, {}).get(col))

    for col in ["외국인_주", "기관_주", "외국인_억", "기관_억", "외국인_5D_억", "기관_5D_억"]:
        df[col] = df["종목코드"].map(lambda c: investor_flows.get(c, {}).get(col))

    df["시장구분"] = df["종목코드"].map(lambda c: code_meta.get(c, {}).get("market", "기타"))
    df["시가총액_억"] = df["종목코드"].map(lambda c: code_meta.get(c, {}).get("marcap_eok"))

    market_dates = df["기준일"].dropna()
    market_date = market_dates.mode().iloc[0] if not market_dates.empty else TODAY_STR

    event_name = os.environ.get("GITHUB_EVENT_NAME", "")
    if event_name == "schedule" and market_date != TODAY_STR:
        print(f"[INFO] KRX 휴장일 감지 (오늘: {TODAY_STR}, 최근 거래일: {market_date}) — 자동 발송을 건너뜁니다.")
        return

    # 업종별 집계
    sector_records = []
    for sec, grp in df.groupby("업종구분", sort=False):
        leaders = grp[grp["대장주여부"].fillna("").str.strip() == "대장"]
        leader_name = leaders["기업명"].iloc[0] if not leaders.empty else "-"
        leader_1d = leaders["1D%"].iloc[0] if not leaders.empty else None

        sum_marcap = round(float(grp["시가총액_억"].fillna(0.0).sum()), 1)
        delta_1d = calc_marcap_delta(grp, "1D%")
        w_1d = weighted_return(grp, "1D%")
        w_1w = weighted_return(grp, "1W%")
        w_1m = weighted_return(grp, "1M%")
        w_3m = weighted_return(grp, "3M%")
        w_6m = weighted_return(grp, "6M%")

        eq_1d = equal_return(grp, "1D%")
        eq_1w = equal_return(grp, "1W%")
        eq_1m = equal_return(grp, "1M%")
        eq_3m = equal_return(grp, "3M%")
        eq_6m = equal_return(grp, "6M%")

        tv_sum = round(float(grp["거래대금_억"].fillna(0.0).sum()), 1)
        tv_avg_sum = round(float(grp["평균거래대금_억"].fillna(0.0).sum()), 1)
        tv_ratio = round(tv_sum / tv_avg_sum, 2) if tv_avg_sum > 0 else 1.0

        valid_1d = grp["1D%"].dropna()
        up_cnt = int((valid_1d > 0).sum())
        tot_cnt = len(grp)
        breadth = round((up_cnt / len(valid_1d)) * 100.0, 1) if len(valid_1d) > 0 else 0.0

        rs_1m = round(w_1m - kospi_1m, 2) if (w_1m is not None and kospi_1m is not None) else None
        rs_1m_eq = round(eq_1m - kospi_1m, 2) if (eq_1m is not None and kospi_1m is not None) else None
        score = calc_momentum_score(w_1d, w_1w, w_1m, tv_ratio)
        score_eq = calc_momentum_score(eq_1d, eq_1w, eq_1m, tv_ratio)
        quad = classify_quadrant(w_1m, w_1w)
        quad_eq = classify_quadrant(eq_1m, eq_1w)

        sector_records.append({
            "업종구분": sec,
            "대장주": leader_name,
            "합산시총_억": sum_marcap,
            "시총증감_1D_억": delta_1d,
            "시총가중_1D%": w_1d,
            "시총가중_1W%": w_1w,
            "시총가중_1M%": w_1m,
            "시총가중_3M%": w_3m,
            "시총가중_6M%": w_6m,
            "산술평균_1D%": eq_1d,
            "산술평균_1W%": eq_1w,
            "산술평균_1M%": eq_1m,
            "산술평균_3M%": eq_3m,
            "산술평균_6M%": eq_6m,
            "대장주_1D%": leader_1d,
            "RS_1M%": rs_1m,
            "산술_RS_1M%": rs_1m_eq,
            "거래대금_억": tv_sum,
            "거래대금배수": tv_ratio,
            "상승종목수": up_cnt,
            "종목수": tot_cnt,
            "상승비율%": breadth,
            "주도점수": score,
            "산술점수": score_eq,
            "국면": quad,
            "산술국면": quad_eq,
        })

    sector_df = pd.DataFrame(sector_records).sort_values("주도점수", ascending=False).reset_index(drop=True)
    sector_df["주도순위"] = sector_df.index + 1
    sector_df["산술순위"] = sector_df["산술점수"].rank(ascending=False, method="first").astype(int)

    total_tv = sector_df["거래대금_억"].sum()
    sector_df["거래대금비중%"] = (
        (sector_df["거래대금_억"] / total_tv * 100.0).round(2) if total_tv > 0 else 0.0
    )

    # 히스토리 CSV 누적 및 전일/주간 순위 변동 계산 (최근 65거래일 역산 포함)
    sector_df, hist_df = build_and_update_sector_history(df, metrics_cache, sector_df, market_date)

    # 공통 요약(골든크로스 포함) & Plotly 그래픽 데이터 생성
    summary = compute_summary_datasets(df, sector_df, metrics_cache)
    plotly_payloads = build_plotly_payloads(df, sector_df, hist_df)

    # HTML 저장 (GitHub Pages용)
    os.makedirs("docs/reports", exist_ok=True)
    report_path = f"docs/reports/{market_date}.html"
    full_html = build_full_html(df, sector_df, summary, indices_list, plotly_payloads, market_date)
    with open(report_path, "w", encoding="utf-8") as fp:
        fp.write(full_html)
    with open("docs/latest.html", "w", encoding="utf-8") as fp:
        fp.write(full_html)
    update_archive_index(market_date)
    print(f"[OK] 리포트 및 히스토리 생성 완료: {report_path}")

    # 오늘자 상세 리포트 URL
    page_url = f"{SITE_BASE_URL}reports/{market_date}.html"

    # 이메일 발송
    top_lead_name = sector_df.iloc[0]["업종구분"] if not sector_df.empty else ""
    subject = f"[주식업종리포트] {market_date} 주도 업종 1위: {top_lead_name}"
    email_html = build_email_html(summary, indices_list, market_date, page_url)
    send_gmail(subject, email_html, report_path)


if __name__ == "__main__":
    main()
