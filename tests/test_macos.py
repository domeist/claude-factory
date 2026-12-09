"""The macOS box. The proof tests run only on a Mac (GitHub's macOS machine); the rest run everywhere."""
import os, socket, subprocess, sys, tempfile, time, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "factory"))
import factory
import macsandbox
import stages

MAC = sys.platform == "darwin"
PY = [sys.executable, "-c"]


class Rules(unittest.TestCase):
    @unittest.skipIf(sys.platform == "win32", "Unix paths and programs; Windows has its own tests")
    def test_profile_lists_every_protection(self):
        p = macsandbox.profile("/wt", "/scratch", ["/home/u/.ssh"], ["/proj/.env.local"], ["/wt/.factory"], True)
        for rule in ("(deny network*)", "(deny file-write*)", f'(deny file-read* file-link (subpath {macsandbox._q("/home/u/.ssh")}))',
                     f'(deny file-read* file-link (literal {macsandbox._q("/proj/.env.local")}))', '(deny file-write* (subpath "/wt/.factory"))',
                     "(deny process-info* (target others))"):
            self.assertIn(rule, p)

    def test_profile_blocks_keychain_launchers_and_symlinked_protected_files(self):
        with tempfile.TemporaryDirectory() as d:
            real, link = os.path.join(d, "real"), os.path.join(d, "CLAUDE.md")
            Path(real).write_text("x")
            os.symlink(real, link)
            p = macsandbox.profile(d, d, [], [], [link])
            self.assertIn(f"(subpath {macsandbox._lit(os.path.realpath(real))})", p)
            self.assertIn(f"(subpath {macsandbox._lit(os.path.join(os.path.realpath(d), 'CLAUDE.md'))})", p)
        p = macsandbox.profile("/wt", "/s")
        for part in ("/usr/bin/security", "/bin/launchctl", "com.apple.securityd", "(deny mach-register)"):
            self.assertIn(part, p)

    def test_refuses_to_run_on_a_mac_that_cannot_match_linux(self):
        saved, argv = macsandbox.problems, sys.argv
        macsandbox.problems = lambda: ["the network could not be cut off from checks."]
        sys.argv = ["factory", "run"]
        try:
            with self.assertRaises(SystemExit) as e:
                factory.main()
        finally:
            macsandbox.problems, sys.argv = saved, argv
        self.assertIn("cannot give jobs the same protections", str(e.exception))
        self.assertIn("network could not be cut off", str(e.exception))

    @unittest.skipIf(sys.platform == "win32", "Unix paths and programs; Windows has its own tests")
    def test_leftover_processes_in_a_folder_are_stopped(self):
        with tempfile.TemporaryDirectory() as d:
            p = subprocess.Popen(["sleep", "60"], cwd=d)
            try:
                time.sleep(0.5)
                stages.stop_leftovers(d)
                self.assertIsNotNone(p.wait(timeout=10))
            finally:
                p.kill()


@unittest.skipUnless(MAC, "needs macOS")
class Box(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = os.path.realpath(self.tmp.name)
        self.wt, self.outside, self.secret = (os.path.join(root, n) for n in ("copy", "outside", "secret"))
        for d in (self.wt, self.outside, self.secret):
            os.mkdir(d)
        self.key = os.path.join(self.secret, "key")
        Path(self.key).write_text("hunter2")

    def tearDown(self):
        self.tmp.cleanup()

    def box(self, code, **kw):
        return macsandbox.run(PY + [code], self.wt, [self.secret], [], timeout=60, **kw)

    def test_works_normally_inside(self):
        r = self.box(f"open({os.path.join(self.wt, 'ok')!r}, 'w').write('x'); print('fine')")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "fine"), r.stdout)

    def test_no_network(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0)); s.listen(1)
            code = f"import socket; socket.create_connection(('127.0.0.1', {s.getsockname()[1]}), 3)"
            self.assertEqual(subprocess.run(PY + [code]).returncode, 0)  # reachable without the box
            self.assertNotEqual(self.box(code).returncode, 0)

    def test_writes_only_inside_the_job_copy(self):
        target = os.path.join(self.outside, "x")
        self.assertNotEqual(self.box(f"open({target!r}, 'w').write('x')").returncode, 0)
        self.assertFalse(os.path.exists(target))
        home_file = os.path.expanduser("~/factory-probe-should-not-exist")
        self.assertNotEqual(self.box(f"open({home_file!r}, 'w').write('x')").returncode, 0)
        self.assertFalse(os.path.exists(home_file))

    def test_secret_files_cannot_be_read(self):
        self.assertEqual(Path(self.key).read_text(), "hunter2")
        r = self.box(f"print(open({self.key!r}).read())")
        self.assertNotEqual(r.returncode, 0)
        self.assertNotIn("hunter2", r.stdout)

    def test_secret_single_file_cannot_be_read(self):
        r = macsandbox.run(PY + [f"open({self.key!r}).read()"], self.wt, [], [self.key], timeout=60)
        self.assertNotEqual(r.returncode, 0)

    def test_protected_files_are_read_only_for_early_checks(self):
        f = os.path.join(self.wt, "checks.sh")
        Path(f).write_text("x")
        r = macsandbox.run(PY + [f"open({f!r}, 'w').write('y')"], self.wt, [], [], protected=[f], timeout=60)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(Path(f).read_text(), "x")

    def test_early_checks_cannot_see_or_signal_other_processes(self):
        marker = "probe-" + os.urandom(6).hex()
        other = subprocess.Popen(["sleep", "30"], env=dict(os.environ, PROBE=marker))
        try:
            ps = f"import subprocess; print(subprocess.run(['/bin/ps','-E','-p','{other.pid}'], capture_output=True, text=True).stdout)"
            self.assertIn(marker, subprocess.run(PY + [ps], capture_output=True, text=True).stdout)  # visible without the box
            self.assertNotIn(marker, self.box(ps, hide_processes=True).stdout)
            self.assertNotEqual(self.box(f"import os; os.kill({other.pid}, 0)", hide_processes=True).returncode, 0)
        finally:
            other.kill()

    def test_a_leftover_background_process_does_not_hold_the_checks_up(self):
        start = time.time()
        r = self.box("import subprocess; subprocess.Popen(['sleep', '60']); print('done')")
        self.assertLess(time.time() - start, 20)
        self.assertIn("done", r.stdout)

    def test_cannot_read_saved_logins_or_start_programs_outside_the_box(self):
        for prog, args in (("/usr/bin/security", ["list-keychains"]), ("/bin/launchctl", ["list"]), ("/usr/bin/osascript", ["-e", "1"])):
            if os.path.exists(prog):
                code = f"import subprocess,sys; sys.exit(subprocess.run([{prog!r}, *{args!r}], capture_output=True).returncode)"
                self.assertNotEqual(self.box(code).returncode, 0, prog)

    def test_secrets_cannot_be_reached_by_hard_link_letter_case_or_the_other_system_path(self):
        link = os.path.join(self.wt, "linked")
        self.assertNotEqual(self.box(f"import os; os.link({self.key!r}, {link!r}); open({link!r}).read()").returncode, 0)
        self.assertNotEqual(self.box(f"open({self.key.swapcase()!r}).read()").returncode, 0)
        self.assertNotEqual(self.box(f"open({'/System/Volumes/Data' + self.key!r}).read()").returncode, 0)

    def test_localhost_is_blocked_unlike_linux(self):  # documented difference; tools must not need a local server
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0)); s.listen(1)
            self.assertNotEqual(self.box(f"import socket; socket.create_connection(('127.0.0.1', {s.getsockname()[1]}), 3)").returncode, 0)

    def test_the_factory_would_accept_this_machine(self):
        self.assertEqual(macsandbox.problems(), [])


if __name__ == "__main__":
    unittest.main()
