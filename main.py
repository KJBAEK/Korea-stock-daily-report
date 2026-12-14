import os
import re
import glob
import html
import smtplib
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

# 주요 지수 정의 (이름, 지역구분, FDR/Yahoo 조회용 심볼 후보, 네이버/야후 링크)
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


def load_krx_meta() -> tuple[dict, dict]:
    """
    KRX 전체 상장 종목 메타 정보 조회:
    - name_map: 종목명 -> 6자리 종목코드
    - code_meta: 6자리 종목코드 -> {'market': 'KOSPI'/'KOSDAQ', 'marcap_eok': float(억원)}
    """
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
                    # Marcap은 원 단위 -> 억원 단위 변환
                    marcap_eok = round(val / 1e8, 1) if val > 1e7 else round(val, 1)
                except Exception:
                    marcap_eok = None
            prev = code_meta.get(code, {})
            code_meta[code] = {
                "market": mkt if mkt != "기타" else prev.get("market", "기타"),
                "marcap_eok": marcap_eok if marcap_eok is not None else prev.get("marcap_eok"),
            }

    # 1차: FinanceDataReader KRX 전체 리스팅 (Market, Marcap 포함)
    try:
        krx = fdr.StockListing("KRX")
        ingest_df(krx)
    except Exception as e:
        print(f"[WARN] FDR StockListing(KRX) 실패: {e}")

    # 2차: 누락 보완용 KOSPI / KOSDAQ 개별 조회
    if not code_meta:
        for mkt_name in ("KOSPI", "KOSDAQ"):
            try:
                ingest_df(fdr.StockListing(mkt_name), default_market=mkt_name)
            except Exception as e:
                print(f"[WARN] FDR StockListing({mkt_name}) 실패: {e}")

    # 3차: KRX KIND 상장법인 목록 폴백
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
    """네이버 금융 자동완성 API로 종목코드 단건 조회"""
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
    """KRX 리스팅에서 누락된 종목의 시장구분·시가총액(억원)을 네이버 모바일 API로 보완"""
    meta = {"market": "기타", "marcap_eok": None}
    try:
        url = f"https://m.stock.naver.com/api/stock/{code}/basic"
        r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=10)
        if r.status_code != 200:
            return meta
        data = r.json()
        ex_name = data.get("stockExchangeType", {}).get("name", "") or data.get("marketName", "")
        meta["market"] = normalize_market(ex_name)

        # integration API에서 시가총액(억원) 조회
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


def calc_returns_from_series(df: pd.DataFrame, is_index: bool = False) -> dict | None:
    """OHLCV DataFrame에서 수익률(1D/1W/1M/3M/6M) 및 기술적 지표 계산"""
    if df is None or len(df) < 2:
        return None
    df = df.dropna(subset=["Close"])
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
    }


def fetch_yahoo_chart_df(yahoo_symbol: str) -> pd.DataFrame | None:
    """Yahoo Finance Chart API 직접 조회 (FDR 지수 조회 실패 시 폴백)"""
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
    """주요 국내·미국 지수 6종 조회 (미국은 KST 21:00 기준 자연스럽게 전일 종가 반영)"""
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

        row = {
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
        }
        results.append(row)
    return results


def fetch_stock_metrics(code: str, start_date: str):
    """개별 종목 시세 조회 및 기술적 지표 계산"""
    try:
        df = fdr.DataReader(code, start_date)
        return calc_returns_from_series(df, is_index=False)
    except Exception as e:
        print(f"[WARN] 시세 조회 실패 ({code}): {e}")
        return None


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
    """시가총액(억원)을 가독성 높은 조/억 단위로 표기"""
    if pd.isna(eok_val) or eok_val is None or eok_val <= 0:
        return "-"
    val = float(eok_val)
    if val >= 10000.0:
        return f"{val / 10000.0:,.1f}조"
    return f"{int(round(val)):,}억"


def pct_color(val) -> str:
    if pd.isna(val) or val is None:
        return "#6b7280"
    if val > 0:
        return "#dc2626"  # 한국 증시 상승 빨강
    if val < 0:
        return "#2563eb"  # 한국 증시 하락 파랑
    return "#374151"


def safe_data_val(val, fallback: float = -999999.0) -> str:
    if pd.isna(val) or val is None:
        return str(fallback)
    return str(val)


def compute_summary_datasets(df: pd.DataFrame, sector_df: pd.DataFrame) -> dict:
    """메일 본문과 웹 리포트에 공통으로 들어갈 핵심 요약 4종 데이터 계산"""
    top_sectors = sector_df.head(5)
    bot_sectors = sector_df.tail(5).iloc[::-1]
    unique_df = df.drop_duplicates(subset=["종목코드"]).dropna(subset=["1D%"])
    top_movers = unique_df.sort_values("1D%", ascending=False).head(7)
    vol_surge = unique_df.dropna(subset=["거래량배수"]).sort_values("거래량배수", ascending=False).head(5)
    return {
        "unique_count": len(unique_df),
        "top_sectors": top_sectors,
        "bot_sectors": bot_sectors,
        "top_movers": top_movers,
        "vol_surge": vol_surge,
    }


def render_indices_table_html(indices_list: list[dict], for_email: bool = False) -> str:
    """주요 국내/미국 지수 현황 테이블 생성"""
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


def render_summary_tables_html(summary: dict, for_email: bool = False) -> str:
    """강세/약세 업종 TOP5(주간 등락률 포함), 상승률 TOP7, 거래량 급증 TOP5 HTML 블록 생성"""
    def make_sec_rows(sub):
        return "".join(
            f"<tr>"
            f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;'>{html.escape(str(r['업종구분']))}</td>"
            f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;'>{html.escape(str(r['대장주']))}</td>"
            f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;text-align:right;font-weight:700;color:{pct_color(r['업종평균_1D%'])};'>{fmt_pct(r['업종평균_1D%'])}</td>"
            f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;text-align:right;color:{pct_color(r['업종평균_1W%'])};'>{fmt_pct(r['업종평균_1W%'])}</td>"
            f"<td style='padding:7px 8px;border-bottom:1px solid #e5e7eb;text-align:right;color:{pct_color(r['대장주_1D%'])};'>{fmt_pct(r['대장주_1D%'])}</td>"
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
      <h3 style="color:#dc2626;margin:0 0 10px 0;font-size:15px;">▲ 강세 업종 TOP 5</h3>
      <table style="width:100%;border-collapse:collapse;font-size:13px;">
        <thead><tr style="background:#f1f5f9;"><th style="padding:7px 8px;text-align:left;">업종</th><th style="padding:7px 8px;text-align:left;">대장주</th><th style="padding:7px 8px;text-align:right;">업종 1D</th><th style="padding:7px 8px;text-align:right;">업종 1W</th><th style="padding:7px 8px;text-align:right;">대장주 1D</th></tr></thead>
        <tbody>{make_sec_rows(summary["top_sectors"])}</tbody>
      </table>
    </div>"""

    sec_bot_box = f"""
    <div class="summary-box">
      <h3 style="color:#2563eb;margin:0 0 10px 0;font-size:15px;">▼ 약세 업종 TOP 5</h3>
      <table style="width:100%;border-collapse:collapse;font-size:13px;">
        <thead><tr style="background:#f1f5f9;"><th style="padding:7px 8px;text-align:left;">업종</th><th style="padding:7px 8px;text-align:left;">대장주</th><th style="padding:7px 8px;text-align:right;">업종 1D</th><th style="padding:7px 8px;text-align:right;">업종 1W</th><th style="padding:7px 8px;text-align:right;">대장주 1D</th></tr></thead>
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
                <td data-str="{html.escape(str(r['업종구분']))}"><strong>{html.escape(str(r['업종구분']))}</strong></td>
                <td data-str="{html.escape(str(r['대장주']))}">{html.escape(str(r['대장주']))}</td>
                <td style="text-align:right;font-weight:700;color:{pct_color(r['업종평균_1D%'])}" data-val="{safe_data_val(r['업종평균_1D%'])}">{fmt_pct(r['업종평균_1D%'])}</td>
                <td style="text-align:right;font-weight:700;color:{pct_color(r['대장주_1D%'])}" data-val="{safe_data_val(r['대장주_1D%'])}">{fmt_pct(r['대장주_1D%'])}</td>
                <td style="text-align:right;font-weight:600;color:{pct_color(r['업종평균_1W%'])}" data-val="{safe_data_val(r['업종평균_1W%'])}">{fmt_pct(r['업종평균_1W%'])}</td>
                <td style="text-align:right;color:{pct_color(r['업종평균_1M%'])}" data-val="{safe_data_val(r['업종평균_1M%'])}">{fmt_pct(r['업종평균_1M%'])}</td>
                <td style="text-align:right;color:{pct_color(r['업종평균_3M%'])}" data-val="{safe_data_val(r['업종평균_3M%'])}">{fmt_pct(r['업종평균_3M%'])}</td>
                <td style="text-align:right;color:{pct_color(r['업종평균_6M%'])}" data-val="{safe_data_val(r['업종평균_6M%'])}">{fmt_pct(r['업종평균_6M%'])}</td>
                <td style="text-align:center;" data-val="{int(r['종목수'])}">{int(r['종목수'])}</td>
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
                <td style="text-align:right;color:{pct_color(r.get('MA20이격%'))}" data-val="{safe_data_val(r.get('MA20이격%'))}">{fmt_pct(r.get('MA20이격%'))}</td>
                <td style="text-align:right;color:{pct_color(r.get('52주고점대비%'))}" data-val="{safe_data_val(r.get('52주고점대비%'))}">{fmt_pct(r.get('52주고점대비%'))}</td>
                <td style="text-align:right;" data-val="{safe_data_val(r.get('거래량배수'), -1.0)}">{fmt_vol(r.get('거래량배수'))}</td>
            </tr>"""
        )

    indices_html_block = render_indices_table_html(indices_list, for_email=False)
    summary_html_block = render_summary_tables_html(summary, for_email=False)
    kospi_cnt = int((df["시장구분"] == "KOSPI").sum())
    kosdaq_cnt = int((df["시장구분"] == "KOSDAQ").sum())

    return f"""<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>한국 주식 업종별 일일 리포트 ({market_date})</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Malgun Gothic", sans-serif; margin: 0; background: #f3f6fa; color: #1f2937; }}
  .container {{ max-width: 1320px; margin: 0 auto; padding: 20px; }}
  .header {{ background: #1b365d; color: #fff; padding: 24px; border-radius: 12px; margin-bottom: 20px; }}
  .header h1 {{ margin: 0 0 8px 0; font-size: 22px; }}
  .header p {{ margin: 0; font-size: 13px; color: #cbd5e1; }}
  .site-bar {{ margin-top: 10px; font-size: 13px; color: #e2e8f0; }}
  .site-bar a {{ color: #93c5fd; font-weight: 600; text-decoration: underline; }}
  .card {{ background: #fff; border-radius: 12px; padding: 18px; margin-bottom: 20px; box-shadow: 0 2px 8px rgba(0,0,0,0.05); overflow-x: auto; }}
  h2 {{ margin: 0 0 14px 0; font-size: 17px; color: #1b365d; border-left: 4px solid #1b365d; padding-left: 10px; }}
  .summary-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(460px, 1fr)); gap: 18px; }}
  .summary-box {{ background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 10px; padding: 14px; overflow-x: auto; }}
  .controls {{ display: flex; flex-wrap: wrap; gap: 10px; margin-bottom: 14px; align-items: center; }}
  .mkt-tabs {{ display: inline-flex; border: 1px solid #cbd5e1; border-radius: 8px; overflow: hidden; }}
  .mkt-btn {{ border: none; background: #fff; color: #334155; padding: 8px 14px; font-size: 13px; font-weight: 600; cursor: pointer; }}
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
    <h2>2. 오늘의 시황 핵심 요약</h2>
    {summary_html_block}
  </div>

  <div class="card">
    <h2>3. 전체 업종별 수익률 분석 (헤더 클릭 시 정렬)</h2>
    <table id="sectorTable">
      <thead>
        <tr>
          <th onclick="sortTableById('sectorTable', 0, true)">업종 구분 ⇅</th>
          <th onclick="sortTableById('sectorTable', 1, true)">대표 대장주 ⇅</th>
          <th onclick="sortTableById('sectorTable', 2, false)">업종 평균 1D ⇅</th>
          <th onclick="sortTableById('sectorTable', 3, false)">대장주 1D ⇅</th>
          <th onclick="sortTableById('sectorTable', 4, false)">업종 평균 1W ⇅</th>
          <th onclick="sortTableById('sectorTable', 5, false)">업종 평균 1M ⇅</th>
          <th onclick="sortTableById('sectorTable', 6, false)">업종 평균 3M ⇅</th>
          <th onclick="sortTableById('sectorTable', 7, false)">업종 평균 6M ⇅</th>
          <th onclick="sortTableById('sectorTable', 8, false)">종목수 ⇅</th>
        </tr>
      </thead>
      <tbody>
        {"".join(sector_rows)}
      </tbody>
    </table>
  </div>

  <div class="card">
    <h2>4. 전체 업종·종목 상세 데이터 (헤더 클릭 시 정렬)</h2>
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
          <th onclick="sortTableById('stockTable', 10, false)">MA20이격 ⇅</th>
          <th onclick="sortTableById('stockTable', 11, false)">52주고점 ⇅</th>
          <th onclick="sortTableById('stockTable', 12, false)">거래량배수 ⇅</th>
        </tr>
      </thead>
      <tbody>
        {"".join(stock_rows)}
      </tbody>
    </table>
  </div>
</div>

<script>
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
    """docs/index.html 날짜별 리포트 목록 자동 갱신"""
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
        <a href="{page_url}" style="display:inline-block;background:#1b365d;color:#ffffff;padding:10px 18px;border-radius:6px;text-decoration:none;font-weight:bold;">오늘자 웹 리포트 바로 보기 →</a>
      </div>
      <div style="font-size:13px;color:#334155;">
        전체 아카이브 사이트: <a href="{SITE_BASE_URL}" style="color:#1d4ed8;font-weight:600;">{SITE_BASE_URL}</a>
      </div>
    </div>"""

    indices_email_block = render_indices_table_html(indices_list, for_email=True)
    summary_email_block = render_summary_tables_html(summary, for_email=True)

    return f"""<html><body style="font-family:'Malgun Gothic',sans-serif;color:#1f2937;line-height:1.5;">
    <div style="max-width:720px;margin:0 auto;padding:16px;">
      <h2 style="color:#1b365d;border-bottom:2px solid #1b365d;padding-bottom:8px;">한국 주식 업종별 일일 요약 ({market_date})</h2>
      <p style="font-size:13px;color:#6b7280;">생성 시각: {RUN_TIME_STR} | 전체 분석 종목(중복 제외): {summary['unique_count']}개</p>
      {link_block}
      <h3 style="color:#1b365d;margin-top:20px;margin-bottom:8px;">■ 주요 증시 지수 (국내 당일 / 미국 전일)</h3>
      {indices_email_block}
      {summary_email_block}
      <p style="font-size:12px;color:#9ca3af;margin-top:24px;">※ 첨부된 HTML 파일을 열거나 상단 링크({SITE_BASE_URL})를 통해 코스피/코스닥 분리 필터 및 업종별 기간 정렬을 이용할 수 있습니다.</p>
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

    # 사용자가 stocks.csv에 '지수' 업종을 직접 추가한 경우, 전용 지수 섹션과 중복되지 않도록 제외
    if "업종구분" in df.columns:
        df = df[df["업종구분"].astype(str).str.strip() != "지수"].copy()

    name_map, code_meta = load_krx_meta()

    if "종목코드" not in df.columns:
        df["종목코드"] = ""

    df["종목코드"] = [
        resolve_ticker(row["기업명"], row.get("종목코드", ""), name_map)
        for _, row in df.iterrows()
    ]

    # 중복 종목은 1회만 시세 및 메타 조회
    start_date = (NOW_KST - timedelta(days=400)).strftime("%Y-%m-%d")
    unique_codes = [c for c in df["종목코드"].unique() if c]

    # 주요 지수 6종 조회
    indices_list = fetch_major_indices(start_date)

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

    for col in ["기준일", "종가", "1D%", "1W%", "1M%", "3M%", "6M%", "MA20이격%", "52주고점대비%", "거래량배수"]:
        df[col] = df["종목코드"].map(lambda c: metrics_cache.get(c, {}).get(col))

    df["시장구분"] = df["종목코드"].map(lambda c: code_meta.get(c, {}).get("market", "기타"))
    df["시가총액_억"] = df["종목코드"].map(lambda c: code_meta.get(c, {}).get("marcap_eok"))

    market_dates = df["기준일"].dropna()
    market_date = market_dates.mode().iloc[0] if not market_dates.empty else TODAY_STR

    # 자동 스케줄(cron) 실행 시 KRX 공휴일이면 중복 발송 방지
    event_name = os.environ.get("GITHUB_EVENT_NAME", "")
    if event_name == "schedule" and market_date != TODAY_STR:
        print(f"[INFO] KRX 휴장일 감지 (오늘: {TODAY_STR}, 최근 거래일: {market_date}) — 자동 발송을 건너뜁니다.")
        return

    # 업종별 집계 (1D, 1W, 1M, 3M, 6M)
    sector_records = []
    for sec, grp in df.groupby("업종구분", sort=False):
        leaders = grp[grp["대장주여부"].fillna("").str.strip() == "대장"]
        leader_name = leaders["기업명"].iloc[0] if not leaders.empty else "-"
        leader_1d = leaders["1D%"].iloc[0] if not leaders.empty else None
        sector_records.append({
            "업종구분": sec,
            "대장주": leader_name,
            "업종평균_1D%": grp["1D%"].mean(),
            "대장주_1D%": leader_1d,
            "업종평균_1W%": grp["1W%"].mean(),
            "업종평균_1M%": grp["1M%"].mean(),
            "업종평균_3M%": grp["3M%"].mean(),
            "업종평균_6M%": grp["6M%"].mean(),
            "종목수": len(grp),
        })
    sector_df = pd.DataFrame(sector_records).sort_values("업종평균_1D%", ascending=False)

    # 공통 핵심 요약 데이터 계산
    summary = compute_summary_datasets(df, sector_df)

    # HTML 저장 (GitHub Pages용)
    os.makedirs("docs/reports", exist_ok=True)
    report_path = f"docs/reports/{market_date}.html"
    full_html = build_full_html(df, sector_df, summary, indices_list, market_date)
    with open(report_path, "w", encoding="utf-8") as fp:
        fp.write(full_html)
    with open("docs/latest.html", "w", encoding="utf-8") as fp:
        fp.write(full_html)
    update_archive_index(market_date)
    print(f"[OK] 리포트 생성 완료: {report_path}")

    # 오늘자 상세 리포트 URL
    page_url = f"{SITE_BASE_URL}reports/{market_date}.html"

    # 이메일 발송
    top_sec_name = sector_df.iloc[0]["업종구분"] if not sector_df.empty else ""
    subject = f"[주식업종리포트] {market_date} 시황 요약 (강세 1위: {top_sec_name})"
    email_html = build_email_html(summary, indices_list, market_date, page_url)
    send_gmail(subject, email_html, report_path)


if __name__ == "__main__":
    main()
