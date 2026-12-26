import os
import re
import glob
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone

import pandas as pd
import requests
import FinanceDataReader as fdr

import main as m

KST = timezone(timedelta(hours=9))
NOW_KST = datetime.now(KST)


def parse_bizdate(val: str) -> str:
    digits = re.sub(r"[^0-9]", "", str(val or ""))
    if len(digits) >= 8:
        return f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}"
    return ""


def fetch_raw_index_dfs(start_date: str) -> dict:
    """주요 6대 지수 OHLCV 원본을 1회만 조회"""
    raw_idx = {}
    for item in m.MAJOR_INDICES:
        df_found = None
        for sym in item["fdr_symbols"]:
            try:
                df = fdr.DataReader(sym, start_date)
                if df is not None and len(df.dropna(subset=["Close"])) >= 2:
                    df_found = df.dropna(subset=["Close"]).sort_index()
                    break
            except Exception:
                continue
        if df_found is None:
            df_yf = m.fetch_yahoo_chart_df(item["yahoo_symbol"])
            if df_yf is not None and len(df_yf) >= 2:
                df_found = df_yf.dropna(subset=["Close"]).sort_index()
        raw_idx[item["name"]] = df_found
    return raw_idx


def fetch_raw_stock_dfs(codes: list[str], start_date: str) -> dict:
    """전체 종목 OHLCV 원본을 1회만 병렬 조회"""
    raw_map = {}

    def _get(code):
        try:
            df = fdr.DataReader(code, start_date)
            if df is not None and len(df.dropna(subset=["Close"])) >= 2:
                return df.dropna(subset=["Close"]).sort_index()
        except Exception as e:
            print(f"[WARN] OHLCV 조회 실패 ({code}): {e}")
        return None

    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(_get, c): c for c in codes}
        for fut in as_completed(futs):
            c = futs[fut]
            df = fut.result()
            if df is not None:
                raw_map[c] = df
    return raw_map


def fetch_flow_history_all(codes: list[str], page_size: int = 60) -> dict:
    """종목별 최근 60거래일 외국인·기관 수급 이력을 1회만 병렬 조회 (code -> {date_str: {...}})"""
    flow_hist = {}
    headers = {"User-Agent": "Mozilla/5.0"}

    def _get(code):
        out = {}
        try:
            url = f"https://m.stock.naver.com/api/stock/{code}/trend"
            r = requests.get(url, params={"pageSize": page_size, "page": 1}, headers=headers, timeout=12)
            if r.status_code == 200:
                rows = r.json()
                if isinstance(rows, list) and rows:
                    parsed = []
                    for row in rows:
                        d_str = parse_bizdate(row.get("bizdate", ""))
                        if not d_str:
                            continue
                        cp = m.parse_signed_int(row.get("closePrice"))
                        fq = m.parse_signed_int(row.get("foreignerPureBuyQuant"))
                        oq = m.parse_signed_int(row.get("organPureBuyQuant"))
                        fe = round((fq * float(cp)) / 1e8, 1) if (fq is not None and cp) else None
                        oe = round((oq * float(cp)) / 1e8, 1) if (oq is not None and cp) else None
                        parsed.append((d_str, fq, oq, fe, oe))
                    # 최신순 정렬되어 있으므로 idx..idx+5가 해당일 포함 5거래일
                    for idx, (d_str, fq, oq, fe, oe) in enumerate(parsed):
                        win = parsed[idx : idx + 5]
                        f5 = [x[3] for x in win if x[3] is not None]
                        o5 = [x[4] for x in win if x[4] is not None]
                        out[d_str] = {
                            "외국인_주": fq,
                            "기관_주": oq,
                            "외국인_억": fe,
                            "기관_억": oe,
                            "외국인_5D_억": round(sum(f5), 1) if f5 else None,
                            "기관_5D_억": round(sum(o5), 1) if o5 else None,
                        }
        except Exception:
            pass
        return out

    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(_get, c): c for c in codes}
        for fut in as_completed(futs):
            flow_hist[futs[fut]] = fut.result()
    return flow_hist


def slice_indices_for_date(raw_idx: dict, target_date: str) -> list[dict]:
    """기준일(target_date) 이하 데이터로 6대 지수 지표 계산 (미국 지수는 전일 종가 기준)"""
    ts_kr = pd.Timestamp(target_date)
    ts_us = ts_kr - timedelta(days=1)
    results = []
    for item in m.MAJOR_INDICES:
        raw_df = raw_idx.get(item["name"])
        cutoff = ts_us if "미국" in item["region"] else ts_kr
        metrics = None
        if raw_df is not None:
            sub = raw_df[raw_df.index <= cutoff]
            metrics = m.calc_returns_from_series(sub, is_index=True)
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


def regenerate_for_date(
    base_df: pd.DataFrame,
    raw_stocks: dict,
    raw_idx: dict,
    code_meta: dict,
    flow_hist: dict,
    target_date: str,
    is_latest: bool = False,
):
    """단일 과거 기준일 리포트를 최신 main.py 양식으로 재생성"""
    ts_target = pd.Timestamp(target_date)
    df = base_df.copy()

    indices_list = slice_indices_for_date(raw_idx, target_date)
    kospi_1m = next((x["1M%"] for x in indices_list if "코스피" in x["지수명"]), None)

    metrics_cache = {}
    est_marcap = {}
    for code, full_df in raw_stocks.items():
        sub = full_df[full_df.index <= ts_target]
        met = m.calc_returns_from_series(sub, is_index=False)
        if met:
            metrics_cache[code] = met
            # 현재 시총 * (기준일 종가 / 최신 종가)로 과거 시점 시가총액 근사 역산
            cur_mc = code_meta.get(code, {}).get("marcap_eok")
            latest_close = float(full_df["Close"].iloc[-1])
            past_close = float(sub["Close"].iloc[-1])
            if cur_mc and latest_close > 0:
                est_marcap[code] = round(float(cur_mc) * (past_close / latest_close), 1)
            else:
                est_marcap[code] = cur_mc

    for col in [
        "기준일", "종가", "1D%", "1W%", "1M%", "3M%", "6M%",
        "MA20이격%", "52주고점대비%", "거래량배수", "거래대금_억", "평균거래대금_억",
    ]:
        df[col] = df["종목코드"].map(lambda c: metrics_cache.get(c, {}).get(col))

    for col in ["외국인_주", "기관_주", "외국인_억", "기관_억", "외국인_5D_억", "기관_5D_억"]:
        df[col] = df["종목코드"].map(lambda c: flow_hist.get(c, {}).get(target_date, {}).get(col))

    df["시장구분"] = df["종목코드"].map(lambda c: code_meta.get(c, {}).get("market", "기타"))
    df["시가총액_억"] = df["종목코드"].map(lambda c: est_marcap.get(c))

    # 업종별 집계 (시총가중 + 산술평균 동시 산출)
    sector_records = []
    for sec, grp in df.groupby("업종구분", sort=False):
        leaders = grp[grp["대장주여부"].fillna("").str.strip() == "대장"]
        leader_name = leaders["기업명"].iloc[0] if not leaders.empty else "-"
        leader_1d = leaders["1D%"].iloc[0] if not leaders.empty else None

        sum_marcap = round(float(grp["시가총액_억"].fillna(0.0).sum()), 1)
        delta_1d = m.calc_marcap_delta(grp, "1D%")
        w_1d = m.weighted_return(grp, "1D%")
        w_1w = m.weighted_return(grp, "1W%")
        w_1m = m.weighted_return(grp, "1M%")
        w_3m = m.weighted_return(grp, "3M%")
        w_6m = m.weighted_return(grp, "6M%")

        eq_1d = m.equal_return(grp, "1D%")
        eq_1w = m.equal_return(grp, "1W%")
        eq_1m = m.equal_return(grp, "1M%")
        eq_3m = m.equal_return(grp, "3M%")
        eq_6m = m.equal_return(grp, "6M%")

        tv_sum = round(float(grp["거래대금_억"].fillna(0.0).sum()), 1)
        tv_avg_sum = round(float(grp["평균거래대금_억"].fillna(0.0).sum()), 1)
        tv_ratio = round(tv_sum / tv_avg_sum, 2) if tv_avg_sum > 0 else 1.0

        valid_1d = grp["1D%"].dropna()
        up_cnt = int((valid_1d > 0).sum())
        tot_cnt = len(grp)
        breadth = round((up_cnt / len(valid_1d)) * 100.0, 1) if len(valid_1d) > 0 else 0.0

        rs_1m = round(w_1m - kospi_1m, 2) if (w_1m is not None and kospi_1m is not None) else None
        rs_1m_eq = round(eq_1m - kospi_1m, 2) if (eq_1m is not None and kospi_1m is not None) else None
        score = m.calc_momentum_score(w_1d, w_1w, w_1m, tv_ratio)
        score_eq = m.calc_momentum_score(eq_1d, eq_1w, eq_1m, tv_ratio)
        quad = m.classify_quadrant(w_1m, w_1w)
        quad_eq = m.classify_quadrant(eq_1m, eq_1w)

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

    sector_df, hist_df = m.build_and_update_sector_history(df, metrics_cache, sector_df, target_date)
    summary = m.compute_summary_datasets(df, sector_df, metrics_cache)
    plotly_payloads = m.build_plotly_payloads(df, sector_df, hist_df)

    os.makedirs("docs/reports", exist_ok=True)
    report_path = f"docs/reports/{target_date}.html"
    full_html = m.build_full_html(df, sector_df, summary, indices_list, plotly_payloads, target_date)
    with open(report_path, "w", encoding="utf-8") as fp:
        fp.write(full_html)
    if is_latest:
        with open("docs/latest.html", "w", encoding="utf-8") as fp:
            fp.write(full_html)
        m.update_archive_index(target_date)
    print(f"[OK] 재발행 완료: {report_path}")


def main():
    # 1. 재발행 대상 날짜 결정 (환경변수 TARGET_DATES가 비어 있으면 docs/reports/*.html 전체 자동 탐색)
    raw_env = os.environ.get("TARGET_DATES", "").strip()
    if raw_env:
        target_dates = sorted({d.strip() for d in raw_env.split(",") if re.match(r"^\d{4}-\d{2}-\d{2}$", d.strip())})
    else:
        existing = glob.glob("docs/reports/*.html")
        target_dates = sorted([
            os.path.basename(p).replace(".html", "")
            for p in existing
            if re.match(r"^\d{4}-\d{2}-\d{2}\.html$", os.path.basename(p))
        ])

    if not target_dates:
        print("[INFO] 재발행할 기존 리포트가 없습니다.")
        return

    print(f"[INFO] 1회 일괄 재발행 대상 ({len(target_dates)}건): {target_dates}")

    # 2. 종목 마스터 로드
    base_df = pd.read_csv("stocks.csv", dtype={"종목코드": str}, encoding="utf-8-sig")
    if "업종구분" in base_df.columns:
        base_df = base_df[base_df["업종구분"].astype(str).str.strip() != "지수"].copy()

    name_map, code_meta = m.load_krx_meta()
    if "종목코드" not in base_df.columns:
        base_df["종목코드"] = ""
    base_df["종목코드"] = [
        m.resolve_ticker(row["기업명"], row.get("종목코드", ""), name_map)
        for _, row in base_df.iterrows()
    ]
    unique_codes = [c for c in base_df["종목코드"].unique() if c]

    # 누락된 시장구분/시총 1회 보완
    for code in unique_codes:
        meta = code_meta.get(code, {})
        if not meta.get("market") or meta.get("market") == "기타" or meta.get("marcap_eok") is None:
            fb = m.fetch_naver_basic_meta(code)
            code_meta[code] = {
                "market": meta.get("market") if meta.get("market") not in (None, "", "기타") else fb["market"],
                "marcap_eok": meta.get("marcap_eok") if meta.get("marcap_eok") is not None else fb["marcap_eok"],
            }

    # 3. 가장 오래된 대상일 기준 420일 전부터 전체 시세·지수·수급을 딱 1회만 조회
    earliest_dt = pd.Timestamp(target_dates[0])
    start_date = (earliest_dt - timedelta(days=420)).strftime("%Y-%m-%d")
    print(f"[INFO] 시세 조회 시작일: {start_date} / 고유 종목 수: {len(unique_codes)}개")

    raw_idx = fetch_raw_index_dfs(start_date)
    raw_stocks = fetch_raw_stock_dfs(unique_codes, start_date)
    flow_hist = fetch_flow_history_all(unique_codes, page_size=60)

    # 4. 과거 날짜 → 최신 날짜 순으로 순차 재발행 (이메일 발송 안 함)
    for i, d_str in enumerate(target_dates):
        regenerate_for_date(
            base_df=base_df,
            raw_stocks=raw_stocks,
            raw_idx=raw_idx,
            code_meta=code_meta,
            flow_hist=flow_hist,
            target_date=d_str,
            is_latest=(i == len(target_dates) - 1),
        )

    print(f"[DONE] 총 {len(target_dates)}건 과거 일일 리포트 재발행 완료!")


if __name__ == "__main__":
    main()
