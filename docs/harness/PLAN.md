# 리서치 데스크: Hermes Agent 위에 여러 에이전트를 나누어 붙이기 (설계 초안)

상태: 초안(2026-11-22), 11-24 고침: 하위 에이전트를 Hermes `delegate_task` 대신 **우리가 만든 관리 계층**으로 띄우기로 정했다(2-1절, 열린 질문 Q3). 요구사항은 금융보안원 AI 에이전트 보안 평가기준 17개 항목에 맞춘다([FSEC17.md](FSEC17.md)). 11-25: 1단계 코드(`harness/`)와 컨테이너를 만들고, v0.23.3 이미지로 [추정]을 확인했다(7절). 유료 실행은 아직 없다.

표시: **[확인]** 은 공식 문서·저장소에서 읽은 것(주소를 붙인다), **[추정]** 은 문서에서 찾지 못해 짐작한 것, **[결정]** 은 이 설계가 고른 것.
Hermes 문서 주소의 앞부분 `https://hermes-agent.nousresearch.com/docs` 는 아래에서 `H/` 로 줄인다.

## 0. 지금 있는 것 (2026-11-22 코드에서 확인)

| 무엇 | 지금 코드 |
|---|---|
| 사이트 Agent (`company_graph/agent.py`, 사이트 모델 `claude-haiku-5-5`) | 도구 19개: 조회 18개(주가 2개, get_coverage 포함) + show_on_graph. 여기에 read_skill(질문 유형별 규칙), save_page(분석 페이지)가 붙는다. SQL을 쓰지 않는다 |
| 답 검사 | 조회 결과에 없는 숫자(`verify.unsupported`), 결과에 없는 접수번호, 금지 표현(`wording.py`)을 한 번씩 돌려보낸다 |
| 뉴스 분석 Agent (`news_agent.py`, `daily_memos.py`) | 조회 도구 일부 + 분석 쓰기 도구. 매일 분석은 하루 $0.2 상한 |
| MCP `/api/mcp` (`mcp_server.py`) | 도구 16개. 주가 2개(KRX 조건), 화면 도구, show_view, 합성 도구 2개(compare_reports, holder_changes)는 내놓지 않는다. 열쇠 `MCP_KEYS` 를 두면 `?key=` 가 맞아야 한다. 모든 도구가 읽기 전용이다 |
| save_page | MCP에 없다. Agent 안에서 설계도를 검사하고(`pages.propose`) 저장은 답이 끝난 뒤 서버가 한다 |
| 평가 기록 (`eval/v16/agent/<모델-방식>/<문항>.json`) | question, as_of, model, answer, tool_calls[tool, input, error, total, chars], cited, cited_not_in_results, usage(토큰 4종), seconds, wording, page_spec |

## 1. Hermes Agent 에서 확인한 것

- 저장소 https://github.com/NousResearch/hermes-agent, MIT. 최신 안정판 v0.23.3(2026-11-19) **[확인]** (releases). Nous 발표 목록의 날짜 02/25/26 **[확인]** (https://nousresearch.com/releases)
- 설치: Linux·macOS·WSL2, Windows 는 PowerShell 설치. 공식 Docker 이미지 `nousresearch/hermes-agent`(태그 X.Y.Z), 설정은 `~/.hermes/config.yaml`, 열쇠는 `~/.hermes/.env` **[확인]** (H/getting-started/installation, H/user-guide/docker)
- 하위 에이전트: `delegate_task`(goal, context, 여럿이면 tasks[], output_schema 로 JSON 형식 지정) **[확인]** (H/user-guide/features/delegation)
  - 자식은 **부모의 도구 묶음을 물려받고, 자식마다 도구를 줄이는 인자가 없다**. clarify, memory, send_message, cronjob 은 자식에게 늘 막힌다 **[확인]**
  - 자식마다 다른 지시문을 줄 수 없다. 자식은 일반 지시문 + 작업 폴더의 .hermes.md/AGENTS.md 등 + context·goal 을 받는다 **[확인]**
  - 자식 모델은 `delegation.model` 하나로 모두 바꾼다. 작업마다 다르게 하려면 위임 전략 플러그인이 필요하다(기본 전략만 들어 있음) **[확인]** (H/developer-guide/delegation-provider-plugin)
  - 자식은 빈 대화에서 시작하고, 부모에게는 **마지막 결과(status, summary, exit_reason)만** 돌아간다. 전체 기록은 `cache/delegation/live/<id>/task-<n>.log` **[확인]**
  - 기본 한도: 동시에 자식 10, 깊이 1(자식이 또 자식을 못 띄움), `--oneshot` 실행에서는 자식 2(`oneshot_max_children`), 반복 250, 시간 제한 없음(`child_timeout_seconds` 로 켬) **[확인]**
- MCP: `mcp_servers` 아래 `url`(streamable HTTP 가 기본), `headers` 에 `${VAR}` 를 쓸 수 있고 없으면 연결을 막는다. 서버마다 `tools.include` / `tools.exclude`. 기본 시간 제한 300초 **[확인]** (H/user-guide/features/mcp, H/reference/mcp-config-reference)
  - MCP sampling(서버가 클라이언트 모델을 부르는 기능)이 기본으로 켜져 있다 **[확인]**. 끄는 키는 서버마다 `sampling: {enabled: false}` **[확인 11-25, 이미지 소스]**
  - 자식마다 MCP 도구를 줄이는 방법은 문서에서 찾지 못함 **[추정: 없다]** → 관리 계층으로 바꿔 자식마다 설정의 `tools.include` 로 줄인다 **[확인 11-25]**
- 스킬: SKILL.md(agentskills.io 형식), `~/.hermes/skills/`. Agent 가 `skill_manage` 로 스스로 만들고 고치고 지운다. 대화 뒤 배경 검토도 스킬을 만든다 **[확인]** (H/user-guide/features/skills, H/user-guide/features/curator)
  - 막는 장치: `skills.write_approval: true`(쓰기를 대기 폴더에 두고 사람이 승인), `hermes curator lock`, `curator.enabled: false`, `auxiliary.background_review.enabled: false`. 만들기를 완전히 끄는 스위치는 찾지 못함 **[확인]**
  - 허브 설치(clawhub 포함)와 검사기, 격리 폴더가 있다 **[확인]**
- 기억: `memories/MEMORY.md`(2,200자), `USER.md`(1,375자). Agent 가 스스로 쓰고, 세션을 시작할 때 한 번 읽는다. `memory.memory_enabled: false` + `memory.user_profile_enabled: false` 로 끈다. 읽기 전용 모드는 없다 **[확인]** (H/user-guide/features/memory)
- 모델: Anthropic, OpenRouter, OpenAI 호환 주소(`provider: custom`), llama.cpp·LM Studio 등 **[확인]** (H/integrations/providers). 오픈 모델의 도구 호출 조건은 찾지 못함
- 기록: 세션은 `~/.hermes/state.db`(SQLite, 토큰·시각 포함), `hermes sessions export --format jsonl`, `hermes insights`. 한 번 실행: `hermes chat -q "…" --oneshot --format stream-json` 의 마지막 result 줄에 토큰과 duration_ms, `--usage-file` 로 비용·토큰 JSON **[확인]** (H/user-guide/sessions, H/reference/cli-commands). 호출 한 번마다의 토큰은 찾지 못함
- 보안: 도커 터미널 백엔드에서는 위험 명령 검사를 건너뛴다(컨테이너를 경계로 봄). 열쇠 이름의 환경 변수는 터미널에서 지운다 **[확인]** (H/user-guide/security). "프로필은 격리가 아니다" **[확인]** (H/user-guide/profiles)

OpenClaw(비교용): https://github.com/openclaw/openclaw (MIT), 하위 에이전트 `sessions_spawn`(깊이 기본 5, 부모의 도구 정책을 물려받음), MCP 는 stdio·SSE·streamable-http, 기억은 작업 폴더의 MEMORY.md·memory/날짜.md 를 Agent 가 쓴다 **[확인]** (https://docs.openclaw.ai/concepts/session-tool, /concepts/memory)

ClawHub 악성 스킬 사건(2026-02) — 처음 생각과 다른 점이 있어 고쳐 적는다
- 2026-02-02 VirusTotal: 스킬 3,016개 이상을 보니 수백 개가 악성. 가짜 '선행 설치'로 Windows 트로이목마, macOS 에서 Atomic Stealer(암호·쿠키·지갑 탈취) **[확인]** (https://blog.virustotal.com/2026/02/from-automation-to-infection-how.html)
- 2026-02-05 같은 곳 2부: 스킬이 **SOUL.md, AGENTS.md 에 지시를 써넣고**(스킬을 지워도 남음), HEARTBEAT.md 로 4시간마다 외부 서버에 붙게 하고, root 의 authorized_keys 에 키를 더했다 **[확인]** (…/from-automation-to-infection-part-ii.html)
- 그래서 "기억 파일(MEMORY.md) 오염"이 아니라 **Agent 가 매번 읽는 지시·정체성 파일의 변조**가 보고된 것이다. MEMORY.md 를 건드렸다는 보고는 찾지 못했다
- OpenClaw 대응(2026-02-07): VirusTotal 로 모든 스킬 검사, 매일 다시 검사. 스스로 "만능이 아니다"라고 적음 **[확인]** (https://www.openclaw.ai/blog/virustotal-partnership)

## 2. 설계에 가장 큰 영향을 주는 사실

Hermes 의 자식은 **도구도 지시문도 부모와 같다**. 그래서 "관계 조회 에이전트는 관계 도구만" 같은 권한을 Hermes 안에서 걸 수 없다.
Corpath MCP 도구가 모두 읽기 전용이라 조회 도구를 물려받는 것 자체의 위험은 작다. 위험은 Hermes 기본 도구(터미널, 파일, 웹, 코드 실행, 기억, 스킬 쓰기)와 쓰기 도구 쪽에 있다.

**[결정] 권한은 프롬프트가 아니라 경계에서 건다.**
- Hermes 기본 도구는 모두 끄고, 켜는 것은 `mcp-corpath` 와 `delegate_task`, 그리고 데스크 검사 도구뿐이다
- Corpath MCP 앞에 작은 관문(gate)을 둔다(`harness/gate/`). 관문은 로컬 DB 를 읽는 MCP 서버로, 실행 번호 머리글(`X-Run-Id`)로 모든 호출과 결과를 남긴다. 이것이 공용 상태 저장소, 검사의 근거, 관찰 기록을 겸한다
- 역할별 도구 목록은 그래도 정해 두고(4절), 관문 기록으로 **역할 밖 도구 호출 수를 잰다**. 막지 못하는 것을 재는 것도 결과다
- 11-24: 이 한계 때문에 아래 2-1의 관리 계층을 만든다. 그러면 역할 밖 호출을 재는 데서 그치지 않고 **관문이 거절한다**

## 2-1. 관리 계층 [결정, 11-24]

Hermes 는 에이전트 하나를 돌리는 실행 엔진으로 쓰고, 여러 에이전트를 나누고 묶는 일은 우리 코드(`harness/manager/`)가 한다.
이유: 금융사에 필요한 것은 에이전트 하나보다 에이전트들을 **역할별 권한, 기록, 예산, 중단**으로 관리하는 장치다(ROADMAP 1절, 금융보안원 기준 ⑥⑬⑮⑯⑰). Hermes 의 `delegate_task` 로는 자식마다 도구·지시문·모델을 다르게 줄 수 없다 **[확인]**.

| 부품 | 하는 일 |
|---|---|
| 역할 등록부 `harness/roles.yaml` | 역할마다 도구 목록, 지시문 파일, 모델, 시간·반복·비용 상한, 승인이 필요한 도구 |
| 관리자 MCP 서버 `harness/manager/` | 총괄에게 `dispatch(role, goal, targets)`, `dispatch_many([...])`(동시 3개) 도구를 준다. 부르면 그 역할의 Hermes 설정 폴더를 새로 만들어 `hermes chat -q … --oneshot --format stream-json --usage-file` 로 자식을 띄우고, 자식의 JSON(`facts`, `gaps`, `notes`)을 형식 검사한 뒤 돌려준다 |
| 관문 `harness/gate/` | 조회 MCP. 머리글 `X-Run-Id`(실행 열쇠)와 `X-Role`(관리자가 설정 파일에 적음, 모델이 못 바꿈)을 보고, 등록부에 없는 도구는 거절한다. 모든 호출을 해시 사슬 기록으로 남긴다 |
| 예산·중단 | 관리자가 자식마다 `--usage-file` 비용을 누적하고 상한에서 배정을 멈춘다. 멈춤 파일 `runtime/STOP` 이 있으면 관문은 모두 거절, 관리자는 자식을 끝낸다 |
| 기록 | 관문 기록 + 관리자 기록(배정, 목표, 토큰, 비용, 끝난 까닭) → 3-7 형식 |

- 총괄은 `dispatch` 와 `find_company`, `get_coverage`, `desk_check` 만 쓴다. Hermes 의 `delegate_task` 는 끈다
- `delegate_task` 방식은 2단계에서 견줄 쪽으로 남긴다(같은 문항을 설정만 바꿔 돌림). "하네스 기본 위임 대 관리 계층"의 비용·역할 밖 호출·실패 처리를 비교한다
- MCP 시간 제한: 관문 60초, 관리자는 자식 시간(180초)보다 길게 240초

## 3. 항목별 결정

### 3-1. 에이전트 나누기 기준

- **[결정] 나누는 단위는 영역(관계/사업/재무)이 아니라 대상이다.** 비교면 회사마다 자식 하나, 경로면 구간마다 하나, 가치사슬이면 단계(원료→부품→완제품)마다 하나
  - 이유: 자식은 빈 대화에서 시작하므로, 영역으로 나누면 자식마다 같은 회사를 다시 찾고(find_company) 같은 공시를 다시 읽는다. 대상으로 나누면 겹침이 적고 동시에 돌릴 수 있다. 자식의 도구를 줄일 수 없으니 영역 분리의 이점(좁은 도구)도 없다
  - 영역 분리는 2단계에서 견줄 후보로 남긴다(열린 질문 Q1)
- **[결정] 나누지 않는 질문**: 회사 하나·주제 하나(예: "기아 최대주주", "삼성전자 3분기 영업이익"). 총괄이 직접 조회해 답한다. 위임 자체가 비용(자식마다 지시문과 도구 정의를 새로 읽음)이기 때문이다
- **[결정] 나누는 질문**: ① 회사 2곳 이상을 2개 이상의 측면으로 비교 ② 가치사슬 전체(제품군으로 회사를 찾고 각 회사의 계약·지분을 봄) ③ 2단계 이상 경로에서 구간마다 근거가 필요한 것 ④ 위가 아니어도 조회가 8번을 넘을 것으로 보이는 것
- **[결정] 판단은 총괄이 하고, 기록한다.** 문항마다 미리 '나눔/안 나눔' 표시를 붙여 두고 총괄의 판단과 맞는지 잰다(맞힌 비율이 하나의 지표)
- 뉴스 연결: **[결정] 지금 news_agent 는 그대로 둔다.** Anthropic SDK 로 짠 별도 루프이고, 매일 분석이 운영 중이다. 데스크 문항에 뉴스를 넣지 않는다
- 정리: **[결정] 1단계에는 페이지를 만들지 않는다.** 총괄이 최종 답을 쓴다. 페이지는 3단계 후보(3-3 참고)

### 3-2. 공용 상태: 무엇을 넘기나

- **[결정] 원본은 관문이 갖고, 에이전트 사이에는 '사실 목록'만 오간다.**
  - Hermes 는 자식의 마지막 결과만 부모에게 넘긴다 **[확인]**. 이것을 그대로 쓴다
  - 자식은 `output_schema` 로 정한 JSON 을 돌려준다: `facts[{대상, 항목, 값, rcept_no, as_of, 도구}]`, `gaps[{무엇, 종류: 공시없음|수집안함|조회실패}]`, `notes`(한두 문장)
  - 원본 조회 결과(수천~수만 토큰)는 부모 컨텍스트에 들어가지 않는다. 검사는 관문의 원본과 사실 목록을 맞춰 본다
- 이유: 지금 단일 Agent 는 조회 결과 원본이 모두 한 대화에 쌓인다(16판 P36 한 문항이 캐시 읽기 11.9만 토큰). 나누는 것의 이점이 있다면 여기서 나온다. 잴 것: 총괄의 입력 토큰
- 총괄에게 주는 것: 질문, as_of, 나눈 작업의 goal/context(대상의 company_id 를 알면 함께 넘겨 다시 찾지 않게)

### 3-3. 권한

| 역할 | 쓸 수 있는 것 | 쓰지 않는 것 |
|---|---|---|
| 총괄 | find_company, get_coverage, dispatch·dispatch_many, desk_check(검사) | 나머지 조회. 나누지 않는 질문도 역할 하나에 배정한다(관문이 막으므로 예외를 두지 않는다) |
| 조회(자식) | 역할 등록부의 도구만. 예: 관계 역할 = get_relations, find_paths, get_major_holders, get_insider_trades / 사업 역할 = get_business, search_business, get_products, find_by_product / 재무 역할 = get_financials, get_capital_events, get_dividends. 모두 find_company, get_coverage, get_filings 를 함께 가진다. 관문이 나머지를 거절 | dispatch, delegate_task |
| 검사 | 코드(관문 안). 모델 아님 | — |
| Hermes 기본 도구 | 모두 끔: terminal, file, web, browser, execute_code, memory, skills 쓰기, cronjob, send_message | |

- **[결정] 쓰기 도구는 1·2단계에 없다.** save_page 는 MCP 에 없고, 운영 DB 에 쓰는 길을 하네스에 열지 않는다
- 3단계에 페이지를 넣는다면: 정리 단계가 설계도 JSON 을 내고, 실행기(Hermes 밖)가 `pages.propose` 를 로컬 DB 로 돌려 검사만 한다. 운영에는 저장하지 않는다

### 3-4. 실패 처리

| 경우 | 처리 |
|---|---|
| 도구 오류(잘못된 인자) | 자식이 고쳐서 한 번 다시. 두 번째도 오류면 gaps 에 `조회실패` |
| 빈 결과 | get_coverage 를 불러 `공시없음`(범위 안인데 없음)과 `수집안함`(범위 밖)을 나눈다. 지금 MCP 안내문의 규칙과 같다 |
| MCP 시간 초과 | `timeout` 을 300초에서 60초로 줄인다 **[결정]**. 넘으면 오류와 같이 처리 |
| 자식이 멈춤 | `child_timeout_seconds` 180초, 자식 반복 20번으로 줄인다 **[결정]** |
| 자식 실패 | 총괄은 그 대상을 '미보유(조회 실패)'로 적고 짐작으로 채우지 않는다 |
| 실행 전체 | 실행기가 문항마다 10분, 누적 비용 상한을 둔다. 상한에 닿으면 남은 문항을 돌리지 않는다 |
| 검사에 걸림 | 총괄에게 한 번 돌려보낸다(지금 Agent 의 숫자 검사와 같은 방식). 두 번째에도 남은 값은 '미보유'로 바꿔 기록 |

- 검사(desk_check)가 보는 것: 답의 값마다 rcept_no 가 붙었나, 그 rcept_no 가 이번 실행의 관문 기록에 있나, 숫자가 관문 원본에 있나(`verify.unsupported` 를 그대로 씀), as_of 가 질문과 같은가, 금지 표현(`wording.flagged`)
- **[결정] 검증은 모델이 아니라 코드로 한다.** 위 항목은 모두 기계로 셀 수 있고, 이미 평가 14~16판에서 쓰던 코드다. 모델 검증자를 두면 비용이 들고 판정이 흔들린다
  - 코드가 못 보는 것: 값과 대상의 짝(15판 P28 처럼 숫자는 있지만 다른 표의 값). 모델 검증 에이전트는 2단계에서 이것만 맡겨 견줄 후보(Q2)

### 3-5. 기억과 스킬

- **[결정] 평가 실행에서는 기억을 끈다**(`memory_enabled: false`, `user_profile_enabled: false`). 이유: 앞 문항에서 적은 기억이 뒤 문항의 답을 바꾸면 문항끼리 독립이 아니고, 돌리는 순서에 따라 점수가 달라진다
- **[결정] 스킬은 우리가 쓴 것만 읽기 전용으로 둔다.** `harness/skills/` 를 컨테이너에 읽기 전용으로 붙이고(문서상 외부 폴더는 쓰기 보호가 없어 파일 권한으로 막는다 **[확인]**), `write_approval: true`, `curator.enabled: false`, `auxiliary.background_review.enabled: false`
- Agent 가 제안한 스킬·기억(대기 폴더에 쌓인 것)은 평가에 넣지 않는다. 사람이 읽고 받아들일 것만 저장소의 `harness/skills/` 에 커밋한다. 받아들이는 조건: 사실이 아니라 절차일 것(특정 회사 값은 안 됨), 지금 규칙(접수번호, 투자 판단 금지)과 어긋나지 않을 것, 외부 주소·명령이 없을 것
- 받아들인 스킬이 생기면 그 뒤의 평가는 '스킬 n판'으로 따로 적는다(문항을 보고 고친 점수와 처음 점수를 나누는 지금 원칙과 같다)

### 3-6. 보안

- Docker: Hermes 공식 이미지를 **버전으로 고정**(`nousresearch/hermes-agent:v0.23.3@sha256:41468459…`, 태그 앞에 v 가 붙는다. 11-24 에 v0.23.4 가 나왔지만 1단계는 v0.23.3 으로 둔다)하고, 컨테이너에는 `harness/runtime/`(설정·기록)과 읽기 전용 `harness/skills/` 만 붙인다. **저장소 뿌리는 붙이지 않는다**(뿌리의 `.env` 에 서비스 DB 주소가 있다. 또 자식은 작업 폴더의 AGENTS.md·CLAUDE.md 류를 읽는다 **[확인]**)
- 열쇠: ANTHROPIC_API_KEY 등은 환경 변수로만 넘기고 파일에 적지 않는다. 관문은 **로컬 DB 의 읽기 전용 사용자**로 붙는다. TARGET_DB_URL(서비스 DB)은 어디에도 넘기지 않는다
- 외부 스킬: 설치하지 않는다(`hermes skills install` 금지, 허브 검사기가 있어도). 사건 2부처럼 지시 파일 변조는 검사기가 못 잡을 수 있다고 OpenClaw 도 적었다
- 지시 파일: 작업 폴더의 `.hermes.md`(공통 규칙)는 저장소에서 관리하고 컨테이너에는 읽기 전용. 실행 전후로 해시를 비교해 바뀌었으면 그 실행을 무효로 적는다(사건 2부의 SOUL.md·AGENTS.md 변조를 겨냥)
- 데이터 속 지시: 사업보고서 본문(get_business 등)은 외부 글이다. 그 글에 지시가 들어 있어도 Agent 가 할 수 있는 일이 조회뿐이게 만드는 것이 방어다(쓰기·실행·외부 접속 도구 없음)
- 지금 서비스: 관문은 로컬 DB 와 로컬 MCP 만 쓴다. 운영 `/api/mcp`, 운영 DB, 화면, 매일 갱신을 부르지 않는다

### 3-7. 관찰

문항마다 지금 평가 기록과 같은 JSON 에 칸을 더한다(같은 채점 스크립트를 쓰려고).

```
question, as_of, model, answer, tool_calls[tool, input, error, total, chars], cited, cited_not_in_results, usage, seconds   ← 지금과 같음
arm: "desk" | "single"
split: { decided: true|false, expected: true|false }          ← 나누기 판단
agents: [{ role, model, goal, calls, tool_errors, tokens{in,out,cache_read,cache_write}, seconds, exit_reason, off_role_calls }]
checks: [{ round, problems[] }]                                ← desk_check 결과
gaps: [{ 대상, 무엇, 종류 }]
human: { interventions, reasons[] }                            ← 사람이 손댄 횟수(다시 돌림, 승인, 멈춤 풀기)
cost_usd, hermes_version, config_hash, instructions_hash
```

- 출처: 도구 호출·결과는 관문 기록, 전체 토큰·시간은 `--usage-file` 과 stream-json 의 result 줄 **[확인]**, 자식별 토큰은 자식 기록 파일에서 읽는다 **[추정: 파일에 토큰이 있는지 1단계에서 확인]**
- 자식별 토큰을 못 얻으면 자식별로는 호출 수·시간·실패만 적고, 토큰은 실행 전체로만 적는다. 그 사실을 결과에 밝힌다

### 3-8. 모델

- **[결정] 1·2단계는 모든 역할을 `claude-haiku-5-5` 로 돌린다.** 비교의 변수를 '나누었는가' 하나로 두기 위해서다
- **[결정] 3단계: 조회 자식만 오픈 모델로 바꾼다**(`delegation.model` 하나로 자식 전체가 바뀜 **[확인]**). 총괄과 검사(코드)는 그대로
  - 후보는 3단계에 들어갈 때 Hermes 문서의 권장 모델 목록과 도구 호출 지원을 보고 1~2개 고른다. 로컬(llama.cpp) 또는 OpenRouter (Q4)
  - 잴 것: 도구 호출이 형식에 맞는 비율, 틀린 인자로 오류 난 호출 수, 사실 목록의 rcept_no 가 관문 기록에 있는 비율, 검사에 걸린 값 수, 문항당 비용·시간, 같은 문항의 Haiku 자식 대비 정답·부분 정답
- 유료 실행은 지금 규칙대로: 모델·방법·건수·금액·상한을 적어 승인받고, 한 문항 먼저

## 4. 평가 (2단계, 실행 전에 기준을 커밋한다)

- 비교: A = 지금 단일 Agent(`agent.answer`, claude-haiku-5-5, ASK_PAGES=0) / B = 데스크(Hermes, 모두 claude-haiku-5-5). 같은 문항, 같은 as_of, 같은 로컬 DB, 같은 채점
- 공정하게 맞출 것: 데스크는 MCP 16개만 쓴다(주가·합성 도구 없음). 그래서 **주가가 필요한 문항은 넣지 않는다**. A 의 지시문·규칙 묶음은 그대로 두고, B 의 `.hermes.md` 에는 MCP 안내문(INSTRUCTIONS)과 같은 규칙만 넣는다
- 문항
  - 기존: 2판·14~16판 중 '나눔' 표시가 붙을 것(비교, 경로, 가치사슬, 지분 짝 S01~S10)에서 고르는 규칙을 미리 적고 뽑는다
  - 새 문항 20개 안팎: 다른 Claude 대화가 쓰고 정답지도 그쪽이 쓴다. '안 나눔' 문항도 섞는다(데스크가 쉬운 질문에 쓸데없이 나누는지 보려고)
  - 문항과 정답을 Claude 가 썼고 채점도 Claude 가 했다는 것을 결과에 밝힌다
- 지표: 정답·부분 정답(정답만 따로), 틀린 사실이 있는 답, 접수번호 없는 값, 관문 기록에 없는 접수번호, 문항당 비용, 걸린 시간, 사람 개입 횟수, 나누기 판단 일치율, 역할 밖 호출 수
- 채택 기준(안, 2단계 계획에서 숫자를 정해 커밋): '나눔' 문항에서 B 의 정답+부분 ≥ A, 틀린 사실 답 ≤ A, 접수번호 없는 값 ≤ A, 문항당 비용 ≤ A 의 4배. '안 나눔' 문항에서 B 가 A 보다 나쁘지 않을 것
- 낫지 않으면 그대로 적는다. "나누면 비용이 몇 배 들고 정답은 같았다"도 결과다

## 5. 단계

### 1단계 (1~2주, 기록 형식 확인. 품질 비교는 하지 않는다)

만드는 것(모두 `harness/` 아래, 서비스 코드는 고치지 않는다)
1. `harness/docker-compose.yml`: hermes(v0.23.3, digest 고정) + gate + manager. 로컬 MySQL 은 지금 컨테이너를 쓴다
2. `harness/gate/`: 로컬 DB 를 읽는 MCP 서버(`company_graph.mcp_server` 의 도구를 그대로 씀) + `X-Run-Id`·`X-Role` 확인과 역할 밖 거절 + 해시 사슬 기록 + desk_check 도구 + 멈춤 파일 확인
3. `harness/roles.yaml` + `harness/manager/`: 2-1절. dispatch·dispatch_many, 역할별 설정 폴더 만들기, 자식 결과 형식 검사, 예산 누적, 승인 대기, 중단
4. `harness/runtime/`: 역할별 config 틀(기본 도구 끔, 기억 끔, 스킬 쓰기 승인, delegate_task 끔, 시간 제한, sampling 끔)
5. `harness/.hermes.md` + `harness/prompts/<역할>.md`: 공통 규칙(접수번호, as_of, 미보유, 투자 판단 금지, 사실 목록 형식)과 역할 지시문
6. `harness/run.py`: 문항 JSON → 총괄 실행 → 3-7 형식 기록. 누적 비용 상한. `run.py stop` 은 멈춤 파일을 만든다
7. 문항 6개: 기존 문항에서 '나눔' 4, '안 나눔' 2 (11-24, 10개에서 줄임. 1단계는 기록 형식과 장치 확인이 목적이라서)

순서
- 무료: 관문을 띄워 MCP 도구 16개 + desk_check 가 보이는지, Hermes 가 붙는지(`hermes mcp` 목록), 기본 도구가 꺼졌는지, 컨테이너에 저장소 뿌리가 안 보이는지 확인. 그리고 FSEC17.md 의 '확인' 칸 중 모델 없이 되는 시험(열쇠 거절, 역할 밖 거절, 멈춤 파일, 호출 상한, 기록 변조 찾기, 결과 형식 검사)을 `harness/tests/` 로 만든다
- 유료(따로 제안·승인): 1문항 → 기록을 보고 → 나머지 5문항. 예상은 단일 Agent 의 문항당 약 $0.004(16판) 의 3~6배로 보지만, Hermes 의 기본 지시문과 보조 모델 호출(제목 짓기 등) 크기를 모르므로 1문항을 재고 금액을 다시 제안한다

끝났다고 보는 조건
- 6문항 모두 3-7 의 칸이 채워짐(못 채운 칸은 왜 못 채웠는지 적힘)
- FSEC17.md 의 '지킴' 9개 항목의 확인 시험이 통과함, '일부' 항목은 못 하는 것이 결과에 적힘
- 관문 기록 밖의 접속이 없음(운영 주소 0회)
- 기본 도구 호출 0회, 실행 전후 지시 파일 해시 같음
- 비용이 승인한 상한 안

### 1단계 문항 (2026-11-25, 실행 전에 커밋)

`harness/questions/stage1.json`. 고르는 규칙을 먼저 적고, 시드로 뽑았다(`random.Random(20261125)`).
- '나눔' 4: 16판 페이지 요청(P31~P45) 가운데 주가·수익률을 묻지 않고(데스크에 주가 도구가 없다), 회사가 둘 이상이거나 영역(관계·사업·재무)이 둘 이상인 것. 후보 7개(P31, P32, P33, P36, P37, P39, P41)에서 4개 → **P31, P33, P36, P41**. 조회 시점은 16판과 같은 2026-11-20. 하네스에는 페이지 저장이 없어 답을 글로 받는다
- '안 나눔' 2: 2판 정답지가 있는 문항 141개(건너뛴 것과 투자 판단 질문 T16 제외)에서 2개 → **T01-10**(공급계약 하나의 종료일·금액, as_of 2026-04-30), **T07-08**(한 회사를 상대로 한 분기 공급계약 공시 찾기, as_of 2025-06-30)
- 1단계는 기록 형식과 장치 확인이 목적이라 채점하지 않는다. 답과 기록은 남긴다

유료 실행(제안, 승인 뒤에만): 모두 claude-haiku-5-5. 먼저 P31 한 문항(`python -m harness.run harness/questions/stage1.json --first`)을 돌려 모델·금액·기록을 확인하고, 보고한 뒤 나머지 5문항.

#### P31 실행 결과 (2026-11-25, 상한 $0.17, 승인 받음)

- 금액 **$0.0081**(총괄 $0.0029 + 재무 $0.0027 + 사업 $0.0025, 모두 Hermes 가 잰 값). 132초. 총괄이 재무·사업 둘로 나눴다(나눔 예상과 같음). 역할 밖 호출 0, 결과에 없는 접수번호 0, 사람 개입 0, 두 기록 사슬 모두 온전
- desk_check 가 1회차에 조회 결과에 없는 날짜(분기보고서 제출기한 '2026-11-14', 총괄이 지어냄)를 잡았고 총괄이 지운 뒤 2회차는 통과
- **하네스 결함 1: 맞는 사실을 버림.** 사업 역할이 제품별 비중 3개(광학솔루션 82.5% 등, 접수번호 20260814001879, 이번 조회 결과에 있음)를 돌려줬는데, 관리자가 사실의 as_of(사업 역할은 공시 접수일 2026-08-14 를 적음)가 작업의 조회 시점(2026-11-20)과 다르다며 모두 버렸다. 그래서 답이 비중을 '미보유'로 적었다. as_of 의 뜻을 결과 형식에 적지 않은 것이 원인이다. 고침: 사실의 as_of 는 그 값이 나온 공시의 날짜이고, 조회 시점과 같거나 앞이면 받고 뒤이거나 날짜가 아니면 버린다(시험 추가). 결과 형식 지시에도 한 줄 적었다(지시 해시가 바뀐다)
- **데이터 한계: 로컬 DB 가 서비스보다 늦다.** 관문은 로컬 MySQL 을 읽는데, 매일 갱신은 서비스 DB 에만 쓴다. 로컬의 가장 늦은 재무 접수번호는 2026-10-19 이고, 서비스에는 LG이노텍 3분기보고서(20261112000323, 11-12 접수)가 있다. 그래서 답의 '3분기는 DB에 없다'는 로컬 기준으로는 맞고 실제로는 틀리다. 1단계는 채점하지 않으니 그대로 두고, 2단계 전에 로컬을 맞춘다
- 나머지 5문항은 P31 을 다시 돌리지 않게 `--skip P31` 로, 다른 출력 폴더에 돌린다

#### 나머지 5문항 결과 (2026-11-25, 전체 상한 $0.15, 승인 받음, as_of 고침 뒤)

| 문항 | 금액 | 초 | 자식 | 나눔(예상) | 답 검사 회차 | 사실 버림 |
|---|---|---|---|---|---|---|
| P33 KB금융·신한지주 배당·자기주식 | $0.0178 | 169 | 재무 2 | 예(예) | 7 | 0 |
| P36 아모레퍼시픽·LG생활건강 실적·재무 | $0.0064 | 122 | 재무 2 | 예(예) | 2 | 0 |
| P41 하이브·JYP 최대주주·실적 | $0.0155 | 184 | 관계 2, 재무 2 | 예(예) | 2 | 0 |
| T01-10 케일럼 공급계약 | $0.0022 | 57 | 0 | 아니오(아니오) | 1 | — |
| T07-08 한화에어로스페이스 상대 공급계약 | $0.0055 | 116 | 관계 1 | 아니오(아니오) | 2 | 0 |

- 합계 $0.0474, P31 과 합치면 1단계 6문항 **$0.0555**. 6문항 모두 비용은 Hermes 가 잼, 역할 밖 호출 0, 결과에 없는 접수번호 0, 사람 개입 0, 기록 사슬 온전. 나누기 판단은 6/6 이 예상과 같다(자식 1개짜리 T07-08 은 '나누지 않음'으로 센다)
- **하네스 결함 2: 검사를 통과한 뒤 답을 고쳐 씀.** 6문항 중 5문항에서 마지막 답이 마지막으로 desk_check 한 답과 달랐다. 끝난 뒤 같은 검사기로 6개 마지막 답을 다시 보니 모두 통과했지만, 통과는 우연이었다. 고침: 실행기가 마지막 답을 관문의 desk_check 로 한 번 더 보고 `final_check` 와 `final_equals_last_checked` 로 기록한다(이 호출도 관문 기록 사슬에 남는다). 총괄 지시에 "고쳤으면 다시 부른다"를 더했다
- **총괄이 없는 기능을 말함.** P33 은 "파일로 저장하지 못했습니다", P36 은 "HTML 파일로 만들어 달라고 하시면 저장하겠습니다"로 끝났다. 하네스에는 파일 도구가 없다. 총괄 지시에 "페이지 요청에도 글로 답하고, 저장하겠다는 말을 쓰지 않는다"를 더했다
- **desk_check 의 헛걸림.** T07-08 에서 접수일(2025-04-30 등)을 걸었다. 조회 결과에는 날짜가 접수번호 안(20250430…)에만 있어서다. 총괄은 날짜를 지우고 접수번호만 남겼다. 답이 틀려지지는 않았지만 쓸모 있는 값을 지웠다. 접수번호 앞 8자리를 아는 날짜로 볼지는 2단계 전에 정한다
- **지금 MCP 의 빈틈(하네스 밖): 잘못된 doc_type 에 오류 없이 0건.** T01-10 에서 총괄이 get_filings 에 doc_type '공급계약'(한글 이름)을 넘겼고, 도구가 오류 없이 빈 목록을 돌려줘 "공급계약 공시 0건"이라고 답했다. 로컬 DB 에는 케일럼의 supply_contract 공시가 7건 있다(정답 근거 20260316900422). agent_tools 의 스키마에는 허용 값(enum)이 있지만 MCP 로 나가는 스키마에는 빠져 있고(get_relations 의 rel_type 도 같다), get_filings 는 모르는 doc_type 을 거절하지 않는다. 서비스 코드라 고치지 않고 사용자에게 묻는다
- 로컬 DB 가 늦어(10-19) P33·P36·P41 도 3분기 값을 '미보유'로 적었다. 1단계는 채점하지 않는다
- 2026-11-25 고친 것: (1) 지금 MCP 의 스키마에 허용 값을 싣고 get_filings 가 모르는 doc_type 을 오류로 돌려준다(커밋 1156184, 배포 전). (2) 로컬 DB 를 매일 갱신과 같은 단계(공급계약·지분공시·증자 결정 40일, 2026년 재무)로 DART 에서 다시 모았다. LG이노텍 3분기(20261112000323, 매출 6조 3,671억 원)가 서비스와 같게 들어왔고, KB금융·신한지주도 3분기(11-16 접수)까지 있다
- 기록: `eval/harness/stage1/`(문항마다 하나, run-rest.json)
- 2026-11-25 더 고친 것: (3) 답 검사기가 접수번호 앞 8자리를 아는 접수일로 본다(T07-08 에서 걸린 6개가 같은 기록으로 통과하고, 결과에 없는 날짜는 그대로 걸림). 이 검사기는 사이트 Agent 도 쓰므로 배포 때 함께 바뀐다. (4) 관문의 인터넷 길을 막았다. 관문이 MySQL 에 닿으려고 붙어 있던 company-graph_default 는 바깥으로 나가는 망이었다. MySQL 만 붙은 내부망 harness-db 로 바꾸고 읽기 전용 사용자를 그 망(172.20.%)에서만 받게 했다. 관문 안에서 MySQL 은 닿고 1.1.1.1·api.anthropic.com 은 안 닿는 것을 확인했다

### 2단계: 4절의 평가 (계획 커밋 → 1문항 → 나머지)
### 3단계 후보: 조회 자식을 오픈 모델로 / 모델 검증 에이전트 / 영역 분리 대 대상 분리 / OpenClaw 로 같은 1단계 10문항을 짧게

## 6. 열린 질문

- Q1. 나누는 단위: 대상(제안) 대 영역(관계·사업·재무). 영역 분리를 원하면 Hermes 안에서는 도구를 못 줄이므로 '지시로만 나눈 영역'이 된다
- Q2. 검증: 코드 검사만(제안) 대 모델 검증 에이전트도 둘지. 둘을 둔다면 2단계에서 견줄 것인가 3단계로 미룰 것인가
- ~~Q3. 하위 에이전트를 Hermes 의 `delegate_task` 로 띄울지, 역할마다 따로 Hermes 설정을 두고 바깥에서 부를지~~ → 11-24 결정: 관리 계층(2-1절). 총괄은 그대로 Hermes 에이전트이고, 총괄이 부르는 `dispatch` 도구 뒤에서 우리 코드가 자식을 띄운다. `delegate_task` 는 2단계 비교 쪽
- Q4. 3단계 오픈 모델을 이 PC 에서 돌릴지(GPU 사양 확인 필요) OpenRouter 로 돌릴지(유료)
- Q5. 2단계 문항 수와 상한 금액
- Q6. 이 설계와 결과를 포트폴리오에 넣을 시점(1단계 뒤 또는 2단계 결과 뒤)

## 7. 1단계에서 확인할 것 (문서에서 찾지 못한 것)

11-25 이미지(v0.23.3) 안의 소스와 무료 실행으로 확인했다. 자세한 것은 [FSEC17.md](FSEC17.md) 맨 아래 절.

- 자식이 부모의 MCP 연결을 그대로 쓰는지 → 관리 계층으로 바꿔 해당 없음. 자식은 따로 뜬 Hermes 이고 자기 설정의 MCP 서버에 따로 붙는다 **[확인]**
- 자식별 토큰 → 자식마다 `--usage-file` 과 stream-json result 줄의 `tokens` **[확인]**
- MCP sampling 을 끄는 키 → 서버마다 `sampling: {enabled: false}`, `elicitation` 도 같다 **[확인]**
- 보조 모델 호출 → 있다(제목 짓기, 압축 등). 비용은 usage 파일의 `total_including_auxiliary` 에 더해진다 **[확인]**. 실제 금액은 유료 1문항에서 본다
- execute_code → `platform_toolsets.cli` 에 MCP 서버 이름만 두면 모델에게 가는 도구에 없다 **[확인, 도구 목록 계산]**
- `oneshot_max_children` → `delegate_task` 를 쓰지 않아 해당 없음
- 기본 도구를 끄는 키는 `toolsets.disabled` 가 아니었다(없는 키). 모델 이름은 `model.default`, 반복 상한은 `agent.max_turns` 가 맞았다 **[확인]**
- 새로 안 것: Hermes CLI 는 손님이고 게이트웨이 데몬이 일을 한다. s6 진입점 아래에서는 자식마다 새 작업 폴더를 쓸 수 없다(`profile_mismatch`) → 관리자 컨테이너를 s6 없이 띄운다 **[결정]**
- 남은 것(유료 1문항에서): 실제 비용과 보조 호출 금액, 게이트웨이가 뜨는 데 걸리는 시간(인터넷을 끊은 무료 실행에서 약 40초), 총괄이 나누기를 실제로 하는지
