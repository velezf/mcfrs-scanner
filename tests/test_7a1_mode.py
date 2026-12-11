"""bin/7a1-mode: the switch for whether the scanner follows 7A1 Ops 1 (tgid 4000).

7A1 is the busiest talkgroup and the one receiver follows one voice channel at a time,
so following it costs traffic on the talkgroups that are recorded for training. The
switch edits the whitelist OP25 loads. OP25 reads that file only when it starts, and
this build's http terminal does not pass a reload on (docs/BRINGUP.md, 2026-12-11), so
a running scanner is restarted to load it. All files here are temporary; systemctl is a
fake.
"""
import contextlib
import importlib.machinery
import importlib.util
import io
import pathlib
import tempfile
import unittest

REPO = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = REPO / "bin" / "7a1-mode"
WHITELIST = REPO / "config" / "mcfrs-whitelist.tsv"


def load():
    loader = importlib.machinery.SourceFileLoader("mode_7a1", str(SCRIPT))
    spec = importlib.util.spec_from_loader("mode_7a1", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def followed(text):
    """The tgids OP25 would load: its reader keeps lines whose first field is an integer."""
    out = []
    for line in text.splitlines():
        try:
            out.append(int(line.split("\t", 1)[0]))
        except ValueError:
            pass
    return out


class Systemctl:
    """Stands in for systemctl: records the calls and answers as a scanner in `active` would.
    `restart_rc` is what a restart returns; `after` is the state a restart leaves behind."""

    def __init__(self, active="active", restart_rc=0, after="active"):
        self.active, self.restart_rc, self.after, self.calls = active, restart_rc, after, []

    def __call__(self, *args):
        self.calls.append(args)
        if args[0] == "is-active":
            return (0 if self.active == "active" else 3), self.active
        if args[0] == "restart":
            if self.restart_rc == 0:
                self.active = self.after
            return self.restart_rc, ""
        raise AssertionError("unexpected systemctl call: %r" % (args,))

    def restarts(self):
        return [c for c in self.calls if c[0] == "restart"]


class SwitchText(unittest.TestCase):
    def setUp(self):
        self.m = load()
        self.text = WHITELIST.read_text()

    def test_the_repo_whitelist_follows_7a1(self):
        self.assertEqual(self.m.state(self.text), "on")

    def test_off_drops_only_7a1_from_what_op25_loads(self):
        off = self.m.switch(self.text, "off")
        before = followed(self.text)
        self.assertEqual(followed(off), [t for t in before if t != 4000])
        self.assertEqual(self.m.state(off), "off")

    def test_on_after_off_gives_back_the_file_byte_for_byte(self):
        self.assertEqual(self.m.switch(self.m.switch(self.text, "off"), "on"), self.text)

    def test_switching_to_the_state_already_set_changes_nothing(self):
        off = self.m.switch(self.text, "off")
        self.assertEqual(self.m.switch(off, "off"), off)
        self.assertEqual(self.m.switch(self.text, "on"), self.text)

    def test_a_longer_tgid_that_starts_with_4000_is_not_touched(self):
        text = "40001\n4000\n4005\n"
        self.assertEqual(followed(self.m.switch(text, "off")), [40001, 4005])

    def test_a_whitelist_with_no_7a1_line_at_all_is_an_error_not_a_guess(self):
        with self.assertRaises(ValueError):
            self.m.state("4005\n4010\n")
        with self.assertRaises(ValueError):
            self.m.switch("4005\n4010\n", "off")


class Command(unittest.TestCase):
    def setUp(self):
        self.m = load()
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = pathlib.Path(self.dir.name) / "mcfrs-whitelist.tsv"
        self.path.write_text(WHITELIST.read_text())
        self.path.chmod(0o644)

    def run_mode(self, *args, systemctl=None):
        systemctl = systemctl if systemctl is not None else Systemctl()
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = self.m.main([*args, "--whitelist", str(self.path)], systemctl=systemctl)
        return rc, out.getvalue(), err.getvalue(), systemctl

    def test_off_rewrites_the_whitelist_and_restarts_the_running_scanner(self):
        rc, out, _, systemctl = self.run_mode("off")
        self.assertEqual(rc, 0)
        self.assertNotIn(4000, followed(self.path.read_text()))
        self.assertEqual(systemctl.restarts(), [("restart", "mcfrs-scanner.service")])
        self.assertIn("off", out)
        self.assertIn("restarted", out)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o644)

    def test_on_brings_7a1_back(self):
        self.run_mode("off")
        rc, _, _, systemctl = self.run_mode("on")
        self.assertEqual(rc, 0)
        self.assertEqual(self.path.read_text(), WHITELIST.read_text())
        self.assertEqual(len(systemctl.restarts()), 1)

    def test_show_is_the_default_and_changes_and_restarts_nothing(self):
        before = self.path.read_text()
        for args in ((), ("show",)):
            rc, out, _, systemctl = self.run_mode(*args)
            self.assertEqual((rc, systemctl.restarts(), self.path.read_text()), (0, [], before))
            self.assertIn("on", out)

    def test_asking_for_the_state_already_set_does_not_interrupt_the_scanner(self):
        rc, out, _, systemctl = self.run_mode("on")
        self.assertEqual((rc, systemctl.restarts()), (0, []))
        self.assertIn("already", out)

    def test_with_the_scanner_not_running_the_file_changes_and_nothing_is_started(self):
        # Starting the scanner would take the dongle from the I-Gate: that is sdr-mode's job.
        rc, out, _, systemctl = self.run_mode("off", systemctl=Systemctl(active="inactive"))
        self.assertEqual((rc, systemctl.restarts()), (0, []))
        self.assertNotIn(4000, followed(self.path.read_text()))
        self.assertIn("next start", out)

    def test_no_restart_changes_only_the_file(self):
        # For the install, which rewrites a file the running scanner has already loaded.
        rc, _, _, systemctl = self.run_mode("off", "--no-restart")
        self.assertEqual((rc, systemctl.calls), (0, []))
        self.assertNotIn(4000, followed(self.path.read_text()))

    def test_a_restart_that_fails_is_a_failure_that_shows(self):
        rc, _, err, _ = self.run_mode("off", systemctl=Systemctl(restart_rc=1))
        self.assertEqual(rc, 1)
        self.assertIn("restart", err)

    def test_a_scanner_that_does_not_come_back_after_the_restart_is_a_failure_that_shows(self):
        rc, _, err, _ = self.run_mode("off", systemctl=Systemctl(after="failed"))
        self.assertEqual(rc, 1)
        self.assertIn("failed", err)

    def test_without_write_access_it_fails_and_names_sudo(self):
        self.path.chmod(0o444)
        pathlib.Path(self.dir.name).chmod(0o555)
        self.addCleanup(pathlib.Path(self.dir.name).chmod, 0o755)
        rc, _, err, systemctl = self.run_mode("off")
        self.assertEqual((rc, systemctl.restarts()), (1, []))
        self.assertIn("sudo", err)
        self.assertIn(4000, followed(self.path.read_text()))

    def test_an_unknown_word_is_a_usage_error(self):
        with self.assertRaises(SystemExit) as stop, contextlib.redirect_stderr(io.StringIO()):
            self.m.main(["maybe", "--whitelist", str(self.path)])
        self.assertEqual(stop.exception.code, 2)


class Install(unittest.TestCase):
    def setUp(self):
        self.script = (REPO / "bin" / "install-on-box.sh").read_text()

    def test_the_switch_is_installed_next_to_sdr_mode(self):
        line = next(l for l in self.script.splitlines() if "/usr/local/bin/" in l and l.startswith("install "))
        self.assertIn("bin/7a1-mode", line)

    def test_an_install_does_not_quietly_turn_7a1_back_on(self):
        # The install copies the repo's whitelist over the box's; the state set on the box
        # is read before that copy and put back after it.
        lines = self.script.splitlines()
        read = next(i for i, l in enumerate(lines) if "7a1-mode" in l and "show" in l)
        copy = next(i for i, l in enumerate(lines) if l.startswith("install ") and "mcfrs-whitelist.tsv" in l)
        back = next(i for i, l in enumerate(lines) if "7a1-mode" in l and "off" in l and "show" not in l)
        self.assertIn("--no-restart", lines[back])
        self.assertLess(read, copy)
        self.assertLess(copy, back)


if __name__ == "__main__":
    unittest.main()
