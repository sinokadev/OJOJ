"""Judge daemon: polls the server for work and judges submissions."""

from __future__ import annotations

import base64
import hashlib
import io
import logging
import os
import shutil
import subprocess
import tempfile
import time
import traceback
import zipfile
from dataclasses import dataclass
from pathlib import Path

from .api import APIError, JudgeAPI, b64
from .languages import Language, build_languages, resolve_run_cmd
from .sandbox import Limits, Sandbox, build_validator_env, classify, compare_output

log = logging.getLogger("judgedaemon")

MAX_STORED_OUTPUT = 64 * 1024  # bytes of program output/error sent back to the server


@dataclass
class DaemonConfig:
    hostname: str
    poll_interval: float
    work_dir: Path
    cache_dir: Path
    compile_time_limit: float = 30.0
    compile_memory_bytes: int = 2 * 1024 * 1024 * 1024
    keep_workdirs: bool = False


def _read_tail(path: Path, limit: int = MAX_STORED_OUTPUT) -> bytes:
    if not path.exists():
        return b""
    size = path.stat().st_size
    with open(path, "rb") as f:
        if size > limit:
            return f.read(limit) + b"\n...[truncated]"
        return f.read()


class JudgeDaemon:
    def __init__(self, api: JudgeAPI, sandbox: Sandbox, config: DaemonConfig, languages: dict[str, Language] | None = None):
        self.api = api
        self.sandbox = sandbox
        self.config = config
        self.languages = languages or build_languages()
        self.tc_cache = config.cache_dir / "testcases"
        self.tc_cache.mkdir(parents=True, exist_ok=True)
        self.exec_cache = config.cache_dir / "executables"
        self.exec_cache.mkdir(parents=True, exist_ok=True)
        config.work_dir.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------ main loop

    def register(self) -> None:
        while True:
            try:
                restarted = self.api.register(self.config.hostname)
                if restarted:
                    log.info("server re-queued %d unfinished judging(s) of this host", len(restarted))
                log.info("registered as judgehost '%s'", self.config.hostname)
                return
            except APIError as e:
                log.warning("registration failed: %s (retrying in 5s)", e)
                time.sleep(5)

    def run_forever(self, once: bool = False) -> None:
        self.register()
        idle_logged = False
        while True:
            try:
                judging = self.api.next_judging(self.config.hostname)
            except APIError as e:
                log.warning("next-judging failed: %s", e)
                if e.status == 401:
                    log.error("authentication failed; check data/restapi.secret")
                time.sleep(max(self.config.poll_interval, 5))
                continue

            if not judging:
                if once:
                    return
                if not idle_logged:
                    log.info("no submissions in queue, polling every %.1fs", self.config.poll_interval)
                    idle_logged = True
                time.sleep(self.config.poll_interval)
                continue

            idle_logged = False
            try:
                self.judge(judging)
            except Exception as e:  # report and keep running
                tb = traceback.format_exc()
                log.error("internal error while judging j%s: %s\n%s", judging.get("judgingid"), e, tb)
                try:
                    self.api.internal_error(
                        self.config.hostname,
                        f"judgehost error: {e}",
                        tb,
                        judgingid=judging.get("judgingid"),
                        cid=judging.get("cid"),
                    )
                except APIError as e2:
                    log.error("could not report internal error: %s", e2)
            if once:
                return

    # ------------------------------------------------------------------ judging

    def fetch_testcase(self, tc: dict) -> tuple[Path, Path]:
        paths = []
        for kind, key in (("input", "md5sum_input"), ("output", "md5sum_output")):
            md5 = tc.get(key) or ""
            path = self.tc_cache / f"{tc['testcaseid']}.{md5 or 'nomd5'}.{kind[:3]}"
            if not path.exists():
                data = self.api.testcase_file(tc["testcaseid"], kind)
                if md5 and hashlib.md5(data).hexdigest() != md5:
                    raise RuntimeError(f"md5 mismatch for testcase {tc['testcaseid']} {kind}")
                tmp = path.with_suffix(path.suffix + ".tmp")
                tmp.write_bytes(data)
                tmp.replace(path)
            paths.append(path)
        return paths[0], paths[1]

    def fetch_compare_executable(self, execid: str, md5sum: str) -> Path:
        """Download, unpack, and (if needed) build a DOMjudge output_validator executable."""
        safe_id = "".join(ch if ch.isalnum() or ch in ("_", "-") else "_" for ch in execid)
        safe_md5 = "".join(ch for ch in (md5sum or "nomd5") if ch.isalnum())[:32] or "nomd5"
        target_dir = self.exec_cache / f"{safe_id}-{safe_md5}"
        run_path = target_dir / "run"
        if run_path.exists() and os.access(run_path, os.X_OK):
            return run_path

        data = self.api.executable(execid)
        if md5sum and hashlib.md5(data).hexdigest() != md5sum:
            raise RuntimeError(f"md5 mismatch for executable '{execid}'")

        tmp_dir = Path(tempfile.mkdtemp(prefix=f"{safe_id}-", dir=self.exec_cache))
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    rel = Path(info.filename)
                    if rel.is_absolute() or ".." in rel.parts:
                        continue
                    dest = (tmp_dir / rel).resolve()
                    if tmp_dir.resolve() not in dest.parents:
                        continue
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(zf.read(info))
                    mode = (info.external_attr >> 16) & 0o777
                    dest.chmod(0o755 if (mode & 0o111) else 0o644)

            build_script = tmp_dir / "build"
            if build_script.exists():
                build_script.chmod(0o755)
                proc = subprocess.run(
                    [str(build_script)],
                    cwd=str(tmp_dir),
                    capture_output=True,
                    text=True,
                    timeout=self.config.compile_time_limit,
                )
                if proc.returncode != 0:
                    raise RuntimeError(
                        f"failed to build compare executable '{execid}': {(proc.stderr or proc.stdout)[:1000]}"
                    )

            built_run = tmp_dir / "run"
            if not built_run.exists():
                raise RuntimeError(f"compare executable '{execid}' did not produce 'run'")
            built_run.chmod(0o755)

            if target_dir.exists():
                shutil.rmtree(tmp_dir, ignore_errors=True)
            else:
                try:
                    tmp_dir.rename(target_dir)
                except OSError:
                    shutil.rmtree(tmp_dir, ignore_errors=True)
            return target_dir / "run"
        except Exception:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise

    def run_custom_compare(
        self,
        compare_run: Path,
        inp: Path,
        ans: Path,
        out: Path,
        feedbackdir: Path,
        env: dict[str, str] | None = None,
    ) -> tuple[str, str]:
        """Run a DOMjudge output_validator (exit 42 = AC, exit 43 = WA)."""
        feedbackdir.mkdir(parents=True, exist_ok=True)
        val_env = build_validator_env(env)
        with open(out, "rb") as fin:
            try:
                proc = subprocess.run(
                    [str(compare_run), str(inp), str(ans), str(feedbackdir)],
                    stdin=fin,
                    env=val_env,
                    capture_output=True,
                    timeout=self.config.compile_time_limit,
                )
            except subprocess.TimeoutExpired:
                raise RuntimeError("output validator timed out")

        msg = ""
        judge_msg = feedbackdir / "judgemessage.txt"
        if judge_msg.exists():
            msg = _read_tail(judge_msg, 8192).decode("utf-8", "replace").strip()

        if proc.returncode == 42:
            return "correct", msg
        if proc.returncode == 43:
            return "wrong-answer", msg or "wrong answer (validator)"
        err_text = proc.stderr.decode("utf-8", "replace")[:500]
        raise RuntimeError(f"output validator exited with unexpected code {proc.returncode}: {err_text}")

    def judge(self, j: dict) -> None:
        jid = j["judgingid"]
        langid = j.get("compile_script") or j.get("langid")
        lang = self.languages.get(langid) or self.languages.get(j.get("langid"))
        if lang is None:
            raise RuntimeError(f"unsupported language '{langid}'")
        log.info("judging j%s: submission s%s, problem %s, %s", jid, j["submitid"], j["probid"], lang.langid)

        workdir = Path(tempfile.mkdtemp(prefix=f"j{jid}-", dir=self.config.work_dir))
        workdir.chmod(0o755)
        try:
            self._judge_in(j, lang, workdir)
        finally:
            if not self.config.keep_workdirs:
                shutil.rmtree(workdir, ignore_errors=True)

    def _judge_in(self, j: dict, lang: Language, workdir: Path) -> None:
        jid = j["judgingid"]
        host = self.config.hostname

        # 1. fetch source
        files = self.api.source_code(j["cid"], j["submitid"])
        if not files:
            raise RuntimeError("submission has no source files")
        src = base64.b64decode(files[0]["source"])
        (workdir / lang.source_name).write_bytes(src)

        # 2. compile
        if lang.compile_cmd:
            compile_out = workdir / "compile.out"
            res = self.sandbox.run(
                lang.compile_cmd,
                workdir,
                Limits(
                    cpu_seconds=self.config.compile_time_limit,
                    wall_seconds=self.config.compile_time_limit * 2,
                    memory_bytes=self.config.compile_memory_bytes,
                    fsize_bytes=256 * 1024 * 1024,
                ),
                stdout=compile_out,
                stderr=compile_out,
                drop_privileges=False,
            )
            compile_text = _read_tail(compile_out).decode("utf-8", "replace").replace(str(workdir) + "/", "")
            compile_ok = res.ok and not res.timelimit
            if res.timelimit:
                compile_text += "\nCompilation time limit exceeded."
        else:
            compile_ok = True
            compile_text = ""
        self.api.update_judging(host, jid, compile_ok, compile_text)
        if not compile_ok:
            log.info("j%s: compile error", jid)
            return

        # 3. run testcases in rank order (lazy: stop at first failure)
        testcases = sorted(j.get("testcases", {}).values(), key=lambda t: (t["rank"], t["testcaseid"]))
        memlimit_bytes = int(j["memlimit"]) * 1024
        outputlimit_bytes = int(j["outputlimit"]) * 1024
        tl = float(j["maxruntime"])
        run_cmd = resolve_run_cmd(lang, workdir)
        # allow the sandbox user to read/execute the compiled program
        for p in workdir.iterdir():
            p.chmod(0o755 if p.is_file() and p.name == "main" else 0o644)

        combined = bool(j.get("combined_run_compare"))
        compare_id = j.get("compare") or "compare"
        compare_run: Path | None = None
        if combined:
            run_exec_id = j.get("run") or compare_id
            compare_run = self.fetch_compare_executable(run_exec_id, j.get("run_md5sum") or "")
        elif compare_id != "compare":
            compare_run = self.fetch_compare_executable(compare_id, j.get("compare_md5sum") or "")
        pass_limit = max(1, int(j.get("pass_limit") or 1)) if compare_run is not None else 1
        submission_lang = str(j.get("langid") or lang.langid)
        validator_env = {"OJ_SUBMISSION_LANG": submission_lang}

        final = "correct"
        for idx, tc in enumerate(testcases, 1):
            inp, ans = self.fetch_testcase(tc)
            out = workdir / "program.out"
            err = workdir / "program.err"

            cur_input = inp
            prev_feedbackdir: Path | None = None
            result = "correct"
            diff = ""
            last_res = None
            max_cpu = 0.0
            max_wall = 0.0
            max_mem = 0
            next_pass_pending = False

            for pass_cnt in range(1, pass_limit + 1):
                next_pass_pending = False
                for f in (out, err):
                    f.unlink(missing_ok=True)
                feedbackdir = workdir / f"feedback-{idx}-p{pass_cnt}"
                if pass_cnt > 1 and prev_feedbackdir is not None and prev_feedbackdir.exists():
                    shutil.copytree(prev_feedbackdir, feedbackdir)
                    (feedbackdir / "nextpass.in").unlink(missing_ok=True)
                else:
                    feedbackdir.mkdir(parents=True, exist_ok=True)

                if combined:
                    assert compare_run is not None
                    res, val_rc, val_first, val_err = self.sandbox.run_interactive(
                        run_cmd,
                        [str(compare_run), str(cur_input), str(ans), str(feedbackdir)],
                        workdir,
                        Limits(
                            cpu_seconds=tl,
                            wall_seconds=(tl * 2 + 1) * 2,
                            memory_bytes=memlimit_bytes + lang.as_slack_bytes,
                            stack_bytes=memlimit_bytes,
                            fsize_bytes=outputlimit_bytes + 1,
                        ),
                        stderr=err,
                        interactor_timeout=max(self.config.compile_time_limit, (tl * 2 + 1) * 2 + 5),
                        interactor_env=validator_env,
                    )
                    last_res = res
                    max_cpu = max(max_cpu, res.cpu_time)
                    max_wall = max(max_wall, res.wall_time)
                    max_mem = max(max_mem, res.memory_bytes)

                    judge_msg = feedbackdir / "judgemessage.txt"
                    diff = _read_tail(judge_msg, 8192).decode("utf-8", "replace").strip() if judge_msg.exists() else ""

                    if val_first and val_rc == 43:
                        result = "wrong-answer"
                        diff = diff or "wrong answer (interactor)"
                    else:
                        classified = classify(res, memlimit_bytes, outputlimit_bytes, out, err)
                        if classified is not None:
                            result = classified
                        elif val_rc == 42:
                            result = "correct"
                        elif val_rc == 43:
                            result = "wrong-answer"
                            diff = diff or "wrong answer (interactor)"
                        else:
                            err_text = val_err.decode("utf-8", "replace")[:500]
                            raise RuntimeError(f"interactor exited with unexpected code {val_rc}: {err_text}")
                else:
                    res = self.sandbox.run(
                        run_cmd,
                        workdir,
                        Limits(
                            cpu_seconds=tl,
                            wall_seconds=tl * 2 + 1,
                            memory_bytes=memlimit_bytes + lang.as_slack_bytes,
                            stack_bytes=memlimit_bytes,
                            fsize_bytes=outputlimit_bytes + 1,
                        ),
                        stdin=cur_input,
                        stdout=out,
                        stderr=err,
                    )
                    last_res = res
                    max_cpu = max(max_cpu, res.cpu_time)
                    max_wall = max(max_wall, res.wall_time)
                    max_mem = max(max_mem, res.memory_bytes)

                    classified = classify(res, memlimit_bytes, outputlimit_bytes, out, err)
                    diff = ""
                    if classified is None:
                        if compare_run is not None:
                            if not out.exists():
                                out.write_bytes(b"")
                            result, diff = self.run_custom_compare(
                                compare_run, cur_input, ans, out, feedbackdir, env=validator_env
                            )
                        else:
                            actual = out.read_bytes() if out.exists() else b""
                            expected = ans.read_bytes()
                            if not actual.strip() and expected.strip():
                                result, diff = "no-output", "program produced no output"
                            else:
                                ok, diff = compare_output(expected, actual)
                                result = "correct" if ok else "wrong-answer"
                    else:
                        result = classified

                if result != "correct":
                    break

                nextpass_file = feedbackdir / "nextpass.in"
                if nextpass_file.exists():
                    feedbackdir.chmod(0o755)
                    nextpass_file.chmod(0o644)
                    cur_input = nextpass_file
                    prev_feedbackdir = feedbackdir
                    next_pass_pending = True
                else:
                    break

            if next_pass_pending:
                raise RuntimeError(f"output validator produced more passes than allowed ({pass_limit})")

            assert last_res is not None
            pass_note = f" passes<={pass_limit}" if pass_limit > 1 else ""
            system_msg = (
                f"exitcode={last_res.exitcode} signal={last_res.signal} cpu={max_cpu:.3f}s "
                f"wall={max_wall:.3f}s memory={max_mem // 1024}KB{pass_note}"
            )
            run = {
                "testcaseid": str(tc["testcaseid"]),
                "runresult": result,
                "runtime": f"{max_cpu:.3f}",
                "memory_kb": str(max_mem // 1024),
                "output_run": b64(_read_tail(out)),
                "output_error": b64(_read_tail(err)),
                "output_system": b64(system_msg),
                "output_diff": b64(diff),
                "output_metadata": b64(last_res.meta_text),
            }
            log.info("j%s: testcase %d/%d (tc%s) -> %s (%s)", jid, idx, len(testcases), tc["testcaseid"], result, system_msg)
            resp = self.api.add_judging_run(self.config.hostname, jid, run)
            if result != "correct":
                final = result
                break
            if isinstance(resp, dict) and resp.get("judging_valid") is False:
                log.info("j%s: judging was invalidated by the server (rejudge); aborting", jid)
                return
        log.info("j%s: finished -> %s", jid, final)
