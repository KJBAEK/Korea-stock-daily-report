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


def load_krx_name_map() -> dict:
    """KRX 전체 상장 종목명 -> 6자리 종목코드 매핑 생성 (다중 폴백)"""
    name_map = {}

    # 1차: FinanceDataReader KRX 리스팅
    try:
        krx = fdr.StockListing("KRX")
        code_col = "Code" if "Code" in krx.columns else "Symbol"
        for _, r in krx.iterrows():
            name_map[str(r["Name"]).strip()] = str(r[code_col]).zfill(6)
        if name_map:
            return name_map
    except Exception as e:
        print(f"[WARN] FDR StockListing 실패, KIND 폴백 시도: {e}")

    # 2차: KRX KIND 상장법인 목록 직접 다운로드
    try:
        url = "https://kind.krx.co.kr/corpgeneral/corpList.do?method=download&searchType=13"
        resp = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=20)
        tables = pd.read_html(resp.content.decode("euc-kr", errors="ignore"))
        if tables:
            df = tables[0]
            for _, r in df.iterrows():
                name_map[str(r["회사명"]).strip()] = str(r["종목코드"]).zfill(6)
    except Exception as e:
        print(f"[WARN] KIND 목록 조회 실패: {e}")

    return name_map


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


def fetch_stock_metrics(code: str, start_date: str):
    """개별 종목 시세 조회 및 기술적 지표 계산 (추후 분석 지표 확장 포인트)"""
    try:
        df = fdr.DataReader(code, start_date)
        if df is None or len(df) < 2:
            return None
        df = df.dropna(subset=["Close"])
        if len(df) < 2:
            return None

        last_date = df.index[-1].strftime("%Y-%m-%d")
        close = float(df["Close"].iloc[-1])
        prev_close = float(df["Close"].iloc[-2])
        ret_1d = (close / prev_close - 1.0) * 100.0 if prev_close else 0.0

        ret_5d = (close / float(df["Close"].iloc[-6]) - 1.0) * 100.0 if len(df) >= 6 else None
        ret_20d = (close / float(df["Close"].iloc[-21]) - 1.0) * 100.0 if len(df) >= 21 else None

        ma20 = float(df["Close"].tail(20).mean()) if len(df) >= 20 else None
        disp_ma20 = (close / ma20 - 1.0) * 100.0 if ma20 else None

        high_52w = (
            float(df["High"].tail(250).max())
            if "High" in df.columns
            else float(df["Close"].tail(250).max())
        )
        from_52w_high = (close / high_52w - 1.0) * 100.0 if high_52w else None

        vol_today = float(df["Volume"].iloc[-1]) if "Volume" in df.columns else 0.0
        vol_ma20 = (
            float(df["Volume"].iloc[-21:-1].mean())
            if ("Volume" in df.columns and len(df) >= 21)
            else 0.0
        )
        vol_ratio = (vol_today / vol_ma20) if vol_ma20 > 0 else None

        return {
            "기준일": last_date,
            "종가": int(round(close)),
            "1D%": round(ret_1d, 2),
            "1W%": round(ret_5d, 2) if ret_5d is not None else None,
            "1M%": round(ret_20d, 2) if ret_20d is not None else None,
            "MA20이격%": round(disp_ma20, 2) if disp_ma20 is not None else None,
            "52주고점대비%": round(from_52w_high, 2) if from_52w_high is not None else None,
            "거래량배수": round(vol_ratio, 2) if vol_ratio is not None else None,
        }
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


def build_full_html(df: pd.DataFrame, sector_df: pd.DataFrame, market_date: str) -> str:
    sectors = sorted(df["업종구분"].unique().tolist())
    sector_options = "\n".join(
        f'<option value="{html.escape(s)}">{html.escape(s)}</option>' for s in sectors
    )

    sector_rows = []
    for _, r in sector_df.iterrows():
        sector_rows.append(
            f"""<tr>
                <td><strong>{html.escape(str(r['업종구분']))}</strong></td>
                <td>{html.escape(str(r['대장주']))}</td>
                <td style="text-align:right;font-weight:700;color:{pct_color(r['업종평균_1D%'])}">{fmt_pct(r['업종평균_1D%'])}</td>
                <td style="text-align:right;font-weight:700;color:{pct_color(r['대장주_1D%'])}">{fmt_pct(r['대장주_1D%'])}</td>
                <td style="text-align:right;color:{pct_color(r['업종평균_1M%'])}">{fmt_pct(r['업종평균_1M%'])}</td>
                <td style="text-align:center;">{int(r['종목수'])}</td>
            </tr>"""
        )

    stock_rows = []
    for _, r in df.iterrows():
        is_leader = str(r.get("대장주여부", "")).strip() == "대장"
        badge = '<span class="badge">대장</span>' if is_leader else ""
        tr_cls = "leader-row" if is_leader else ""
        code = html.escape(str(r.get("종목코드", "")).strip())
        naver_url = f"https://finance.naver.com/item/main.naver?code={code}" if code else "#"
        opm_str = f"{float(r['영업이익률']):.1f}%" if pd.notna(r.get("영업이익률")) else "-"

        stock_rows.append(
            f"""<tr class="{tr_cls}" data-sector="{html.escape(str(r['업종구분']))}" data-leader="{'1' if is_leader else '0'}">
                <td>{html.escape(str(r['업종구분']))}</td>
                <td><a href="{naver_url}" target="_blank" rel="noopener">{html.escape(str(r['기업명']))}</a> {badge}</td>
                <td style="text-align:right;">{fmt_num(r.get('종가'))}</td>
                <td style="text-align:right;font-weight:700;color:{pct_color(r.get('1D%'))}" data-val="{safe_data_val(r.get('1D%'))}">{fmt_pct(r.get('1D%'))}</td>
                <td style="text-align:right;color:{pct_color(r.get('1W%'))}" data-val="{safe_data_val(r.get('1W%'))}">{fmt_pct(r.get('1W%'))}</td>
                <td style="text-align:right;color:{pct_color(r.get('1M%'))}" data-val="{safe_data_val(r.get('1M%'))}">{fmt_pct(r.get('1M%'))}</td>
                <td style="text-align:right;color:{pct_color(r.get('MA20이격%'))}" data-val="{safe_data_val(r.get('MA20이격%'))}">{fmt_pct(r.get('MA20이격%'))}</td>
                <td style="text-align:right;color:{pct_color(r.get('52주고점대비%'))}" data-val="{safe_data_val(r.get('52주고점대비%'))}">{fmt_pct(r.get('52주고점대비%'))}</td>
                <td style="text-align:right;" data-val="{safe_data_val(r.get('거래량배수'), -1.0)}">{fmt_vol(r.get('거래량배수'))}</td>
                <td style="text-align:right;">{fmt_num(r.get('매출액'))}</td>
                <td style="text-align:right;">{fmt_num(r.get('영업이익'))}</td>
                <td style="text-align:right;">{opm_str}</td>
            </tr>"""
        )

    return f"""<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>한국 주식 업종별 일일 리포트 ({market_date})</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Malgun Gothic", sans-serif; margin: 0; background: #f3f6fa; color: #1f2937; }}
  .container {{ max-width: 1280px; margin: 0 auto; padding: 20px; }}
  .header {{ background: #1b365d; color: #fff; padding: 24px; border-radius: 12px; margin-bottom: 20px; }}
  .header h1 {{ margin: 0 0 8px 0; font-size: 22px; }}
  .header p {{ margin: 0; font-size: 13px; color: #cbd5e1; }}
  .card {{ background: #fff; border-radius: 12px; padding: 18px; margin-bottom: 20px; box-shadow: 0 2px 8px rgba(0,0,0,0.05); overflow-x: auto; }}
  h2 {{ margin: 0 0 14px 0; font-size: 17px; color: #1b365d; border-left: 4px solid #1b365d; padding-left: 10px; }}
  .controls {{ display: flex; flex-wrap: wrap; gap: 10px; margin-bottom: 14px; align-items: center; }}
  select, input[type="text"] {{ padding: 8px 12px; border: 1px solid #d1d5db; border-radius: 8px; font-size: 14px; }}
  label {{ font-size: 14px; cursor: pointer; display: flex; align-items: center; gap: 6px; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 13px; white-space: nowrap; }}
  th {{ background: #e8eef5; color: #1b365d; padding: 10px 8px; border-bottom: 2px solid #cbd5e1; text-align: center; cursor: pointer; }}
  td {{ padding: 9px 8px; border-bottom: 1px solid #e5e7eb; }}
  tr.leader-row {{ background: #fef9e7; }}
  tr:hover {{ background: #f1f5f9; }}
  a {{ color: #1d4ed8; text-decoration: none; font-weight: 600; }}
  a:hover {{ text-decoration: underline; }}
  .badge {{ background: #f59e0b; color: #fff; font-size: 11px; padding: 2px 6px; border-radius: 4px; margin-left: 4px; }}
  .nav-link {{ display: inline-block; margin-top: 10px; color: #93c5fd; font-size: 13px; }}
</style>
</head>
<body>
<div class="container">
  <div class="header">
    <h1>한국 주식 업종별·대장주 일일 시황 리포트</h1>
    <p>종가 기준일: {market_date} | 생성 시각: {RUN_TIME_STR} | 실적 단위: 26년 상반기 억원</p>
    <a class="nav-link" href="../index.html">← 전체 날짜별 리포트 목록 보기</a>
  </div>

  <div class="card">
    <h2>1. 업종별 수익률 요약 (당일 등락률 순)</h2>
    <table>
      <thead>
        <tr>
          <th>업종 구분</th><th>대표 대장주</th><th>업종 평균 1D</th><th>대장주 1D</th><th>업종 평균 1M</th><th>종목수</th>
        </tr>
      </thead>
      <tbody>
        {"".join(sector_rows)}
      </tbody>
    </table>
  </div>

  <div class="card">
    <h2>2. 전체 업종·종목 상세 데이터 (헤더 클릭 시 정렬)</h2>
    <div class="controls">
      <select id="sectorFilter" onchange="filterTable()">
        <option value="">전체 업종 보기</option>
        {sector_options}
      </select>
      <input type="text" id="searchInput" placeholder="종목명 검색..." onkeyup="filterTable()">
      <label><input type="checkbox" id="leaderOnly" onchange="filterTable()"> 대장주만 보기</label>
    </div>
    <table id="stockTable">
      <thead>
        <tr>
          <th>업종</th><th>기업명</th><th>종가</th>
          <th onclick="sortTable(3)">1D ⇅</th><th onclick="sortTable(4)">1W ⇅</th>
          <th onclick="sortTable(5)">1M ⇅</th><th onclick="sortTable(6)">MA20이격 ⇅</th>
          <th onclick="sortTable(7)">52주고점 ⇅</th><th onclick="sortTable(8)">거래량배수 ⇅</th>
          <th>26H1매출</th><th>26H1영익</th><th>OPM</th>
        </tr>
      </thead>
      <tbody>
        {"".join(stock_rows)}
      </tbody>
    </table>
  </div>
</div>

<script>
function filterTable() {{
  const sec = document.getElementById("sectorFilter").value;
  const q = document.getElementById("searchInput").value.toLowerCase();
  const leaderOnly = document.getElementById("leaderOnly").checked;
  const rows = document.querySelectorAll("#stockTable tbody tr");
  rows.forEach(tr => {{
    const matchSec = !sec || tr.dataset.sector === sec;
    const matchLeader = !leaderOnly || tr.dataset.leader === "1";
    const matchQ = !q || tr.innerText.toLowerCase().includes(q);
    tr.style.display = (matchSec && matchLeader && matchQ) ? "" : "none";
  }});
}}

let sortDir = {{}};
function sortTable(colIdx) {{
  const tbody = document.querySelector("#stockTable tbody");
  const rows = Array.from(tbody.querySelectorAll("tr"));
  sortDir[colIdx] = !sortDir[colIdx];
  const asc = sortDir[colIdx];
  rows.sort((a, b) => {{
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


def build_email_html(df: pd.DataFrame, sector_df: pd.DataFrame, market_date: str, page_url: str) -> str:
    top_sectors = sector_df.head(5)
    bot_sectors = sector_df.tail(5).iloc[::-1]
    unique_df = df.drop_duplicates(subset=["종목코드"]).dropna(subset=["1D%"])
    top_movers = unique_df.sort_values("1D%", ascending=False).head(7)
    vol_surge = unique_df.dropna(subset=["거래량배수"]).sort_values("거래량배수", ascending=False).head(5)

    def make_sec_rows(sub):
        return "".join(
            f"<tr><td style='padding:6px;border-bottom:1px solid #e5e7eb;'>{html.escape(str(r['업종구분']))}</td>"
            f"<td style='padding:6px;border-bottom:1px solid #e5e7eb;'>{html.escape(str(r['대장주']))}</td>"
            f"<td style='padding:6px;border-bottom:1px solid #e5e7eb;text-align:right;font-weight:bold;color:{pct_color(r['업종평균_1D%'])};'>{fmt_pct(r['업종평균_1D%'])}</td>"
            f"<td style='padding:6px;border-bottom:1px solid #e5e7eb;text-align:right;color:{pct_color(r['대장주_1D%'])};'>{fmt_pct(r['대장주_1D%'])}</td></tr>"
            for _, r in sub.iterrows()
        )

    mover_rows = "".join(
        f"<tr><td style='padding:6px;border-bottom:1px solid #e5e7eb;'>{html.escape(str(r['업종구분']))}</td>"
        f"<td style='padding:6px;border-bottom:1px solid #e5e7eb;'><strong>{html.escape(str(r['기업명']))}</strong></td>"
        f"<td style='padding:6px;border-bottom:1px solid #e5e7eb;text-align:right;'>{fmt_num(r.get('종가'), '원')}</td>"
        f"<td style='padding:6px;border-bottom:1px solid #e5e7eb;text-align:right;font-weight:bold;color:{pct_color(r['1D%'])};'>{fmt_pct(r['1D%'])}</td>"
        f"<td style='padding:6px;border-bottom:1px solid #e5e7eb;text-align:right;'>{fmt_vol(r.get('거래량배수'))}</td></tr>"
        for _, r in top_movers.iterrows()
    )

    vol_rows = "".join(
        f"<tr><td style='padding:6px;border-bottom:1px solid #e5e7eb;'>{html.escape(str(r['기업명']))}</td>"
        f"<td style='padding:6px;border-bottom:1px solid #e5e7eb;text-align:right;font-weight:bold;color:{pct_color(r['1D%'])};'>{fmt_pct(r['1D%'])}</td>"
        f"<td style='padding:6px;border-bottom:1px solid #e5e7eb;text-align:right;font-weight:bold;'>{r['거래량배수']:.1f}배</td></tr>"
        for _, r in vol_surge.iterrows()
    )

    link_block = (
        f'<div style="margin:18px 0;"><a href="{page_url}" style="background:#1b365d;color:#ffffff;padding:12px 20px;border-radius:6px;text-decoration:none;font-weight:bold;">웹에서 전체 업종·검색 리포트 보기 →</a></div>'
        if page_url else ""
    )

    return f"""<html><body style="font-family:'Malgun Gothic',sans-serif;color:#1f2937;line-height:1.5;">
    <div style="max-width:680px;margin:0 auto;padding:16px;">
      <h2 style="color:#1b365d;border-bottom:2px solid #1b365d;padding-bottom:8px;">한국 주식 업종별 일일 요약 ({market_date})</h2>
      <p style="font-size:13px;color:#6b7280;">생성 시각: {RUN_TIME_STR} | 전체 분석 종목(중복 제외): {len(unique_df)}개</p>
      {link_block}
      <h3 style="color:#dc2626;margin-top:20px;">▲ 강세 업종 TOP 5</h3>
      <table style="width:100%;border-collapse:collapse;font-size:13px;">
        <tr style="background:#f1f5f9;"><th style="padding:6px;text-align:left;">업종</th><th style="padding:6px;text-align:left;">대장주</th><th style="padding:6px;text-align:right;">업종평균</th><th style="padding:6px;text-align:right;">대장주</th></tr>
        {make_sec_rows(top_sectors)}
      </table>
      <h3 style="color:#2563eb;margin-top:20px;">▼ 약세 업종 TOP 5</h3>
      <table style="width:100%;border-collapse:collapse;font-size:13px;">
        <tr style="background:#f1f5f9;"><th style="padding:6px;text-align:left;">업종</th><th style="padding:6px;text-align:left;">대장주</th><th style="padding:6px;text-align:right;">업종평균</th><th style="padding:6px;text-align:right;">대장주</th></tr>
        {make_sec_rows(bot_sectors)}
      </table>
      <h3 style="color:#1b365d;margin-top:20px;">★ 당일 상승률 상위 종목 TOP 7</h3>
      <table style="width:100%;border-collapse:collapse;font-size:13px;">
        <tr style="background:#f1f5f9;"><th style="padding:6px;text-align:left;">업종</th><th style="padding:6px;text-align:left;">종목명</th><th style="padding:6px;text-align:right;">종가</th><th style="padding:6px;text-align:right;">1D</th><th style="padding:6px;text-align:right;">거래량</th></tr>
        {mover_rows}
      </table>
      <h3 style="color:#1b365d;margin-top:20px;">⚡ 거래량 급증 TOP 5 (20일 평균 대비)</h3>
      <table style="width:100%;border-collapse:collapse;font-size:13px;">
        <tr style="background:#f1f5f9;"><th style="padding:6px;text-align:left;">종목명</th><th style="padding:6px;text-align:right;">1D</th><th style="padding:6px;text-align:right;">거래량 배수</th></tr>
        {vol_rows}
      </table>
      <p style="font-size:12px;color:#9ca3af;margin-top:24px;">※ 첨부된 HTML 파일을 열거나 상단 링크를 통해 전체 업종 상세 필터링을 이용할 수 있습니다.</p>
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
    name_map = load_krx_name_map()

    if "종목코드" not in df.columns:
        df["종목코드"] = ""

    df["종목코드"] = [
        resolve_ticker(row["기업명"], row.get("종목코드", ""), name_map)
        for _, row in df.iterrows()
    ]

    # 중복 종목은 1회만 시세 조회
    start_date = (NOW_KST - timedelta(days=400)).strftime("%Y-%m-%d")
    unique_codes = [c for c in df["종목코드"].unique() if c]
    metrics_cache = {}
    for code in unique_codes:
        m = fetch_stock_metrics(code, start_date)
        if m:
            metrics_cache[code] = m

    for col in ["기준일", "종가", "1D%", "1W%", "1M%", "MA20이격%", "52주고점대비%", "거래량배수"]:
        df[col] = df["종목코드"].map(lambda c: metrics_cache.get(c, {}).get(col))

    market_dates = df["기준일"].dropna()
    market_date = market_dates.mode().iloc[0] if not market_dates.empty else TODAY_STR

    # 자동 스케줄(cron) 실행 시 KRX 공휴일이면 중복 발송 방지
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
        sector_records.append({
            "업종구분": sec,
            "대장주": leader_name,
            "업종평균_1D%": grp["1D%"].mean(),
            "대장주_1D%": leader_1d,
            "업종평균_1M%": grp["1M%"].mean(),
            "종목수": len(grp),
        })
    sector_df = pd.DataFrame(sector_records).sort_values("업종평균_1D%", ascending=False)

    # HTML 저장 (GitHub Pages용)
    os.makedirs("docs/reports", exist_ok=True)
    report_path = f"docs/reports/{market_date}.html"
    full_html = build_full_html(df, sector_df, market_date)
    with open(report_path, "w", encoding="utf-8") as fp:
        fp.write(full_html)
    with open("docs/latest.html", "w", encoding="utf-8") as fp:
        fp.write(full_html)
    update_archive_index(market_date)
    print(f"[OK] 리포트 생성 완료: {report_path}")

    # GitHub Pages URL 자동 조합
    gh_repo = os.environ.get("GITHUB_REPOSITORY", "")
    page_url = ""
    if "/" in gh_repo:
        owner, repo = gh_repo.split("/", 1)
        page_url = f"https://{owner}.github.io/{repo}/reports/{market_date}.html"

    # 이메일 발송
    top_sec_name = sector_df.iloc[0]["업종구분"] if not sector_df.empty else ""
    subject = f"[주식업종리포트] {market_date} 시황 요약 (강세 1위: {top_sec_name})"
    email_html = build_email_html(df, sector_df, market_date, page_url)
    send_gmail(subject, email_html, report_path)


if __name__ == "__main__":
    main()
