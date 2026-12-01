"""bin/mcfrs-audio, the glue from OP25's UDP audio to the pacer and ffmpeg (docs/AUDIO.md).

The script runs with stand-in op25-pcm-pace and ffmpeg first on PATH (systemd
gives a unit the default PATH, which has /usr/local/bin), so each test sees the
arguments both were started with, without OP25, ffmpeg or Icecast.
"""
import pathlib
import subprocess
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
SCRIPT = HERE.parent / "bin" / "mcfrs-audio"

# Records its arguments one per line; ffmpeg's stand-in also drains the pipe.
STUB = """#!/bin/sh
printf '%s\\n' "$@" > "$STUB_DIR/{name}.args"
{drain}
"""


class AudioScriptTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = pathlib.Path(tmp.name)
        for name, drain in (("op25-pcm-pace", ""), ("ffmpeg", "cat > /dev/null")):
            stub = self.dir / name
            stub.write_text(STUB.format(name=name, drain=drain))
            stub.chmod(0o755)

    def run_script(self, **env):
        base = {"PATH": "%s:/usr/bin:/bin" % self.dir, "STUB_DIR": str(self.dir)}
        base.update(env)
        return subprocess.run(["/bin/sh", str(SCRIPT)], env=base, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=10)

    def args(self, name):
        path = self.dir / (name + ".args")
        return path.read_text().splitlines() if path.exists() else None

    def test_pacer_reads_the_op25_audio_port(self):
        r = self.run_script(ICECAST_PW="pw", OP25_AUDIO_PORT="23456")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.args("op25-pcm-pace"), ["--port", "23456"])

    def test_ffmpeg_sends_to_icecast_with_the_password_port_and_mount(self):
        r = self.run_script(ICECAST_PW="pw", ICECAST_PORT="8100", ICECAST_MOUNT="mcfrs.mp3")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("icecast://source:pw@127.0.0.1:8100/mcfrs.mp3", self.args("ffmpeg") or [])

    def test_pacer_tees_to_the_recorder_port_when_set(self):
        # docs/adr/0004-per-call-audio-tap.md decision 1: mcfrs-calltap listens on loopback
        r = self.run_script(ICECAST_PW="pw", OP25_AUDIO_PORT="23456", CALLTAP_PORT="23470")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.args("op25-pcm-pace"), ["--port", "23456", "--tee", "127.0.0.1:23470"])

    def test_empty_recorder_port_means_no_tee(self):
        # an audio.env from before ADR 0004 has no CALLTAP_PORT; empty must behave the same
        r = self.run_script(ICECAST_PW="pw", OP25_AUDIO_PORT="23456", CALLTAP_PORT="")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.args("op25-pcm-pace"), ["--port", "23456"])

    def test_missing_icecast_password_stops_before_starting_anything(self):
        r = self.run_script()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("ICECAST_PW", r.stderr)
        self.assertIsNone(self.args("op25-pcm-pace"))
        self.assertIsNone(self.args("ffmpeg"))


if __name__ == "__main__":
    unittest.main()
