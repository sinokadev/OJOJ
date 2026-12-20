"""Minimal DOMjudge-compatible REST client (stdlib only)."""

from __future__ import annotations

import base64
import json
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


class APIError(RuntimeError):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def read_restapi_secret(path: Path) -> tuple[str, str, str]:
    """Parse a DOMjudge style restapi.secret: ``<id>\\t<url>\\t<user>\\t<password>``."""
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) >= 4:
            return parts[1], parts[2], parts[3]
    raise APIError(f"no credentials found in {path}")


def b64(data: bytes | str) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8", "replace")
    return base64.b64encode(data).decode("ascii")


class JudgeAPI:
    def __init__(self, base_url: str, user: str, password: str, timeout: float = 30.0):
        self.base_url = base_url.rstrip("/") + "/"
        token = base64.b64encode(f"{user}:{password}".encode()).decode()
        self.auth_header = f"Basic {token}"
        self.timeout = timeout

    def request(self, method: str, path: str, data: dict | None = None, params: dict | None = None):
        url = self.base_url + path.lstrip("/")
        if params:
            url += "?" + urllib.parse.urlencode(params)
        body = None
        headers = {"Authorization": self.auth_header, "Accept": "application/json"}
        if data is not None:
            body = urllib.parse.urlencode(data).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        req = urllib.request.Request(url, data=body, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:500]
            raise APIError(f"{method} {url} -> HTTP {e.code}: {detail}", e.code) from None
        except (urllib.error.URLError, OSError) as e:
            raise APIError(f"{method} {url} failed: {e}") from None
        if not raw:
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return raw.decode("utf-8", "replace")

    # --- endpoints -----------------------------------------------------------------

    def version(self):
        return self.request("GET", "version")

    def register(self, hostname: str):
        return self.request("POST", "judgehosts", {"hostname": hostname})

    def next_judging(self, hostname: str):
        return self.request("POST", f"judgehosts/next-judging/{urllib.parse.quote(hostname)}", {})

    def source_code(self, cid, submitid) -> list[dict]:
        return self.request("GET", f"contests/{cid}/submissions/{submitid}/source-code")

    def testcase_file(self, testcaseid, kind: str) -> bytes:
        data = self.request("GET", f"testcases/{testcaseid}/file/{kind}")
        return base64.b64decode(data or "")

    def executable(self, execid: str) -> bytes:
        data = self.request("GET", f"executables/{urllib.parse.quote(execid)}")
        return base64.b64decode(data or "")

    def update_judging(self, hostname: str, judgingid, compile_success: bool, output_compile: str):
        return self.request(
            "PUT",
            f"judgehosts/update-judging/{urllib.parse.quote(hostname)}/{judgingid}",
            {"compile_success": "1" if compile_success else "0", "output_compile": b64(output_compile)},
        )

    def add_judging_run(self, hostname: str, judgingid, run: dict):
        return self.request(
            "POST", f"judgehosts/add-judging-run/{urllib.parse.quote(hostname)}/{judgingid}", run
        )

    def internal_error(self, hostname: str, description: str, log: str, judgingid=None, cid=None):
        data = {
            "description": description[:250],
            "judgehostlog": b64(log[-20000:]),
            "disabled": json.dumps({"kind": "judgehost", "hostname": hostname}),
        }
        if judgingid is not None:
            data["judgingid"] = str(judgingid)
        if cid is not None:
            data["cid"] = str(cid)
        return self.request("POST", "judgehosts/internal-error", data)
