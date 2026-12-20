# 한국 주식 업종별·대장주 시황 리포트 (Korea Stock Daily/Weekly/Monthly Report)

국내 상장 주요 **57개 업종 · 283개 고유 종목**과 **국내·미국 주요 증시 지수 6종**을 자동으로 수집·분석하여 **인터랙티브 웹 대시보드(GitHub Pages)**와 **Gmail HTML 첨부 리포트**를 일간·주간·월간 단위로 자동 발행하는 시스템입니다.

- **웹 리포트 아카이브**: https://kjbaek.github.io/Korea-stock-daily-report/

---

## 1. 주요 기능

### 일일 리포트 (`main.py`)
1. **주요 증시 지수 현황**: 코스피, 코스닥(당일 종가) 및 다우존스, S&P 500, 나스닥, 필라델피아반도체(전일 종가)의 1D · 1W · 1M · 3M · 6M 등락률
2. **핵심 시황 요약**:
   - **주도 업종 TOP 6**: 시총가중 수익률(1D·1W·1M)과 거래대금 유입 배수 기반 종합 모멘텀 순위, 전일비 순위 등락(`▲/▼`), 국면 배지, 시총 증감, 상승확산
   - **골든크로스 발생 종목**: `5-20일`, `20-60일`, `50-200일` 이평선 상향 돌파(최근 5거래일 내 발생·유지) 종목 및 외국인·기관 수급 동반 여부
   - **강세·약세 업종 TOP 5**, **당일 상승률 TOP 7**, **거래량 급증 TOP 5**
3. **인터랙티브 그래픽 대시보드 (Plotly.js)**:
   - **시가총액 히트맵 (Treemap)**: 사각형 크기(시총) × 색상(1D/1W/1M 전환 등락률)
   - **주도 업종 로테이션 4분면 버블 차트**: X축(1M 중기 추세) × Y축(1W 단기 가속도) × 크기(합산시총) × 색상(거래대금 유입 배수) + 실전 투자 가이드 내장
   - **주도 업종 순위 추이 (Bump Chart)**: `1주 / 2주 / 1개월 / 3개월 / 전체` 프리셋, `◀ 이전 / 다음 ▶` 구간 이동, 직접 날짜 지정, 종료일/최신일 TOP 10 기준 전환
4. **전체 업종별 주도력·시총·관심도 분석**:
   - 전일비·주간비 순위 변동, 국면(`주도강세` / `순환매초기` / `눌림목` / `약세소외`), 합산시총, 시총증감, 시총가중 수익률, 코스피 대비 상대강도 `RS(1M)`, 거래대금 비중·유입배수, 상승확산
   - 전 컬럼 헤더 클릭 정렬, **업종명 클릭 시 소속 종목 상세 팝업(Modal)**, 국면 해설 및 투자 가이드 내장
5. **전체 업종·종목 상세 데이터**:
   - `전체 / KOSPI / KOSDAQ` 시장 분리 탭, 업종 필터, 종목명 검색, 대장주 필터
   - 시가총액, 종가, 1D~6M 수익률, **외국인·기관 당일 순매수 추정액(억원)** (마우스 오버 시 당일 주수 및 5거래일 누적 추정액 툴팁), MA20 이격, 52주 고점 대비, 거래량 배수

### 주간 · 월간 리포트 (`periodic_report.py`)
- 일일 리포트의 핵심 항목을 **주간(해당 주 월~금)** 및 **월간(해당 월 1일~말일)** 단위로 집계합니다.
- **구성**: 강세·약세 업종 TOP 5, 기간 시가총액 히트맵(Treemap), 상승률/하락률/외국인 누적 순매수/기관 누적 순매수/거래량 급증 종목 랭킹, 전체 업종별 주도력·시총·관심도 표(정렬 및 업종 팝업 지원)

### 통합 아카이브 및 Gmail 자동 발송
- `docs/index.html`에서 **일일 / 주간 / 월간** 탭으로 과거 리포트 전체를 조회할 수 있습니다.
- 실행 완료 시 요약 HTML 본문과 함께 필터·정렬·차트가 그대로 작동하는 전체 HTML 파일을 첨부해 Gmail로 자동 발송합니다.

---

## 2. 자동 실행 스케줄 (GitHub Actions)

| 구분 | 워크플로우 파일 | 실행 시각 (KST) | Cron (UTC) | 비고 |
| :--- | :--- | :--- | :--- | :--- |
| **일일 리포트** | `daily_report.yml` | 월~금 21:00대 | `17 12 * * 1-5` | KRX 휴장일 자동 감지 및 중복 발송 방지 |
| **주간 리포트** | `weekly_report.yml` | 매주 토요일 20:00 | `0 11 * * 6` | 해당 주 월~금 누적 분석 |
| **월간 리포트** | `monthly_report.yml` | 매달 말일 21:00 | `0 12 28-31 * *` | 코드 내 말일(`내일 == 1일`) 자동 판별 후 발행 |

> 모든 워크플로우는 GitHub 저장소 `Actions` 탭에서 **`Run workflow`** 버튼으로 언제든 수동 실행할 수 있습니다.

---

## 3. 프로젝트 구조

```text
Korea-stock-daily-report/
├── stocks.csv                          # 추적 대상 57개 업종 · 283개 종목 리스트
├── main.py                             # 일일 리포트 생성, 히스토리 누적 및 메일 발송
├── periodic_report.py                  # 주간(--mode weekly) · 월간(--mode monthly) 리포트 생성
├── requirements.txt                    # Python 의존성 패키지 목록
├── .github/workflows/
│   ├── daily_report.yml                # 일일 자동화 스케줄
│   ├── weekly_report.yml               # 주간 자동화 스케줄
│   └── monthly_report.yml              # 월간 자동화 스케줄
└── docs/                               # GitHub Pages 배포 디렉토리
    ├── index.html                      # 일일·주간·월간 통합 아카이브
    ├── latest.html                     # 최신 일일 리포트
    ├── weekly_latest.html              # 최신 주간 리포트
    ├── monthly_latest.html             # 최신 월간 리포트
    ├── reports/YYYY-MM-DD.html         # 일일 리포트 저장소
    ├── weekly/YYYY-Www.html            # 주간 리포트 저장소
    ├── monthly/YYYY-MM.html            # 월간 리포트 저장소
    └── history/sector_history.csv      # 업종별 일일 순위·시총·거래대금 누적 데이터
```

---

## 4. 설정 및 운영 가이드

### GitHub Secrets 등록 (`Settings → Secrets and variables → Actions`)
| Secret 이름 | 설명 |
| :--- | :--- |
| `GMAIL_USER` | 발신용 Gmail 주소 |
| `GMAIL_APP_PASSWORD` | Google 2단계 인증 후 발급받은 16자리 앱 비밀번호 (공백 없이 입력) |
| `MAIL_TO` | 리포트를 수신할 이메일 주소 (여러 명일 경우 쉼표 `,`로 구분) |

### GitHub Pages 및 권한 설정
- **Pages**: `Settings → Pages → Build and deployment`에서 `Branch: main`, 폴더 `/docs` 지정
- **Actions 권한**: `Settings → Actions → General → Workflow permissions`에서 **`Read and write permissions`** 활성화

### 종목·업종 추가 및 수정 (`stocks.csv`)
- `업종구분`, `기업명`, `대장주여부`(`대장` 또는 빈칸), `종목코드`(선택, 비워두면 KRX/네이버에서 자동 매핑) 형식으로 편집합니다.
- 엑셀에서 수정할 경우 반드시 **`CSV UTF-8(쉼표로 분리)`** 형식으로 저장한 뒤 저장소 최상위에 업로드하세요.

### 로컬 실행 방법
```bash
pip install -r requirements.txt

# 일일 리포트 생성
python main.py

# 주간 / 월간 리포트 생성
python periodic_report.py --mode weekly
python periodic_report.py --mode monthly
```
