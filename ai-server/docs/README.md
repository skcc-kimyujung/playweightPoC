# UI 테스트 자동화 시스템 — 동작 설명서

> 비개발자도 이해할 수 있도록 작성된 문서입니다.

---

## 한 줄 요약

**"사람이 한 번 브라우저를 사용한 기록을 AI가 분석해서, 테스트 케이스를 정리하고, 이후에는 AI 없이 자동으로 같은 동작을 반복 실행한다."**

---

## 전체 흐름

```mermaid
flowchart TD
    A([👤 사람이 브라우저에서\n직접 테스트 수행]) --> B[test_execution_action\n_202603191715.json\n📄 원본 수행 기록]

    B --> C{{"🤖 AI 분석\nanalyze_and_update_tc.py"}}
    D[test_cases_no_type\n_202603191715.html\n📄 기존 테스트 케이스] --> C

    C --> E[① 액션을\nTool Group으로 묶기\n로그인 / 메뉴 진입 / 추가 / 삭제...]
    C --> F[② 기존 TC와 매핑\n어떤 테스트 케이스를 수행했는가?]
    C --> G[③ 신규 TC 발굴\n기존에 없던 시나리오 발견]

    E --> H[chunks_202603191715.json\n📄 그룹 묶음 정보]
    F --> I[test_execution_action\n_updated.json\n📄 실행 준비된 액션 목록]
    G --> J[test_cases_no_type\n_updated.html\n📄 정리된 테스트 케이스 문서]

    H --> K{{"🎭 브라우저 자동 실행\nrun_from_updated_json.py\nAI 없음"}}
    I --> K

    K --> L[브라우저 순차 실행\n로그인 → 메뉴 클릭 → 입력 → 저장...]
    L --> M[test_execution_action\n_202603311007.json\n📄 회귀 실행 결과 기록]

    M --> N([📊 원본 기록과 비교\nDOM 스냅샷 diff])
```

---

## 구성 요소 설명

### 📄 입력 파일 2개

| 파일 | 설명 |
|------|------|
| `docs/json/test_execution_action_202603191715.json` | 사람이 직접 브라우저에서 테스트한 기록. 클릭, 타이핑, API 요청 등 모든 행동이 담겨 있음 |
| `docs/ts/test_cases_no_type_202603191715.html` | 기존에 작성된 테스트 케이스 문서 (어떤 기능을 어떻게 테스트해야 하는지 정의) |

---

### 🤖 스크립트 ① — AI 분석 (`analyze_and_update_tc.py`)

**하는 일:** 위 두 파일을 읽어서 AI(LLM)가 3단계 분석을 수행합니다.

```mermaid
flowchart LR
    IN1[원본 수행 기록] --> LLM1["🤖 AI ①\n액션 묶기\nTool Group 분리"]
    IN1 --> LLM2["🤖 AI ②\n기존 TC와 매핑\n어떤 TC를 수행했나?"]
    IN2[기존 TC 문서] --> LLM2
    LLM2 --> LLM3["🤖 AI ③\n신규 TC 발굴\n기존에 없는 시나리오"]

    LLM1 --> OUT1[chunks JSON\n그룹 묶음]
    LLM2 --> OUT2[updated JSON\nmcp_tool 포함]
    LLM3 --> OUT3[updated HTML\nTC 문서]
```

**출력 결과:**

| 결과물 | 위치 | 내용 |
|--------|------|------|
| Tool Group 묶음 | `docs/updatejson/chunks_*.json` | 로그인, 메뉴 진입, 요구사항 추가 등 의미 단위로 그룹화 |
| 실행 준비된 액션 | `docs/updatejson/test_execution_action_*_updated.json` | 각 액션에 Playwright 도구 정보(`mcp_tool`) 추가됨 |
| 정리된 TC 문서 | `docs/updatets/test_cases_no_type_*_updated.html` | mapping / update mapping / add mapping 만 표시 |

**TC 문서에 나오는 3가지 상태:**

| 표시 | 의미 |
|------|------|
| `mapping` | 기존 TC와 수행 기록이 일치 — 그대로 유지 |
| `update mapping` | 기존 TC인데 기대 결과 등 보완이 필요 — 내용 수정됨 |
| `add mapping` | 수행 기록에 있는데 기존 TC에 없음 — 새로 추가됨 |

> **`not_covered` TC는 표시되지 않습니다.** 이번 수행에서 실행하지 않은 테스트 케이스는 별도로 검토가 필요한 항목이므로 문서에서 제외됩니다.

---

### 🎭 스크립트 ② — 브라우저 자동 실행 (`run_from_updated_json.py`)

**하는 일:** AI 없이, 위에서 만들어진 파일만 보고 실제 브라우저를 자동으로 조작합니다.

```mermaid
flowchart TD
    START([실행 시작]) --> LOAD[updated JSON + chunks 로드]
    LOAD --> NAV[로그인 페이지로 이동]
    NAV --> LOOP{다음 Tool Group}

    LOOP --> G1["그룹 실행\n순서대로 액션 처리"]

    G1 --> ACT{액션 종류}
    ACT -->|navigate| A1[페이지 이동\n3초 대기]
    ACT -->|click| A2[화면 스냅샷 촬영\n버튼 위치 찾기\n클릭]
    ACT -->|type| A3[화면 스냅샷 촬영\n입력 필드 찾기\n텍스트 입력]
    ACT -->|excluded| A4[스킵]

    A1 --> SNAP[스냅샷 저장\nDOM 기록]
    A2 --> SNAP
    A3 --> SNAP

    SNAP --> NEXT{더 남은 액션?}
    NEXT -->|Yes| ACT
    NEXT -->|No| GRPEND[그룹 종료\n결과 기록]

    GRPEND --> LOOP
    LOOP -->|모든 그룹 완료| SAVE[회귀 결과 JSON 저장\ndocs/regression/]
    SAVE --> END([완료])
```

**특별 처리 규칙:**

| 상황 | 처리 방법 |
|------|-----------|
| 로그인 폼 타이핑 후 페이지 이동 | 이동 직전에 자동으로 Enter 키 입력 (폼 제출) |
| 버튼을 못 찾는 경우 | 2초 기다리고 다시 시도 (최대 10회) |
| 그룹 첫 액션에서 버튼 없음 | 조건 미충족으로 판단 → 그룹 전체 SKIPPED |
| 다운로드/엑셀 내보내기 버튼 | 브라우저 자동화로 처리 불가 → 자동으로 제외 |

---

## 실행 방법

```bash
# 1단계: AI 분석 (TC 정리 + mcp_tool 생성)
cd ai-server
python scripts/analyze_and_update_tc.py

# 2단계: 브라우저 자동 실행 (회귀 테스트)
python scripts/run_from_updated_json.py
```

---

## 출력 파일 구조

```
ai-server/docs/
├── json/
│   └── test_execution_action_202603191715.json       # 원본 수행 기록 (입력)
├── ts/
│   └── test_cases_no_type_202603191715.html          # 기존 TC 문서 (입력)
├── updatejson/
│   ├── chunks_202603191715.json                      # Tool Group 묶음
│   └── test_execution_action_202603191715_updated.json  # 실행 준비된 액션
├── updatets/
│   └── test_cases_no_type_202603191715_updated.html  # 정리된 TC 문서
└── regression/
    └── test_execution_action_202603311007.json       # 회귀 실행 결과
```

---

## 실행 결과 예시

```
실행 결과 요약
============================================================
  ✅ [1] 로그인                      | ✅ 4  ❌ 0
  ✅ [2] 공정상세 관리 - 분석 페이지 진입  | ✅ 3  ❌ 0
  ✅ [3] 엑셀 다운로드                 | ✅ 0  ❌ 0   ← 제외 항목 (다운로드)
  ⏭  [4] 요구사항 삭제                | SKIPPED      ← 삭제 대상 없어서 스킵
  ✅ [5] 요구사항 추가                 | ✅ 7  ❌ 0
============================================================
```

> **SKIPPED** 는 실패가 아닙니다. 현재 데이터 상태에서 실행 조건이 충족되지 않아 넘어간 것입니다. (예: 삭제할 항목이 없는 경우)

---

## 다음 단계 (예정)

향후 예외 발생 시 AI가 상황을 판단하고 자동으로 재시도·해소하는 **Agent** 를 추가할 예정입니다.

```mermaid
flowchart LR
    RUN[브라우저 자동 실행] -->|실패 발생| AGENT["🤖 AI Agent\n상황 판단 및 해소"]
    AGENT -->|해소 완료| RUN
    RUN -->|전체 완료| RESULT[최종 결과]
```