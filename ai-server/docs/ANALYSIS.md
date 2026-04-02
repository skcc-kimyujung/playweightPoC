# 기록 분석 — 구간 분리 · TC 매핑 · 신규 TC 발굴

> `analyze_and_update_tc.py` 스크립트가 하는 일을 설명합니다.

---

## 한 줄 요약

**"사람이 브라우저에서 한 행동 기록을 AI가 읽고, 기존 테스트 케이스와 비교해 정리한 뒤, 빠진 케이스까지 새로 만들어준다."**

---

## 전체 흐름

```mermaid
flowchart TD
    IN1["📄 원본 수행 기록\ntest_execution_action_...json\n(클릭·입력·API 요청 등 모든 행동)"]
    IN2["📄 기존 테스트 케이스 문서\ntest_cases_no_type_...html\n(원래 작성된 TC 목록)"]

    IN1 --> STEP1
    IN1 --> STEP2
    IN2 --> STEP2
    IN2 --> STEP3

    subgraph STEP1["🤖 AI ① — 구간 분리"]
        S1["연속된 행동들을\n의미 단위로 묶기\n예: 로그인 / 메뉴 진입 / 요구사항 추가"]
    end

    subgraph STEP2["🤖 AI ② — TC 매핑"]
        S2["구간(chunk)과 기존 TC를 비교\n어떤 TC를 수행했는지 판정\ncovered / partial / not_covered"]
    end

    subgraph STEP3["🤖 AI ③ — 신규 TC 발굴"]
        S3["기존 TC엔 없는 행동 발굴\nEdge Case 추가 제안\n변경 필요한 TC 보완"]
    end

    STEP1 --> OUT1["📄 chunks_...json\nTool Group 묶음"]
    STEP1 --> STEP2
    STEP2 --> STEP3
    STEP3 --> OUT2["📄 updated.json\n실행 준비된 액션 목록"]
    STEP3 --> OUT3["📄 updated.html\n정리된 TC 문서"]
```

---

## AI ① — 구간 분리 (Chunk)

### 무엇을 하나요?

원본 수행 기록에는 수십~수백 개의 행동(클릭, 타이핑, API 요청 등)이 나열되어 있습니다.
AI가 이 행동들을 읽고 **"이 사람이 지금 뭘 하려는 거지?"** 를 판단해서 묶어줍니다.

### 예시

```
원본 기록 (행동 나열)          →    구간으로 묶은 결과
──────────────────────              ──────────────────
seq=1  아이디 필드 클릭              [chunk 1] 로그인
seq=2  아이디 입력 "07102"              seq 1, 2, 3
seq=3  비밀번호 입력 "****"
seq=4  POST /api/login            [chunk 2] 대시보드 진입
seq=5  GET /api/users/info            seq 4~34
...
seq=35 공정상세 관리 클릭            [chunk 3] 분석 메뉴 진입
seq=36 분석 클릭                      seq 35, 36, 38
seq=38 요구사항 정의 클릭
```

### 출력

```json
// chunks_202603191715.json
[
  {
    "chunk_id": 1,
    "name": "로그인",
    "description": "아이디·비밀번호 입력 후 로그인",
    "action_sequences": [1, 2, 3]
  },
  {
    "chunk_id": 3,
    "name": "공정상세 관리 - 분석 메뉴 진입",
    "description": "사이드 메뉴에서 분석 > 요구사항 정의 클릭",
    "action_sequences": [35, 36, 38]
  }
]
```

---

## AI ② — TC 매핑 (커버리지 판정)

### 무엇을 하나요?

AI ①에서 만든 구간(chunk)과 **기존에 작성된 테스트 케이스(TC)** 를 나란히 놓고 비교합니다.
"이번 수행 기록에서 이 TC가 실제로 실행됐는가?" 를 판정합니다.

### 판정 기준 3가지

| 판정 | 의미 | 예시 |
|------|------|------|
| `covered` | TC의 입력 조건과 기대 결과를 모두 확인할 수 있음 | 로그인 → 대시보드 이동 확인 |
| `partial` | TC의 일부만 수행됨 | 저장은 했지만 ID 자동 채번 확인 누락 |
| `not_covered` | 이번 수행 기록에 해당 TC 행동이 전혀 없음 | 수행 자체를 안 한 TC |

### 출력 예시

```
② TC 빗대기 결과
✅ TC-01-01 요구사항 전체 목록 로딩  → covered
✅ TC-01-02 요구사항 추가            → covered
⚠️ TC-01-03 요구사항 수정            → partial
○  TC-02-01 공지사항 조회            → not_covered

커버리지 요약: covered=5 | partial=2 | not_covered=8
```

> `not_covered` TC는 이번 수행에서 실행하지 않은 항목으로, 최종 결과 문서에서 제외됩니다.

---

## AI ③ — 신규 TC 발굴

### 무엇을 하나요?

AI ②의 결과를 바탕으로 세 가지 작업을 합니다.

```mermaid
flowchart LR
    A["② 커버리지 결과"] --> B["기존 TC 처리\nkeep / revise / add"]
    A --> C["신규 TC 발굴\n기록엔 있는데 TC엔 없음"]
    A --> D["Edge Case 제안\n빈값·중복·최대길이 등"]

    B --> OUT["최종 TC 카탈로그"]
    C --> OUT
    D --> OUT
```

### 기존 TC 처리 방식

| 분류 | AI 판단 기준 | 최종 문서 표시 |
|------|-------------|---------------|
| `keep` + covered | 기존 TC 그대로 유지, 이번에 수행됨 | **mapping** |
| `revise` | 기존 TC인데 기대 결과 보완 필요 | **update mapping** |
| `add` | 수행 기록엔 있는데 기존 TC에 없음 | **add mapping** |
| `keep` + not_covered | 이번 수행에서 실행 안 됨 | 문서에서 제외 |

### Edge Case 예시 (AI가 자동 제안)

| 유형 | 예시 |
|------|------|
| 빈값 입력 | 요구사항명 없이 저장 버튼 클릭 |
| 공백만 입력 | 이름에 스페이스만 입력 후 저장 |
| 최대 길이 초과 | 255자 초과 입력 시 처리 |
| 특수문자·이모지 | `<script>`, `😀` 입력 |
| 중복값 | 동일한 요구사항명 두 번 등록 |
| 취소·ESC | 삭제 확인 팝업에서 취소 클릭 |

---

## 최종 출력 파일

### 📄 정리된 TC 문서 (`updatets/test_cases_no_type_*_updated.html`)

브라우저에서 열면 아래처럼 정리된 TC 목록을 확인할 수 있습니다.

```
섹션: 로그인
┌────────────┬─────────────────┬───────────────────���──────┬───────────────┐
│ TC ID      │ TC 명           │ 기대 결과                 │ 상태          │
├────────────┼─────────────────┼──────────────────────────┼───────────────┤
│ TC-00-01   │ 정상 로그인      │ 대시보드 이동             │ mapping       │
│ TC-00-02   │ 잘못된 비밀번호  │ 오류 메시지 표시          │ add mapping   │
├────────────┼─────────────────┼──────────────────────────┼───────────────┤
섹션: 요구사항 정의
│ TC-01-01   │ 요구사항 추가    │ 목록에 신규 행 추가됨     │ mapping       │
│ TC-01-02   │ 빈값 저장 시도   │ 유효성 오류 메시지 표시   │ add mapping   │
│ TC-01-03   │ 요구사항 수정    │ 변경 내용 저장 확인       │ update mapping│
└────────────┴───���─────────────┴────────────���─────────────┴───────────────┘
```

### 📄 실행 준비된 액션 (`updatejson/test_execution_action_*_updated.json`)

각 액션에 Playwright 실행 정보(`mcp_tool`)가 추가된 파일입니다.
이 파일은 다음 단계인 **브라우저 자동 실행**에서 사용합니다.

```json
{
  "action_sequence": 35,
  "action_type": "click",
  "description": "공정상세 관리 클릭",
  "mcp_tool": {
    "tool_name": "browser_click",
    "params": { "element": "공정상세 관리" }
  }
}
```

---

## 실행 방법

```bash
cd ai-server
python scripts/analyze_and_update_tc.py
```

### 실행 중 출력 예시

```
① 구간 자동 분리
  → 구간 6개 분리 완료
     [1] 로그인          | seq 1~4   (4개 액션)
     [2] 대시보드 진입    | seq 5~34  (30개 액션)
     [3] 분석 메뉴 진입   | seq 35~44 (7개 액션)
     ...

② TC 빗대기 (chunk ↔ 기존 TC 매핑)
  → TC 15개 커버리지 분석 완료
     ✅ TC-01-01 요구사항 목록 조회 → covered
     ✅ TC-01-02 요구사항 추가      → covered
     ○  TC-02-01 공지사항 조회      → not_covered
     ...
     커버리지 요약: covered=8 | partial=2 | not_covered=5

③ 신규 TC 발굴
  → 섹션 4개 생성
     [TC-00] 로그인           | TC 3개 (add=2 revise=0 keep=1)
     [TC-01] 요구사항 정의    | TC 8개 (add=4 revise=1 keep=3)
     ...

④ mcp_tool 규칙 기반 매핑
     browser_click   : 8개
     browser_type    : 5개
     browser_navigate: 2개
     excluded        : 32개
```

---

## 주의 사항

- **AI를 3번 호출**하므로 실행에 수십 초~수 분이 걸릴 수 있습니다.
- 분석 결과는 AI 판단에 따라 매번 조금씩 다를 수 있습니다. 결과물을 검토 후 사용하세요.
- `analyze_and_update_tc.py` 실행 후 `run_from_updated_json.py`를 실행해야 회귀 테스트가 가능합니다.
