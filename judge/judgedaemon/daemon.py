"""Judge daemon: polls the server for work and judges submissions."""

from __future__ import annotations

import base64
import hashlib
import logging
import shutil
import tempfile
import time
import traceback
from dataclasses import dataclass
from pathlib import Path

from .api import APIError, JudgeAPI, b64
from .languages import Language, build_languages, resolve_run_cmd
from .sandbox import Limits, Sandbox, classify, compare_output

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

        final = "correct"
        for idx, tc in enumerate(testcases, 1):
            inp, ans = self.fetch_testcase(tc)
            out = workdir / "program.out"
            err = workdir / "program.err"
            for f in (out, err):
                f.unlink(missing_ok=True)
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
                stdin=inp,
                stdout=out,
                stderr=err,
            )
            result = classify(res, memlimit_bytes, outputlimit_bytes, out, err)
            diff = ""
            if result is None:
                actual = out.read_bytes() if out.exists() else b""
                expected = ans.read_bytes()
                if not actual.strip() and expected.strip():
                    result, diff = "no-output", "program produced no output"
                else:
                    ok, diff = compare_output(expected, actual)
                    result = "correct" if ok else "wrong-answer"

            system_msg = (
                f"exitcode={res.exitcode} signal={res.signal} cpu={res.cpu_time:.3f}s "
                f"wall={res.wall_time:.3f}s memory={res.memory_bytes // 1024}KB"
            )
            run = {
                "testcaseid": str(tc["testcaseid"]),
                "runresult": result,
                "runtime": f"{res.cpu_time:.3f}",
                "output_run": b64(_read_tail(out)),
                "output_error": b64(_read_tail(err)),
                "output_system": b64(system_msg),
                "output_diff": b64(diff),
                "output_metadata": b64(res.meta_text),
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
