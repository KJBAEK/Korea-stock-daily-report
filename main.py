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
    """
    네이버 모바일 API로 외국인·기관 순매수량(주) 및 추정 순매수액(억원) 조회
    - 1차: m.stock.naver.com/api/stock/{code}/trend?pageSize=5&page=1
    - 2차 폴백: finance.naver.com/item/frgn.naver?code={code}
    """
    empty = {
        "외국인_주": None,
        "기관_주": None,
        "외국인_억": None,
        "기관_억": None,
        "외국인_5D_억": None,
        "기관_5D_억": None,
    }
    headers = {"User-Agent": "Mozilla/5.0"}

    # 1차: 네이버 모바일 JSON API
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

                # 최근 5거래일 누적 추정액(억원)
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

    # 2차 폴백: 네이버 금융 PC 페이지 테이블 파싱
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
    """병렬 호출로 전체 종목 외국인/기관 수급을 빠르게 조회"""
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
    """
    단기/장기 이평선(5-20일, 20-60일, 50-200일) 골든크로스 감지
    - 당일 포함 최근 GC_LOOKBACK_DAYS(5거래일) 이내 상향 돌파 AND 현재도 단기 > 장기 유지 중인 경우만 추출
    """
    hits = []
    n = len(close_series)
    for short_w, long_w, label in GOLDEN_CROSS_PAIRS:
        if n < long_w + 2:
            continue
        ma_s = close_series.rolling(short_w).mean()
        ma_l = close_series.rolling(long_w).mean()

        # 오늘 현재 골든크로스 상태(단기 > 장기)가 유지되고 있어야 유효
        if pd.isna(ma_s.iloc[-1]) or pd.isna(ma_l.iloc[-1]) or ma_s.iloc[-1] <= ma_l.iloc[-1]:
            continue

        # 최근 GC_LOOKBACK_DAYS 이내 돌파 시점 탐색 (가장 최근 돌파 우선)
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
    """OHLCV DataFrame에서 수익률(1D/1W/1M/3M/6M), 거래대금, 기술적 지표, 골든크로스 계산"""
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

    # 거래대금(억원) 계산
    if "Volume" in df.columns:
        tv_series = (df["Close"] * df["Volume"]) / 1e8
        tv_today = round(float(tv_series.iloc[-1]), 1)
        tv_ma20 = round(float(tv_series.iloc[-21:-1].mean()), 1) if len(tv_series) >= 21 else round(float(tv_series.mean()), 1)
    else:
        tv_today = 0.0
        tv_ma20 = 0.0

    # 골든크로스 감지 (5-20일, 20-60일, 50-200일)
    golden_crosses = detect_golden_crosses(df["Close"])

    # 최근 10거래일 업종 순위 추이(Bump Chart) 역산용 스냅샷
    daily_history = {}
    recent_len = min(len(df), 35)
    sub = df.tail(recent_len)
    closes = sub["Close"].values
    vols = sub["Volume"].values if "Volume" in sub.columns else [0.0] * len(sub)
    dates = [d.strftime("%Y-%m-%d") for d in sub.index]
    for i in range(max(1, len(sub) - 10), len(sub)):
        c_i = float(closes[i])
        r1 = ((c_i / float(closes[i - 1]) - 1.0) * 100.0) if i >= 1 and closes[i - 1] > 0 else 0.0
        r5 = ((c_i / float(closes[i - 5]) - 1.0) * 100.0) if i >= 5 and closes[i - 5] > 0 else r1
        r20 = ((c_i / float(closes[i - 20]) - 1.0) * 100.0) if i >= 20 and closes[i - 20] > 0 else r5
        tv_i = (c_i * float(vols[i])) / 1e8
        if i >= 20:
            tv_prev = [(float(closes[k]) * float(vols[k])) / 1e8 for k in range(i - 20, i)]
            tv_avg_i = sum(tv_prev) / len(tv_prev) if tv_prev else 0.0
        else:
            tv_avg_i = tv_ma20
        daily_history[dates[i]] = {
            "1D%": r1,
            "1W%": r5,
            "1M%": r20,
            "tv": tv_i,
            "tv_avg": tv_avg_i,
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
    date_counts = {}
    for m in metrics_cache.values():
        for d_str in m.get("daily_history", {}).keys():
            date_counts[d_str] = date_counts.get(d_str, 0) + 1
    valid_dates = sorted([d for d, cnt in date_counts.items() if cnt >= max(3, len(metrics_cache) // 3)])
    recent_dates = valid_dates[-10:]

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
    """외국인·기관 순매수 추정액(억원) 표기"""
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
    """중복 종목 제외 후 골든크로스(5-20, 20-60, 50-200) 발생 종목 리스트 생성"""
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
    # 정렬: 당일 발생 우선 -> 장기 크로스(50-200 > 20-60 > 5-20) -> 1D% 높은 순
    rows.sort(key=lambda x: (x["경과일"], x["유형순서"], -(x["1D%"] if pd.notna(x["1D%"]) else -999)))
    return rows


def compute_summary_datasets(df: pd.DataFrame, sector_df: pd.DataFrame, metrics_cache: dict) -> dict:
    leading_sectors = sector_df.sort_values("주도순위", ascending=True).head(6)
    rank_climbers = sector_df.dropna(subset=["전일순위변동"]).sort_values("전일순위변동", ascending=False).head(5)
    top_sectors = sector_df.sort_values("시총가중_1D%", ascending=False).head(5)
    bot_sectors = sector_df.sort_values("시총가중_1D%", ascending=True).head(5)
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

    # 2) 주도 업종 로테이션 4분면 버블 차트
    bubble_data = {
        "x": [float(v) if pd.notna(v) else 0.0 for v in sector_df["시총가중_1M%"]],
        "y": [float(v) if pd.notna(v) else 0.0 for v in sector_df["시총가중_1W%"]],
        "labels": [str(v) for v in sector_df["업종구분"]],
        "sizes": [max(14.0, min(58.0, (float(v) ** 0.36) * 0.75)) if pd.notna(v) and v > 0 else 14.0 for v in sector_df["합산시총_억"]],
        "colors": [float(v) if pd.notna(v) else 1.0 for v in sector_df["거래대금배수"]],
        "hover": [
            f"<b>{r['업종구분']}</b> (주도 {int(r['주도순위'])}위 / {r['국면']})<br>"
            f"합산시총: {fmt_marcap(r['합산시총_억'])} (1D {fmt_marcap_delta(r['시총증감_1D_억'])})<br>"
            f"시총가중 1M: {fmt_pct(r['시총가중_1M%'])} | 1W: {fmt_pct(r['시총가중_1W%'])} | 1D: {fmt_pct(r['시총가중_1D%'])}<br>"
            f"거래대금: {fmt_marcap(r['거래대금_억'])} (20일 평균 대비 {fmt_vol(r['거래대금배수'])})<br>"
            f"상승종목비율: {int(r['상승종목수'])}/{int(r['종목수'])} ({r['상승비율%']:.0f}%)"
            for _, r in sector_df.iterrows()
        ],
    }

    # 3) 업종 순위 추이 범프 차트
    recent_dates = sorted(hist_df["날짜"].unique())[-10:]
    top10_secs = sector_df.sort_values("주도순위").head(10)["업종구분"].tolist()
    bump_traces = []
    for sec in top10_secs:
        sub = hist_df[(hist_df["업종구분"] == sec) & (hist_df["날짜"].isin(recent_dates))].set_index("날짜")
        y_ranks = [int(sub.loc[d, "순위"]) if d in sub.index else None for d in recent_dates]
        bump_traces.append({
            "name": sec,
            "x": [d[5:] for d in recent_dates],
            "y": y_ranks,
        })

    return {
        "treemap": treemap_data,
        "bubble": bubble_data,
        "bump": bump_traces,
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
            f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;'><strong>{html.escape(str(r['업종구분']))}</strong> {quad_badge_html(str(r['국면']))}</td>"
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
    """골든크로스(5-20일, 20-60일, 50-200일) 발생 종목 요약 표"""
    if not gc_rows:
        return """
        <div class="summary-box" style="margin-bottom:16px;background:#fffbeb;border:1px solid #fde68a;border-radius:10px;padding:14px;">
          <h3 style="color:#b45309;margin:0 0 6px 0;font-size:15px;">✨ 골든크로스 발생 종목 (5-20일 · 20-60일 · 50-200일 / 최근 5거래일)</h3>
          <p style="margin:0;font-size:13px;color:#78716c;">최근 5거래일 내 골든크로스 발생(유지) 종목이 없습니다.</p>
        </div>"""

    # 유형별 건수 요약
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
    def make_sec_rows(sub):
        return "".join(
            f"<tr>"
            f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;'>{html.escape(str(r['업종구분']))}</td>"
            f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;'>{html.escape(str(r['대장주']))}</td>"
            f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;text-align:right;font-weight:700;color:{pct_color(r['시총가중_1D%'])};'>{fmt_pct(r['시총가중_1D%'])}</td>"
            f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;text-align:right;color:{pct_color(r['시총가중_1W%'])};'>{fmt_pct(r['시총가중_1W%'])}</td>"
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

    sec_top_box = f"""
    <div class="summary-box">
      <h3 style="color:#dc2626;margin:0 0 10px 0;font-size:15px;">▲ 강세 업종 TOP 5 (시총가중 1D 기준)</h3>
      <table style="width:100%;border-collapse:collapse;font-size:13px;">
        <thead><tr style="background:#f1f5f9;"><th style="padding:7px 8px;text-align:left;">업종</th><th style="padding:7px 8px;text-align:left;">대장주</th><th style="padding:7px 8px;text-align:right;">가중 1D</th><th style="padding:7px 8px;text-align:right;">가중 1W</th><th style="padding:7px 8px;text-align:right;">시총증감</th></tr></thead>
        <tbody>{make_sec_rows(summary["top_sectors"])}</tbody>
      </table>
    </div>"""

    sec_bot_box = f"""
    <div class="summary-box">
      <h3 style="color:#2563eb;margin:0 0 10px 0;font-size:15px;">▼ 약세 업종 TOP 5 (시총가중 1D 기준)</h3>
      <table style="width:100%;border-collapse:collapse;font-size:13px;">
        <thead><tr style="background:#f1f5f9;"><th style="padding:7px 8px;text-align:left;">업종</th><th style="padding:7px 8px;text-align:left;">대장주</th><th style="padding:7px 8px;text-align:right;">가중 1D</th><th style="padding:7px 8px;text-align:right;">가중 1W</th><th style="padding:7px 8px;text-align:right;">시총증감</th></tr></thead>
        <tbody>{make_sec_rows(summary["bot_sectors"])}</tbody>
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

    sector_rows = []
    for _, r in sector_df.iterrows():
        sector_rows.append(
            f"""<tr>
                <td style="text-align:center;font-weight:700;" data-val="{int(r['주도순위'])}">{int(r['주도순위'])}</td>
                <td style="text-align:center;" data-val="{safe_data_val(r.get('전일순위변동'), 0)}">{fmt_rank_delta(r.get('전일순위변동'))}</td>
                <td style="text-align:center;" data-val="{safe_data_val(r.get('주간순위변동'), 0)}">{fmt_rank_delta(r.get('주간순위변동'))}</td>
                <td data-str="{html.escape(str(r['업종구분']))}"><strong>{html.escape(str(r['업종구분']))}</strong> {quad_badge_html(str(r['국면']))}</td>
                <td data-str="{html.escape(str(r['대장주']))}">{html.escape(str(r['대장주']))}</td>
                <td style="text-align:right;" data-val="{safe_data_val(r['합산시총_억'], 0)}">{fmt_marcap(r['합산시총_억'])}</td>
                <td style="text-align:right;color:{pct_color(r['시총증감_1D_억'])}" data-val="{safe_data_val(r['시총증감_1D_억'], 0)}">{fmt_marcap_delta(r['시총증감_1D_억'])}</td>
                <td style="text-align:right;font-weight:700;color:{pct_color(r['시총가중_1D%'])}" data-val="{safe_data_val(r['시총가중_1D%'])}">{fmt_pct(r['시총가중_1D%'])}</td>
                <td style="text-align:right;font-weight:600;color:{pct_color(r['시총가중_1W%'])}" data-val="{safe_data_val(r['시총가중_1W%'])}">{fmt_pct(r['시총가중_1W%'])}</td>
                <td style="text-align:right;color:{pct_color(r['시총가중_1M%'])}" data-val="{safe_data_val(r['시총가중_1M%'])}">{fmt_pct(r['시총가중_1M%'])}</td>
                <td style="text-align:right;color:{pct_color(r['업종평균_3M%'])}" data-val="{safe_data_val(r['업종평균_3M%'])}">{fmt_pct(r['업종평균_3M%'])}</td>
                <td style="text-align:right;color:{pct_color(r['업종평균_6M%'])}" data-val="{safe_data_val(r['업종평균_6M%'])}">{fmt_pct(r['업종평균_6M%'])}</td>
                <td style="text-align:right;color:{pct_color(r.get('RS_1M%'))}" data-val="{safe_data_val(r.get('RS_1M%'))}">{fmt_pct(r.get('RS_1M%'))}</td>
                <td style="text-align:right;" data-val="{safe_data_val(r['거래대금비중%'], 0)}">{r['거래대금비중%']:.1f}%</td>
                <td style="text-align:right;font-weight:700;" data-val="{safe_data_val(r['거래대금배수'], 0)}">{fmt_vol(r['거래대금배수'])}</td>
                <td style="text-align:center;" data-val="{safe_data_val(r['상승비율%'], 0)}">{int(r['상승종목수'])}/{int(r['종목수'])} ({r['상승비율%']:.0f}%)</td>
            </tr>"""
        )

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
  .chart-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(540px, 1fr)); gap: 18px; margin-top: 16px; }}
  .chart-panel {{ background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 10px; padding: 14px; }}
  .chart-header {{ display: flex; justify-content: space-between; align-items: center; margin-bottom: 8px; flex-wrap: wrap; gap: 8px; }}
  .chart-title {{ font-size: 15px; font-weight: 700; color: #1b365d; }}
  .controls {{ display: flex; flex-wrap: wrap; gap: 10px; margin-bottom: 14px; align-items: center; }}
  .mkt-tabs {{ display: inline-flex; border: 1px solid #cbd5e1; border-radius: 8px; overflow: hidden; }}
  .mkt-btn {{ border: none; background: #fff; color: #334155; padding: 7px 13px; font-size: 13px; font-weight: 600; cursor: pointer; }}
  .mkt-btn + .mkt-btn {{ border-left: 1px solid #cbd5e1; }}
  .mkt-btn.active {{ background: #1b365d; color: #fff; }}
  select, input[type="text"] {{ padding: 8px 12px; border: 1px solid #d1d5db; border-radius: 8px; font-size: 14px; }}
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
    <div class="sub-note">주도 순위 = 시총가중 수익률(1D·1W·1M) + 거래대금 유입 배수 | 골든크로스 = 최근 5거래일 내 상향 돌파(현재 유지 중)</div>
    {leading_html_block}
    {gc_html_block}
    {summary_html_block}
  </div>

  <div class="card">
    <h2>3. 시장 그래픽 대시보드 (시총 히트맵 · 로테이션 4분면 · 순위 추이)</h2>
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

    <div class="chart-grid">
      <div class="chart-panel">
        <div class="chart-header">
          <span class="chart-title">② 주도 업종 로테이션 4분면 (X: 1M 추세 / Y: 1W 가속도 / 크기: 시총 / 색: 거래대금 유입)</span>
        </div>
        <div id="bubbleChart" style="width:100%;height:420px;"></div>
      </div>
      <div class="chart-panel">
        <div class="chart-header">
          <span class="chart-title">③ 주도 업종 순위 추이 (최근 10거래일 TOP 10)</span>
        </div>
        <div id="bumpChart" style="width:100%;height:420px;"></div>
      </div>
    </div>
  </div>

  <div class="card">
    <h2>4. 전체 업종별 주도력·시총·관심도 분석 (헤더 클릭 시 정렬)</h2>
    <table id="sectorTable">
      <thead>
        <tr>
          <th onclick="sortTableById('sectorTable', 0, false)">순위 ⇅</th>
          <th onclick="sortTableById('sectorTable', 1, false)">전일비 ⇅</th>
          <th onclick="sortTableById('sectorTable', 2, false)">주간비 ⇅</th>
          <th onclick="sortTableById('sectorTable', 3, true)">업종 / 국면 ⇅</th>
          <th onclick="sortTableById('sectorTable', 4, true)">대장주 ⇅</th>
          <th onclick="sortTableById('sectorTable', 5, false)">합산시총 ⇅</th>
          <th onclick="sortTableById('sectorTable', 6, false)">시총증감(1D) ⇅</th>
          <th onclick="sortTableById('sectorTable', 7, false)">가중 1D ⇅</th>
          <th onclick="sortTableById('sectorTable', 8, false)">가중 1W ⇅</th>
          <th onclick="sortTableById('sectorTable', 9, false)">가중 1M ⇅</th>
          <th onclick="sortTableById('sectorTable', 10, false)">평균 3M ⇅</th>
          <th onclick="sortTableById('sectorTable', 11, false)">평균 6M ⇅</th>
          <th onclick="sortTableById('sectorTable', 12, false)">RS(1M) ⇅</th>
          <th onclick="sortTableById('sectorTable', 13, false)">거래대금비중 ⇅</th>
          <th onclick="sortTableById('sectorTable', 14, false)">유입배수 ⇅</th>
          <th onclick="sortTableById('sectorTable', 15, false)">상승확산 ⇅</th>
        </tr>
      </thead>
      <tbody>
        {"".join(sector_rows)}
      </tbody>
    </table>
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

function renderBubble() {{
  const b = CHART_DATA.bubble;
  const trace = {{
    type: "scatter",
    mode: "markers+text",
    x: b.x,
    y: b.y,
    text: b.labels,
    textposition: "top center",
    textfont: {{ size: 11, color: "#1e293b" }},
    hovertext: b.hover,
    hoverinfo: "text",
    marker: {{
      size: b.sizes,
      color: b.colors,
      colorscale: [[0, "#94a3b8"], [0.5, "#f59e0b"], [1, "#dc2626"]],
      cmin: 0.6,
      cmax: 2.2,
      opacity: 0.85,
      line: {{ width: 1.2, color: "#1b365d" }},
      colorbar: {{ title: "거래대금<br>유입(x)", thickness: 12 }}
    }}
  }};
  Plotly.newPlot("bubbleChart", [trace], {{
    margin: {{ t: 24, l: 50, r: 20, b: 45 }},
    xaxis: {{ title: "중기 추세 (시총가중 1M %)", zeroline: true, zerolinecolor: "#94a3b8", zerolinewidth: 1.5 }},
    yaxis: {{ title: "단기 가속도 (시총가중 1W %)", zeroline: true, zerolinecolor: "#94a3b8", zerolinewidth: 1.5 }},
    annotations: [
      {{ xref: "paper", yref: "paper", x: 0.98, y: 0.98, text: "주도강세", showarrow: false, font: {{ color: "#dc2626", size: 12 }} }},
      {{ xref: "paper", yref: "paper", x: 0.02, y: 0.98, text: "순환매초기", showarrow: false, font: {{ color: "#b45309", size: 12 }} }},
      {{ xref: "paper", yref: "paper", x: 0.98, y: 0.02, text: "눌림목", showarrow: false, font: {{ color: "#3730a3", size: 12 }} }},
      {{ xref: "paper", yref: "paper", x: 0.02, y: 0.02, text: "약세소외", showarrow: false, font: {{ color: "#64748b", size: 12 }} }}
    ]
  }}, {{ responsive: true, displayModeBar: false }});
}}

function renderBump() {{
  const traces = CHART_DATA.bump.map(tr => ({{
    type: "scatter",
    mode: "lines+markers",
    name: tr.name,
    x: tr.x,
    y: tr.y,
    line: {{ width: 2.5, shape: "spline" }},
    marker: {{ size: 7 }},
    hovertemplate: "<b>" + tr.name + "</b><br>%{{x}}: %{{y}}위<extra></extra>"
  }}));
  Plotly.newPlot("bumpChart", traces, {{
    margin: {{ t: 20, l: 45, r: 10, b: 40 }},
    yaxis: {{ title: "주도 순위", autorange: "reversed", dtick: 2 }},
    xaxis: {{ title: "거래일" }},
    legend: {{ orientation: "h", y: -0.22, font: {{ size: 11 }} }}
  }}, {{ responsive: true, displayModeBar: false }});
}}

renderTreemap("1d");
renderBubble();
renderBump();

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
</script>
</body>
</html>"""


def update_archive_index(latest_date: str):
    files = sorted(glob.glob("docs/reports/*.html"), reverse=True)
    items = []
    for f in files:
        fname = os.path.basename(f)
        date_label = fname.replace(".html", "")
        items.append(
            f'<li><a href="reports/{fname}"><strong>{date_label}</strong> 한국 주식 업종·대장주 일일 리포트</a></li>'
        )

    index_html = f"""<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>한국 주식 업종별 일일 리포트 아카이브</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Malgun Gothic", sans-serif; max-width: 760px; margin: 40px auto; padding: 0 20px; background: #f8fafc; color: #1e293b; }}
  h1 {{ color: #1b365d; border-bottom: 3px solid #1b365d; padding-bottom: 12px; }}
  .latest-btn {{ display: inline-block; background: #1b365d; color: #fff; padding: 12px 20px; border-radius: 8px; text-decoration: none; font-weight: 700; margin: 12px 0 24px; }}
  ul {{ list-style: none; padding: 0; }}
  li {{ background: #fff; margin-bottom: 10px; padding: 14px 18px; border-radius: 8px; box-shadow: 0 1px 4px rgba(0,0,0,0.06); }}
  a {{ color: #1d4ed8; text-decoration: none; }}
</style>
</head>
<body>
  <h1>한국 주식 업종별 일일 리포트</h1>
  <a class="latest-btn" href="latest.html">최신 리포트 바로 보기 ({latest_date})</a>
  <ul>
    {"".join(items)}
  </ul>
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
      <p style="font-size:12px;color:#9ca3af;margin-top:24px;">※ 첨부된 HTML 파일 또는 상단 링크({SITE_BASE_URL})에서 시총 히트맵, 로테이션 4분면, 순위 추이 차트와 외국인/기관 수급 정렬을 이용할 수 있습니다.</p>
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

    # 200일 이동평균(MA200) 및 골든크로스 탐색을 위해 420일치 조회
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

        tv_sum = round(float(grp["거래대금_억"].fillna(0.0).sum()), 1)
        tv_avg_sum = round(float(grp["평균거래대금_억"].fillna(0.0).sum()), 1)
        tv_ratio = round(tv_sum / tv_avg_sum, 2) if tv_avg_sum > 0 else 1.0

        valid_1d = grp["1D%"].dropna()
        up_cnt = int((valid_1d > 0).sum())
        tot_cnt = len(grp)
        breadth = round((up_cnt / len(valid_1d)) * 100.0, 1) if len(valid_1d) > 0 else 0.0

        rs_1m = round(w_1m - kospi_1m, 2) if (w_1m is not None and kospi_1m is not None) else None
        score = calc_momentum_score(w_1d, w_1w, w_1m, tv_ratio)
        quad = classify_quadrant(w_1m, w_1w)

        sector_records.append({
            "업종구분": sec,
            "대장주": leader_name,
            "합산시총_억": sum_marcap,
            "시총증감_1D_억": delta_1d,
            "시총가중_1D%": w_1d,
            "시총가중_1W%": w_1w,
            "시총가중_1M%": w_1m,
            "대장주_1D%": leader_1d,
            "업종평균_3M%": grp["3M%"].mean(),
            "업종평균_6M%": grp["6M%"].mean(),
            "RS_1M%": rs_1m,
            "거래대금_억": tv_sum,
            "거래대금배수": tv_ratio,
            "상승종목수": up_cnt,
            "종목수": tot_cnt,
            "상승비율%": breadth,
            "주도점수": score,
            "국면": quad,
        })

    sector_df = pd.DataFrame(sector_records).sort_values("주도점수", ascending=False).reset_index(drop=True)
    sector_df["주도순위"] = sector_df.index + 1

    total_tv = sector_df["거래대금_억"].sum()
    sector_df["거래대금비중%"] = (
        (sector_df["거래대금_억"] / total_tv * 100.0).round(2) if total_tv > 0 else 0.0
    )

    # 히스토리 CSV 누적 및 전일/주간 순위 변동 계산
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
