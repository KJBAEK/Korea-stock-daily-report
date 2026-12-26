import os
import re
import glob
import json
import html
import argparse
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

SITE_BASE_URL = "https://kjbaek.github.io/Korea-stock-daily-report/"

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
    "펨트론": "168360",
    "S-Oil": "010950",
    "금호석유": "011780",
    "SOOP": "067160",
    "JYP Ent.": "035900",
}


def is_last_day_of_month(dt: datetime) -> bool:
    """내일이 1일이면 오늘이 해당 월의 마지막 날"""
    return (dt + timedelta(days=1)).day == 1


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


def get_period_window(last_dt: pd.Timestamp, mode: str) -> tuple[pd.Timestamp, pd.Timestamp, str, str]:
    """
    주간/월간 분석 구간 산출:
    - weekly: 해당 주 월요일 ~ 최근 거래일
    - monthly: 해당 월 1일 ~ 최근 거래일
    """
    if mode == "weekly":
        start_dt = (last_dt - timedelta(days=last_dt.weekday())).normalize()
        iso_year, iso_week, _ = last_dt.isocalendar()
        period_id = f"{iso_year}-W{iso_week:02d}"
        period_label = f"{iso_year}년 {iso_week}주차 ({start_dt.strftime('%Y-%m-%d')} ~ {last_dt.strftime('%Y-%m-%d')})"
    else:
        start_dt = last_dt.replace(day=1).normalize()
        period_id = last_dt.strftime("%Y-%m")
        period_label = f"{last_dt.strftime('%Y년 %m월')} ({start_dt.strftime('%Y-%m-%d')} ~ {last_dt.strftime('%Y-%m-%d')})"
    return start_dt, last_dt.normalize(), period_id, period_label


def calc_period_metrics(df: pd.DataFrame, mode: str) -> dict | None:
    """개별 종목 OHLCV에서 주간 또는 월간 수익률·거래량배수·거래대금 산출"""
    if df is None or len(df) < 2:
        return None
    df = df.dropna(subset=["Close"]).sort_index()
    if len(df) < 2:
        return None

    last_dt = df.index[-1]
    start_dt, end_dt, _, _ = get_period_window(last_dt, mode)

    period_df = df[(df.index >= start_dt) & (df.index <= end_dt)]
    prior_df = df[df.index < start_dt]

    if period_df.empty:
        return None

    close = float(period_df["Close"].iloc[-1])
    if not prior_df.empty:
        base_close = float(prior_df["Close"].iloc[-1])
    else:
        base_close = float(period_df["Close"].iloc[0])

    period_ret = round((close / base_close - 1.0) * 100.0, 2) if base_close > 0 else 0.0

    # 보조 기간 수익률 (주간 리포트에서는 1M, 월간 리포트에서는 3M)
    aux_lookback = 20 if mode == "weekly" else 60
    aux_ret = None
    if len(df) > aux_lookback:
        aux_base = float(df["Close"].iloc[-(aux_lookback + 1)])
        if aux_base > 0:
            aux_ret = round((close / aux_base - 1.0) * 100.0, 2)

    # 거래량 및 거래대금 배수 (기간 일평균 vs 직전 기준 구간 일평균)
    baseline_days = 20 if mode == "weekly" else 60
    if "Volume" in df.columns:
        vol_period_avg = float(period_df["Volume"].mean())
        vol_period_sum = int(round(float(period_df["Volume"].sum())))
        prior_vol_slice = prior_df["Volume"].tail(baseline_days) if not prior_df.empty else df["Volume"].iloc[:-len(period_df)]
        vol_base_avg = float(prior_vol_slice.mean()) if len(prior_vol_slice) > 0 else 0.0
        vol_ratio = round(vol_period_avg / vol_base_avg, 2) if vol_base_avg > 0 else None

        tv_period_series = (period_df["Close"] * period_df["Volume"]) / 1e8
        tv_period_sum = round(float(tv_period_series.sum()), 1)
        tv_period_avg = float(tv_period_series.mean())

        if not prior_df.empty:
            prior_tv_slice = ((prior_df["Close"] * prior_df["Volume"]) / 1e8).tail(baseline_days)
            tv_base_avg = float(prior_tv_slice.mean()) if len(prior_tv_slice) > 0 else 0.0
        else:
            tv_base_avg = 0.0
        tv_ratio = round(tv_period_avg / tv_base_avg, 2) if tv_base_avg > 0 else 1.0
    else:
        vol_period_sum = 0
        vol_ratio = None
        tv_period_sum = 0.0
        tv_base_avg = 0.0
        tv_ratio = 1.0

    return {
        "기준일": last_dt.strftime("%Y-%m-%d"),
        "종가": int(round(close)),
        "기간수익률%": period_ret,
        "보조수익률%": aux_ret,
        "기간거래량": vol_period_sum,
        "거래량배수": vol_ratio,
        "기간거래대금_억": tv_period_sum,
        "일평균거래대금_억": round(tv_period_avg, 1) if "Volume" in df.columns else 0.0,
        "기준일평균거래대금_억": round(tv_base_avg, 1),
        "거래대금배수": tv_ratio,
        "거래일수": len(period_df),
    }


def fetch_stock_period_metrics(code: str, start_date: str, mode: str):
    try:
        df = fdr.DataReader(code, start_date)
        return calc_period_metrics(df, mode)
    except Exception as e:
        print(f"[WARN] 시세 조회 실패 ({code}): {e}")
        return None


def fetch_kospi_period_ret(start_date: str, mode: str) -> float | None:
    for sym in ("KS11", "^KS11"):
        try:
            df = fdr.DataReader(sym, start_date)
            m = calc_period_metrics(df, mode)
            if m:
                return m["기간수익률%"]
        except Exception:
            continue
    return None


def parse_bizdate(val: str) -> str:
    """'20261218' 또는 '2026.12.18' 또는 '2026-12-18' -> 'YYYY-MM-DD'"""
    digits = re.sub(r"[^0-9]", "", str(val or ""))
    if len(digits) >= 8:
        return f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}"
    return ""


def fetch_period_investor_flow(
    code: str,
    start_str: str,
    end_str: str,
    mode: str,
    fallback_close: float | None = None,
) -> dict:
    """네이버 모바일 API로 주간(최대 10일) 또는 월간(최대 26일) 누적 외국인·기관 순매수액(억원) 집계"""
    empty = {"외국인_억": None, "기관_억": None, "외국인_주": None, "기관_주": None}
    page_size = 10 if mode == "weekly" else 26
    headers = {"User-Agent": "Mozilla/5.0"}

    try:
        url = f"https://m.stock.naver.com/api/stock/{code}/trend"
        r = requests.get(url, params={"pageSize": page_size, "page": 1}, headers=headers, timeout=12)
        if r.status_code == 200:
            rows = r.json()
            if isinstance(rows, list) and rows:
                f_eok = 0.0
                o_eok = 0.0
                f_qty_sum = 0
                o_qty_sum = 0
                f_hit = o_hit = False
                for row in rows:
                    dt_str = parse_bizdate(row.get("bizdate", ""))
                    if dt_str and (dt_str < start_str or dt_str > end_str):
                        continue
                    cp = parse_signed_int(row.get("closePrice")) or fallback_close
                    fq = parse_signed_int(row.get("foreignerPureBuyQuant"))
                    oq = parse_signed_int(row.get("organPureBuyQuant"))
                    if fq is not None and cp:
                        f_eok += (fq * float(cp)) / 1e8
                        f_qty_sum += fq
                        f_hit = True
                    if oq is not None and cp:
                        o_eok += (oq * float(cp)) / 1e8
                        o_qty_sum += oq
                        o_hit = True
                return {
                    "외국인_억": round(f_eok, 1) if f_hit else None,
                    "기관_억": round(o_eok, 1) if o_hit else None,
                    "외국인_주": f_qty_sum if f_hit else None,
                    "기관_주": o_qty_sum if o_hit else None,
                }
    except Exception:
        pass
    return empty


def fetch_all_period_flows(
    codes: list[str],
    metrics_cache: dict,
    start_str: str,
    end_str: str,
    mode: str,
) -> dict:
    flow_map = {}
    with ThreadPoolExecutor(max_workers=8) as ex:
        fut_to_code = {
            ex.submit(
                fetch_period_investor_flow,
                code,
                start_str,
                end_str,
                mode,
                metrics_cache.get(code, {}).get("종가"),
            ): code
            for code in codes
        }
        for fut in as_completed(fut_to_code):
            code = fut_to_code[fut]
            try:
                flow_map[code] = fut.result()
            except Exception:
                flow_map[code] = {}
    return flow_map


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


def calc_period_score(ret_main, ret_aux, tv_ratio, breadth) -> float:
    vm = float(ret_main) if pd.notna(ret_main) else 0.0
    va = float(ret_aux) if pd.notna(ret_aux) else vm
    tvr = float(tv_ratio) if pd.notna(tv_ratio) and tv_ratio > 0 else 1.0
    br = float(breadth) if pd.notna(breadth) else 50.0
    tv_bonus = 2.0 * (min(tvr, 3.0) - 1.0)
    br_bonus = (br - 50.0) * 0.03
    return round(0.65 * vm + 0.35 * va + tv_bonus + br_bonus, 2)


def classify_quadrant(ret_aux, ret_main) -> str:
    va = float(ret_aux) if pd.notna(ret_aux) else 0.0
    vm = float(ret_main) if pd.notna(ret_main) else 0.0
    if va >= 0 and vm >= 0:
        return "주도강세"
    if va < 0 and vm >= 0:
        return "순환매초기"
    if va >= 0 and vm < 0:
        return "눌림목"
    return "약세소외"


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


def safe_data_val(val, fallback: float = -999999.0) -> str:
    if pd.isna(val) or val is None:
        return str(fallback)
    return str(val)


def render_sector_trigger(sec_name: str, for_email: bool = False) -> str:
    esc = html.escape(str(sec_name), quote=True)
    if for_email:
        return f"<strong>{esc}</strong>"
    return f'<button type="button" class="sector-link-btn" data-sector-trigger="{esc}" onclick="openSectorModal(this.dataset.sectorTrigger)" title="클릭하여 업종 소속 종목 상세 보기"><strong>{esc}</strong></button>'


def build_treemap_payload(df: pd.DataFrame, sector_df: pd.DataFrame, unit_ko: str) -> dict:
    tm_ids = ["전체시장"]
    tm_labels = ["추적 종목 전체"]
    tm_parents = [""]
    tm_values = [0.0]
    tm_colors = [0.0]
    tm_texts = [""]

    for _, sr in sector_df.iterrows():
        sec = str(sr["업종구분"])
        tm_ids.append(f"SEC::{sec}")
        tm_labels.append(sec)
        tm_parents.append("전체시장")
        tm_values.append(0.0)
        s_ret = float(sr["시총가중수익률%"]) if pd.notna(sr["시총가중수익률%"]) else 0.0
        tm_colors.append(s_ret)
        tm_texts.append(f"{fmt_marcap(sr['합산시총_억'])} | {unit_ko} {fmt_pct(s_ret)}")

    for _, r in df.iterrows():
        sec = str(r["업종구분"])
        comp = str(r["기업명"])
        mc = float(r["시가총액_억"]) if pd.notna(r.get("시가총액_억")) and r.get("시가총액_억") > 0 else 100.0
        v_ret = float(r["기간수익률%"]) if pd.notna(r.get("기간수익률%")) else 0.0
        tm_ids.append(f"STK::{sec}::{comp}")
        tm_labels.append(comp)
        tm_parents.append(f"SEC::{sec}")
        tm_values.append(round(mc, 1))
        tm_colors.append(v_ret)
        tm_texts.append(f"{fmt_marcap(mc)}<br>{unit_ko}: {fmt_pct(v_ret)}")

    # 팝업 모달용 업종별 소속 종목 데이터
    modal_stocks = {}
    for sec, grp in df.groupby("업종구분", sort=False):
        items = []
        for _, r in grp.sort_values("기간수익률%", ascending=False).iterrows():
            code = str(r.get("종목코드", "")).strip()
            items.append({
                "market": str(r.get("시장구분", "기타")),
                "name": str(r["기업명"]),
                "code": code,
                "leader": str(r.get("대장주여부", "")).strip() == "대장",
                "marcap": fmt_marcap(r.get("시가총액_억")),
                "marcap_val": float(r["시가총액_억"]) if pd.notna(r.get("시가총액_억")) else -1.0,
                "close": fmt_num(r.get("종가")),
                "ret": fmt_pct(r.get("기간수익률%")),
                "ret_val": float(r["기간수익률%"]) if pd.notna(r.get("기간수익률%")) else -999999.0,
                "ret_color": pct_color(r.get("기간수익률%")),
                "aux": fmt_pct(r.get("보조수익률%")),
                "aux_color": pct_color(r.get("보조수익률%")),
                "vol_ratio": fmt_vol(r.get("거래량배수")),
                "vol_val": float(r["거래량배수"]) if pd.notna(r.get("거래량배수")) else -1.0,
                "f_eok": fmt_flow_eok(r.get("외국인_억")),
                "f_val": float(r["외국인_억"]) if pd.notna(r.get("외국인_억")) else -999999.0,
                "f_color": pct_color(r.get("외국인_억")),
                "o_eok": fmt_flow_eok(r.get("기관_억")),
                "o_val": float(r["기관_억"]) if pd.notna(r.get("기관_억")) else -999999.0,
                "o_color": pct_color(r.get("기관_억")),
            })
        modal_stocks[str(sec)] = items

    sector_meta = {}
    for _, r in sector_df.iterrows():
        sector_meta[str(r["업종구분"])] = {
            "rank": int(r["주도순위"]),
            "quad": str(r["국면"]),
            "marcap": fmt_marcap(r["합산시총_억"]),
            "delta": fmt_marcap_delta(r["시총증감_억"]),
            "ret": fmt_pct(r["시총가중수익률%"]),
            "tv_ratio": fmt_vol(r["거래대금배수"]),
            "breadth": f"{int(r['상승종목수'])}/{int(r['종목수'])}",
        }

    return {
        "treemap": {
            "ids": tm_ids,
            "labels": tm_labels,
            "parents": tm_parents,
            "values": tm_values,
            "colors": tm_colors,
            "texts": tm_texts,
        },
        "modal_stocks": modal_stocks,
        "sector_meta": sector_meta,
    }


def render_top_bot_sectors_html(sector_df: pd.DataFrame, unit_ko: str, for_email: bool = False) -> str:
    top_sec = sector_df.sort_values("시총가중수익률%", ascending=False).head(7)
    bot_sec = sector_df.sort_values("시총가중수익률%", ascending=True).head(7)
    top_sec_eq = sector_df.sort_values("산술평균수익률%", ascending=False).head(7)
    bot_sec_eq = sector_df.sort_values("산술평균수익률%", ascending=True).head(7)

    def make_rows(sub, ret_col: str = "시총가중수익률%"):
        return "".join(
            f"<tr>"
            f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;'>{render_sector_trigger(r['업종구분'], for_email)}</td>"
            f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;'>{html.escape(str(r['대장주']))}</td>"
            f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;text-align:right;font-weight:700;color:{pct_color(r[ret_col])};'>{fmt_pct(r[ret_col])}</td>"
            f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;text-align:right;color:{pct_color(r['시총증감_억'])};'>{fmt_marcap_delta(r['시총증감_억'])}</td>"
            f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;text-align:center;'>{int(r['상승종목수'])}/{int(r['종목수'])}</td>"
            f"</tr>"
            for _, r in sub.iterrows()
        )

    if for_email:
        top_box = f"""
        <div class="summary-box">
          <h3 style="color:#dc2626;margin:0 0 10px 0;font-size:15px;">▲ {unit_ko} 강세 업종 TOP 7 (시총가중 기준)</h3>
          <table style="width:100%;border-collapse:collapse;font-size:13px;">
            <thead><tr style="background:#f1f5f9;"><th style="padding:7px 8px;text-align:left;">업종</th><th style="padding:7px 8px;text-align:left;">대장주</th><th style="padding:7px 8px;text-align:right;">{unit_ko} 수익률</th><th style="padding:7px 8px;text-align:right;">시총증감</th><th style="padding:7px 8px;text-align:center;">상승확산</th></tr></thead>
            <tbody>{make_rows(top_sec)}</tbody>
          </table>
        </div>"""

        bot_box = f"""
        <div class="summary-box">
          <h3 style="color:#2563eb;margin:0 0 10px 0;font-size:15px;">▼ {unit_ko} 약세 업종 TOP 7 (시총가중 기준)</h3>
          <table style="width:100%;border-collapse:collapse;font-size:13px;">
            <thead><tr style="background:#f1f5f9;"><th style="padding:7px 8px;text-align:left;">업종</th><th style="padding:7px 8px;text-align:left;">대장주</th><th style="padding:7px 8px;text-align:right;">{unit_ko} 수익률</th><th style="padding:7px 8px;text-align:right;">시총증감</th><th style="padding:7px 8px;text-align:center;">상승확산</th></tr></thead>
            <tbody>{make_rows(bot_sec)}</tbody>
          </table>
        </div>"""
        return f"<div style='margin-top:16px;'>{top_box}</div><div style='margin-top:16px;'>{bot_box}</div>"

    top_box = f"""
    <div class="summary-box">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;gap:8px;flex-wrap:wrap;">
        <h3 id="topSecTitle" style="color:#dc2626;margin:0;font-size:15px;">▲ {unit_ko} 강세 업종 TOP 7 (시총가중)</h3>
        <div class="mkt-tabs sum-sec-tabs">
          <button type="button" class="mkt-btn active" data-mode="w" onclick="setSummarySectorMode('w')">시총가중</button>
          <button type="button" class="mkt-btn" data-mode="eq" onclick="setSummarySectorMode('eq')">산술평균</button>
        </div>
      </div>
      <table style="width:100%;border-collapse:collapse;font-size:13px;">
        <thead><tr style="background:#f1f5f9;"><th style="padding:7px 8px;text-align:left;">업종</th><th style="padding:7px 8px;text-align:left;">대장주</th><th class="sum-col-ret" style="padding:7px 8px;text-align:right;">가중 {unit_ko}</th><th style="padding:7px 8px;text-align:right;">시총증감</th><th style="padding:7px 8px;text-align:center;">상승확산</th></tr></thead>
        <tbody id="topSecBodyW">{make_rows(top_sec, "시총가중수익률%")}</tbody>
        <tbody id="topSecBodyEq" style="display:none;">{make_rows(top_sec_eq, "산술평균수익률%")}</tbody>
      </table>
    </div>"""

    bot_box = f"""
    <div class="summary-box">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;gap:8px;flex-wrap:wrap;">
        <h3 id="botSecTitle" style="color:#2563eb;margin:0;font-size:15px;">▼ {unit_ko} 약세 업종 TOP 7 (시총가중)</h3>
        <div class="mkt-tabs sum-sec-tabs">
          <button type="button" class="mkt-btn active" data-mode="w" onclick="setSummarySectorMode('w')">시총가중</button>
          <button type="button" class="mkt-btn" data-mode="eq" onclick="setSummarySectorMode('eq')">산술평균</button>
        </div>
      </div>
      <table style="width:100%;border-collapse:collapse;font-size:13px;">
        <thead><tr style="background:#f1f5f9;"><th style="padding:7px 8px;text-align:left;">업종</th><th style="padding:7px 8px;text-align:left;">대장주</th><th class="sum-col-ret" style="padding:7px 8px;text-align:right;">가중 {unit_ko}</th><th style="padding:7px 8px;text-align:right;">시총증감</th><th style="padding:7px 8px;text-align:center;">상승확산</th></tr></thead>
        <tbody id="botSecBodyW">{make_rows(bot_sec, "시총가중수익률%")}</tbody>
        <tbody id="botSecBodyEq" style="display:none;">{make_rows(bot_sec_eq, "산술평균수익률%")}</tbody>
      </table>
    </div>"""
    return f"<div class='summary-grid'>{top_box}{bot_box}</div>"


def render_stock_rankings_html(unique_df: pd.DataFrame, unit_ko: str, for_email: bool = False) -> str:
    n_show = 7 if for_email else 10
    top_gainers = unique_df.dropna(subset=["기간수익률%"]).sort_values("기간수익률%", ascending=False).head(n_show)
    top_losers = unique_df.dropna(subset=["기간수익률%"]).sort_values("기간수익률%", ascending=True).head(n_show)
    vol_surge = unique_df.dropna(subset=["거래량배수"]).sort_values("거래량배수", ascending=False).head(n_show)
    top_foreign = unique_df.dropna(subset=["외국인_억"]).sort_values("외국인_억", ascending=False).head(n_show)
    top_organ = unique_df.dropna(subset=["기관_억"]).sort_values("기관_억", ascending=False).head(n_show)

    def stock_link(r):
        name = html.escape(str(r["기업명"]))
        if for_email:
            return f"<strong>{name}</strong>"
        code = html.escape(str(r.get("종목코드", "")).strip())
        url = f"https://finance.naver.com/item/main.naver?code={code}" if code else "#"
        return f'<a href="{url}" target="_blank" rel="noopener">{name}</a>'

    def make_ret_rows(sub):
        return "".join(
            f"<tr>"
            f"<td style='padding:6px 8px;border-bottom:1px solid #e5e7eb;'>{html.escape(str(r['업종구분']))}</td>"
            f"<td style='padding:6px 8px;border-bottom:1px solid #e5e7eb;'>{stock_link(r)}</td>"
            f"<td style='padding:6px 8px;border-bottom:1px solid #e5e7eb;text-align:right;'>{fmt_num(r.get('종가'), '원')}</td>"
            f"<td style='padding:6px 8px;border-bottom:1px solid #e5e7eb;text-align:right;font-weight:700;color:{pct_color(r['기간수익률%'])};'>{fmt_pct(r['기간수익률%'])}</td>"
            f"<td style='padding:6px 8px;border-bottom:1px solid #e5e7eb;text-align:right;'>{fmt_vol(r.get('거래량배수'))}</td>"
            f"</tr>"
            for _, r in sub.iterrows()
        )

    vol_rows = "".join(
        f"<tr>"
        f"<td style='padding:6px 8px;border-bottom:1px solid #e5e7eb;'>{html.escape(str(r['업종구분']))}</td>"
        f"<td style='padding:6px 8px;border-bottom:1px solid #e5e7eb;'>{stock_link(r)}</td>"
        f"<td style='padding:6px 8px;border-bottom:1px solid #e5e7eb;text-align:right;font-weight:700;color:{pct_color(r['기간수익률%'])};'>{fmt_pct(r['기간수익률%'])}</td>"
        f"<td style='padding:6px 8px;border-bottom:1px solid #e5e7eb;text-align:right;font-weight:700;color:#b45309;'>{r['거래량배수']:.1f}배</td>"
        f"<td style='padding:6px 8px;border-bottom:1px solid #e5e7eb;text-align:right;'>{fmt_marcap(r.get('기간거래대금_억'))}</td>"
        f"</tr>"
        for _, r in vol_surge.iterrows()
    )

    def make_flow_rows(sub, col):
        return "".join(
            f"<tr>"
            f"<td style='padding:6px 8px;border-bottom:1px solid #e5e7eb;'>{html.escape(str(r['업종구분']))}</td>"
            f"<td style='padding:6px 8px;border-bottom:1px solid #e5e7eb;'>{stock_link(r)}</td>"
            f"<td style='padding:6px 8px;border-bottom:1px solid #e5e7eb;text-align:right;color:{pct_color(r.get('기간수익률%'))};'>{fmt_pct(r.get('기간수익률%'))}</td>"
            f"<td style='padding:6px 8px;border-bottom:1px solid #e5e7eb;text-align:right;font-weight:700;color:{pct_color(r[col])};'>{fmt_flow_eok(r[col])}억</td>"
            f"</tr>"
            for _, r in sub.iterrows()
        )

    gain_box = f"""
    <div class="summary-box">
      <h3 style="color:#dc2626;margin:0 0 10px 0;font-size:15px;">▲ {unit_ko} 상승률 상위 종목 TOP {n_show}</h3>
      <table style="width:100%;border-collapse:collapse;font-size:13px;">
        <thead><tr style="background:#f1f5f9;"><th style="padding:7px 8px;text-align:left;">업종</th><th style="padding:7px 8px;text-align:left;">종목명</th><th style="padding:7px 8px;text-align:right;">종가</th><th style="padding:7px 8px;text-align:right;">{unit_ko}</th><th style="padding:7px 8px;text-align:right;">거래량</th></tr></thead>
        <tbody>{make_ret_rows(top_gainers)}</tbody>
      </table>
    </div>"""

    lose_box = f"""
    <div class="summary-box">
      <h3 style="color:#2563eb;margin:0 0 10px 0;font-size:15px;">▼ {unit_ko} 하락률 상위 종목 TOP {n_show}</h3>
      <table style="width:100%;border-collapse:collapse;font-size:13px;">
        <thead><tr style="background:#f1f5f9;"><th style="padding:7px 8px;text-align:left;">업종</th><th style="padding:7px 8px;text-align:left;">종목명</th><th style="padding:7px 8px;text-align:right;">종가</th><th style="padding:7px 8px;text-align:right;">{unit_ko}</th><th style="padding:7px 8px;text-align:right;">거래량</th></tr></thead>
        <tbody>{make_ret_rows(top_losers)}</tbody>
      </table>
    </div>"""

    vol_box = f"""
    <div class="summary-box">
      <h3 style="color:#b45309;margin:0 0 10px 0;font-size:15px;">⚡ {unit_ko} 거래량 급증 종목 TOP {n_show}</h3>
      <table style="width:100%;border-collapse:collapse;font-size:13px;">
        <thead><tr style="background:#f1f5f9;"><th style="padding:7px 8px;text-align:left;">업종</th><th style="padding:7px 8px;text-align:left;">종목명</th><th style="padding:7px 8px;text-align:right;">{unit_ko}</th><th style="padding:7px 8px;text-align:right;">거래량배수</th><th style="padding:7px 8px;text-align:right;">누적거래대금</th></tr></thead>
        <tbody>{vol_rows}</tbody>
      </table>
    </div>"""

    frgn_box = f"""
    <div class="summary-box">
      <h3 style="color:#1b365d;margin:0 0 10px 0;font-size:15px;">🌐 {unit_ko} 외국인 순매수 상위 TOP {n_show}</h3>
      <table style="width:100%;border-collapse:collapse;font-size:13px;">
        <thead><tr style="background:#f1f5f9;"><th style="padding:7px 8px;text-align:left;">업종</th><th style="padding:7px 8px;text-align:left;">종목명</th><th style="padding:7px 8px;text-align:right;">{unit_ko}</th><th style="padding:7px 8px;text-align:right;">외국인 누적</th></tr></thead>
        <tbody>{make_flow_rows(top_foreign, '외국인_억')}</tbody>
      </table>
    </div>"""

    org_box = f"""
    <div class="summary-box">
      <h3 style="color:#1b365d;margin:0 0 10px 0;font-size:15px;">🏦 {unit_ko} 기관 순매수 상위 TOP {n_show}</h3>
      <table style="width:100%;border-collapse:collapse;font-size:13px;">
        <thead><tr style="background:#f1f5f9;"><th style="padding:7px 8px;text-align:left;">업종</th><th style="padding:7px 8px;text-align:left;">종목명</th><th style="padding:7px 8px;text-align:right;">{unit_ko}</th><th style="padding:7px 8px;text-align:right;">기관 누적</th></tr></thead>
        <tbody>{make_flow_rows(top_organ, '기관_억')}</tbody>
      </table>
    </div>"""

    if for_email:
        return (
            f"<div style='margin-top:16px;'>{gain_box}</div>"
            f"<div style='margin-top:16px;'>{lose_box}</div>"
            f"<div style='margin-top:16px;'>{vol_box}</div>"
            f"<div style='margin-top:16px;'>{frgn_box}</div>"
            f"<div style='margin-top:16px;'>{org_box}</div>"
        )

    return f"""
    <div class="summary-grid" style="margin-bottom:18px;">
      {gain_box}
      {lose_box}
    </div>
    <div class="summary-grid" style="margin-bottom:18px;">
      {frgn_box}
      {org_box}
    </div>
    <div>
      {vol_box}
    </div>
    """


def build_periodic_html(
    df: pd.DataFrame,
    sector_df: pd.DataFrame,
    payload: dict,
    mode: str,
    period_label: str,
    unique_count: int,
) -> str:
    unit_ko = "주간" if mode == "weekly" else "월간"
    aux_label = "1M" if mode == "weekly" else "3M"
    c_range = 10 if mode == "weekly" else 20

    top_bot_html = render_top_bot_sectors_html(sector_df, unit_ko, for_email=False)
    unique_df = df.drop_duplicates(subset=["종목코드"])
    rankings_html = render_stock_rankings_html(unique_df, unit_ko, for_email=False)

    def make_p_sector_rows(sdf: pd.DataFrame, m: str) -> list[str]:
        is_eq = (m == "eq")
        rk_c = "산술순위" if is_eq else "주도순위"
        qd_c = "산술국면" if is_eq else "국면"
        rm_c = "산술평균수익률%" if is_eq else "시총가중수익률%"
        ra_c = "보조산술수익률%" if is_eq else "보조가중수익률%"
        rs_c = "산술_RS%" if is_eq else "RS%"
        out = []
        for _, r in sdf.sort_values(rk_c, ascending=True).iterrows():
            out.append(
                f"""<tr>
                    <td style="text-align:center;font-weight:700;" data-val="{int(r[rk_c])}">{int(r[rk_c])}</td>
                    <td data-str="{html.escape(str(r['업종구분']))}">{render_sector_trigger(r['업종구분'], False)} {quad_badge_html(str(r[qd_c]))}</td>
                    <td data-str="{html.escape(str(r['대장주']))}">{html.escape(str(r['대장주']))}</td>
                    <td style="text-align:right;" data-val="{safe_data_val(r['합산시총_억'], 0)}">{fmt_marcap(r['합산시총_억'])}</td>
                    <td style="text-align:right;color:{pct_color(r['시총증감_억'])}" data-val="{safe_data_val(r['시총증감_억'], 0)}">{fmt_marcap_delta(r['시총증감_억'])}</td>
                    <td style="text-align:right;font-weight:700;color:{pct_color(r[rm_c])}" data-val="{safe_data_val(r[rm_c])}">{fmt_pct(r[rm_c])}</td>
                    <td style="text-align:right;color:{pct_color(r[ra_c])}" data-val="{safe_data_val(r[ra_c])}">{fmt_pct(r[ra_c])}</td>
                    <td style="text-align:right;color:{pct_color(r.get(rs_c))}" data-val="{safe_data_val(r.get(rs_c))}">{fmt_pct(r.get(rs_c))}</td>
                    <td style="text-align:right;" data-val="{safe_data_val(r['거래대금비중%'], 0)}">{r['거래대금비중%']:.1f}%</td>
                    <td style="text-align:right;font-weight:700;" data-val="{safe_data_val(r['거래대금배수'], 0)}">{fmt_vol(r['거래대금배수'])}</td>
                    <td style="text-align:center;" data-val="{safe_data_val(r['상승비율%'], 0)}">{int(r['상승종목수'])}/{int(r['종목수'])} ({r['상승비율%']:.0f}%)</td>
                </tr>"""
            )
        return out

    sector_rows_w = make_p_sector_rows(sector_df, "w")
    sector_rows_eq = make_p_sector_rows(sector_df, "eq")

    payload_json = json.dumps(payload, ensure_ascii=False)
    header_bg = "#1e3a5f" if mode == "weekly" else "#312e81"

    return f"""<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>한국 주식 업종별 {unit_ko} 리포트 ({period_label})</title>
<script src="https://cdn.plot.ly/plotly-2.32.0.min.js"></script>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Malgun Gothic", sans-serif; margin: 0; background: #f3f6fa; color: #1f2937; }}
  .container {{ max-width: 1380px; margin: 0 auto; padding: 20px; }}
  .header {{ background: {header_bg}; color: #fff; padding: 24px; border-radius: 12px; margin-bottom: 20px; }}
  .header h1 {{ margin: 0 0 8px 0; font-size: 22px; }}
  .header p {{ margin: 0; font-size: 13px; color: #cbd5e1; }}
  .site-bar {{ margin-top: 10px; font-size: 13px; color: #e2e8f0; }}
  .site-bar a {{ color: #93c5fd; font-weight: 600; text-decoration: underline; }}
  .card {{ background: #fff; border-radius: 12px; padding: 18px; margin-bottom: 20px; box-shadow: 0 2px 8px rgba(0,0,0,0.05); overflow-x: auto; }}
  h2 {{ margin: 0 0 14px 0; font-size: 17px; color: #1b365d; border-left: 4px solid {header_bg}; padding-left: 10px; }}
  .sub-note {{ font-size: 12px; color: #64748b; margin: -8px 0 14px 14px; }}
  .summary-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(460px, 1fr)); gap: 18px; }}
  .summary-box {{ background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 10px; padding: 14px; overflow-x: auto; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 13px; white-space: nowrap; }}
  th {{ background: #e8eef5; color: #1b365d; padding: 10px 8px; border-bottom: 2px solid #cbd5e1; text-align: center; cursor: pointer; user-select: none; }}
  th:hover {{ background: #dce6f2; }}
  td {{ padding: 8px; border-bottom: 1px solid #e5e7eb; }}
  tr:hover {{ background: #f1f5f9; }}
  a {{ color: #1d4ed8; text-decoration: none; font-weight: 600; }}
  a:hover {{ text-decoration: underline; }}
  .sector-link-btn {{ background: none; border: none; padding: 0; font: inherit; color: #1d4ed8; cursor: pointer; text-align: left; text-decoration: underline; text-underline-offset: 2px; }}
  .sector-link-btn:hover {{ color: #1e3a8a; }}
  .badge {{ background: #f59e0b; color: #fff; font-size: 11px; padding: 2px 6px; border-radius: 4px; margin-left: 4px; }}
  .mkt-badge {{ display: inline-block; font-size: 11px; font-weight: 700; padding: 2px 6px; border-radius: 4px; }}
  .mkt-kospi {{ background: #dbeafe; color: #1d4ed8; }}
  .mkt-kosdaq {{ background: #dcfce7; color: #15803d; }}
  .mkt-etc {{ background: #e5e7eb; color: #4b5563; }}
  .nav-link {{ display: inline-block; margin-top: 10px; color: #93c5fd; font-size: 13px; }}
  .mkt-tabs {{ display: inline-flex; border: 1px solid #cbd5e1; border-radius: 8px; overflow: hidden; }}
  .mkt-btn {{ border: none; background: #fff; color: #334155; padding: 6px 11px; font-size: 12px; font-weight: 600; cursor: pointer; }}
  .mkt-btn + .mkt-btn {{ border-left: 1px solid #cbd5e1; }}
  .mkt-btn.active {{ background: {header_bg}; color: #fff; }}
  .modal-backdrop {{ display: none; position: fixed; inset: 0; background: rgba(15, 23, 42, 0.58); z-index: 9999; align-items: center; justify-content: center; padding: 18px; }}
  .modal-backdrop.open {{ display: flex; }}
  .modal-box {{ background: #fff; border-radius: 12px; width: 100%; max-width: 1180px; max-height: 85vh; display: flex; flex-direction: column; box-shadow: 0 20px 50px rgba(0,0,0,0.25); overflow: hidden; }}
  .modal-header {{ background: {header_bg}; color: #fff; padding: 14px 18px; display: flex; align-items: center; justify-content: space-between; gap: 12px; }}
  .modal-header h3 {{ margin: 0; font-size: 17px; }}
  .modal-meta {{ font-size: 12px; color: #cbd5e1; margin-top: 4px; }}
  .modal-close {{ background: rgba(255,255,255,0.15); border: none; color: #fff; width: 32px; height: 32px; border-radius: 8px; font-size: 18px; cursor: pointer; }}
  .modal-body {{ padding: 16px; overflow: auto; }}
</style>
</head>
<body>
<div class="container">
  <div class="header">
    <h1>한국 주식 업종별 {unit_ko} 분석 리포트</h1>
    <p>분석 기간: {period_label} | 생성 시각: {RUN_TIME_STR} | 분석 종목(중복 제외): {unique_count}개</p>
    <div class="site-bar">리포트 아카이브 사이트: <a href="{SITE_BASE_URL}" target="_blank" rel="noopener">{SITE_BASE_URL}</a></div>
    <a class="nav-link" href="{SITE_BASE_URL}">← 일일·주간·월간 전체 리포트 목록 보기</a>
  </div>

  <div class="card">
    <h2>1. {unit_ko} 강세 · 약세 업종 TOP 7</h2>
    <div class="sub-note">업종명을 클릭하면 해당 업종 소속 종목의 {unit_ko} 성과를 팝업으로 확인할 수 있습니다.</div>
    {top_bot_html}
  </div>

  <div class="card">
    <h2>2. {unit_ko} 시가총액 히트맵 (크기: 시가총액 / 색상: {unit_ko} 등락률)</h2>
    <div id="treemapChart" style="width:100%;height:520px;"></div>
  </div>

  <div class="card">
    <h2>3. {unit_ko} 상승률 · 하락률 · 외국인/기관 순매수 · 거래량 급증 종목</h2>
    {rankings_html}
  </div>

  <div class="card">
    <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px;margin-bottom:10px;">
      <h2 style="margin:0;">4. 전체 업종별 {unit_ko} 주도력 · 시총 · 관심도 분석 (헤더 클릭 시 정렬)</h2>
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
          <th onclick="sortTableById('sectorTableW', 1, true)">업종 / 국면 ⇅</th>
          <th onclick="sortTableById('sectorTableW', 2, true)">대장주 ⇅</th>
          <th onclick="sortTableById('sectorTableW', 3, false)">합산시총 ⇅</th>
          <th onclick="sortTableById('sectorTableW', 4, false)">{unit_ko} 시총증감 ⇅</th>
          <th onclick="sortTableById('sectorTableW', 5, false)">가중 {unit_ko} ⇅</th>
          <th onclick="sortTableById('sectorTableW', 6, false)">가중 {aux_label} ⇅</th>
          <th onclick="sortTableById('sectorTableW', 7, false)">RS(코스피비) ⇅</th>
          <th onclick="sortTableById('sectorTableW', 8, false)">거래대금비중 ⇅</th>
          <th onclick="sortTableById('sectorTableW', 9, false)">유입배수 ⇅</th>
          <th onclick="sortTableById('sectorTableW', 10, false)">상승확산 ⇅</th>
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
          <th onclick="sortTableById('sectorTableEq', 1, true)">업종 / 국면 ⇅</th>
          <th onclick="sortTableById('sectorTableEq', 2, true)">대장주 ⇅</th>
          <th onclick="sortTableById('sectorTableEq', 3, false)">합산시총 ⇅</th>
          <th onclick="sortTableById('sectorTableEq', 4, false)">{unit_ko} 시총증감 ⇅</th>
          <th onclick="sortTableById('sectorTableEq', 5, false)">평균 {unit_ko} ⇅</th>
          <th onclick="sortTableById('sectorTableEq', 6, false)">평균 {aux_label} ⇅</th>
          <th onclick="sortTableById('sectorTableEq', 7, false)">평균RS(코스피비) ⇅</th>
          <th onclick="sortTableById('sectorTableEq', 8, false)">거래대금비중 ⇅</th>
          <th onclick="sortTableById('sectorTableEq', 9, false)">유입배수 ⇅</th>
          <th onclick="sortTableById('sectorTableEq', 10, false)">상승확산 ⇅</th>
        </tr>
      </thead>
      <tbody>
        {"".join(sector_rows_eq)}
      </tbody>
    </table>
  </div>
</div>

<!-- 업종 소속 종목 팝업 -->
<div id="sectorModal" class="modal-backdrop" onclick="if(event.target===this) closeSectorModal()">
  <div class="modal-box" role="dialog" aria-modal="true">
    <div class="modal-header">
      <div>
        <h3 id="modalSectorTitle">업종 상세</h3>
        <div class="modal-meta" id="modalSectorMeta"></div>
      </div>
      <button type="button" class="modal-close" onclick="closeSectorModal()">✕</button>
    </div>
    <div class="modal-body">
      <table id="modalStockTable">
        <thead>
          <tr>
            <th>시장</th>
            <th>기업명</th>
            <th onclick="sortTableById('modalStockTable', 2, false)">시가총액 ⇅</th>
            <th>종가</th>
            <th onclick="sortTableById('modalStockTable', 4, false)">{unit_ko} ⇅</th>
            <th>{aux_label}</th>
            <th onclick="sortTableById('modalStockTable', 6, false)">외국인(억) ⇅</th>
            <th onclick="sortTableById('modalStockTable', 7, false)">기관(억) ⇅</th>
            <th onclick="sortTableById('modalStockTable', 8, false)">거래량배수 ⇅</th>
          </tr>
        </thead>
        <tbody></tbody>
      </table>
    </div>
  </div>
</div>

<script>
const REPORT_DATA = {payload_json};

(function renderTreemap() {{
  const tm = REPORT_DATA.treemap;
  const trace = {{
    type: "treemap",
    ids: tm.ids,
    labels: tm.labels,
    parents: tm.parents,
    values: tm.values,
    text: tm.texts,
    textinfo: "label+text",
    hovertemplate: "<b>%{{label}}</b><br>%{{text}}<extra></extra>",
    marker: {{
      colors: tm.colors,
      colorscale: [[0, "#1d4ed8"], [0.5, "#f1f5f9"], [1, "#dc2626"]],
      cmid: 0,
      cmin: -{c_range},
      cmax: {c_range},
      line: {{ width: 1, color: "#ffffff" }}
    }}
  }};
  Plotly.newPlot("treemapChart", [trace], {{
    margin: {{ t: 10, l: 6, r: 6, b: 6 }}
  }}, {{ responsive: true, displayModeBar: false }});
}})();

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

function openSectorModal(secName) {{
  const items = (REPORT_DATA.modal_stocks || {{}})[secName] || [];
  const tbody = document.querySelector("#modalStockTable tbody");
  tbody.innerHTML = "";
  items.forEach(it => {{
    const mktCls = it.market === "KOSPI" ? "mkt-kospi" : (it.market === "KOSDAQ" ? "mkt-kosdaq" : "mkt-etc");
    const badge = it.leader ? '<span class="badge">대장</span>' : "";
    const url = it.code ? ("https://finance.naver.com/item/main.naver?code=" + it.code) : "#";
    const tr = document.createElement("tr");
    if (it.leader) tr.style.background = "#fef9e7";
    tr.innerHTML =
      '<td style="text-align:center;"><span class="mkt-badge ' + mktCls + '">' + it.market + '</span></td>' +
      '<td><a href="' + url + '" target="_blank" rel="noopener">' + it.name + '</a> ' + badge + '</td>' +
      '<td style="text-align:right;" data-val="' + it.marcap_val + '">' + it.marcap + '</td>' +
      '<td style="text-align:right;">' + it.close + '</td>' +
      '<td style="text-align:right;font-weight:700;color:' + it.ret_color + ';" data-val="' + it.ret_val + '">' + it.ret + '</td>' +
      '<td style="text-align:right;color:' + it.aux_color + ';">' + it.aux + '</td>' +
      '<td style="text-align:right;font-weight:600;color:' + it.f_color + ';" data-val="' + it.f_val + '">' + it.f_eok + '</td>' +
      '<td style="text-align:right;font-weight:600;color:' + it.o_color + ';" data-val="' + it.o_val + '">' + it.o_eok + '</td>' +
      '<td style="text-align:right;" data-val="' + it.vol_val + '">' + it.vol_ratio + '</td>';
    tbody.appendChild(tr);
  }});
  document.getElementById("modalSectorTitle").innerText = secName + " — 소속 종목 (" + items.length + "개)";
  const sm = (REPORT_DATA.sector_meta || {{}})[secName];
  document.getElementById("modalSectorMeta").innerText = sm
    ? ("주도 " + sm.rank + "위 (" + sm.quad + ") | 합산시총 " + sm.marcap + " (" + sm.delta + ") | 가중 수익률 " + sm.ret + " | 유입배수 " + sm.tv_ratio + " | 상승확산 " + sm.breadth)
    : ("총 " + items.length + "개 종목");
  document.getElementById("sectorModal").classList.add("open");
  document.body.style.overflow = "hidden";
}}

function closeSectorModal() {{
  document.getElementById("sectorModal").classList.remove("open");
  document.body.style.overflow = "";
}}

function setSummarySectorMode(mode) {{
  const isEq = (mode === "eq");
  document.getElementById("topSecBodyW").style.display = isEq ? "none" : "";
  document.getElementById("topSecBodyEq").style.display = isEq ? "" : "none";
  document.getElementById("botSecBodyW").style.display = isEq ? "none" : "";
  document.getElementById("botSecBodyEq").style.display = isEq ? "" : "none";
  document.getElementById("topSecTitle").innerText = isEq ? "▲ {unit_ko} 강세 업종 TOP 7 (산술평균)" : "▲ {unit_ko} 강세 업종 TOP 7 (시총가중)";
  document.getElementById("botSecTitle").innerText = isEq ? "▼ {unit_ko} 약세 업종 TOP 7 (산술평균)" : "▼ {unit_ko} 약세 업종 TOP 7 (시총가중)";
  document.querySelectorAll(".sum-col-ret").forEach(el => el.innerText = isEq ? "평균 {unit_ko}" : "가중 {unit_ko}");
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

document.addEventListener("keydown", e => {{ if (e.key === "Escape") closeSectorModal(); }});
</script>
</body>
</html>"""


def build_periodic_email_html(
    df: pd.DataFrame,
    sector_df: pd.DataFrame,
    mode: str,
    period_label: str,
    page_url: str,
    unique_count: int,
) -> str:
    unit_ko = "주간" if mode == "weekly" else "월간"
    top_bot_html = render_top_bot_sectors_html(sector_df, unit_ko, for_email=True)
    unique_df = df.drop_duplicates(subset=["종목코드"])
    rankings_html = render_stock_rankings_html(unique_df, unit_ko, for_email=True)

    # 전체 업종별 주도력 상위 10개 요약
    lead_rows = "".join(
        f"<tr>"
        f"<td style='padding:6px 8px;border-bottom:1px solid #e5e7eb;text-align:center;font-weight:700;'>{int(r['주도순위'])}</td>"
        f"<td style='padding:6px 8px;border-bottom:1px solid #e5e7eb;'><strong>{html.escape(str(r['업종구분']))}</strong> {quad_badge_html(str(r['국면']))}</td>"
        f"<td style='padding:6px 8px;border-bottom:1px solid #e5e7eb;text-align:right;font-weight:700;color:{pct_color(r['시총가중수익률%'])};'>{fmt_pct(r['시총가중수익률%'])}</td>"
        f"<td style='padding:6px 8px;border-bottom:1px solid #e5e7eb;text-align:right;color:{pct_color(r['시총증감_억'])};'>{fmt_marcap_delta(r['시총증감_억'])}</td>"
        f"<td style='padding:6px 8px;border-bottom:1px solid #e5e7eb;text-align:right;'>{fmt_vol(r['거래대금배수'])}</td>"
        f"<td style='padding:6px 8px;border-bottom:1px solid #e5e7eb;text-align:center;'>{int(r['상승종목수'])}/{int(r['종목수'])}</td>"
        f"</tr>"
        for _, r in sector_df.head(10).iterrows()
    )

    return f"""<html><body style="font-family:'Malgun Gothic',sans-serif;color:#1f2937;line-height:1.5;">
    <div style="max-width:740px;margin:0 auto;padding:16px;">
      <h2 style="color:#1b365d;border-bottom:2px solid #1b365d;padding-bottom:8px;">한국 주식 업종별 {unit_ko} 리포트 ({period_label})</h2>
      <p style="font-size:13px;color:#6b7280;">생성 시각: {RUN_TIME_STR} | 분석 종목(중복 제외): {unique_count}개</p>
      <div style="margin:16px 0;padding:14px;background:#f8fafc;border:1px solid #cbd5e1;border-radius:8px;">
        <div style="margin-bottom:8px;">
          <a href="{page_url}" style="display:inline-block;background:#1b365d;color:#ffffff;padding:10px 18px;border-radius:6px;text-decoration:none;font-weight:bold;">{unit_ko} 웹 리포트(히트맵 · 전체 업종 정렬) 보기 →</a>
        </div>
        <div style="font-size:13px;color:#334155;">전체 아카이브: <a href="{SITE_BASE_URL}" style="color:#1d4ed8;font-weight:600;">{SITE_BASE_URL}</a></div>
      </div>
      {top_bot_html}
      <h3 style="color:#1b365d;margin-top:20px;margin-bottom:8px;">■ {unit_ko} 주도 업종 TOP 10 (주도력 · 시총증감 · 유입배수)</h3>
      <table style="width:100%;border-collapse:collapse;font-size:13px;">
        <thead><tr style="background:#e8eef5;color:#1b365d;"><th style="padding:7px;text-align:center;">순위</th><th style="padding:7px;text-align:left;">업종 / 국면</th><th style="padding:7px;text-align:right;">가중 {unit_ko}</th><th style="padding:7px;text-align:right;">시총증감</th><th style="padding:7px;text-align:right;">유입배수</th><th style="padding:7px;text-align:center;">확산</th></tr></thead>
        <tbody>{lead_rows}</tbody>
      </table>
      {rankings_html}
      <p style="font-size:12px;color:#9ca3af;margin-top:22px;">※ 첨부된 HTML 파일 또는 상단 링크({SITE_BASE_URL})에서 {unit_ko} 시가총액 히트맵과 전체 57개 업종별 정렬·팝업을 이용할 수 있습니다.</p>
    </div></body></html>"""


def update_unified_archive_index():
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

    btns = []
    if os.path.exists("docs/latest.html"):
        btns.append('<a class="latest-btn" href="latest.html">최신 일일 리포트</a>')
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


def send_gmail(subject: str, html_body: str, attachment_path: str, attachment_name: str):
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
        part = MIMEApplication(f.read(), Name=attachment_name)
        part["Content-Disposition"] = f'attachment; filename="{attachment_name}"'
        msg.attach(part)

    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as smtp:
        smtp.login(gmail_user, gmail_pw)
        smtp.sendmail(gmail_user, recipients, msg.as_string())
    print(f"[OK] 이메일 발송 완료 -> {recipients}")


def run_periodic_report(mode: str):
    event_name = os.environ.get("GITHUB_EVENT_NAME", "")
    # 월간 스케줄(28~31일 실행) 시 매달 마지막 날이 아니면 종료 (수동 실행은 항상 실행)
    if mode == "monthly" and event_name == "schedule" and not is_last_day_of_month(NOW_KST):
        print(f"[INFO] 오늘({TODAY_STR})은 월말이 아니므로 월간 리포트 자동 발행을 건너뜁니다.")
        return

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

    lookback_cal_days = 150 if mode == "weekly" else 240
    start_date = (NOW_KST - timedelta(days=lookback_cal_days)).strftime("%Y-%m-%d")
    unique_codes = [c for c in df["종목코드"].unique() if c]

    kospi_ret = fetch_kospi_period_ret(start_date, mode)

    # 개별 종목 기간 지표 + 메타 보완
    metrics_cache = {}
    for code in unique_codes:
        m = fetch_stock_period_metrics(code, start_date, mode)
        if m:
            metrics_cache[code] = m
        meta = code_meta.get(code, {})
        if not meta.get("market") or meta.get("market") == "기타" or meta.get("marcap_eok") is None:
            fb = fetch_naver_basic_meta(code)
            code_meta[code] = {
                "market": meta.get("market") if meta.get("market") not in (None, "", "기타") else fb["market"],
                "marcap_eok": meta.get("marcap_eok") if meta.get("marcap_eok") is not None else fb["marcap_eok"],
            }

    for col in [
        "기준일", "종가", "기간수익률%", "보조수익률%", "기간거래량",
        "거래량배수", "기간거래대금_억", "일평균거래대금_억", "기준일평균거래대금_억", "거래대금배수",
    ]:
        df[col] = df["종목코드"].map(lambda c: metrics_cache.get(c, {}).get(col))

    df["시장구분"] = df["종목코드"].map(lambda c: code_meta.get(c, {}).get("market", "기타"))
    df["시가총액_억"] = df["종목코드"].map(lambda c: code_meta.get(c, {}).get("marcap_eok"))

    market_dates = df["기준일"].dropna()
    last_date_str = market_dates.mode().iloc[0] if not market_dates.empty else TODAY_STR
    last_dt = pd.Timestamp(last_date_str)
    start_dt, end_dt, period_id, period_label = get_period_window(last_dt, mode)

    # 기간 누적 외국인/기관 순매수 병렬 조회
    flows = fetch_all_period_flows(
        unique_codes, metrics_cache, start_dt.strftime("%Y-%m-%d"), end_dt.strftime("%Y-%m-%d"), mode
    )
    for col in ["외국인_억", "기관_억", "외국인_주", "기관_주"]:
        df[col] = df["종목코드"].map(lambda c: flows.get(c, {}).get(col))

    # 업종별 집계
    sector_records = []
    for sec, grp in df.groupby("업종구분", sort=False):
        leaders = grp[grp["대장주여부"].fillna("").str.strip() == "대장"]
        leader_name = leaders["기업명"].iloc[0] if not leaders.empty else "-"

        sum_marcap = round(float(grp["시가총액_억"].fillna(0.0).sum()), 1)
        delta_marcap = calc_marcap_delta(grp, "기간수익률%")
        w_main = weighted_return(grp, "기간수익률%")
        w_aux = weighted_return(grp, "보조수익률%")
        eq_main = equal_return(grp, "기간수익률%")
        eq_aux = equal_return(grp, "보조수익률%")

        tv_sum = round(float(grp["기간거래대금_억"].fillna(0.0).sum()), 1)
        tv_avg_sum = float(grp["일평균거래대금_억"].fillna(0.0).sum())
        tv_base_sum = float(grp["기준일평균거래대금_억"].fillna(0.0).sum())
        tv_ratio = round(tv_avg_sum / tv_base_sum, 2) if tv_base_sum > 0 else 1.0

        valid = grp["기간수익률%"].dropna()
        up_cnt = int((valid > 0).sum())
        tot_cnt = len(grp)
        breadth = round((up_cnt / len(valid)) * 100.0, 1) if len(valid) > 0 else 0.0

        rs = round(w_main - kospi_ret, 2) if (w_main is not None and kospi_ret is not None) else None
        rs_eq = round(eq_main - kospi_ret, 2) if (eq_main is not None and kospi_ret is not None) else None
        score = calc_period_score(w_main, w_aux, tv_ratio, breadth)
        score_eq = calc_period_score(eq_main, eq_aux, tv_ratio, breadth)
        quad = classify_quadrant(w_aux, w_main)
        quad_eq = classify_quadrant(eq_aux, eq_main)

        sector_records.append({
            "업종구분": sec,
            "대장주": leader_name,
            "합산시총_억": sum_marcap,
            "시총증감_억": delta_marcap,
            "시총가중수익률%": w_main,
            "보조가중수익률%": w_aux,
            "산술평균수익률%": eq_main,
            "보조산술수익률%": eq_aux,
            "RS%": rs,
            "산술_RS%": rs_eq,
            "기간거래대금_억": tv_sum,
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

    total_tv = sector_df["기간거래대금_억"].sum()
    sector_df["거래대금비중%"] = (
        (sector_df["기간거래대금_억"] / total_tv * 100.0).round(2) if total_tv > 0 else 0.0
    )

    unit_ko = "주간" if mode == "weekly" else "월간"
    unique_count = df["종목코드"].nunique()
    payload = build_treemap_payload(df, sector_df, unit_ko)

    # HTML 저장
    sub_dir = "weekly" if mode == "weekly" else "monthly"
    os.makedirs(f"docs/{sub_dir}", exist_ok=True)
    report_path = f"docs/{sub_dir}/{period_id}.html"
    latest_path = f"docs/{sub_dir}_latest.html"

    full_html = build_periodic_html(df, sector_df, payload, mode, period_label, unique_count)
    with open(report_path, "w", encoding="utf-8") as fp:
        fp.write(full_html)
    with open(latest_path, "w", encoding="utf-8") as fp:
        fp.write(full_html)
    update_unified_archive_index()
    print(f"[OK] {unit_ko} 리포트 생성 완료: {report_path}")

    # 이메일 발송
    page_url = f"{SITE_BASE_URL}{sub_dir}/{period_id}.html"
    top_sec_name = sector_df.iloc[0]["업종구분"] if not sector_df.empty else ""
    subject = f"[주식{unit_ko}리포트] {period_id} 주도 업종 1위: {top_sec_name}"
    email_html = build_periodic_email_html(df, sector_df, mode, period_label, page_url, unique_count)
    send_gmail(subject, email_html, report_path, f"{period_id}_{mode}.html")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["weekly", "monthly"], default=os.environ.get("REPORT_MODE", "weekly"))
    args = parser.parse_args()
    run_periodic_report(args.mode)
