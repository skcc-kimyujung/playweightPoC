# 회귀 실행 — run_from_updated_json.py

> AI 없이, 준비된 파일 2개를 읽어 브라우저를 자동으로 조작합니다.

---

## 입력 파일 2개

```mermaid
flowchart LR
    A["📄 chunks_202603191715.json\n실행 순서 · 그룹 묶음"]
    B["📄 test_execution_action\n_202603191715_updated.json\n각 액션의 tool 정보"]

    A --> C["🎭 run_from_updated_json.py"]
    B --> C

    C --> D["브라우저 자동 실행\n순차적으로 액션 처리"]
    D --> E["📄 회귀 결과 JSON 저장\ndocs/regression/"]
```

| 파일 | 역할 |
|------|------|
| `chunks_*.json` | **실행 순서·묶음** — 어떤 그룹을 먼저 실행할지 |
| `*_updated.json` | **실행 내용** — 각 액션에서 어떤 tool로 무엇을 할지 |

> chunks 파일이 없으면 updated JSON의 전체 액션을 하나의 그룹으로 순서대로 실행합니다.

---

## 실행 방법

```bash
cd ai-server
python scripts/run_from_updated_json.py
```

---

## 출력 파일

```
docs/regression/test_execution_action_202603311007.json
```

원본 수행 기록과 동일한 구조로 저장되며, 각 액션에 실행 후 DOM 스냅샷이 추가됩니다.
이 파일을 원본과 비교해 회귀 여부를 판단합니다.
