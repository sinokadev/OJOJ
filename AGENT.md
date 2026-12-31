# AGENT.md

이 문서는 OJOJ 저장소에서 작업하는 AI 에이전트를 위한 프로젝트 규칙을 정의합니다.

## DB 관련 변경 시 개인정보 처리방침 업데이트 규칙

데이터베이스 스키마 또는 개인정보/이용자 데이터 처리 방식이 변경되는 작업을 수행할 때는 **반드시** 아래 절차를 함께 수행하세요.

### 적용 대상
- `server/oj/models.py`의 ORM 모델 변경 (테이블 추가/삭제/변경, 컬럼 추가/삭제/변경)
- `server/oj/migrations.py`의 마이그레이션 추가
- 사용자 정보, 인증 정보, 제출 데이터, 게시판 활동, 로그, 토큰, 쿠키/세션 데이터 등의 수집·보관·삭제 정책 변경
- 외부 서비스(Gravatar, 이메일 발송 API, CDN 등)로의 데이터 전송 또는 처리 위탁 변경

### 필수 절차
1. **영향도 검토**: 변경된 테이블·컬럼·외부 연동이 개인정보 수집 항목, 이용 목적, 보유·파기 기간, 안전성 확보 조치에 영향을 주는지 확인합니다.
2. **개인정보 처리방침 문서 갱신**: `server/oj/templates/_privacy_content.html`의 해당 항목(테이블/컬럼 목록, 이용 목적, 보유 기간, 외부 서비스 안내 등)을 실제 코드 및 스키마와 일치하도록 업데이트합니다.
3. **변경 이력 추가**: `server/oj/templates/_privacy_content.html`의 "개인정보 처리방침 변경 이력" 섹션에 날짜와 변경 요약을 추가합니다.
4. **버전 업데이트**: 개인정보 처리방침 내용이 변경된 경우 `server/oj/config.py`의 `PRIVACY_POLICY_VERSION`을 새 버전 문자열(예: `YYYY-MM-DD`, 같은 날 여러 번 변경 시 `YYYY-MM-DD.2` 등)로 갱신합니다.
   - `[privacy] require_consent = true` (또는 환경변수 `OJ_REQUIRE_PRIVACY_CONSENT=true`)일 때, 버전이 갱신되면 기존에 이전 버전에 동의했거나 미동의한 로그인 사용자는 접속 시 `/privacy/consent`로 리다이렉트되어 재동의하게 됩니다.
   - 이 기능을 끄려면 `data/config.toml`에서 `[privacy] require_consent = false`로 설정하거나 환경변수 `OJ_REQUIRE_PRIVACY_CONSENT=false`를 지정합니다.
### 참고: 셀프 호스팅 설정 분리
- 운영자별 정보(서비스명, 운영자명, 연락처 이메일, 보유 기간, 관할 국가/법률 기준, 서드파티 고지 토글, 시행일자, 외부 URL)는 코드에 하드코딩하지 않고 `data/config.toml`(`config.example.toml` 참고)의 `[policy]` 섹션 및 환경변수(`.env.example` 참고)로 분리되어 있습니다.
- 이용약관 내장 템플릿은 `server/oj/templates/_terms_content.html`에 위치하며, 계정 제한 기준 등 DB/정책 변경 시 함께 점검하세요.

### 테스트
- 변경 후 `cd server && .venv/bin/python -m unittest discover -s tests`로 기존 테스트 및 관련 테스트가 통과하는지 확인합니다.
