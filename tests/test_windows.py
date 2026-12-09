import contextlib, io, os, subprocess, sys, tempfile, time, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "factory"))
import agent
import common
import factory
import platform_guard
import shell
import stages

FACTORY_PY = str(Path(platform_guard.__file__).with_name("factory.py"))


class Gate(unittest.TestCase):
    def test_windows_needs_the_user_to_accept_no_safety_box(self):
        msg = platform_guard.stop_message(True, False)
        for part in ("WITHOUT its safety box", "windows_no_safety_box", "WSL2", "SSH keys"):
            self.assertIn(part, msg)
        self.assertIsNone(platform_guard.stop_message(True, True))
        self.assertIsNone(platform_guard.stop_message(False, False))  # Linux and Mac are not asked

    def test_refuses_to_run_on_windows_until_accepted(self):
        for command in ("run", "init", "report", "suggestions"):
            for value in (False, "false", "yes", 1):  # only a real true counts
                with self.windows(value, command), self.assertRaises(SystemExit) as e:
                    factory.main()
                self.assertIn("WITHOUT its safety box", str(e.exception))
                self.assertIn("do not change that setting", str(e.exception))

    def test_when_accepted_it_warns_and_goes_ahead(self):
        ran, err = [], io.StringIO()
        saved = factory.cmd_run
        factory.cmd_run = lambda a: ran.append(1)
        try:
            with self.windows(True, "run"), contextlib.redirect_stderr(err):
                parser_f = factory.main  # the parser binds cmd_run at build time, so build it after the swap
                parser_f()
        finally:
            factory.cmd_run = saved
        self.assertEqual(ran, [1])
        self.assertIn("WARNING: running without the safety box", err.getvalue())

    def windows(self, value, command):
        test = self

        class Ctx:
            def __enter__(self):
                self.saved = common.is_windows, common.CFG, sys.argv
                common.is_windows = lambda: True
                common.CFG = dict(common.CFG, windows_no_safety_box=value)
                factory.CFG = common.CFG
                sys.argv = ["factory", command]

            def __exit__(self, *exc):
                common.is_windows, common.CFG, sys.argv = self.saved
                factory.CFG = common.CFG
        return Ctx()


class WithoutTheBox(unittest.TestCase):
    def setUp(self):
        self.saved = common.is_windows

    def tearDown(self):
        common.is_windows = self.saved

    def test_agents_are_unsandboxed_on_windows_with_a_speed_bump_and_unchanged_elsewhere(self):
        common.is_windows = lambda: False
        s = agent.builder_settings("/wt", None)
        self.assertTrue(s["sandbox"]["enabled"])
        self.assertNotIn("Bash(gh *)", s["permissions"]["deny"])
        common.is_windows = lambda: True
        s = agent.builder_settings("/wt", None)
        self.assertEqual(s["sandbox"], {"enabled": False})
        self.assertIn("Bash(git push*)", s["permissions"]["deny"])
        self.assertIn("Read(~/.ssh/**)", s["permissions"]["deny"])
        r = agent.reviewer_settings("/wt", None)
        self.assertEqual(r["sandbox"], {"enabled": False})  # no crash without a sandbox
        self.assertIn("Bash(git push*)", r["permissions"]["deny"])  # screen reviewers keep the speed bump
        self.assertIn("Edit(./**)", r["permissions"]["deny"])
        for rule in ("Read(~/.netrc)", "Write(~/.git-credentials)", "Edit(~/.ssh/**)"):  # single files and folders, all three tools
            self.assertIn(rule, s["permissions"]["deny"])

    def test_missing_git_bash_stops_with_a_clear_message_instead_of_picking_the_wsl_one(self):
        common.is_windows = lambda: True
        saved = common.shutil.which, dict(os.environ)
        common.shutil.which = lambda name: None
        for k in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
            os.environ.pop(k, None)
        try:
            with self.assertRaises(SystemExit) as e:
                common.bash()
        finally:
            common.shutil.which = saved[0]
            os.environ.update(saved[1])
        self.assertIn("Git for Windows", str(e.exception))

    def test_settings_written_by_notepad_with_a_byte_order_mark_still_load(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / ".factory").mkdir()
            (Path(d) / ".factory" / "config.json").write_bytes(b'\xef\xbb\xbf{"main_branch": "dev"}')
            saved = common.HERE
            try:
                common.HERE = Path(d) / ".factory"
                self.assertEqual(common.load_config()["main_branch"], "dev")
            finally:
                common.HERE = saved

    def test_pid_check_is_a_plain_look(self):
        self.assertTrue(common.pid_alive(os.getpid()))
        p = subprocess.Popen([sys.executable, "-c", "pass"])
        p.wait()
        self.assertFalse(common.pid_alive(p.pid))


@unittest.skipUnless(sys.platform == "win32", "the real thing only on Windows")
class RealWindows(unittest.TestCase):
    def test_text_with_a_tick_survives_the_trip_through_a_program_we_start(self):
        # pull request text has characters Windows' legacy encoding cannot hold; this broke a real job's last step
        code = ("import sys; sys.path.insert(0, sys.argv[1]); import shell; "
                "print(shell.sh([sys.executable, '-c', 'import sys; print(sys.stdin.read())'], input='\\u2705 done').strip())")
        r = subprocess.run([sys.executable, "-X", "utf8", "-c", code, str(Path(FACTORY_PY).parent)],
                           capture_output=True, text=True, encoding="utf-8", env=dict(os.environ, PYTHONUTF8="1"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("done", r.stdout)

    def test_the_factory_itself_starts_and_exits_cleanly_through_its_utf8_restart(self):
        r = subprocess.run([sys.executable, FACTORY_PY, "decide", "x", "accepted"], capture_output=True, text=True)
        self.assertNotIn("UnicodeEncodeError", r.stderr)
        self.assertNotIn("Traceback (most recent call last):\n  File \"<frozen", r.stderr)

    def test_a_timeout_stops_the_programs_the_script_started_too(self):
        start = time.time()
        with self.assertRaises(subprocess.TimeoutExpired):  # the child keeps the output open; the old code waited for it
            shell.run_with_timeout([common.bash(), "-c", "python -c 'import time; time.sleep(60)'; sleep 60"], timeout=3,
                                   capture_output=True, text=True)
        self.assertLess(time.time() - start, 30)

    def test_leftover_programs_started_from_a_folder_are_stopped(self):
        with tempfile.TemporaryDirectory() as d:
            p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", d])
            time.sleep(1)
            stages.stop_leftovers(d)
            self.assertIsNotNone(p.wait(timeout=30))

    def test_the_pid_check_sees_live_and_gone_processes(self):
        self.assertTrue(common.pid_alive(os.getpid()))
        p = subprocess.Popen([sys.executable, "-c", "pass"])
        p.wait()
        self.assertFalse(common.pid_alive(p.pid))

    def test_bash_is_gits_not_the_wsl_launcher(self):
        self.assertIn("Git", common.bash())
        out = subprocess.run([common.bash(), "-c", "echo hi"], capture_output=True, text=True).stdout
        self.assertEqual(out.strip(), "hi")


if __name__ == "__main__":
    unittest.main()
