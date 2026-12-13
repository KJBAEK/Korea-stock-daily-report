# 한국 주식 업종별 일일 분석 자동화 (KRX 21:00)

매일 평일(월~금) KRX 정규장 마감 후 **오후 9시(21:00 KST)**에 자동 실행되어:
1. `stocks.csv`에 등록된 업종별 종목의 당일 종가·수익률·이평선 이격도·52주 고점 대비·거래량 급증 배수를 분석하고
2. 인터랙티브 HTML 리포트를 생성해 **GitHub Pages**에 날짜별로 자동 게시하며
3. 핵심 요약 표와 HTML 리포트 첨부파일을 **Gmail**로 자동 발송합니다.

> ※ 평일이라도 KRX 공휴일(설·추석·국경일 등)인 경우 자동 스케줄 실행 시 당일 거래 데이터가 없음을 감지해 중복 발송을 자동으로 건너뜁니다. (수동 실행 `Run workflow`는 주말·휴일에도 즉시 테스트 가능)

---

## 설치 및 설정 순서

### 1. 파일 업로드
압축을 푼 뒤 아래 구조 그대로 GitHub 저장소(Public) 최상위에 업로드합니다.
```text
├── stocks.csv
├── requirements.txt
├── main.py
├── README.md
└── .github/
    └── workflows/
        └── daily_report.yml
```
> **웹 브라우저에서 업로드 시 주의**: GitHub 웹의 `Add file → Upload files`에서는 숨김 폴더(`.github`)가 OS에 따라 보이지 않을 수 있습니다. 폴더째 드래그하거나, `.github/workflows/daily_report.yml`만 `Add file → Create new file`로 직접 경로를 입력해 붙여넣으시면 됩니다.

### 2. Gmail Secrets 등록
저장소 **Settings → Secrets and variables → Actions → New repository secret**에서 3개 등록:
- `GMAIL_USER`: 발신용 Gmail 주소
- `GMAIL_APP_PASSWORD`: Google 계정 2단계 인증 후 발급받은 16자리 앱 비밀번호 (공백 제거)
- `MAIL_TO`: 수신 이메일 주소 (복수 수신자는 쉼표 `,`로 구분)

### 3. Actions 쓰기 권한 활성화
- **Settings → Actions → General → Workflow permissions** → **Read and write permissions** 선택 후 **Save**

### 4. 수동 테스트 및 GitHub Pages 활성화
1. 상단 **Actions** 탭 → **Daily Korean Stock Sector Report** → **Run workflow** 실행
2. 실행 완료 후 `docs/` 폴더가 자동 생성되면 **Settings → Pages** 이동
3. **Branch**: `main`, 폴더: `/docs` 선택 후 **Save**
4. 약 1분 뒤 `https://<GitHub아이디>.github.io/<저장소명>/`에서 리포트 확인

---

## 추후 종목·카테고리 수정 방법
- `stocks.csv` 파일을 엑셀이나 GitHub 웹 편집기에서 열어 행을 추가·수정하면 다음 실행부터 즉시 반영됩니다.
- `종목코드` 칸은 비워두어도 자동 조회되지만, 사명이 최근 변경되었거나 영문 표기인 종목은 6자리 종목코드를 직접 입력해 두면 가장 정확합니다.
