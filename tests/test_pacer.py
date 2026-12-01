"""Pacer core for bin/op25-pcm-pace — the thing that keeps Icecast fed between calls.

Why it exists (docs/AUDIO.md): Icecast disconnects a source after its socket
timeout when no bytes arrive, and OP25 only emits PCM during a call. The pacer
turns bursty UDP PCM into a continuous 8 kHz s16le stream: real audio when
buffered, digital silence otherwise, bounded latency.
"""
import contextlib
import importlib.machinery
import importlib.util
import io
import pathlib
import socket
import unittest

HERE = pathlib.Path(__file__).resolve().parent
SCRIPT = HERE.parent / "bin" / "op25-pcm-pace"


def load():
    loader = importlib.machinery.SourceFileLoader("op25_pcm_pace", str(SCRIPT))
    spec = importlib.util.spec_from_loader("op25_pcm_pace", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


FRAME = 320  # 20 ms of 8 kHz s16le mono


class PacerTests(unittest.TestCase):
    def setUp(self):
        self.m = load()
        self.p = self.m.Pacer(frame_bytes=FRAME, max_buffer_bytes=4 * FRAME)

    def test_silence_when_nothing_buffered(self):
        self.assertEqual(self.p.next_frame(), b"\x00" * FRAME)

    def test_passes_audio_through_in_order(self):
        a, b = bytes(range(160)) * 2, bytes(range(160, 0, -1)) * 2
        self.p.feed(a)
        self.p.feed(b)
        self.assertEqual(self.p.next_frame(), a)
        self.assertEqual(self.p.next_frame(), b)
        self.assertEqual(self.p.next_frame(), b"\x00" * FRAME)

    def test_partial_frame_is_padded_with_silence(self):
        self.p.feed(b"\x01" * 100)
        self.assertEqual(self.p.next_frame(), b"\x01" * 100 + b"\x00" * 220)

    def test_two_byte_control_packets_are_dropped(self):
        # sockaudio.py treats a 2-byte datagram as a command, not PCM
        self.p.feed(b"\x00\x01")
        self.assertEqual(self.p.next_frame(), b"\x00" * FRAME)

    def test_odd_byte_datagram_is_dropped(self):
        self.p.feed(b"\x01" * 3)
        self.assertEqual(self.p.next_frame(), b"\x00" * FRAME)

    def test_latency_is_bounded_by_dropping_oldest(self):
        for i in range(10):
            self.p.feed(bytes([i]) * FRAME)
        # only the newest max_buffer_bytes (4 frames) survive
        self.assertEqual(self.p.next_frame(), bytes([6]) * FRAME)
        self.assertEqual(self.p.buffered, 3 * FRAME)


class ArgTests(unittest.TestCase):
    def test_defaults_match_op25(self):
        m = load()
        a = m.parse_args([])
        self.assertEqual((a.port, a.rate, a.frame_ms), (23456, 8000, 20))

    def test_no_tee_by_default(self):
        self.assertIsNone(load().parse_args([]).tee)

    def test_tee_is_host_and_port(self):
        a = load().parse_args(["--tee", "127.0.0.1:23470"])
        self.assertEqual(a.tee, ("127.0.0.1", 23470))

    def test_bad_tee_spec_is_rejected_with_usage_hint(self):
        m = load()
        for spec in ("nonsense", "127.0.0.1:", "127.0.0.1:notaport", "127.0.0.1:70000"):
            err = io.StringIO()
            with self.subTest(spec=spec), contextlib.redirect_stderr(err):
                with self.assertRaises(SystemExit):
                    m.parse_args(["--tee", spec])
                self.assertIn("HOST:PORT", err.getvalue())


class TeeTests(unittest.TestCase):
    """--tee: a second, unchanged copy of every OP25 datagram for mcfrs-calltap
    (docs/adr/0004-per-call-audio-tap.md, decision 1). The recorder needs the
    2-byte DRAIN/DROP flags that the pacer itself discards."""

    def setUp(self):
        self.m = load()
        self.rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.rx.bind(("127.0.0.1", 0))
        self.rx.settimeout(1.0)
        self.addCleanup(self.rx.close)
        self.tee = self.m.Tee(self.rx.getsockname())
        self.addCleanup(self.tee.close)

    def test_frames_and_flags_are_forwarded_unchanged_in_order(self):
        pacer = self.m.Pacer(frame_bytes=FRAME, max_buffer_bytes=4 * FRAME)
        sent = [bytes(range(160)) * 2, b"\x00\x00", b"\x01\x00", b"\x01" * 3]
        for d in sent:
            self.m.handle_datagram(d, pacer, self.tee)
        self.assertEqual([self.rx.recv(65536) for _ in sent], sent)

    def test_pacing_is_identical_with_and_without_tee(self):
        with_tee = self.m.Pacer(frame_bytes=FRAME, max_buffer_bytes=4 * FRAME)
        without = self.m.Pacer(frame_bytes=FRAME, max_buffer_bytes=4 * FRAME)
        for d in (b"\x05" * FRAME, b"\x00\x00", b"\x06" * 100, b"\x01" * 3):
            self.m.handle_datagram(d, with_tee, self.tee)
            self.m.handle_datagram(d, without, None)
        self.assertEqual([with_tee.next_frame() for _ in range(3)],
                         [without.next_frame() for _ in range(3)])

    def test_tee_failure_never_stops_the_icecast_path(self):
        class Broken:
            def sendto(self, _data, _addr):
                raise OSError("network is unreachable")

            def close(self):
                pass

        tee = self.m.Tee(("127.0.0.1", 9), sock=Broken())
        pacer = self.m.Pacer(frame_bytes=FRAME, max_buffer_bytes=4 * FRAME)
        self.m.handle_datagram(b"\x07" * FRAME, pacer, tee)
        self.m.handle_datagram(b"\x08" * FRAME, pacer, tee)
        self.assertEqual(pacer.next_frame(), b"\x07" * FRAME)
        self.assertEqual(tee.errors, 2)


if __name__ == "__main__":
    unittest.main()
