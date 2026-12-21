"""Running untrusted programs under runguard (subprocess + rlimit)."""

from __future__ import annotations

import errno
import hashlib
import os
import shutil
import signal
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

RUNGUARD_SRC = Path(__file__).with_name("runguard.c")


class SandboxError(RuntimeError):
    pass


def build_validator_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Build a minimal, clean environment for output_validator/interactor processes.

    Avoids exposing arbitrary host environment variables; passes only minimal locale/PATH
    defaults plus explicitly allowlisted variables such as OJ_SUBMISSION_LANG.
    """
    val_env = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "LC_CTYPE": "C.UTF-8",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    if extra:
        val_env.update(extra)
    return val_env


def build_runguard(cache_dir: Path, compiler: str | None = None) -> Path:
    """Compile runguard.c into cache_dir (only when the source changed)."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    src = RUNGUARD_SRC.read_bytes()
    digest = hashlib.sha256(src).hexdigest()[:16]
    binary = cache_dir / f"runguard-{digest}"
    if binary.exists() and os.access(binary, os.X_OK):
        return binary

    candidates = [compiler] if compiler else ["cc", "gcc", "clang", "g++"]
    for cc in candidates:
        if not cc or not shutil.which(cc):
            continue
        cmd = [cc, "-O2", "-o", str(binary) + ".tmp", str(RUNGUARD_SRC), "-lm"]
        if cc.endswith("++"):
            cmd = [cc, "-x", "c++", "-O2", "-o", str(binary) + ".tmp", str(RUNGUARD_SRC)]
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode == 0:
            os.replace(str(binary) + ".tmp", binary)
            os.chmod(binary, 0o755)
            return binary
        last_err = proc.stderr
    else:
        last_err = "no C compiler found (tried: %s)" % ", ".join(c for c in candidates if c)
    raise SandboxError(f"failed to build runguard: {last_err}")


@dataclass
class RunResult:
    exitcode: int = 0
    signal: int = 0
    cpu_time: float = 0.0
    wall_time: float = 0.0
    memory_bytes: int = 0
    timelimit: bool = False
    wall_killed: bool = False
    exec_errno: int = 0
    meta_text: str = ""
    raw: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.exitcode == 0 and self.signal == 0 and self.exec_errno == 0


@dataclass
class Limits:
    cpu_seconds: float = 0.0
    wall_seconds: float = 0.0
    memory_bytes: int = 0  # RLIMIT_AS (0 = unlimited)
    stack_bytes: int = 0
    fsize_bytes: int = 0
    nproc: int = 0


class Sandbox:
    def __init__(self, runguard: Path, run_uid: int | None = None, run_gid: int | None = None):
        self.runguard = runguard
        self.run_uid = run_uid
        self.run_gid = run_gid

    def run(
        self,
        argv: list[str],
        workdir: Path,
        limits: Limits,
        stdin: Path | None = None,
        stdout: Path | None = None,
        stderr: Path | None = None,
        env: dict[str, str] | None = None,
        drop_privileges: bool = True,
    ) -> RunResult:
        meta = workdir / f".meta-{os.getpid()}-{id(argv)}"
        cmd = [str(self.runguard), "-d", str(workdir), "-M", str(meta)]
        if limits.cpu_seconds > 0:
            cmd += ["-t", f"{limits.cpu_seconds:.3f}"]
        if limits.wall_seconds > 0:
            cmd += ["-w", f"{limits.wall_seconds:.3f}"]
        if limits.memory_bytes > 0:
            cmd += ["-m", str(int(limits.memory_bytes))]
        if limits.stack_bytes > 0:
            cmd += ["-s", str(int(limits.stack_bytes))]
        if limits.fsize_bytes > 0:
            cmd += ["-f", str(int(limits.fsize_bytes))]
        if drop_privileges and self.run_uid is not None:
            if self.run_gid is not None:
                cmd += ["-g", str(self.run_gid)]
            cmd += ["-u", str(self.run_uid)]
            cmd += ["-p", str(limits.nproc or 64)]
        if stdin:
            cmd += ["-i", str(stdin)]
        if stdout:
            cmd += ["-o", str(stdout)]
        if stderr:
            cmd += ["-e", str(stderr)]
        cmd += ["--", *argv]

        run_env = {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "HOME": str(workdir),
            "TMPDIR": str(workdir),
            "PYTHONIOENCODING": "utf-8",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        if env:
            run_env.update(env)

        proc = subprocess.run(cmd, env=run_env, capture_output=True, text=True)
        if proc.returncode != 0 or not meta.exists():
            raise SandboxError(f"runguard failed (rc={proc.returncode}): {proc.stderr.strip()}")
        text = meta.read_text()
        meta.unlink(missing_ok=True)
        return parse_meta(text)

    def run_interactive(
        self,
        argv: list[str],
        interactor_argv: list[str],
        workdir: Path,
        limits: Limits,
        stderr: Path | None = None,
        interactor_timeout: float = 30.0,
        env: dict[str, str] | None = None,
        interactor_env: dict[str, str] | None = None,
        drop_privileges: bool = True,
    ) -> tuple[RunResult, int, bool, bytes]:
        """Run submission under runguard connected via bidirectional pipes to an interactor.

        Returns (run_result, interactor_exitcode, interactor_exited_first, interactor_stderr).
        """
        meta = workdir / f".meta-int-{os.getpid()}-{id(argv)}"
        cmd = [str(self.runguard), "-d", str(workdir), "-M", str(meta), "-i", "-", "-o", "-"]
        if limits.cpu_seconds > 0:
            cmd += ["-t", f"{limits.cpu_seconds:.3f}"]
        if limits.wall_seconds > 0:
            cmd += ["-w", f"{limits.wall_seconds:.3f}"]
        if limits.memory_bytes > 0:
            cmd += ["-m", str(int(limits.memory_bytes))]
        if limits.stack_bytes > 0:
            cmd += ["-s", str(int(limits.stack_bytes))]
        if limits.fsize_bytes > 0:
            cmd += ["-f", str(int(limits.fsize_bytes))]
        if drop_privileges and self.run_uid is not None:
            if self.run_gid is not None:
                cmd += ["-g", str(self.run_gid)]
            cmd += ["-u", str(self.run_uid)]
            cmd += ["-p", str(limits.nproc or 64)]
        if stderr:
            cmd += ["-e", str(stderr)]
        cmd += ["--", *argv]

        run_env = {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "HOME": str(workdir),
            "TMPDIR": str(workdir),
            "PYTHONIOENCODING": "utf-8",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        if env:
            run_env.update(env)

        val_env = build_validator_env(interactor_env)

        to_sub_r, to_sub_w = os.pipe()
        to_val_r, to_val_w = os.pipe()
        sub_proc: subprocess.Popen | None = None
        val_proc: subprocess.Popen | None = None
        val_err_path = workdir / f".val-err-{os.getpid()}-{id(argv)}"
        val_err_f = open(val_err_path, "wb")
        try:
            sub_proc = subprocess.Popen(
                cmd,
                stdin=to_sub_r,
                stdout=to_val_w,
                stderr=subprocess.PIPE,
                env=run_env,
                close_fds=True,
            )
            val_proc = subprocess.Popen(
                interactor_argv,
                stdin=to_val_r,
                stdout=to_sub_w,
                stderr=val_err_f,
                env=val_env,
                close_fds=True,
            )
            # Parent must close all pipe ends so EOF propagates cleanly between child processes
            for fd in (to_sub_r, to_sub_w, to_val_r, to_val_w):
                os.close(fd)
            to_sub_r = to_sub_w = to_val_r = to_val_w = -1

            deadline = time.monotonic() + max(interactor_timeout, (limits.wall_seconds or 10.0) + 10.0)
            val_exited_first = False
            sub_rc: int | None = None
            val_rc: int | None = None

            while sub_rc is None or val_rc is None:
                if sub_rc is None:
                    sub_rc = sub_proc.poll()
                if val_rc is None:
                    val_rc = val_proc.poll()
                    if val_rc is not None and sub_rc is None:
                        val_exited_first = True
                if sub_rc is not None and val_rc is not None:
                    break
                if time.monotonic() > deadline:
                    if sub_rc is None:
                        sub_proc.kill()
                    if val_rc is None:
                        val_proc.kill()
                    raise SandboxError("interactive judging timed out")
                time.sleep(0.01)

            rg_stderr = sub_proc.stderr.read().decode("utf-8", "replace") if sub_proc.stderr else ""
            if sub_rc != 0 or not meta.exists():
                raise SandboxError(f"runguard failed (rc={sub_rc}): {rg_stderr.strip()}")
            text = meta.read_text()
            val_err_f.close()
            val_err_bytes = val_err_path.read_bytes() if val_err_path.exists() else b""
            return parse_meta(text), val_rc, val_exited_first, val_err_bytes
        finally:
            for fd in (to_sub_r, to_sub_w, to_val_r, to_val_w):
                if fd >= 0:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
            try:
                val_err_f.close()
            except OSError:
                pass
            if sub_proc is not None and sub_proc.poll() is None:
                sub_proc.kill()
                sub_proc.wait()
            if val_proc is not None and val_proc.poll() is None:
                val_proc.kill()
                val_proc.wait()
            meta.unlink(missing_ok=True)
            val_err_path.unlink(missing_ok=True)


def parse_meta(text: str) -> RunResult:
    raw: dict[str, str] = {}
    for line in text.splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            raw[k.strip()] = v.strip()

    def num(key, conv=int, default=0):
        try:
            return conv(raw.get(key, default) or default)
        except ValueError:
            return default

    return RunResult(
        exitcode=num("exitcode"),
        signal=num("signal"),
        cpu_time=num("cpu-time", float, 0.0),
        wall_time=num("wall-time", float, 0.0),
        memory_bytes=num("memory-bytes"),
        timelimit=raw.get("time-result", "") == "timelimit",
        wall_killed=raw.get("wall-killed", "0") == "1",
        exec_errno=num("exec-errno"),
        meta_text=text,
        raw=raw,
    )


MEMORY_ERROR_MARKERS = (
    b"MemoryError",
    b"std::bad_alloc",
    b"Cannot allocate memory",
    b"out of memory",
)


def classify(
    res: RunResult,
    memlimit_bytes: int,
    outputlimit_bytes: int,
    stdout_path: Path,
    stderr_path: Path,
) -> str | None:
    """Return a DOMjudge runresult for abnormal runs, or None if output must be compared."""
    if res.exec_errno == errno.ENOMEM:
        return "memory-limit"
    if res.exec_errno:
        return "run-error"
    if res.timelimit:
        return "timelimit"
    if res.memory_bytes > memlimit_bytes:
        return "memory-limit"
    out_size = stdout_path.stat().st_size if stdout_path.exists() else 0
    if res.signal == signal.SIGXFSZ or (outputlimit_bytes and out_size > outputlimit_bytes):
        return "output-limit"
    if not res.ok:
        tail = b""
        if stderr_path.exists():
            with open(stderr_path, "rb") as f:
                f.seek(max(0, stderr_path.stat().st_size - 8192))
                tail = f.read()
        if any(m in tail for m in MEMORY_ERROR_MARKERS):
            return "memory-limit"
        # A SIGKILL we did not send ourselves (no wall timeout) means the kernel
        # killed the process, e.g. it could not map its memory under RLIMIT_AS.
        if res.signal == signal.SIGKILL and not res.wall_killed:
            return "memory-limit"
        # The kernel could not map the program image (e.g. huge static arrays over
        # RLIMIT_AS) and killed it during exec, before the dynamic loader even ran.
        if res.signal in (signal.SIGSEGV, signal.SIGBUS) and res.memory_bytes < 1024 * 1024 and res.cpu_time < 0.005:
            return "memory-limit"
        return "run-error"
    return None


def compare_output(expected: bytes, actual: bytes) -> tuple[bool, str]:
    """Line-based comparison ignoring trailing whitespace and trailing blank lines."""

    def norm(data: bytes) -> list[bytes]:
        lines = [ln.rstrip(b" \t\r\f\v") for ln in data.split(b"\n")]
        while lines and lines[-1] == b"":
            lines.pop()
        return lines

    exp, act = norm(expected), norm(actual)
    if exp == act:
        return True, ""
    for i in range(max(len(exp), len(act))):
        e = exp[i] if i < len(exp) else None
        a = act[i] if i < len(act) else None
        if e != a:
            def show(x):
                if x is None:
                    return "<EOF>"
                s = x[:200].decode("utf-8", "replace")
                return s + ("..." if len(x) > 200 else "")
            return False, f"line {i + 1}: expected '{show(e)}', got '{show(a)}'"
    return False, "outputs differ"
