# 웹 자동화 서버 (Playwright MCP + AI)

유인사이트에서 녹화한 테스트 기록(JSON)을 AI가 분석해서,
어떤 사이트든 자동으로 브라우저를 조작하는 서버입니다.

---

## 어떻게 동작하나요?

### 전체 흐름

```
[테스트 기록 JSON]
       ↓
  1. AI가 JSON을 읽고
     "이 사이트 URL이 뭔지, 아이디/비밀번호가 뭔지" 파악
       ↓
  2. 브라우저가 해당 페이지로 이동
       ↓
  3. 브라우저가 현재 페이지 구조를 AI에게 전달
       ↓
  4. AI가 구조를 보고
     "아이디 입력란이 어디인지, 버튼이 어디인지" 파악
       ↓
  5. 브라우저가 자동으로 입력하고 버튼 클릭
```

---

## AI(LLM) 호출 횟수

총 **2번** 호출됩니다.

| 순서 | 언제 | 무엇을 판단하나 |
|------|------|----------------|
| 🤖 LLM #1 | JSON 기록 분석 시 | "이 기록에서 URL, 아이디, 비밀번호가 뭔지" |
| 🤖 LLM #2 | 브라우저 페이지 열린 후 | "이 페이지에서 입력란과 버튼이 어디 있는지 (ref 추출)" |

---

## Playwright(브라우저 조작) 호출 횟수

매번 고정으로 실행되는 2가지 + JSON에 담긴 입력/클릭 액션 수만큼 추가됩니다.

```
[고정] 페이지 이동       (browser_navigate)  1회
[고정] 페이지 구조 수집  (browser_snapshot)  1회
[가변] 텍스트 입력       (browser_type)      입력 필드 수만큼
[가변] 버튼 클릭         (browser_click)     클릭 액션 수만큼
```

예시) 아이디 입력 + 비밀번호 입력 + 로그인 버튼 클릭인 경우
→ 2(고정) + 2(type) + 1(click) = **총 5번**

---

## 핵심 역할 분담

```
AI (LLM)          → 판단 담당: "어디에 뭘 입력해야 하나"
MCP               → 연결 담당: AI 지시를 Playwright에 전달
Playwright        → 실행 담당: 실제 브라우저 조작
Chromium 브라우저 → 화면 담당: 실제로 열리는 브라우저 창
```

---

## 서버 실행

```bash
cd ai-server
pip install -r requirements.txt
# .env 파일에 LLM_API_KEY, MCP_PLAYWRIGHT_CMD=npx 설정
uvicorn app.main:app --reload
```

Windows:
```powershell
py -m pip install -r requirements.txt
py -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

---

## API 엔드포인트

| 엔드포인트 | 설명 |
|-----------|------|
| `GET /health` | 서버 상태 확인 |
| `POST /login/playwright` | 브라우저 자동화 실행 |
| `GET /playwright/snapshot` | 현재 브라우저 페이지 구조 확인 (디버깅용) |

### 요청 예시

```json
{
  "url": "https://example.com/login",
  "user_id": "아이디",
  "password": "비밀번호"
}
```

---

## 테스트 실행

유인사이트 기록 JSON으로 자동화 테스트:

```bash
python scripts/test_login_from_json.py
```

---

## 파일 구조

```
ai-server/
├── app/
│   ├── main.py                      # 서버 진입점 (API 엔드포인트)
│   ├── client/
│   │   ├── llm_client.py            # AI(LLM) 호출
│   │   └── playwright_mcp_client.py # 브라우저 자동화 핵심 로직
│   └── schema/
│       └── dto.py                   # 요청/응답 데이터 형식
├── scripts/
│   └── test_login_from_json.py      # 테스트 스크립트
└── docs/
    └── test_execution_action_*.json # 유인사이트 테스트 기록 샘플
```

---

## 환경변수 (.env)

```
LLM_API_KEY=...             # OpenRouter API 키
LLM_BASE_URL=...            # LLM 서버 주소
LLM_MODEL=...               # 사용할 AI 모델

MCP_PLAYWRIGHT_CMD=npx                    # Playwright MCP 실행 명령
MCP_PLAYWRIGHT_ARGS=-y,@playwright/mcp@latest

close_browser=false         # 자동화 완료 후 브라우저 유지 여부
```
