"""Resumable jobs for managed agent runs (agent_delegate.py / delegate_lifecycle.py).

Uses developer/fake_session_cli.py, which emulates how codex, claude and agy report and resume a
session, so the whole start -> turn -> resume -> close path runs without any real model.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import agent_delegate  # noqa: E402
import delegate_lifecycle as lifecycle  # noqa: E402

FAKE = HERE / "fake_session_cli.py"
SCRIPT = HERE.parent / "agent_delegate.py"
TARGETS = ("codex", "claude", "antigravity")
IDLE = agent_delegate.JOB_IDLE_MAX_AGE_DAYS


def ns(**overrides):
    base = dict(target="claude", prompt="do it", cwd="/tmp/work", timeout=900, sandbox="read-only",
                json=False, model="haiku", reasoning_effort="medium", isolated=True, stream_progress=True,
                allowed_tools=["Read"], available_tools=None, permission_mode=None)
    base.update(overrides)
    return argparse.Namespace(**base)


class BuildCommandJobsTest(unittest.TestCase):
    def test_first_turn_of_a_job_persists_the_session_but_stays_isolated(self):
        codex = lifecycle.build_command(ns(target="codex", keep_session=True), "/bin/codex")
        self.assertNotIn("--ephemeral", codex)
        self.assertIn("--ignore-user-config", codex)
        self.assertIn("--ignore-rules", codex)
        claude = lifecycle.build_command(ns(target="claude", keep_session=True), "/bin/claude")
        self.assertNotIn("--no-session-persistence", claude)
        self.assertIn("--safe-mode", claude)
        self.assertIn("--strict-mcp-config", claude)

    def test_one_shot_keeps_the_old_non_persistent_flags(self):
        self.assertIn("--ephemeral", lifecycle.build_command(ns(target="codex"), "/bin/codex"))
        self.assertIn("--no-session-persistence", lifecycle.build_command(ns(target="claude"), "/bin/claude"))

    def test_codex_resume_command_has_no_unsupported_flags(self):
        cmd = lifecycle.build_command(
            ns(target="codex", resume_session="sess-1", keep_session=True, sandbox="workspace-write"), "/bin/codex")
        self.assertEqual(cmd[:3], ["/bin/codex", "exec", "resume"])
        self.assertNotIn("-s", cmd)
        self.assertNotIn("-C", cmd)
        self.assertNotIn("--ephemeral", cmd)
        self.assertIn('sandbox_mode="workspace-write"', cmd)
        self.assertEqual(cmd[-3:], ["--", "sess-1", "do it"])

    def test_claude_resume_uses_resume_flag_and_keeps_persistence_on(self):
        cmd = lifecycle.build_command(ns(target="claude", resume_session="sess-2", keep_session=True), "/bin/claude")
        self.assertEqual(cmd[cmd.index("--resume") + 1], "sess-2")
        self.assertNotIn("--no-session-persistence", cmd)
        self.assertEqual(cmd[-2:], ["--", "do it"])

    def test_antigravity_resume_uses_conversation_and_no_new_project(self):
        cmd = lifecycle.build_command(ns(target="antigravity", resume_session="sess-3", keep_session=True), "/bin/agy")
        self.assertEqual(cmd[cmd.index("--conversation") + 1], "sess-3")
        self.assertNotIn("--new-project", cmd)
        first = lifecycle.build_command(ns(target="antigravity", keep_session=True), "/bin/agy")
        self.assertIn("--new-project", first)

    def test_only_a_real_string_id_switches_to_resume(self):
        for bad in (None, "", mock.Mock(), 0):
            cmd = lifecycle.build_command(ns(target="claude", resume_session=bad), "/bin/claude")
            self.assertNotIn("--resume", cmd, bad)


class ExtractSessionIdTest(unittest.TestCase):
    def test_each_target_reports_its_id_in_its_own_event(self):
        cases = {
            "codex": [{"type": "thread.started", "thread_id": "T1"}, {"type": "turn.started"}],
            "claude": [{"type": "system", "subtype": "init", "session_id": "S1"}, {"type": "result", "session_id": "S1"}],
            "antigravity": [{"event": "init", "conversation_id": "C1"}, {"event": "step_update"}],
        }
        want = {"codex": "T1", "claude": "S1", "antigravity": "C1"}
        for target, events in cases.items():
            text = "\n".join(json.dumps(e) for e in events)
            self.assertEqual(lifecycle.extract_session_id(text, target), want[target], target)

    def test_missing_or_garbage_output_gives_none(self):
        for target in TARGETS:
            self.assertIsNone(lifecycle.extract_session_id("", target))
            self.assertIsNone(lifecycle.extract_session_id("not json\n{broken", target))
        # an agy failure reports an empty conversation id: not a usable session
        self.assertIsNone(lifecycle.extract_session_id(json.dumps({"event": "init", "conversation_id": ""}), "antigravity"))
        # another target's event shape must not be mistaken for this one
        self.assertIsNone(lifecycle.extract_session_id(json.dumps({"event": "init", "conversation_id": "C"}), "claude"))


class JobLifecycleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.runs = Path(self.tmp) / "runs"
        self.store = Path(self.tmp) / "sessions"
        self.work = Path(self.tmp) / "work"
        self.work.mkdir()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.counter = 0

    def delegate(self, target, prompt, *flags, **env_extra):
        self.counter += 1
        run_id = f"jobrun{self.counter:04d}x"
        env = {**os.environ, "ENDMEMEX_AGENT_RUNS_DIR": str(self.runs), "FAKE_TARGET": target,
               "FAKE_SESSION_DIR": str(self.store), **env_extra}
        cmd = [sys.executable, str(SCRIPT), target, prompt, "--binary", str(FAKE), "--isolated",
               "--stream-progress", "--cwd", str(self.work), "--timeout", "60", "--run-id", run_id,
               "--result-format", "json", *flags]
        done = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=120)
        try:
            payload = json.loads(done.stdout.strip().splitlines()[-1])
        except (IndexError, json.JSONDecodeError):
            payload = {}
        return done.returncode, payload, done

    def job(self, job_id):
        return json.loads((self.runs / job_id / "job.json").read_text(encoding="utf-8"))

    def argv_of(self, session_id, turn):
        return json.loads((self.store / f"{session_id}.argv.{turn}.json").read_text(encoding="utf-8"))

    def test_first_turn_opens_a_job_and_records_the_session(self):
        for target in TARGETS:
            with self.subTest(target=target):
                code, result, _ = self.delegate(target, f"first {target}", "--keep-session", "--role", "reviewer")
                self.assertEqual(code, 0, result)
                job = self.job(result["job_id"])
                self.assertEqual(result["job_id"], result["run_id"])
                self.assertEqual(result["turn"], 1)
                self.assertTrue(result["session_id"])
                self.assertEqual(job["status"], "open")
                self.assertEqual(job["session_id"], result["session_id"])
                self.assertEqual(job["turns"], [result["run_id"]])
                self.assertIsNone(job["active_run"])
                argv = self.argv_of(result["session_id"], 1)
                self.assertNotIn("--ephemeral", argv)
                self.assertNotIn("--no-session-persistence", argv)

    def test_resume_continues_the_same_session_and_inherits_the_job_settings(self):
        for target in TARGETS:
            with self.subTest(target=target):
                _, first, _ = self.delegate(target, "remember apple", "--keep-session", "--role", "reviewer",
                                            "--reasoning-effort", "high")
                code, second, _ = self.delegate(target, "what did I say", "--resume-from", first["run_id"])
                self.assertEqual(code, 0, second)
                self.assertEqual(second["session_id"], first["session_id"])
                self.assertEqual((second["job_id"], second["turn"]), (first["run_id"], 2))
                self.assertEqual(self.job(first["run_id"])["turns"], [first["run_id"], second["run_id"]])
                self.assertIsNone(self.job(first["run_id"])["active_run"])
                # defaults of THIS call (role worker, medium effort) must not override the job's
                request = json.loads((self.runs / second["run_id"] / "request.json").read_text(encoding="utf-8"))
                self.assertEqual((request["role"], request["reasoning_effort"]), ("reviewer", "high"))
                self.assertEqual(request["cwd"], str(self.work))
                answer = (self.runs / second["run_id"] / "stdout.attempt-1.log").read_text(encoding="utf-8")
                self.assertIn("turn=2", answer)             # the CLI continued its own session...
                self.assertIn("remember apple", answer)     # ...and still remembers what turn 1 said
                argv = self.argv_of(first["session_id"], 2)
                if target == "codex":
                    self.assertEqual(argv[1:3], ["exec", "resume"])
                    self.assertIn('sandbox_mode="read-only"', argv)
                elif target == "claude":
                    self.assertEqual(argv[argv.index("--resume") + 1], first["session_id"])
                else:
                    self.assertEqual(argv[argv.index("--conversation") + 1], first["session_id"])
                    self.assertNotIn("--new-project", argv)

    def test_a_resumed_turn_can_itself_be_resumed(self):
        _, first, _ = self.delegate("claude", "one", "--keep-session")
        _, second, _ = self.delegate("claude", "two", "--resume-from", first["run_id"])
        code, third, _ = self.delegate("claude", "three", "--resume-from", second["run_id"])  # any run of the job works
        self.assertEqual(code, 0, third)
        self.assertEqual((third["job_id"], third["turn"]), (first["run_id"], 3))

    def test_one_shot_runs_are_not_resumable(self):
        code, result, _ = self.delegate("codex", "just once")
        self.assertEqual(code, 0)
        self.assertIsNone(result["job_id"])
        self.assertIn("--ephemeral", self.argv_of(result["session_id"], 1))
        code, rejected, _ = self.delegate("codex", "again", "--resume-from", result["run_id"])
        self.assertEqual(code, 2)
        self.assertIn("not part of a resumable job", rejected["error"])

    def test_resume_rejects_unknown_run_wrong_target_and_missing_session(self):
        code, rejected, _ = self.delegate("claude", "x", "--resume-from", "doesnotexist01")
        self.assertEqual(code, 2)
        self.assertIn("not found", rejected["error"])
        _, first, _ = self.delegate("claude", "one", "--keep-session")
        code, rejected, _ = self.delegate("codex", "x", "--resume-from", first["run_id"])
        self.assertEqual(code, 2)
        self.assertIn("must use the same target", rejected["error"])
        # first turn that never reported a session id
        code, failed, _ = self.delegate("claude", "boom", "--keep-session", FAKE_FAIL_BEFORE_INIT="1")
        self.assertNotEqual(code, 0)
        code, rejected, _ = self.delegate("claude", "again", "--resume-from", failed["run_id"])
        self.assertEqual(code, 2)
        self.assertIn("no session id", rejected["error"])

    def test_close_blocks_resume_and_is_idempotent(self):
        _, first, _ = self.delegate("claude", "one", "--keep-session")
        env = {**os.environ, "ENDMEMEX_AGENT_RUNS_DIR": str(self.runs)}
        closed = subprocess.run([sys.executable, str(SCRIPT), "close", first["run_id"]], env=env,
                                capture_output=True, text=True)
        self.assertEqual(closed.returncode, 0, closed.stdout)
        self.assertEqual(json.loads(closed.stdout)["status"], "closed")
        again = subprocess.run([sys.executable, str(SCRIPT), "close", first["run_id"]], env=env,
                               capture_output=True, text=True)
        self.assertEqual(again.returncode, 0)
        self.assertIn("already closed", json.loads(again.stdout)["message"])
        code, rejected, _ = self.delegate("claude", "more", "--resume-from", first["run_id"])
        self.assertEqual(code, 2)
        self.assertIn("is closed", rejected["error"])

    def test_close_unknown_run_is_a_clear_error(self):
        env = {**os.environ, "ENDMEMEX_AGENT_RUNS_DIR": str(self.runs)}
        done = subprocess.run([sys.executable, str(SCRIPT), "close", "neverexisted01"], env=env,
                              capture_output=True, text=True)
        self.assertEqual(done.returncode, 3)
        self.assertIn("endeavor_agent_jobs", json.loads(done.stdout)["error"])

    def test_jobs_lists_open_jobs_and_hides_closed_ones(self):
        _, a, _ = self.delegate("claude", "topic alpha", "--keep-session")
        _, b, _ = self.delegate("codex", "topic beta", "--keep-session")
        env = {**os.environ, "ENDMEMEX_AGENT_RUNS_DIR": str(self.runs)}
        subprocess.run([sys.executable, str(SCRIPT), "close", a["run_id"]], env=env, capture_output=True, text=True)
        out = subprocess.run([sys.executable, str(SCRIPT), "jobs"], env=env, capture_output=True, text=True)
        rows = json.loads(out.stdout)["jobs"]
        self.assertEqual([r["job_id"] for r in rows], [b["run_id"]])
        self.assertEqual((rows[0]["target"], rows[0]["turns"], rows[0]["last_run_status"]), ("codex", 1, "completed"))
        self.assertEqual(rows[0]["title"], "topic beta")
        out = subprocess.run([sys.executable, str(SCRIPT), "jobs", "--all"], env=env, capture_output=True, text=True)
        self.assertEqual({r["job_id"] for r in json.loads(out.stdout)["jobs"]}, {a["run_id"], b["run_id"]})

    def test_status_tells_how_to_continue_while_the_job_is_open(self):
        _, first, _ = self.delegate("claude", "one", "--keep-session")
        env = {**os.environ, "ENDMEMEX_AGENT_RUNS_DIR": str(self.runs)}
        status = json.loads(subprocess.run([sys.executable, str(SCRIPT), "status", first["run_id"], "--json"],
                                           env=env, capture_output=True, text=True).stdout)
        self.assertEqual(status["job_status"], "open")
        self.assertIn(f"resume_run_id={first['run_id']}", status["resume_hint"])
        subprocess.run([sys.executable, str(SCRIPT), "close", first["run_id"]], env=env, capture_output=True, text=True)
        status = json.loads(subprocess.run([sys.executable, str(SCRIPT), "status", first["run_id"], "--json"],
                                           env=env, capture_output=True, text=True).stdout)
        self.assertEqual(status["job_status"], "closed")
        self.assertNotIn("resume_hint", status)

    def test_background_start_reports_the_job_and_can_be_resumed_after_waiting(self):
        env = {**os.environ, "ENDMEMEX_AGENT_RUNS_DIR": str(self.runs), "FAKE_TARGET": "claude",
               "FAKE_SESSION_DIR": str(self.store)}
        base = [sys.executable, str(SCRIPT)]
        started = subprocess.run([*base, "claude", "bg one", "--binary", str(FAKE), "--isolated", "--stream-progress",
                                  "--background", "--keep-session", "--cwd", str(self.work), "--timeout", "60",
                                  "--run-id", "bgrun0001x"], env=env, capture_output=True, text=True)
        payload = json.loads(started.stdout)
        self.assertEqual((payload["job_id"], payload["turn"], payload["resumable"]), ("bgrun0001x", 1, True))
        self.assertIn("resume_run_id=bgrun0001x", payload["resume_hint"])
        waited = subprocess.run([*base, "wait", "bgrun0001x", "--timeout", "60", "--json"], env=env,
                                capture_output=True, text=True)
        self.assertEqual(json.loads(waited.stdout)["status"], "completed")
        resumed = subprocess.run([*base, "claude", "bg two", "--binary", str(FAKE), "--isolated", "--stream-progress",
                                  "--background", "--resume-from", "bgrun0001x", "--timeout", "60",
                                  "--run-id", "bgrun0002x"], env=env, capture_output=True, text=True)
        self.assertEqual(json.loads(resumed.stdout)["turn"], 2, resumed.stdout)
        subprocess.run([*base, "wait", "bgrun0002x", "--timeout", "60", "--json"], env=env, capture_output=True, text=True)
        self.assertEqual(len(self.job("bgrun0001x")["turns"]), 2)


class JobGuardsTest(unittest.TestCase):
    """Direct unit tests of the turn slot and pruning (no child process)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.runs = Path(self.tmp.name)
        self.enterContext(mock.patch.object(agent_delegate, "RUNS_DIR", self.runs))

    def make_run(self, run_id, status, job_id=None, age_days=0):
        directory = self.runs / run_id
        directory.mkdir()
        state = {"run_id": run_id, "status": status}
        if job_id:
            state["job_id"] = job_id
        (directory / "state.json").write_text(json.dumps(state), encoding="utf-8")
        if age_days:
            old = time.time() - age_days * 86_400
            os.utime(directory / "state.json", (old, old))
        return directory

    def make_job(self, job_id, status="open", session="S", active=None, idle_days=None):
        directory = self.make_run(job_id, "completed", job_id=job_id, age_days=30)
        job = {"job_id": job_id, "status": status, "session_id": session, "turns": [job_id], "active_run": active,
               "target": "claude"}
        if idle_days is not None:
            job["updated_at"] = datetime.fromtimestamp(time.time() - idle_days * 86_400).astimezone().isoformat(
                timespec="seconds")
        (directory / "job.json").write_text(json.dumps(job), encoding="utf-8")

    def test_a_job_runs_one_turn_at_a_time(self):
        self.make_run("busyrun0001", "running")
        self.make_job("jobguard0001", active="busyrun0001")
        with self.assertRaisesRegex(agent_delegate.JobError, "still has a turn running"):
            agent_delegate.claim_turn("jobguard0001", "newturn0001")
        (self.runs / "busyrun0001" / "state.json").write_text(json.dumps({"status": "completed"}), encoding="utf-8")
        job, turn = agent_delegate.claim_turn("jobguard0001", "newturn0001")
        self.assertEqual((job["active_run"], turn), ("newturn0001", 2))

    def test_a_turn_whose_directory_vanished_does_not_block_the_job(self):
        self.make_job("jobguard0002", active="ghostrun0001")
        job, turn = agent_delegate.claim_turn("jobguard0002", "newturn0002")
        self.assertEqual(turn, 2)

    def test_close_refuses_while_a_turn_runs_then_succeeds(self):
        self.make_run("busyrun0002", "running")
        self.make_job("jobguard0003", active="busyrun0002")
        with mock.patch("builtins.print") as printed:
            self.assertEqual(agent_delegate.close_main("jobguard0003"), 2)
        self.assertIn("still running", printed.call_args.args[0])
        (self.runs / "busyrun0002" / "state.json").write_text(json.dumps({"status": "failed"}), encoding="utf-8")
        with mock.patch("builtins.print"):
            self.assertEqual(agent_delegate.close_main("jobguard0003"), 0)
        self.assertEqual(agent_delegate.read_job("jobguard0003")["status"], "closed")

    def test_prune_keeps_the_runs_of_an_open_job_and_removes_closed_ones(self):
        self.make_job("jobkeep00001", status="open")
        self.make_job("jobdrop00001", status="closed")
        self.make_run("plainold0001", "completed", age_days=30)
        removed = agent_delegate.prune_old_runs()
        self.assertTrue((self.runs / "jobkeep00001").exists())
        self.assertFalse((self.runs / "jobdrop00001").exists())
        self.assertFalse((self.runs / "plainold0001").exists())
        self.assertEqual(removed, 2)


    def test_an_open_job_idle_past_the_limit_is_closed_automatically(self):
        self.make_job("jobidle00001", idle_days=IDLE + 1)
        self.make_job("jobfresh0001", idle_days=IDLE * 0.9)
        self.make_job("jobnoclock01")                      # no readable updated_at: never auto-closed
        self.assertEqual(agent_delegate.close_idle_jobs(), 1)
        idle = agent_delegate.read_job("jobidle00001")
        self.assertEqual((idle["status"], idle["closed_reason"]), ("closed", "idle_timeout"))
        self.assertTrue(idle["closed_at"])
        self.assertEqual(agent_delegate.read_job("jobfresh0001")["status"], "open")
        self.assertEqual(agent_delegate.read_job("jobnoclock01")["status"], "open")

    def test_a_job_with_a_running_turn_is_not_auto_closed(self):
        self.make_run("busyrun0003", "running")
        self.make_job("jobidle00002", idle_days=IDLE * 2, active="busyrun0003")
        self.assertEqual(agent_delegate.close_idle_jobs(), 0)
        self.assertEqual(agent_delegate.read_job("jobidle00002")["status"], "open")

    def test_auto_close_runs_on_the_prune_path_and_keeps_the_runs_for_14_more_days(self):
        self.make_job("jobidle00003", idle_days=IDLE + 15)
        agent_delegate.prune_old_runs()                    # what every run start calls
        self.assertEqual(agent_delegate.read_job("jobidle00003")["closed_reason"], "idle_timeout")
        self.assertTrue((self.runs / "jobidle00003").exists(), "reason must stay visible for a while")
        agent_delegate.prune_old_runs(now=time.time() + 15 * 86_400)
        self.assertFalse((self.runs / "jobidle00003").exists())

    def test_idle_limit_wording_is_singular_for_one_day(self):
        self.assertEqual(agent_delegate.idle_days_text(1), "1 day")
        self.assertEqual(agent_delegate.idle_days_text(30), "30 days")
        self.assertEqual(agent_delegate.idle_days_text(0.5), "0.5 days")

    def test_resuming_a_closed_job_says_why(self):
        self.make_job("jobidle00004", idle_days=IDLE + 10)
        agent_delegate.close_idle_jobs()
        with self.assertRaisesRegex(agent_delegate.JobError, f"closed automatically after being idle for {agent_delegate.idle_days_text()}"):
            agent_delegate.claim_turn("jobidle00004", "newturn0009")
        self.make_job("jobdrop00009", status="closed")      # closed by hand: no automatic-close wording
        with self.assertRaisesRegex(agent_delegate.JobError, "job jobdrop00009 is closed;"):
            agent_delegate.claim_turn("jobdrop00009", "newturn0010")

    def test_jobs_listing_reports_idle_days_and_close_reason(self):
        self.make_job("jobidle00005", idle_days=IDLE * 0.25)
        self.make_job("jobidle00006", idle_days=IDLE + 20)
        agent_delegate.close_idle_jobs()
        rows = {r["job_id"]: r for r in agent_delegate.list_jobs(include_closed=True)}
        self.assertAlmostEqual(rows["jobidle00005"]["idle_days"], IDLE * 0.25, delta=0.1)
        self.assertEqual(rows["jobidle00006"]["closed_reason"], "idle_timeout")
        self.assertEqual([r["job_id"] for r in agent_delegate.list_jobs()], ["jobidle00005"])


if __name__ == "__main__":
    unittest.main()
