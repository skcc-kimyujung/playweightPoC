"""
test_execution_action + test_cases HTML → 누락 액션 검사 + 3단계 LLM 분석 후 파일 저장

⓪ Python  : seq 간격 검사 → 누락 의심 구간 탐지 + LLM 추정
① LLM #1 : 수행기록 → 의미 단위 구간 분리 (chunk)
② LLM #2 : chunk ↔ 기존 TC 빗대기 (covered / partial / not_covered)
③ LLM #3 : 신규 TC 발굴 (기록엔 있는데 TC엔 없는 행동 + Edge Case)
④ Python  : mcp_tool 규칙 기반 매핑 → updatejson 저장
⑤ Python  : TC catalog → HTML 렌더링 → updatets 저장

실행:
    cd ai-server && python scripts/analyze_and_update_add_case.py
"""

import json
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv
load_dotenv(ROOT / ".env")

from app.client.llm_client import LlmClient

# ---------------------------------------------------------------------------
# 경로
# ---------------------------------------------------------------------------
JSON_PATH     = ROOT / "docs" / "json"      / "test_execution_action_202603191715.json"
TS_PATH       = ROOT / "docs" / "ts"        / "testcase_202603191715.html"
OUT_JSON_PATH   = ROOT / "docs" / "updatejson"/ "test_execution_action_202603191715_updated.json"
OUT_CHUNKS_PATH  = ROOT / "docs" / "updatejson"/ "chunks_202603191715.json"
OUT_TS_PATH      = ROOT / "docs" / "updatets"  / "testcase_202603191715_updated.html"
OUT_GAP_PATH     = ROOT / "docs" / "updatejson"/ "gap_report_202603191715.json"

# ---------------------------------------------------------------------------
# 파일 로드
# ---------------------------------------------------------------------------
with open(JSON_PATH, encoding="utf-8-sig") as f:
    raw = json.load(f)
actions: list[dict] = next(iter(raw.values()))
print(f"[로드] 액션 {len(actions)}개")

with open(TS_PATH, encoding="utf-8") as f:
    tc_html = f.read()
print(f"[로드] TC HTML {len(tc_html)} bytes")

llm = LlmClient()

# ===========================================================================
# ⓪ seq 간격 검사 — 누락 액션 탐지
# ===========================================================================
print("\n" + "="*60)
print("⓪ seq 간격 검사 (누락 액션 탐지)")
print("="*60)

def _detect_gaps(actions: list[dict]) -> list[dict]:
    """연속하지 않는 seq 구간을 찾아 반환."""
    sorted_acts = sorted(
        [a for a in actions if a.get("action_sequence") is not None],
        key=lambda x: x["action_sequence"],
    )
    gaps = []
    for i in range(len(sorted_acts) - 1):
        cur  = sorted_acts[i]
        nxt  = sorted_acts[i + 1]
        cur_seq = cur["action_sequence"]
        nxt_seq = nxt["action_sequence"]
        if nxt_seq - cur_seq > 1:
            gaps.append({
                "before_seq" : cur_seq,
                "after_seq"  : nxt_seq,
                "missing_cnt": nxt_seq - cur_seq - 1,
                "before_action": cur,
                "after_action" : nxt,
            })
    return gaps


def _llm_infer_gap(gap: dict) -> dict:
    """갭 전후 액션을 보고 LLM이 누락된 액션을 추정."""
    before = gap["before_action"]
    after  = gap["after_action"]

    def _summarize(a: dict) -> str:
        import json as _json
        meta = {}
        try:
            meta = _json.loads(a.get("metadata") or "{}")
        except Exception:
            pass
        return (
            f"seq={a.get('action_sequence')} | type={a.get('action_type')} | "
            f"desc={a.get('description','')[:80]} | "
            f"label={meta.get('label','')} | url={(a.get('http_url') or '')[:60]}"
        )

    prompt = f"""
너는 UI 테스트 자동화 분석 엔진이다.
수행기록의 action_sequence 번호가 연속되지 않아 {gap['missing_cnt']}개의 액션이 누락된 것으로 의심된다.

## 누락 구간 전후 액션
- 직전 액션: {_summarize(before)}
- 직후 액션: {_summarize(after)}

## 판단 기준
- 직전/직후 액션의 흐름을 보고, 사이에 어떤 UI 조작이 빠졌을 가능성이 높은지 추정하라.
- 라디오버튼, 체크박스, 커스텀 컴포넌트 클릭처럼 녹화 도구가 놓치기 쉬운 액션을 우선 고려하라.
- 단순 번호 누락(실제 액션 없음)일 가능성도 판단하라.

반드시 아래 JSON 형식으로만 답하라 (설명 없이):
{{
  "suspicion_level": "high | medium | low",
  "estimated_missing": [
    {{
      "action_type": "click",
      "description": "삭제 대상 행의 라디오버튼 클릭 (행 선택)",
      "reason": "삭제 버튼이 행 선택 없이는 비활성화되는 UI 패턴"
    }}
  ],
  "summary": "한 문장 요약"
}}
"""
    raw = llm.complete(prompt, max_tokens=400, timeout=60.0)
    import re as _re, json as _json
    raw = _re.sub(r"```(?:json)?\s*", "", raw).replace("```", "").strip()
    m = _re.search(r"\{.*\}", raw, _re.DOTALL)
    if m:
        try:
            return _json.loads(m.group())
        except Exception:
            pass
    return {"suspicion_level": "low", "estimated_missing": [], "summary": "LLM 파싱 실패"}


gaps = _detect_gaps(actions)
gap_report = []

if not gaps:
    print("  → 누락 의심 구간 없음 ✅")
else:
    print(f"  → 누락 의심 구간 {len(gaps)}개 발견\n")
    for g in gaps:
        print(f"  [seq {g['before_seq']} → {g['after_seq']}] {g['missing_cnt']}개 누락 의심")
        result = _llm_infer_gap(g)
        level  = result.get("suspicion_level", "low")
        icon   = "🔴" if level == "high" else "🟡" if level == "medium" else "⚪"
        print(f"    {icon} 의심도: {level}")
        print(f"    요약: {result.get('summary', '')}")
        for est in result.get("estimated_missing", []):
            print(f"    → 추정 누락: [{est.get('action_type')}] {est.get('description')}")
            print(f"       이유: {est.get('reason')}")
        print()

        gap_report.append({
            "before_seq"       : g["before_seq"],
            "after_seq"        : g["after_seq"],
            "missing_cnt"      : g["missing_cnt"],
            "suspicion_level"  : level,
            "estimated_missing": result.get("estimated_missing", []),
            "summary"          : result.get("summary", ""),
        })

# gap report 저장
OUT_GAP_PATH.parent.mkdir(parents=True, exist_ok=True)
with open(OUT_GAP_PATH, "w", encoding="utf-8") as f:
    import json as _json_gap
    _json_gap.dump(gap_report, f, ensure_ascii=False, indent=2)
print(f"  [저장] {OUT_GAP_PATH.name}\n")


# ---------------------------------------------------------------------------
# 액션 요약 (토큰 절감)
# ---------------------------------------------------------------------------
def _parse_meta(raw_meta: str | None) -> dict:
    try:
        return json.loads(raw_meta or "{}")
    except Exception:
        return {}

summarized = []
for a in sorted(actions, key=lambda x: x.get("action_sequence") or 0):
    meta = _parse_meta(a.get("metadata"))
    coords = meta.get("coordinates") or {}
    summarized.append({
        "action_id":       a.get("action_id"),
        "action_sequence": a.get("action_sequence"),
        "action_type":     a.get("action_type"),
        "description":     a.get("description"),
        "label":           meta.get("label"),
        "value":           meta.get("value"),
        "http_url":        a.get("http_url"),
        "http_method":     a.get("http_method"),
        "http_status":     a.get("http_status"),
        "coord_x":         coords.get("x"),
        "coord_y":         coords.get("y"),
    })

# ---------------------------------------------------------------------------
# 공통 헬퍼
# ---------------------------------------------------------------------------
def _clean_json(text: str) -> str:
    return re.sub(r"```(?:json)?\s*", "", text).replace("```", "").strip()

def _extract_json_array(text: str) -> list:
    text = _clean_json(text)
    match = re.search(r"\[.*\]", text, re.DOTALL)
    if match:
        try:
            return json.loads(match.group())
        except Exception:
            pass
    return []

def _extract_json_object(text: str) -> dict:
    text = _clean_json(text)
    start = text.find("{")
    if start == -1:
        return {}
    depth, end = 0, -1
    for i, ch in enumerate(text[start:], start):
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                end = i
                break
    if end == -1:
        return {}
    try:
        return json.loads(text[start:end + 1])
    except Exception as exc:
        print(f"[경고] JSON 파싱 실패: {exc}")
        return {}

# ===========================================================================
# ① LLM #1 : 구간 자동 분리
# ===========================================================================
print("\n" + "="*60)
print("① 구간 자동 분리")
print("="*60)

prompt_chunk = f"""
너는 UI 테스트 자동화 분석 엔진이다.
아래 수행기록(action_sequence 순)을 읽고, 사용자의 행동을 의미 단위로 구간(chunk) 분리하라.

규칙:
- 연속된 액션들이 하나의 기능/목적을 수행하면 하나의 chunk로 묶는다
- request 액션은 chunk 경계 판단에 참고하되 chunk 이름에 영향을 주지 않는다
- chunk 이름은 사용자가 무엇을 하려 했는지 명확하게 작성 (예: "로그인", "요구사항 정의 페이지 진입", "목록 조회", "엑셀 다운로드", "요구사항 삭제", "요구사항 추가")

skip_if 작성 규칙:
- 각 chunk가 이미 완료된 상태인지 판단하기 위한 조건을 정의한다
- url_contains       : 이 URL 패턴 중 하나라도 포함되면 완료 후보 (OR 조건)
- visible_text_any   : 이 텍스트 중 하나라도 화면에 보이면 완료 신호 (OR 조건)
- not_visible_text_all: 이 텍스트들이 하나라도 보이면 아직 미완료 (AND 블로커)
- 조건이 불명확하거나 판단하기 어려운 chunk는 skip_if를 null로 설정

예시:
- 로그인 chunk → 로그아웃 버튼/대시보드가 보이면 이미 로그인됨
- 페이지 진입 chunk → 해당 페이지 URL이 현재 URL에 포함되면 이미 진입됨
- 데이터 추가/삭제 chunk → 실행 결과를 URL/텍스트만으로 판단하기 어려우므로 null

반드시 아래 JSON 배열 형식으로만 답하라 (설명 없이):
[
  {{
    "chunk_id": 1,
    "name": "로그인",
    "description": "아이디·비밀번호 입력 후 로그인 버튼 클릭",
    "action_sequences": [1, 2, 3],
    "skip_if": {{
      "url_contains": ["/dashboard", "/home", "/ko"],
      "visible_text_any": ["로그아웃", "대시보드", "내정보", "프로필"],
      "not_visible_text_all": ["아이디", "비밀번호", "로그인"]
    }}
  }},
  {{
    "chunk_id": 2,
    "name": "요구사항 삭제",
    "description": "삭제 버튼 클릭 후 확인",
    "action_sequences": [10, 11],
    "skip_if": null
  }},
  ...
]

수행기록:
{json.dumps(summarized, ensure_ascii=False, indent=2)}
"""

resp_chunk = llm.complete(prompt_chunk, max_tokens=3000)
chunks: list[dict] = _extract_json_array(resp_chunk)

print(f"  → 구간 {len(chunks)}개 분리 완료")
for c in chunks:
    seqs = c.get("action_sequences", [])
    print(f"     [{c.get('chunk_id')}] {c.get('name')} | seq {seqs[0] if seqs else '?'}~{seqs[-1] if seqs else '?'} ({len(seqs)}개 액션)")

# ===========================================================================
# ② LLM #2 : TC 빗대기
# ===========================================================================
print("\n" + "="*60)
print("② TC 빗대기 (chunk ↔ 기존 TC 매핑)")
print("="*60)

prompt_mapping = f"""
너는 UI 테스트 자동화 분석 엔진이다.
분리된 구간(chunk)과 기존 TC 목록을 비교해 커버리지를 판정하라.

커버리지 기준:
- covered   : chunk에서 TC의 입력/조건과 기대 결과를 모두 확인할 수 있음
- partial   : chunk에서 TC의 일부만 수행됨 (예: 저장은 했지만 ID 채번 검증 없음)
- not_covered: 수행기록에 해당 TC 행동이 전혀 없음

반드시 아래 JSON 배열 형식으로만 답하라 (설명 없이):
[
  {{
    "tc_id": "TC-01-01",
    "tc_name": "전체 목록 로딩",
    "coverage": "covered",
    "matched_chunk_ids": [3],
    "matched_chunk_names": ["목록 조회"],
    "reason": "POST search 호출 후 3건 목록 렌더링 확인"
  }},
  ...
]

기존 TC (HTML):
{tc_html}

분리된 구간:
{json.dumps(chunks, ensure_ascii=False, indent=2)}
"""

resp_mapping = llm.complete(prompt_mapping, max_tokens=4000)
tc_coverage: list[dict] = _extract_json_array(resp_mapping)

print(f"  → TC {len(tc_coverage)}개 커버리지 분석 완료")
cov_counts = {"covered": 0, "partial": 0, "not_covered": 0}
for tc in tc_coverage:
    cov = tc.get("coverage", "not_covered")
    cov_counts[cov] = cov_counts.get(cov, 0) + 1
    icon = "✅" if cov == "covered" else "⚠️" if cov == "partial" else "○"
    print(f"     {icon} {tc.get('tc_id')} {tc.get('tc_name')} → {cov}")
print(f"\n     커버리지 요약: covered={cov_counts['covered']} | partial={cov_counts['partial']} | not_covered={cov_counts['not_covered']}")

# ===========================================================================
# ③ LLM #3 : 신규 TC 발굴
# ===========================================================================
print("\n" + "="*60)
print("③ 신규 TC 발굴 (기록엔 있는데 TC엔 없는 행동 + Edge Case)")
print("="*60)

prompt_discover = f"""
너는 UI 테스트 자동화 분석 엔진이다.
수행기록 구간과 기존 TC 커버리지 결과를 바탕으로 다음을 수행하라:

1. 기존 TC 변경안 생성 (keep / revise / add / remove_candidate)
   - 수행기록에 없다고 TC를 삭제하지 말 것 → remove_candidate로만 표시
   - covered된 TC 중 기대결과 보완이 필요하면 revise
2. 수행기록에 있는 행동인데 기존 TC에 없는 것 → 신규 TC (add)
3. Edge Case 적극 발굴:
   빈값 입력 / 공백만 입력 / 최대길이 초과 / 특수문자·이모지 /
   다중 선택 / 취소·ESC·팝업닫기 / 중복값 / API 호출 검증
4. 수행기록의 모든 click 액션은 반드시 TC에 포함시켜야 한다
   - 어떤 클릭도 "사전 조건"이나 "전제"로 흡수시키지 말 것
   - 메뉴 탭 클릭, 버튼 클릭, 링크 클릭 등 모두 독립된 TC로 만들 것
   - 예: "공정상세 관리 탭 클릭" → TC "공정상세 관리 메뉴 클릭 시 해당 페이지로 이동"
   - 클릭 TC는 별도 섹션(EDGE 등)으로 분리하지 말고 반드시 관련 기능 섹션 안에 포함시킬 것
   - 예: 목록 페이지 진입을 위한 메뉴 클릭 → 목록 조회 섹션에 포함
   - 예: 추가하기 버튼 클릭 → 요구사항 추가 섹션에 포함
   - 예: 삭제 버튼 클릭 → 삭제 섹션에 포함
5. 각 섹션 내 TC 순서 규칙
   - 기존 TC(keep / revise) → 신규 TC(add) 순으로 배치
   - 신규 TC는 해당 기능의 실행 흐름 순서대로 배치할 것
   - 예: 목록 조회 섹션 → 메뉴 클릭(페이지 진입) → 목록 로딩 확인 → 검색/필터 순
   - 예: 요구사항 추가 섹션 → 추가하기 버튼 클릭 → 폼 입력 → 저장 순

반드시 아래 JSON 형식으로만 답하라 (설명 없이):
{{
  "sections": [
    {{
      "section_id": "TC-00",
      "section_name": "로그인",
      "badge_color": "badge-teal",
      "badge_label": "기능",
      "tcs": [
        {{
          "tc_id": "TC-00-01",
          "name": "정상 로그인",
          "condition": "아이디(07102) + 비밀번호 입력 후 로그인 클릭",
          "expected": "대시보드로 이동, 로그인 성공",
          "coverage": "covered",
          "change_type": "add",
          "source_chunk": "로그인"
        }}
      ]
    }},
    ...
  ]
}}

기존 TC HTML:
{tc_html}

구간 목록:
{json.dumps(chunks, ensure_ascii=False, indent=2)}

TC 커버리지 결과:
{json.dumps(tc_coverage, ensure_ascii=False, indent=2)}
"""

resp_discover = llm.complete(prompt_discover, max_tokens=8000, timeout=300.0)
tc_catalog: dict = _extract_json_object(resp_discover)

sections = tc_catalog.get("sections", [])
print(f"  → 섹션 {len(sections)}개 생성")
for sec in sections:
    tcs = sec.get("tcs", [])
    add_cnt  = sum(1 for t in tcs if t.get("change_type") == "add")
    rev_cnt  = sum(1 for t in tcs if t.get("change_type") == "revise")
    keep_cnt = sum(1 for t in tcs if t.get("change_type") == "keep")
    print(f"     [{sec.get('section_id')}] {sec.get('section_name')} | TC {len(tcs)}개 (add={add_cnt} revise={rev_cnt} keep={keep_cnt})")

# ===========================================================================
# ④ Python: mcp_tool 규칙 기반 매핑
# ===========================================================================
print("\n" + "="*60)
print("④ mcp_tool 규칙 기반 매핑")
print("="*60)

# MCP 실행에서 제외할 클릭 키워드 (다운로드/내보내기 계열)
_EXCLUDED_CLICK_KW = [
    "다운로드", "download", "엑셀", "excel", "csv",
    "export", "내보내기", "인쇄", "print", "pdf",
]


def _normalize_label(label: str) -> str:
    """중복 텍스트 제거: 'ABC ABC' → 'ABC'"""
    if not label:
        return label
    half = len(label) // 2
    if half > 1 and label[:half] == label[half:]:
        return label[:half]
    return label


def _is_excluded_click(label: str) -> bool:
    """다운로드·내보내기 성격의 클릭이면 True → execution_excluded 처리"""
    lw = _normalize_label(label).lower()
    return any(kw in lw for kw in _EXCLUDED_CLICK_KW)


def _build_mcp_tool(a: dict) -> dict | None:
    atype = a.get("action_type")
    meta  = _parse_meta(a.get("metadata"))
    coords = meta.get("coordinates") or {}
    raw_label = meta.get("label") or a.get("description") or ""
    label = _normalize_label(raw_label)   # 중복 텍스트 정규화
    value = meta.get("value")
    x, y  = coords.get("x"), coords.get("y")

    if atype == "click":
        # 다운로드/내보내기 버튼은 MCP 실행 불가 → 제외
        if _is_excluded_click(label):
            return {
                "tool_name": None,
                "execution_excluded": True,
                "purpose": "download_excluded",
                "reason": f"download/export action: {label}",
            }
        params: dict = {"element": label}
        if x is not None and y is not None:
            params["coordinate"] = [x, y]
        return {"tool_name": "browser_click", "params": params}

    if atype == "type":
        params = {"element": label}
        if value is not None:
            params["text"] = value
        return {"tool_name": "browser_type", "params": params}

    if atype == "navigate":
        nav_url = a.get("http_url") or ""
        if not nav_url:
            desc = a.get("description", "")
            m = re.search(r"https?://\S+", desc)
            nav_url = m.group() if m else ""
        return {"tool_name": "browser_navigate", "params": {"url": nav_url}}

    if atype == "submit":
        return {"tool_name": "browser_press_key", "params": {"key": "Enter"}}

    if atype == "request":
        return {
            "tool_name": None,
            "execution_excluded": True,
            "purpose": "validation_only",
            "http_method": a.get("http_method"),
            "http_url": a.get("http_url"),
            "http_status": a.get("http_status"),
        }

    return None

updated_actions = []
tool_counts: dict[str, int] = {}
for a in actions:
    a_copy = dict(a)
    a_copy["mcp_tool"] = _build_mcp_tool(a)
    tool_name = (a_copy["mcp_tool"] or {}).get("tool_name") or "excluded"
    tool_counts[tool_name] = tool_counts.get(tool_name, 0) + 1
    updated_actions.append(a_copy)

for tool, cnt in tool_counts.items():
    print(f"     {tool}: {cnt}개")

# ===========================================================================
# ⑤ Python: TC catalog → HTML 렌더링
# ===========================================================================
print("\n" + "="*60)
print("⑤ TC HTML 렌더링")
print("="*60)

COV_BADGE = {
    "covered":     '<span class="cov-covered">✅ covered</span>',
    "partial":     '<span class="cov-partial">⚠️ partial</span>',
    "not_covered": '<span class="cov-not">○ not covered</span>',
}
CHG_CLASS = {
    "mapping":        "ct-keep",
    "update mapping": "ct-revise",
    "add mapping":    "ct-add",
    "remove_candidate": "ct-remove",
}

def _to_display_change(chg: str, cov: str) -> str:
    """LLM change_type → 표시용 레이블 변환"""
    if chg == "add":
        return "add mapping"
    if chg in ("revise", "deprecate"):
        return "update mapping"
    if chg == "keep" and cov in ("covered", "partial"):
        return "mapping"
    return chg  # remove_candidate 등 그대로

def _render_html(catalog: dict) -> str:
    style = """<style>
* { box-sizing: border-box; }
.wrap { padding: 16px 0; font-size: 14px; color: var(--color-text-primary); }
.section { margin-bottom: 20px; border: 1px solid var(--color-border-tertiary); border-radius: var(--border-radius-lg); overflow: hidden; }
.sec-header { display: flex; align-items: center; gap: 10px; padding: 12px 16px; background: var(--color-background-secondary); cursor: pointer; user-select: none; }
.sec-header:hover { background: var(--color-background-tertiary); }
.sec-badge { font-size: 11px; font-weight: 500; padding: 2px 8px; border-radius: 99px; }
.badge-purple { background: #EEEDFE; color: #3C3489; }
.badge-teal   { background: #E1F5EE; color: #085041; }
.badge-amber  { background: #FAEEDA; color: #633806; }
.badge-coral  { background: #FAECE7; color: #712B13; }
.badge-blue   { background: #E6F1FB; color: #0C447C; }
@media (prefers-color-scheme: dark) {
  .badge-purple { background: #26215C; color: #CECBF6; }
  .badge-teal   { background: #04342C; color: #9FE1CB; }
  .badge-amber  { background: #412402; color: #FAC775; }
  .badge-coral  { background: #4A1B0C; color: #F5C4B3; }
  .badge-blue   { background: #042C53; color: #B5D4F4; }
}
.sec-title { font-weight: 500; font-size: 14px; flex: 1; }
.arrow { transition: transform .2s; font-size: 12px; color: var(--color-text-secondary); }
.arrow.open { transform: rotate(90deg); }
.tc-table { width: 100%; border-collapse: collapse; }
.tc-table th { font-size: 11px; font-weight: 500; color: var(--color-text-secondary); padding: 8px 14px; text-align: left; border-bottom: 1px solid var(--color-border-tertiary); background: var(--color-background-secondary); }
.tc-table td { font-size: 12px; padding: 9px 14px; border-bottom: 1px solid var(--color-border-tertiary); vertical-align: top; line-height: 1.5; }
.tc-table tr:last-child td { border-bottom: none; }
.tc-table tr:hover td { background: var(--color-background-secondary); }
.tc-id { color: var(--color-text-secondary); font-family: var(--font-mono); font-size: 11px; }
.body-content { display: none; }
.body-content.open { display: block; }
.cov-covered { background: #d1fae5; color: #065f46; border-radius: 99px; padding: 1px 6px; font-size: 10px; white-space: nowrap; }
.cov-partial  { background: #fef3c7; color: #92400e; border-radius: 99px; padding: 1px 6px; font-size: 10px; white-space: nowrap; }
.cov-not      { background: #f3f4f6; color: #6b7280; border-radius: 99px; padding: 1px 6px; font-size: 10px; white-space: nowrap; }
.ct-keep   { color: #6b7280; font-size: 10px; }
.ct-revise { color: #2563eb; font-size: 10px; font-weight: 600; }
.ct-add    { color: #059669; font-size: 10px; font-weight: 600; }
.ct-remove { color: #dc2626; font-size: 10px; font-weight: 600; }
</style>"""

    rows_html = []
    for sec in catalog.get("sections", []):
        tcs = sec.get("tcs", [])
        tc_rows = []
        for t in tcs:
            cov   = t.get("coverage", "not_covered")
            chg   = t.get("change_type", "keep")
            # 수행기록에 없는 TC는 제외 (change 종류 무관)
            if cov == "not_covered":
                continue
            display_chg = _to_display_change(chg, cov)
            tc_rows.append(
                f'    <tr><td class="tc-id">{t.get("tc_id", "")}</td>'
                f'<td>{t.get("name", "")}</td>'
                f'<td>{t.get("condition", "")}</td>'
                f'<td>{t.get("expected", "")}</td>'
                f'<td class="{CHG_CLASS.get(display_chg, "ct-keep")}">{display_chg}</td></tr>'
            )
        tc_body = "\n".join(tc_rows)
        rows_html.append(f"""
<div class="section">
  <div class="sec-header" onclick="toggle(this)">
    <span class="sec-badge {sec.get('badge_color', 'badge-blue')}">{sec.get('badge_label', '기능')}</span>
    <span class="sec-title">{sec.get('section_id')} · {sec.get('section_name')}</span>
    <span class="arrow open">▶</span>
  </div>
  <div class="body-content open">
  <table class="tc-table">
    <tr><th style="width:80px">TC ID</th><th style="width:200px">테스트 항목</th><th>입력/조건</th><th>기대 결과</th><th style="width:90px">구분</th></tr>
{tc_body}
  </table>
  </div>
</div>""")

    script = """<script>
function toggle(header) {
  const body = header.nextElementSibling;
  const arrow = header.querySelector('.arrow');
  const isOpen = body.classList.contains('open');
  body.classList.toggle('open', !isOpen);
  arrow.classList.toggle('open', !isOpen);
}
</script>"""

    return style + '\n<div class="wrap">\n' + "\n".join(rows_html) + "\n</div>\n" + script

updated_html = _render_html(tc_catalog) if sections else ""
total_tcs = sum(len(s.get("tcs", [])) for s in sections)
print(f"  → TC 총 {total_tcs}개 렌더링 완료")

# ===========================================================================
# 파일 저장
# ===========================================================================
OUT_JSON_PATH.parent.mkdir(parents=True, exist_ok=True)
OUT_TS_PATH.parent.mkdir(parents=True, exist_ok=True)

original_key = next(iter(raw.keys()))
with open(OUT_JSON_PATH, "w", encoding="utf-8") as f:
    json.dump({original_key: updated_actions}, f, ensure_ascii=False, indent="\t")
print(f"\n[저장] {OUT_JSON_PATH.name}")

with open(OUT_CHUNKS_PATH, "w", encoding="utf-8") as f:
    json.dump({"chunks": chunks, "tc_catalog": tc_catalog}, f, ensure_ascii=False, indent=2)
print(f"[저장] {OUT_CHUNKS_PATH.name}")

if updated_html:
    with open(OUT_TS_PATH, "w", encoding="utf-8") as f:
        f.write(updated_html)
    print(f"[저장] {OUT_TS_PATH.name}")
else:
    print("[경고] TC catalog가 비어 있어 HTML 저장 스킵")

# ===========================================================================
print("\n" + "="*60)
print("완료")
print(f"  ① 구간       : {len(chunks)}개")
print(f"  ② 커버리지   : covered={cov_counts['covered']} partial={cov_counts['partial']} not_covered={cov_counts['not_covered']}")
print(f"  ③ 총 TC      : {total_tcs}개")
print(f"  updatejson : {OUT_JSON_PATH.name}")
print(f"  updatets   : {OUT_TS_PATH.name}")
print("="*60)