# OJOJ

> 바이브 코딩으로 개발됩니다!

Forgejo처럼 개인이나 소규모 팀이 직접 설치해 사용할 수 있는 **문제 아카이브 중심의 설치형 온라인 저지(OJ)**입니다.  
대회 기능을 제외하고 BOJ 스타일의 문제 아카이브, 코드 제출/채점, 채점 현황, 문제 및 테스트케이스 관리에 집중했습니다.

## 주요 기능

- **문제 아카이브 (1000번부터 시작)**
  - 문제 목록: 문제 번호, 제목, 출처, 맞힌 사람, 제출 수, 정답 비율, 검색
  - 문제 상세: Markdown + KaTeX 수식 렌더링, 시간/메모리 제한, 출처, 예제 입출력 복사
  - 최초 실행 시 **1000번 `A+B`** 문제와 테스트케이스 5개가 자동으로 생성됩니다.
- **코드 제출 및 채점**
  - 파일 업로드 없이 코드 복붙 제출 + `highlight.js` 기반 코드 하이라이팅 에디터
  - 지원 언어: **C++17** (`g++ -std=gnu++17 -O2`), **Python 3**, **Text** (제출 텍스트 그대로 출력)
  - 채점 결과: `AC`, `WA`, `TLE`, `MLE`, `OLE`, `RE`, `CE`
  - 채점 격리: C로 작성된 `runguard` 헬퍼(`subprocess` + `setrlimit` + `wait4` 기반 CPU/Wall 시간 및 RSS 메모리 측정)
- **채점 현황 & 유저 프로필**
  - 제출 번호, 아이디, 문제 번호, 결과(채점 중 진행률 `%` 실시간 폴링), 메모리, 시간, 언어, 코드 길이, 제출 시각 표시 및 필터링
  - 유저 페이지(`/users/{username}`): Gravatar 프로필, 자기소개 편집, 1년 스트릭 히트맵, 맞은/실패한 문제 번호 목록, 사용 언어 통계
- **문제 및 테스트케이스 관리**
  - 문제 등록/수정/삭제, 공개/비공개 설정, 재채점
  - 테스트케이스 개별 입력·파일 업로드, ZIP 일괄 업로드(`.in`/`.out` 또는 `.ans`), 순서 변경, 예제 지정
  - 첫 번째로 회원가입하는 사용자에게 자동으로 관리자 권한이 부여됩니다.
- **DOMjudge 호환 Judgehost REST API**
  - `server/`와 `judge/`가 HTTP Basic Auth + DOMjudge v4 호환 REST API(`/api/v4/...`)로 통신합니다.
  - 자세한 명세는 [`docs/judgehost-api.md`](docs/judgehost-api.md)를 참고하세요.

## 디렉토리 구조

```text
OJOJ/
├── README.md
├── docs/
│   └── judgehost-api.md         # 설계 및 DOMjudge 호환 API 명세
├── server/                      # FastAPI + Jinja2 SSR 웹 서버 (uv 프로젝트)
│   ├── pyproject.toml
│   └── oj/
│       ├── __main__.py          # CLI (serve / create-admin)
│       ├── config.py            # 경로, 언어, 결과 코드, 시크릿 설정
│       ├── db.py                # SQLite 스키마 및 1000번 A+B 초기 시드
│       ├── judging.py           # 채점 큐, 판정 확정, 재채점
│       ├── markdown_render.py   # Markdown + KaTeX 수식 보호 렌더러
│       ├── security.py          # 비밀번호 해시, 세션 인증
│       ├── testcases.py         # data/testcases 파일 저장소
│       ├── main.py              # FastAPI 앱
│       ├── routes/              # web.py, admin.py, judgehost_api.py
│       ├── templates/           # Jinja2 템플릿
│       └── static/              # style.css, app.js
├── judge/                       # 독립 채점 데몬 (uv 프로젝트, 외부 의존성 없음)
│   ├── pyproject.toml
│   └── judgedaemon/
│       ├── __main__.py          # CLI 엔트리포인트
│       ├── api.py               # DOMjudge 호환 REST 클라이언트
│       ├── daemon.py            # next-judging 폴링 및 채점 루프
│       ├── languages.py         # C++17, Python 3, Text 컴파일/실행 스펙
│       ├── sandbox.py           # runguard 빌드/실행 및 판정 분류
│       └── runguard.c           # rlimit + wait4 기반 실행 감시 도구
└── data/                        # 공통 런타임 데이터 (git 제외)
    ├── config.toml              # 사이트 제목/푸터/색상/공지 설정 (자동 생성)
    ├── oj.sqlite3               # SQLite DB (서버 첫 실행 시 자동 생성)
    ├── testcases/{문제번호}/    # 테스트케이스 파일 (.in / .out)
    ├── restapi.secret           # judgehost 인증 정보 (자동 생성)
    └── secret_key               # 세션 서명 키 (자동 생성)
```

## 요구 사항

- Linux 환경 (runguard의 `setrlimit` / `wait4` 사용)
- Python 3.11+
- [`uv`](https://docs.astral.sh/uv/)
- `g++` (C++17 채점 및 `runguard.c` 자동 빌드용)

## 실행 방법 (`uv` 기반)

### 1. 환경 세팅

```bash
# 서버 의존성 설치
cd server
uv sync

# 저지 환경 세팅 (외부 의존성 없음)
cd ../judge
uv sync
```

### 2. 서버(`server`) 실행

```bash
cd server
# 로컬 HTTP 개발/테스트 시에는 OJ_HTTPS_ONLY=0 을 지정하세요 (상용 HTTPS 기본값: 1)
OJ_HTTPS_ONLY=0 uv run python -m oj serve --host 127.0.0.1 --port 8000
```

서버를 처음 실행하면 `data/` 디렉토리에 다음 파일이 자동 생성됩니다.
- `data/config.toml` (사이트 제목, 푸터, 공지 배너, 색상, 회원가입 허용 설정)
- `data/oj.sqlite3` (1000번 `A+B` 문제 포함)
- `data/testcases/1000/` (예제 1개 포함 총 5개 테스트케이스)
- `data/restapi.secret` (judgehost 접속 URL 및 계정)
- `data/secret_key` (세션 서명 키)

> CLI로 관리자 계정을 미리 만들 수도 있습니다:
> ```bash
> cd server
> uv run python -m oj create-admin admin
> ```

### 3. 저지(`judge`) 실행

새 터미널에서 실행합니다. 기본적으로 `../data/restapi.secret`을 읽어 서버에 자동 연결하며, 처음 실행 시 `runguard.c`를 자동 컴파일합니다.

```bash
cd judge
uv run python -m judgedaemon
```

여러 대의 저지 워커를 띄우거나 원격 서버에 붙일 때:

```bash
cd judge
uv run python -m judgedaemon \
  --hostname judge-2 \
  --api-url http://127.0.0.1:8000/api/v4 \
  --user judgehost \
  --password <restapi.secret의 비밀번호>
```

> 운영 환경에서 제출 코드를 별도 비권한 계정으로 실행하려면 root 권한에서 `--run-user nobody` 옵션을 지정할 수 있습니다.

### 4. 1000번 문제(`A+B`) 제출 및 채점 확인

1. 브라우저에서 `http://127.0.0.1:8000` 접속
2. 우측 상단 **회원가입**으로 계정 생성 (첫 가입자는 자동으로 관리자 권한 획득)
3. 문제 목록에서 **1000번 A+B** 클릭 → **제출** 클릭
4. 언어 선택 후 코드 붙여넣기:
   - **Python 3**:
     ```python
     a, b = map(int, input().split())
     print(a + b)
     ```
   - **C++17**:
     ```cpp
     #include <iostream>
     int main() {
         int a, b;
         std::cin >> a >> b;
         std::cout << a + b << '\n';
     }
     ```
5. 제출하면 **채점 현황**(`/submissions`)으로 이동하며, `judge`가 채점을 완료하는 즉시 결과(`맞았습니다!!`), 실행 시간, 메모리가 자동으로 갱신됩니다.

## Docker Compose로 실행

`uv`나 `g++`를 호스트에 직접 설치하지 않고 Docker Compose로 `server`와 `judge`를 한 번에 띄울 수 있습니다.

```bash
# 빌드 및 실행
docker compose up -d --build

# 로그 확인
docker compose logs -f

# 채점기(judge)를 여러 개로 확장
docker compose up -d --scale judge=2

# 종료 (data/ 디렉토리의 DB와 테스트케이스는 유지됨)
docker compose down
```

- 포트 변경이 필요하면 `OJ_PORT=8080 docker compose up -d`처럼 지정합니다. (기본적으로 `127.0.0.1:8000`에 바인딩됩니다.)
- 로컬 HTTP 환경에서 Docker로 테스트할 때는 `OJ_HTTPS_ONLY=false`를 함께 지정하세요 (`OJ_HTTPS_ONLY=false docker compose up -d --build`).
- `judge` 컨테이너는 `./data`를 읽기 전용(`:ro`)으로 마운트해 `restapi.secret`만 읽고, 모든 채점 통신은 DOMjudge 호환 REST API(`http://server:8000/api/v4`)로 수행하며, 제출 코드는 비권한 계정(`judge-runner`)으로 실행됩니다.

### 공식 DOMjudge Judgehost(`domjudge/judgehost`)와 함께 실행

내장 `judge` 대신 **공식 DOMjudge judgehost** 컨테이너를 채점 서버로 붙이고 싶다면 `docker-compose.domjudge.yml`을 사용하세요. `OJ_API_PASSWORD`는 보안을 위해 기본값이 없으므로 `.env` 파일 또는 환경 변수로 반드시 지정해야 합니다.

```bash
# 1) .env 파일에 강력한 랜덤 비밀번호 저장 (권장)
echo "OJ_API_PASSWORD=$(openssl rand -base64 24)" > .env

# 2) 실행
docker compose -f docker-compose.domjudge.yml up -d --build
```

- 공식 `domjudge/judgehost:9.0.1`(cgroup v2 네이티브 지원)가 OJOJ 서버의 `/api/v4` 엔드포인트(`fetch-work`, `get_files`, `get_version_commands`, `update-judging`, `add-judging-run`)로 직접 통신해 cgroup v2 + chroot 환경에서 채점합니다.
- `domjudge/judgehost`는 Linux cgroup 격리를 위해 `privileged: true`, `cgroup: host` 및 `/sys/fs/cgroup` 마운트가 필요합니다. (DOMjudge 8.x는 구형 cgroup v1만 지원하므로 최신 리눅스에서는 9.0+ 이미지를 사용하세요.)

## 상용 배포 및 보안 설정 (Cloudflare Tunnel / HTTPS)

OJOJ는 상용 HTTPS 배포를 기본값으로 가정하여 다음 보안 기능이 기본 활성화되어 있습니다.

- **인증 및 세션**: `SHA-256 사전해시 + bcrypt(rounds=12)` 비밀번호 해싱(72바이트 제한 없음), `HttpOnly` + `SameSite=Lax` + `Secure` 세션 쿠키, 로그인/회원가입 시 세션 초기화(Session Fixation 방지)
- **웹 보안**: 모든 `POST` 폼 CSRF 토큰 + `Origin`/`Sec-Fetch-Site` 검증, 오픈 리다이렉트(`next`) 차단, Markdown HTML Sanitizer(Stored XSS 방지), 보안 응답 헤더(`HSTS`, `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy`, `Permissions-Policy`)
- **내부 API 보호**: `OJ_INTERNAL_API_ONLY=true`(기본) 시 `/api`, `/api/v4` Judgehost REST API에 대해 외부 프록시 경유 요청(`CF-Connecting-IP`, `X-Forwarded-For`) 및 비사설 IP 접근을 `403`으로 차단하며, `/api/docs`와 `/openapi.json`도 기본 비활성화
- **리소스/DoS 방어**: 로그인(IP당 10회/분)·회원가입(IP당 10회/시간)·제출(유저당 15회/분) 레이트 리밋, 소스코드 64KB·개별 테스트케이스 32MB·ZIP 업로드 100MB(최대 500파일, 압축 해제 누적 256MB) 제한

### 주요 보안/배포 환경 변수

| 환경 변수 | 기본값 | 설명 |
|---|---|---|
| `OJ_HTTPS_ONLY` | `true` | 세션 쿠키 `Secure` 플래그 및 `HSTS` 헤더 활성화 (로컬 HTTP 테스트 시 `false`) |
| `OJ_ENABLE_DOCS` | `false` | `/api/docs`, `/openapi.json` 노출 여부 (상용에서는 `false` 유지 권장) |
| `OJ_INTERNAL_API_ONLY` | `true` | `/api`, `/api/v4` 접근을 내부 Docker/사설 네트워크로 제한 |
| `OJ_API_PASSWORD` | (필수, domjudge compose) | Judgehost REST API HTTP Basic 비밀번호 (`.env`에 랜덤 문자열 권장) |
| `OJ_BIND` / `OJ_PORT` | `127.0.0.1` / `8000` | Docker Compose 호스트 바인딩 주소 및 포트 |
| `TZ` | `Asia/Seoul` | 컨테이너 및 서버 시간대 |

### Cloudflare Tunnel + WAF 이중 차단 권장 설정

1. **Cloudflare Tunnel (`cloudflared`)**: 터널 오리진을 `http://127.0.0.1:8000` (또는 Docker 내부 네트워크 `http://server:8000`)으로 연결합니다. 호스트 포트는 기본 `127.0.0.1`에만 바인딩되므로 공인 IP로의 직접 우회 접근이 차단됩니다.
2. **Cloudflare WAF Custom Rule** (`Security → WAF → Custom rules`): 앱 단 차단에 더해 엣지 단에서도 Judgehost API 경로를 이중 차단합니다.
   - Expression: `(starts_with(http.request.uri.path, "/api/") or http.request.uri.path eq "/api")`
   - Action: **Block**

## 사이트 설정 (`data/config.toml`)

서버를 처음 실행하면 `data/config.toml`이 자동 생성됩니다. 파일을 수정하면 **서버 재시작 없이 즉시 반영**됩니다.

```toml
[site]
name = "OJOJ"
description = "Self-hosted Online Judge"
footer = "OJOJ · self-hosted online judge"
announcement = ""
accent_color = "#0d6efd"
header_bg = "#1f2328"
timezone = "Asia/Seoul"

[registration]
allow = true
```

환경 변수(`OJ_CONFIG_FILE`, `OJ_SITE_NAME`, `OJ_SITE_FOOTER`, `OJ_SITE_ANNOUNCEMENT`, `OJ_ACCENT_COLOR`, `OJ_HEADER_BG`, `OJ_TIMEZONE`, `OJ_ALLOW_REGISTER`)로도 덮어쓸 수 있습니다.

