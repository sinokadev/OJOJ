"""Paths, constants and secrets."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import secrets
import tomllib
from datetime import timedelta, timezone, tzinfo
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

SERVER_DIR = Path(__file__).resolve().parent.parent
REPO_DIR = SERVER_DIR.parent
DATA_DIR = Path(os.environ.get("OJ_DATA_DIR", REPO_DIR / "data")).resolve()
DB_PATH = DATA_DIR / "oj.sqlite3"
TESTCASE_DIR = DATA_DIR / "testcases"
ASSETS_DIR = DATA_DIR / "assets"
SECRET_KEY_FILE = DATA_DIR / "secret_key"
RESTAPI_SECRET_FILE = DATA_DIR / "restapi.secret"
CONFIG_FILE = Path(os.environ.get("OJ_CONFIG_FILE", DATA_DIR / "config.toml")).resolve()

SITE_NAME = os.environ.get("OJ_SITE_NAME", "OJOJ")
DEFAULT_CONFIG_TOML = """# OJOJ 사이트 설정 파일
# 이 파일을 수정하면 서버를 재시작하지 않아도 바로 반영됩니다.

[site]
# 사이트 이름 (상단 네비게이션 및 브라우저 탭 제목)
name = "OJOJ"

# 사이트 설명 (<meta name="description">)
description = "Self-hosted Online Judge"

# 하단 푸터 문구
footer = "OJOJ · self-hosted online judge"

# 상단 공지 배너 (비워두면 표시하지 않음)
announcement = ""

# 포인트 색상 (링크, 버튼, 제목 밑줄 등)
accent_color = "#0d6efd"

# 상단 헤더 배경색
header_bg = "#1f2328"

# 시간대 (예: "Asia/Seoul", "UTC")
timezone = "Asia/Seoul"

[registration]
# 신규 회원가입 허용 여부 (false로 설정하면 기존 계정 로그인만 가능)
allow = true

[privacy]
# 개인정보 처리방침 변경 시 미동의 로그인 사용자의 동의 화면 리다이렉트 및 회원가입 동의 필수 여부
require_consent = true

[policy]
# 운영자(관리자) 이름 또는 조직명 (비워두면 기본 안내 문구 표시)
operator_name = ""

# 개인정보 문의 및 삭제 요청 연락처 이메일 (비워두면 기본 안내 문구 표시)
contact_email = ""

# 개인정보 및 접속 로그 보유·파기 기간 (비워두면 기본 안내 문구 표시)
data_retention_period = ""

# 서버 위치 또는 관할 국가/법률 기준 (예: "대한민국", 비워두면 기본 안내 문구 표시)
jurisdiction = ""

# 시행일자 / 최종 수정일 (비워두면 내장 기본 버전 사용, 예: "2027-01-01")
updated_at = ""

# 외부 서비스/서드파티 연동 고지 여부
use_cloudflare = false
use_oauth = false
use_analytics = false

# 추가 서드파티 연동 안내 문구 (선택, 자유 텍스트)
third_party_notice = ""

# 외부 개인정보처리방침 / 이용약관 페이지 URL (비워두면 내장 페이지 사용)
privacy_url = ""
terms_url = ""

[umami]
# Umami (https://umami.is/) 웹 분석 사용 여부 (true로 설정하면 활성화)
enabled = false

# Umami 스크립트 URL (Umami Cloud 또는 셀프 호스팅 주소)
script_url = "https://cloud.umami.is/script.js"

# Umami Website ID
website_id = ""

[email]
# Resend 호환 이메일 발송/인증 사용 여부 (true로 설정하면 활성화)
enabled = false

# Resend 호환 API 기본 URL (기본값: "https://api.resend.com")
api_base_url = "https://api.resend.com"

# API 키 (보안상 환경변수 OJ_RESEND_API_KEY 사용 권장)
api_key = ""

# 발신자 이메일 주소 (예: "OJOJ <noreply@example.com>")
from_address = ""

# 이메일 인증/재설정 링크에 사용할 사이트 기본 URL (예: "https://oj.example.com")
public_base_url = ""

# 회원가입 시 이메일 인증 필수 여부 (email.enabled = true일 때 적용)
require_verification_on_signup = false

# 이메일/비밀번호가 미설정(또는 미인증)인 유저 로그인 시 설정 페이지로 리다이렉트 여부
require_account_setup = false

# 허용할 이메일 도메인 목록 (비어 있으면 전체 허용, 예: ["school.ac.kr", "example.com"])
allowed_domains = []

# 허용할 특정 이메일 주소 목록 (예: ["admin@other.com"])
allowed_addresses = []

# 차단할 이메일 도메인 목록 (예: ["spam.example"])
blocked_domains = []

# 차단할 특정 이메일 주소 목록
blocked_addresses = []

# 언어별 시간/메모리 제한 보정 설정
# 최종 시간 제한 = 문제 시간 제한 * time_factor + time_extra (초)
# 최종 메모리 제한 = 문제 메모리 제한 * memory_factor + memory_extra (MB)
[languages.cpp17]
time_factor = 1.0
time_extra = 0.0
memory_factor = 1.0
memory_extra = 0.0

[languages.python3]
# 언어별 추가 시간/메모리 예: time_factor = 3.0, time_extra = 2.0, memory_factor = 2.0, memory_extra = 32.0
time_factor = 1.0
time_extra = 0.0
memory_factor = 1.0
memory_extra = 0.0

[languages.pypy3]
time_factor = 1.0
time_extra = 0.0
memory_factor = 1.0
memory_extra = 0.0

[languages.text]
time_factor = 1.0
time_extra = 0.0
memory_factor = 1.0
memory_extra = 0.0
"""

_config_cache: tuple[str, int | None, dict] = ("", None, {})


def ensure_config_file() -> Path:
    ensure_data_dir()
    if not CONFIG_FILE.exists():
        CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        CONFIG_FILE.write_text(DEFAULT_CONFIG_TOML, encoding="utf-8")
    return CONFIG_FILE


_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{3,8}$")
_UMAMI_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,128}$")


def _safe_color(value: object, default: str) -> str:
    s = str(value or "").strip()
    return s if _HEX_COLOR_RE.match(s) else default


def _safe_policy_url(value: object) -> str:
    """Allow only http(s) URLs or single-leading-slash relative paths for custom policy links."""
    s = str(value or "").strip()
    if not s:
        return ""
    if s.startswith("/") and not s.startswith("//") and not s.startswith("/\\"):
        return s
    lower = s.lower()
    if lower.startswith("https://") or lower.startswith("http://"):
        return s
    return ""


def _safe_http_url(value: object) -> str:
    """Allow only absolute http(s) URLs with a host."""
    s = str(value or "").strip()
    if not s:
        return ""
    parsed = urlsplit(s)
    if parsed.scheme in ("http", "https") and parsed.netloc:
        return s
    return ""


def _url_origin(url: str) -> str:
    parsed = urlsplit(url)
    if parsed.scheme in ("http", "https") and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}"
    return ""


def _env_bool(name: str, default: bool) -> bool:
    val = os.environ.get(name)
    if val is None:
        return default
    return val.strip().lower() not in ("0", "false", "no", "off", "")


def https_only() -> bool:
    """Whether session cookies require HTTPS (Secure flag). Default True for production."""
    return _env_bool("OJ_HTTPS_ONLY", True)


def enable_docs() -> bool:
    """Whether /api/docs and /openapi.json are exposed. Default False for production."""
    return _env_bool("OJ_ENABLE_DOCS", False)


def internal_api_only() -> bool:
    """Restrict /api and /api/v4 judgehost endpoints to internal/private networks only."""
    return _env_bool("OJ_INTERNAL_API_ONLY", True)


def trust_cf_header() -> bool:
    """Whether to trust the CF-Connecting-IP header from trusted proxies (enable only behind Cloudflare)."""
    return _env_bool("OJ_TRUST_CF_HEADER", False)


_DEFAULT_TRUSTED_PROXIES = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("fc00::/7"),
)


def trusted_proxies() -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    """Return networks allowed to supply forwarding headers (override via OJ_TRUSTED_PROXIES)."""
    raw = os.environ.get("OJ_TRUSTED_PROXIES")
    if raw is None:
        return _DEFAULT_TRUSTED_PROXIES
    cleaned = raw.strip()
    if not cleaned or cleaned.lower() in ("none", "false", "0"):
        return ()
    nets: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for part in cleaned.split(","):
        token = part.strip()
        if not token:
            continue
        try:
            nets.append(ipaddress.ip_network(token, strict=False))
        except ValueError:
            continue
    return tuple(nets)


def is_trusted_proxy_ip(host: str | None) -> bool:
    if not host:
        return False
    try:
        ip = ipaddress.ip_address(host.strip())
    except ValueError:
        return False
    return any(ip in net for net in trusted_proxies())


def admin_api_token() -> str:
    """Optional bearer token required for privileged API operations (e.g. problem import)."""
    return os.environ.get("OJ_ADMIN_API_TOKEN", "").strip()


def _safe_float(value: object, default: float, *, min_val: float, max_val: float) -> float:
    if isinstance(value, bool):
        return default
    try:
        num = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    if not (min_val <= num <= max_val):
        return default
    return num


def get_site_config() -> dict:
    """Load site settings from data/config.toml (auto-reloaded on file change)."""
    global _config_cache
    cfg_key = str(CONFIG_FILE)
    mtime = CONFIG_FILE.stat().st_mtime_ns if CONFIG_FILE.exists() else None
    if _config_cache[0] == cfg_key and _config_cache[1] == mtime and _config_cache[2]:
        return _config_cache[2]

    raw: dict = {}
    if CONFIG_FILE.exists():
        try:
            raw = tomllib.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError:
            raw = {}

    site = raw.get("site", {}) if isinstance(raw.get("site"), dict) else {}
    reg = raw.get("registration", {}) if isinstance(raw.get("registration"), dict) else {}
    privacy_raw = raw.get("privacy", {}) if isinstance(raw.get("privacy"), dict) else {}
    policy_raw = raw.get("policy", {}) if isinstance(raw.get("policy"), dict) else {}
    umami_raw = raw.get("umami", {}) if isinstance(raw.get("umami"), dict) else {}
    email_raw = raw.get("email", {}) if isinstance(raw.get("email"), dict) else {}
    langs_raw = raw.get("languages", {}) if isinstance(raw.get("languages"), dict) else {}

    lang_overrides: dict[str, dict[str, float]] = {}
    for lid, base in LANGUAGES.items():
        lsec = langs_raw.get(lid, {}) if isinstance(langs_raw.get(lid), dict) else {}
        lang_overrides[lid] = {
            "time_factor": _safe_float(
                lsec.get("time_factor"), float(base["time_factor"]), min_val=0.1, max_val=20.0
            ),
            "time_extra": _safe_float(
                lsec.get("time_extra"), float(base["time_extra"]), min_val=0.0, max_val=60.0
            ),
            "memory_factor": _safe_float(
                lsec.get("memory_factor"), float(base["memory_factor"]), min_val=0.1, max_val=20.0
            ),
            "memory_extra": _safe_float(
                lsec.get("memory_extra"), float(base["memory_extra"]), min_val=0.0, max_val=4096.0
            ),
        }

    name = os.environ.get("OJ_SITE_NAME") or str(site.get("name", "OJOJ")).strip() or "OJOJ"
    footer_default = f"{name} · self-hosted online judge"
    footer = os.environ.get("OJ_SITE_FOOTER")
    if footer is None:
        footer = str(site.get("footer", footer_default))

    email_cfg = {
        "enabled": _env_bool("OJ_EMAIL_ENABLED", bool(email_raw.get("enabled", False))),
        "api_base_url": (
            os.environ.get("OJ_RESEND_API_BASE_URL")
            or str(email_raw.get("api_base_url", "https://api.resend.com")).strip()
            or "https://api.resend.com"
        ).rstrip("/"),
        "api_key": (os.environ.get("OJ_RESEND_API_KEY") or str(email_raw.get("api_key", "")).strip()),
        "from_address": (os.environ.get("OJ_EMAIL_FROM") or str(email_raw.get("from_address", "")).strip()),
        "public_base_url": (
            os.environ.get("OJ_PUBLIC_BASE_URL") or str(email_raw.get("public_base_url", "")).strip()
        ).rstrip("/"),
        "require_verification_on_signup": _env_bool(
            "OJ_REQUIRE_EMAIL_VERIFICATION",
            bool(email_raw.get("require_verification_on_signup", False)),
        ),
        "require_account_setup": _env_bool(
            "OJ_REQUIRE_ACCOUNT_SETUP",
            bool(email_raw.get("require_account_setup", False)),
        ),
        "allowed_domains": _normalize_str_list(email_raw.get("allowed_domains")),
        "allowed_addresses": _normalize_str_list(email_raw.get("allowed_addresses")),
        "blocked_domains": _normalize_str_list(email_raw.get("blocked_domains")),
        "blocked_addresses": _normalize_str_list(email_raw.get("blocked_addresses")),
    }

    policy_updated_at = (
        os.environ.get("OJ_POLICY_UPDATED_AT")
        or str(policy_raw.get("updated_at", "")).strip()
        or PRIVACY_POLICY_VERSION
    )
    policy_cfg = {
        "operator_name": (
            os.environ.get("OJ_OPERATOR_NAME") or str(policy_raw.get("operator_name", "")).strip()
        ),
        "contact_email": (
            os.environ.get("OJ_CONTACT_EMAIL") or str(policy_raw.get("contact_email", "")).strip()
        ),
        "data_retention_period": (
            os.environ.get("OJ_DATA_RETENTION_PERIOD")
            or str(policy_raw.get("data_retention_period", "")).strip()
        ),
        "jurisdiction": (
            os.environ.get("OJ_JURISDICTION") or str(policy_raw.get("jurisdiction", "")).strip()
        ),
        "updated_at": policy_updated_at,
        "use_cloudflare": _env_bool(
            "OJ_POLICY_USE_CLOUDFLARE",
            bool(policy_raw.get("use_cloudflare", False)),
        ),
        "use_oauth": _env_bool(
            "OJ_POLICY_USE_OAUTH",
            bool(policy_raw.get("use_oauth", False)),
        ),
        "use_analytics": _env_bool(
            "OJ_POLICY_USE_ANALYTICS",
            bool(policy_raw.get("use_analytics", False)),
        ),
        "third_party_notice": (
            os.environ.get("OJ_THIRD_PARTY_NOTICE")
            or str(policy_raw.get("third_party_notice", "")).strip()
        ),
        "privacy_url": _safe_policy_url(
            os.environ.get("OJ_PRIVACY_URL") or policy_raw.get("privacy_url", "")
        ),
        "terms_url": _safe_policy_url(
            os.environ.get("OJ_TERMS_URL") or policy_raw.get("terms_url", "")
        ),
    }

    umami_script_url = _safe_http_url(
        os.environ.get("OJ_UMAMI_SCRIPT_URL")
        or str(umami_raw.get("script_url", "https://cloud.umami.is/script.js")).strip()
    )
    raw_umami_id = (
        os.environ.get("OJ_UMAMI_WEBSITE_ID") or str(umami_raw.get("website_id", "")).strip()
    )
    umami_website_id = raw_umami_id if _UMAMI_ID_RE.match(raw_umami_id) else ""
    umami_enabled_flag = _env_bool("OJ_UMAMI_ENABLED", bool(umami_raw.get("enabled", False)))
    umami_active = bool(umami_enabled_flag and umami_script_url and umami_website_id)
    umami_cfg = {
        "enabled": umami_active,
        "script_url": umami_script_url,
        "website_id": umami_website_id,
        "origin": _url_origin(umami_script_url) if umami_active else "",
    }

    cfg = {
        "name": name,
        "description": os.environ.get("OJ_SITE_DESCRIPTION", str(site.get("description", "Self-hosted Online Judge"))),
        "footer": footer,
        "announcement": os.environ.get("OJ_SITE_ANNOUNCEMENT", str(site.get("announcement", ""))).strip(),
        "accent_color": _safe_color(os.environ.get("OJ_ACCENT_COLOR", site.get("accent_color", "#0d6efd")), "#0d6efd"),
        "header_bg": _safe_color(os.environ.get("OJ_HEADER_BG", site.get("header_bg", "#1f2328")), "#1f2328"),
        "timezone": os.environ.get("OJ_TIMEZONE") or str(site.get("timezone", "")).strip() or os.environ.get("TZ") or "Asia/Seoul",
        "allow_register": _env_bool("OJ_ALLOW_REGISTER", bool(reg.get("allow", True))),
        "privacy": {
            "require_consent": _env_bool(
                "OJ_REQUIRE_PRIVACY_CONSENT",
                bool(privacy_raw.get("require_consent", True)),
            ),
            "version": PRIVACY_POLICY_VERSION,
        },
        "policy": policy_cfg,
        "umami": umami_cfg,
        "email": email_cfg,
        "languages": lang_overrides,
    }
    _config_cache = (cfg_key, mtime, cfg)
    return cfg


_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _normalize_str_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for item in value:
        s = str(item or "").strip().lower()
        if s and s not in out:
            out.append(s)
    return out


def _domain_matches(domain: str, pattern: str) -> bool:
    pat = pattern.strip().lower().lstrip("@")
    if not pat:
        return False
    if pat.startswith("*."):
        suffix = pat[1:]  # ".example.com"
        return domain.endswith(suffix) and len(domain) > len(suffix)
    return domain == pat


def get_email_config() -> dict:
    return get_site_config()["email"]


def is_email_verification_required() -> bool:
    ec = get_email_config()
    return bool(ec["enabled"] and ec["require_verification_on_signup"])


def is_account_setup_required() -> bool:
    ec = get_email_config()
    return bool(ec["require_account_setup"])


PRIVACY_POLICY_VERSION = "2027-01-01.2"
WITHDRAWN_USER_LABEL = "탈퇴된 사용자"


def get_privacy_config() -> dict:
    return get_site_config()["privacy"]


def get_policy_config() -> dict:
    return get_site_config()["policy"]


def get_umami_config() -> dict:
    return get_site_config()["umami"]


def is_privacy_consent_required() -> bool:
    return bool(get_privacy_config()["require_consent"])


def is_email_allowed(email: str) -> tuple[bool, str | None]:
    """Validate email syntax and enforce email allow/block lists from config.toml."""
    addr = (email or "").strip().lower()
    if not addr:
        return False, "이메일 주소를 입력해 주세요."
    if len(addr) > 120 or not _EMAIL_RE.match(addr) or addr.count("@") != 1:
        return False, "올바른 이메일 주소 형식이 아닙니다."
    _, domain = addr.rsplit("@", 1)

    ec = get_email_config()
    if addr in ec["blocked_addresses"]:
        return False, "사용이 제한된 이메일 주소입니다."
    if any(_domain_matches(domain, pat) for pat in ec["blocked_domains"]):
        return False, "사용이 제한된 이메일 도메인입니다."

    allowed_domains = ec["allowed_domains"]
    allowed_addresses = ec["allowed_addresses"]
    if allowed_domains or allowed_addresses:
        if addr in allowed_addresses or any(_domain_matches(domain, pat) for pat in allowed_domains):
            return True, None
        return False, "허용되지 않은 이메일 주소 또는 도메인입니다."
    return True, None


def get_tz() -> tzinfo:
    tz_name = get_site_config()["timezone"]
    try:
        return ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        if tz_name in ("Asia/Seoul", "KST"):
            return timezone(timedelta(hours=9))
        return timezone.utc
FIRST_PROBLEM_ID = 1000
MAX_SOURCE_BYTES = 64 * 1024
MAX_VALIDATOR_BYTES = 256 * 1024
MAX_TESTCASE_FILE_BYTES = int(os.environ.get("OJ_MAX_TESTCASE_FILE_BYTES", str(128 * 1024 * 1024)))
MAX_ZIP_UPLOAD_BYTES = int(os.environ.get("OJ_MAX_ZIP_UPLOAD_BYTES", str(256 * 1024 * 1024)))
MAX_ZIP_UNCOMPRESSED_BYTES = int(os.environ.get("OJ_MAX_ZIP_UNCOMPRESSED_BYTES", str(512 * 1024 * 1024)))
MAX_ZIP_FILES = 500
MAX_CONTEST_ZIP_UPLOAD_BYTES = int(os.environ.get("OJ_MAX_CONTEST_ZIP_UPLOAD_BYTES", str(1024 * 1024 * 1024)))
MAX_CONTEST_ZIP_UNCOMPRESSED_BYTES = int(
    os.environ.get("OJ_MAX_CONTEST_ZIP_UNCOMPRESSED_BYTES", str(2048 * 1024 * 1024))
)
MAX_CONTEST_ZIP_FILES = int(os.environ.get("OJ_MAX_CONTEST_ZIP_FILES", "20000"))
DEFAULT_OUTPUT_LIMIT_KB = int(os.environ.get("OJ_OUTPUT_LIMIT_KB", str(128 * 1024)))  # 128 MiB
STALE_JUDGING_INITIAL_SECONDS = int(os.environ.get("OJ_STALE_JUDGING_INITIAL_SECONDS", "120"))
STALE_JUDGING_TIMEOUT_SECONDS = int(os.environ.get("OJ_STALE_JUDGING_TIMEOUT_SECONDS", "300"))
MAX_STALE_RETRIES = 3
ARCHIVE_CID = 1  # pseudo contest id used in the DOMjudge compatible API

PROBLEM_CATEGORIES: dict[str, dict] = {
    "OFFICIAL": {"label": "공식", "full_label": "공식 문제"},
    "UNOFFICIAL": {"label": "번외", "full_label": "번외 문제"},
}

BOARD_CATEGORIES: dict[str, dict] = {
    "FREE": {"label": "자유 게시판", "description": "자유롭게 이야기를 나누는 공간입니다."},
}
MAX_POST_TITLE_LEN = 120
MAX_POST_CONTENT_LEN = 30000
MAX_COMMENT_CONTENT_LEN = 2000

VALIDATOR_LANGS: dict[str, dict] = {
    "python3": {"name": "Python 3", "ext": ".py"},
    "cpp17": {"name": "C++17", "ext": ".cpp"},
    "sh": {"name": "Shell (sh)", "ext": ".sh"},
}

# langid -> settings. maxruntime = time_limit * time_factor + time_extra
LANGUAGES: dict[str, dict] = {
    "cpp17": {
        "name": "C++17",
        "extensions": ["cpp", "cc", "cxx"],
        "filename": "main.cpp",
        "time_factor": 1.0,
        "time_extra": 0.0,
        "memory_factor": 1.0,
        "memory_extra": 0.0,
        "hljs": "cpp",
        "template": "#include <bits/stdc++.h>\nusing namespace std;\n\nint main() {\n    \n    return 0;\n}\n",
    },
    "python3": {
        "name": "Python 3",
        "extensions": ["py"],
        "filename": "main.py",
        "time_factor": 1.0,
        "time_extra": 0.0,
        "memory_factor": 1.0,
        "memory_extra": 0.0,
        "hljs": "python",
        "template": "",
    },
    "pypy3": {
        "name": "PyPy3",
        "extensions": ["py"],
        "filename": "main.py",
        "time_factor": 1.0,
        "time_extra": 0.0,
        "memory_factor": 1.0,
        "memory_extra": 0.0,
        "hljs": "python",
        "template": "",
    },
    "text": {
        "name": "Text",
        "extensions": ["txt"],
        "filename": "main.txt",
        "time_factor": 1.0,
        "time_extra": 0.0,
        "memory_factor": 1.0,
        "memory_extra": 0.0,
        "hljs": "plaintext",
        "template": "",
    },
}


def get_languages() -> dict[str, dict]:
    """Return all configured languages with live time_factor/time_extra overrides from config.toml."""
    overrides = get_site_config().get("languages", {})
    out: dict[str, dict] = {}
    for lid, base in LANGUAGES.items():
        merged = dict(base)
        ov = overrides.get(lid)
        if isinstance(ov, dict):
            merged["time_factor"] = ov.get("time_factor", base["time_factor"])
            merged["time_extra"] = ov.get("time_extra", base["time_extra"])
            merged["memory_factor"] = ov.get("memory_factor", base["memory_factor"])
            merged["memory_extra"] = ov.get("memory_extra", base["memory_extra"])
        out[lid] = merged
    return out


def get_language(lang_id: str) -> dict:
    """Return effective settings for a single language ID."""
    return get_languages()[lang_id]


def parse_allowed_languages(raw: str | None) -> list[str] | None:
    """Parse Problem.allowed_languages JSON into an ordered list of valid language IDs, or None if unrestricted."""
    if not raw or not str(raw).strip():
        return None
    try:
        items = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if not isinstance(items, list) or not items:
        return None
    wanted = {str(x).strip() for x in items}
    ordered = [lid for lid in LANGUAGES if lid in wanted]
    return ordered if ordered else None


def serialize_allowed_languages(lang_ids: list[str] | None) -> str | None:
    """Serialize selected language IDs to JSON, returning None when empty (all languages allowed)."""
    if not lang_ids:
        return None
    wanted = {str(x).strip() for x in lang_ids}
    ordered = [lid for lid in LANGUAGES if lid in wanted]
    return json.dumps(ordered) if ordered else None


def get_allowed_languages(raw: str | None) -> dict[str, dict]:
    """Return the dict of allowed languages for a problem (all LANGUAGES when unrestricted)."""
    langs = get_languages()
    allowed = parse_allowed_languages(raw)
    if allowed is None:
        return langs
    return {lid: langs[lid] for lid in allowed}


def is_language_allowed(raw: str | None, lang_id: str) -> bool:
    """Check whether lang_id is a known language and permitted by the problem's allowed_languages setting."""
    if lang_id not in LANGUAGES:
        return False
    allowed = parse_allowed_languages(raw)
    return allowed is None or lang_id in allowed

# Submission result codes
RESULTS: dict[str, dict] = {
    "PD": {"label": "기다리는 중", "cls": "pending"},
    "JG": {"label": "채점 중", "cls": "pending"},
    "AC": {"label": "맞았습니다!!", "cls": "ac"},
    "WA": {"label": "틀렸습니다", "cls": "wa"},
    "TLE": {"label": "시간 초과", "cls": "tle"},
    "MLE": {"label": "메모리 초과", "cls": "mle"},
    "OLE": {"label": "출력 초과", "cls": "ole"},
    "RE": {"label": "런타임 에러", "cls": "re"},
    "CE": {"label": "컴파일 에러", "cls": "ce"},
    "IE": {"label": "채점 오류", "cls": "ie"},
}
FINAL_RESULTS = ("AC", "WA", "TLE", "MLE", "OLE", "RE", "CE")

# DOMjudge runresult -> our result code
RUNRESULT_MAP = {
    "correct": "AC",
    "wrong-answer": "WA",
    "no-output": "WA",
    "presentation-error": "WA",
    "timelimit": "TLE",
    "memory-limit": "MLE",
    "output-limit": "OLE",
    "run-error": "RE",
    "compiler-error": "CE",
}


def ensure_data_dir() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    TESTCASE_DIR.mkdir(parents=True, exist_ok=True)
    ASSETS_DIR.mkdir(parents=True, exist_ok=True)


def _write_private(path: Path, content: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(content)


def get_secret_key() -> str:
    env = os.environ.get("OJ_SECRET_KEY")
    if env:
        return env
    ensure_data_dir()
    if not SECRET_KEY_FILE.exists():
        _write_private(SECRET_KEY_FILE, secrets.token_hex(32) + "\n")
    return SECRET_KEY_FILE.read_text().strip()


def ensure_restapi_secret(api_url: str | None = None) -> tuple[str, str]:
    """Return (user, password) for the judgehost API, creating data/restapi.secret if needed.

    If ``OJ_API_USER`` and ``OJ_API_PASSWORD`` are set in the environment, they take precedence
    (useful when pairing with the official ``domjudge/judgehost`` container).
    Otherwise uses DOMjudge's file format: ``<id>\\t<api url>\\t<user>\\t<password>``.
    """
    env_user = os.environ.get("OJ_API_USER")
    env_pass = os.environ.get("OJ_API_PASSWORD")
    if env_user and env_pass:
        return env_user, env_pass
    ensure_data_dir()
    if not RESTAPI_SECRET_FILE.exists():
        url = api_url or os.environ.get("OJ_API_URL", "http://127.0.0.1:8000/api/v4")
        password = secrets.token_urlsafe(24)
        _write_private(
            RESTAPI_SECRET_FILE,
            "# Format: <ID> <API url> <user> <password>  (DOMjudge compatible)\n"
            f"default\t{url}\tjudgehost\t{password}\n",
        )
    for line in RESTAPI_SECRET_FILE.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) >= 4:
            return parts[2], parts[3]
    raise RuntimeError(f"invalid {RESTAPI_SECRET_FILE}")
