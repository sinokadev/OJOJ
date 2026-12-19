# OJOJ 설계 개요 & DOMjudge 호환 Judgehost API 명세

## 1. 디렉토리 구조

```
OJOJ/
├── README.md
├── docs/
│   └── judgehost-api.md        # 이 문서
├── server/                     # FastAPI + Jinja2 SSR 웹 서버 (uv 프로젝트)
│   ├── pyproject.toml
│   └── oj/
│       ├── __main__.py         # `uv run python -m oj` (serve / create-admin)
│       ├── config.py           # 경로, 언어, 결과 코드, 시크릿 관리
│       ├── db.py               # SQLite 스키마 / 시드(1000번 A+B)
│       ├── security.py         # 비밀번호 해시, 세션 유저
│       ├── markdown_render.py  # Markdown(+수식 보호) → HTML
│       ├── testcases.py        # data/testcases 파일 저장소
│       ├── judging.py          # 채점 큐 / 판정 확정 / 재채점
│       ├── main.py             # FastAPI 앱
│       ├── routes/
│       │   ├── web.py          # 문제/제출/채점 현황/로그인
│       │   ├── admin.py        # 문제·테스트케이스·유저 관리
│       │   └── judgehost_api.py# DOMjudge 호환 REST API (/api/v4)
│       ├── templates/          # Jinja2 템플릿
│       └── static/             # CSS, 코드 에디터 JS
├── judge/                      # 독립 채점 데몬 (uv 프로젝트, 외부 의존성 없음)
│   ├── pyproject.toml
│   └── judgedaemon/
│       ├── __main__.py         # `uv run python -m judgedaemon`
│       ├── api.py              # REST 클라이언트 (HTTP Basic)
│       ├── daemon.py           # 폴링 루프 / 채점 로직
│       ├── languages.py        # 컴파일·실행 명령
│       ├── sandbox.py          # runguard 빌드/실행, 판정
│       └── runguard.c          # rlimit + wait4 기반 실행 감시 도구
└── data/                       # 공유 데이터 (git 에서 제외)
    ├── oj.sqlite3              # SQLite DB
    ├── testcases/{문제번호}/{id}.in|.out
    ├── restapi.secret          # judgehost 계정 (DOMjudge 와 같은 형식)
    └── secret_key              # 세션 서명 키
```

## 2. 채점 격리 방식: subprocess + rlimit (runguard)

Docker 대신 **subprocess + 자원 제한** 방식을 사용합니다 (DOMjudge 의 `runguard` 와 같은 구조).

* `judge/judgedaemon/runguard.c` 를 judge 시작 시 g++ 로 자동 컴파일합니다.
* runguard 는 `fork → setrlimit → exec` 후 `wait4()` 로 **CPU 시간 / wall 시간 / 최대 RSS** 를 측정합니다.
  * `RLIMIT_CPU`(CPU 시간), `RLIMIT_AS`(메모리 + 여유분), `RLIMIT_STACK`(= 메모리 제한),
    `RLIMIT_FSIZE`(출력 제한), `RLIMIT_CORE=0`, wall-clock 타임아웃 시 프로세스 그룹 SIGKILL.
  * judge 를 root 로 실행하고 `--run-user` 를 주면 제출 코드를 전용 계정으로 setuid 하고, `RLIMIT_NPROC` 도 겁니다.
* Python 에서 직접 fork 하면 부모(인터프리터)의 RSS(~10MB)가 `ru_maxrss` 에 섞이기 때문에 C 헬퍼를 사용합니다.

| 판정 | 조건 |
|------|------|
| TLE | CPU 시간 > 제한, 또는 wall 시간 초과로 강제 종료 |
| MLE | 최대 RSS > 제한, 또는 비정상 종료 + `MemoryError`/`bad_alloc`/외부 SIGKILL |
| OLE | SIGXFSZ, 또는 출력 크기 > 제한 |
| RE  | 0이 아닌 종료 코드 또는 시그널 |
| WA  | 출력 불일치 (각 줄 끝 공백, 마지막 빈 줄은 무시) |
| CE  | 컴파일 실패 (C++: g++, Python: `compile()` 문법 검사) |
| AC  | 모든 테스트케이스 통과 |

언어별 시간 제한: C++17 = 문제 시간 제한, Python 3 = 제한 × 3 + 2초 (BOJ 방식).

## 3. DOMjudge 호환 Judgehost REST API

* Base URL: `http://<server>/api/v4` (`/api` 도 동일하게 동작)
* 인증: HTTP Basic (`data/restapi.secret` 의 사용자/비밀번호, 서버 최초 실행 시 자동 생성)
* 요청 본문: `application/x-www-form-urlencoded` (DOMjudge judgedaemon 과 동일)
* 바이너리/텍스트 데이터는 모두 **base64** 로 주고받습니다.
* 대회 기능이 없으므로 `cid` 는 항상 `1` (문제 아카이브라는 가상의 contest) 입니다.

| Method | Endpoint | 설명 |
|--------|----------|------|
| GET  | `/version` | `{"api_version": 4}` |
| GET  | `/info` | API/서버 버전 정보 |
| GET  | `/config?name=` | judgehost 설정값 (`script_timelimit`, `output_storage_limit` 등) |
| POST | `/judgehosts` | judgehost 등록. form: `hostname`. 해당 호스트의 미완료 채점을 큐로 되돌리고 그 목록 반환 |
| PUT  | `/judgehosts/{hostname}` | form: `active` (0/1) |
| POST | `/judgehosts/next-judging/{hostname}` | 다음 채점 작업 할당. 없으면 `null` |
| PUT  | `/judgehosts/update-judging/{hostname}/{judgingid}` | 컴파일 결과. form: `compile_success`(0/1), `output_compile`(b64) |
| POST | `/judgehosts/add-judging-run/{hostname}/{judgingid}` | 테스트케이스 결과. form: `testcaseid`, `runresult`, `runtime`, `output_run`, `output_error`, `output_system`, `output_diff`, `output_metadata` (b64) 또는 `batch`(위 필드 객체의 JSON 배열) |
| POST | `/judgehosts/internal-error` | form: `description`, `judgehostlog`(b64), `disabled`(JSON), `cid`, `judgingid` |
| GET  | `/executables/{id}` | 컴파일/실행/비교 스크립트 ZIP (base64, 공식 `domjudge/judgehost` 호환) |
| GET  | `/testcases/{id}/file/input` | 입력 파일 (JSON 문자열, base64) |
| GET  | `/testcases/{id}/file/output` | 정답 파일 (JSON 문자열, base64) |
| GET  | `/contests/{cid}/submissions/{submitid}/source-code` | `[{"id","submission_id","filename","source"(b64)}]` |
| GET  | `/languages` | 지원 언어 목록 |

### next-judging 응답 예시

```json
{
  "submitid": 12, "cid": 1, "teamid": 3, "probid": 1000,
  "langid": "cpp17", "language_extensions": ["cpp", "cc"],
  "rejudgingid": null, "entry_point": null, "origsubmitid": null,
  "maxruntime": 1.0, "memlimit": 262144, "outputlimit": 65536,
  "run": "run", "compare": "compare", "compare_args": "",
  "compile_script": "cpp17", "combined_run_compare": false,
  "judgingid": 15,
  "testcases": {
    "1": {"testcaseid": 1, "rank": 1, "md5sum_input": "…", "md5sum_output": "…"}
  }
}
```

`memlimit`, `outputlimit` 단위는 KB, `maxruntime` 은 언어 보정이 적용된 초 단위입니다.

### runresult 값

`correct`, `wrong-answer`, `no-output`, `timelimit`, `run-error`, `output-limit`, `compiler-error`
(DOMjudge 표준) + **`memory-limit`** (MLE 구분을 위한 확장).
메모리 사용량은 DOMjudge runguard 와 같이 `output_metadata` 안의 `memory-bytes: N` 줄로 전달합니다.

### 채점 흐름

```
judge                                     server
  │ POST /judgehosts (hostname)  ───────────▶ 등록, 미완료 채점 반환
  │ POST /judgehosts/next-judging/{host} ───▶ 대기(PD) 제출 → judging 생성(JG)
  │ GET  /contests/1/submissions/{id}/source-code
  │ (컴파일)
  │ PUT  /judgehosts/update-judging/{host}/{jid}  ─▶ 실패 시 CE 확정
  │ for testcase (rank 순):
  │   GET /testcases/{id}/file/input|output (md5 캐시)
  │   (runguard 로 실행 → 비교)
  │   POST /judgehosts/add-judging-run/{host}/{jid} ─▶ 오답이면 즉시 확정, 모두 통과하면 AC
  │   (오답이 나오면 즉시 중단: lazy evaluation)
```
