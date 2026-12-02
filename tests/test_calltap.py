"""Recorder core for bin/mcfrs-calltap: one WAV and one JSON per dispatch transmission.

Spec: docs/adr/0004-per-call-audio-tap.md, decisions 2-4. OP25 sends 8 kHz s16le
mono PCM datagrams (320 bytes = 20 ms on the P25 path); a 2-byte datagram is a flag,
0 = DRAIN (end of a transmission), 1 = DROP. There is no start marker and no DRAIN
on a retune. Labels come from the OP25 terminal's `update` reply, which lags the
audio by up to a poll. All audio here is synthetic bytes; radio IDs are made up.
"""
import argparse
import collections
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import pathlib
import queue
import re
import struct
import tempfile
import time
import unittest
import unittest.mock
import wave

HERE = pathlib.Path(__file__).resolve().parent
REPO = HERE.parent
SCRIPT = REPO / "bin" / "mcfrs-calltap"


def load():
    loader = importlib.machinery.SourceFileLoader("mcfrs_calltap", str(SCRIPT))
    spec = importlib.util.spec_from_loader("mcfrs_calltap", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


T0 = 1796040000.0                  # 2026-11-30T12:00:00Z
TGS = {4000, 4005, 4010, 4015}     # the shape of config/mcfrs-calltap.tsv (checked below)
OPS1, DISP, EMRC = 4000, 4005, 4385
UNIT_A, UNIT_B = 2501234, 2501235  # synthetic radio IDs
VOICE_F, VOICE_F2, CC_F = 853237500, 854012500, 851412500   # synthetic frequencies, Hz
DRAIN = struct.pack("<h", 0)
DROP = struct.pack("<h", 1)
FRAME_SAMPLES = 160                # 20 ms at 8 kHz


def frame(i=1):
    """20 ms of synthetic, never-silent PCM; i makes frames distinguishable."""
    return struct.pack("<160h", *[(((i * 37 + k) % 200) - 100) or 1 for k in range(FRAME_SAMPLES)])


def pcm(first, n):
    return b"".join(frame(first + i) for i in range(n))


def op25(tgid=0, tag="", srcaddr=0, encrypted=0, freq=None):
    """Shape of one OP25 terminal `update` reply, in OP25's order: rx.py process_qmsg
    'update' appends trunk_update, then change_freq, then rx_update (read on the box,
    gr310 @ 5b58335, 2026-11-30)."""
    if freq is None:
        freq = VOICE_F if tgid else CC_F
    return [
        {"json_type": "trunk_update", "srcaddr": srcaddr, "grpaddr": tgid, "encrypted": encrypted, "nac": 2274},
        {"json_type": "change_freq", "tgid": tgid or None, "tag": tag, "freq": freq, "tdma": 0},
        {"json_type": "rx_update", "error": None, "fine_tune": 0, "files": []},
    ]


def talk(seg, start, n, first=1, step=0.02):
    """Feed n frames from `start`, one every `step` s. Returns (finished, time of last frame)."""
    out, t = [], start
    for i in range(n):
        t = start + i * step
        out += seg.feed(frame(first + i), t)
    return out, t


# ------------------------------------------------------------- segmenter ----

class SegmenterTests(unittest.TestCase):
    def setUp(self):
        self.m = load()
        self.s = self.m.Segmenter(TGS, timeout_s=1.0, min_s=0.4, seed_s=1.0)

    def assertNoDrops(self):
        self.assertEqual(sum(self.s.dropped.values()), 0, dict(self.s.dropped))

    def test_frames_then_drain_make_one_labelled_segment(self):
        out, t = talk(self.s, T0, 25)                     # label not known yet
        out += self.s.observe(op25(DISP, "MCFR 7A2 Disp", UNIT_A), t + 0.01)
        more, t = talk(self.s, t + 0.02, 25, first=26)
        done = self.s.feed(DRAIN, t + 0.02)
        self.assertEqual(out + more, [])
        self.assertEqual(len(done), 1)
        seg = done[0]
        self.assertEqual((seg.tgid, seg.tag, seg.srcaddr, seg.srcaddrs), (DISP, "MCFR 7A2 Disp", UNIT_A, [UNIT_A]))
        self.assertEqual(seg.pcm, pcm(1, 50))
        self.assertEqual((seg.start, seg.samples, seg.end_reason, seg.label_conflict), (T0, 50 * FRAME_SAMPLES, "drain", []))
        self.assertNoDrops()

    def test_repeated_drains_close_only_one_segment(self):
        # Phase II sends DRAIN on call end, MAC_END_PTT, MAC_IDLE and MAC_HANGTIME
        self.s.observe(op25(DISP, "MCFR 7A2 Disp", UNIT_A), T0)
        _, t = talk(self.s, T0 + 0.1, 25)
        done = []
        for k in range(4):
            done += self.s.feed(DRAIN, t + 0.02 + 0.01 * k)
        self.assertEqual([x.srcaddr for x in done], [UNIT_A])
        self.assertNoDrops()
        self.s.observe(op25(DISP, "MCFR 7A2 Disp", UNIT_B), t + 1.0)   # the reply, same talkgroup
        _, t = talk(self.s, t + 1.1, 25, first=100)
        self.assertEqual([x.srcaddr for x in self.s.feed(DRAIN, t + 0.02)], [UNIT_B])

    def test_lost_drain_closes_on_timeout(self):
        self.s.observe(op25(DISP, "MCFR 7A2 Disp", UNIT_A), T0)
        _, t = talk(self.s, T0 + 0.1, 25)
        self.assertEqual(self.s.tick(t + 0.99), [])
        done = self.s.tick(t + 1.0)
        self.assertEqual([(x.tgid, x.end_reason, x.samples) for x in done], [(DISP, "timeout", 25 * FRAME_SAMPLES)])
        self.assertEqual(self.s.tick(t + 5.0), [])

    def test_lost_drain_splits_two_transmissions_even_without_a_tick(self):
        self.s.observe(op25(DISP, "MCFR 7A2 Disp", UNIT_A), T0)
        _, t = talk(self.s, T0 + 0.1, 25)
        done = self.s.observe(op25(DISP, "MCFR 7A2 Disp", UNIT_B), t + 1.4)   # next speaker tuned
        self.assertEqual([(x.srcaddrs, x.end_reason) for x in done], [([UNIT_A], "timeout")])
        more, t2 = talk(self.s, t + 1.5, 25, first=100)
        self.assertEqual(more, [])
        done = self.s.feed(DRAIN, t2 + 0.02)
        self.assertEqual([(x.srcaddrs, x.start, x.pcm) for x in done], [([UNIT_B], t + 1.5, pcm(100, 25))])

    def test_a_frame_after_a_long_gap_starts_a_new_segment_without_a_tick(self):
        self.s.observe(op25(DISP, "MCFR 7A2 Disp", UNIT_A), T0)
        _, t = talk(self.s, T0 + 0.1, 25)
        done, _ = talk(self.s, t + 3.0, 25, first=100)
        self.assertEqual([(x.end_reason, x.pcm) for x in done], [("timeout", pcm(1, 25))])

    def test_drop_flag_closes_the_segment(self):
        self.s.observe(op25(DISP, "MCFR 7A2 Disp", UNIT_A), T0)
        _, t = talk(self.s, T0 + 0.1, 25)
        done = self.s.feed(DROP, t + 0.02)
        self.assertEqual([(x.tgid, x.end_reason, x.samples) for x in done], [(DISP, "drop", 25 * FRAME_SAMPLES)])

    def test_talkgroup_change_without_drain_cuts_the_segment(self):
        # OP25 sends no DRAIN when it preempts to another talkgroup
        self.s.observe(op25(OPS1, "MCFR 7A1 Ops 1", UNIT_A), T0)
        _, t = talk(self.s, T0 + 0.1, 25)
        self.assertEqual(self.s.observe(op25(OPS1, "MCFR 7A1 Ops 1", UNIT_A), t + 0.01), [])
        _, t = talk(self.s, t + 0.02, 10, first=26)
        cut = self.s.observe(op25(DISP, "MCFR 7A2 Disp", UNIT_B), t + 0.01)
        self.assertEqual([(x.tgid, x.end_reason, x.srcaddrs, x.pcm) for x in cut],
                         [(OPS1, "retune", [UNIT_A], pcm(1, 35))])
        more, t2 = talk(self.s, t + 0.02, 25, first=200)
        done = self.s.feed(DRAIN, t2 + 0.02)
        self.assertEqual(more, [])
        self.assertEqual([(x.tgid, x.tag, x.srcaddr, x.start, x.pcm, x.end_reason) for x in done],
                         [(DISP, "MCFR 7A2 Disp", UNIT_B, t + 0.02, pcm(200, 25), "drain")])

    def test_a_new_grant_on_another_frequency_cuts_the_segment(self):
        self.s.observe(op25(DISP, "MCFR 7A2 Disp", UNIT_A, freq=VOICE_F), T0)
        _, t = talk(self.s, T0 + 0.1, 25)
        self.s.observe(op25(DISP, "MCFR 7A2 Disp", UNIT_A, freq=VOICE_F), t + 0.01)
        cut = self.s.observe(op25(DISP, "MCFR 7A2 Disp", UNIT_B, freq=VOICE_F2), t + 0.3)
        self.assertEqual([(x.end_reason, x.srcaddrs) for x in cut], [("retune", [UNIT_A])])

    def test_null_talkgroup_and_zero_radio_after_end_ptt_do_not_relabel_or_close(self):
        self.s.observe(op25(DISP, "MCFR 7A2 Disp", UNIT_A), T0)
        _, t = talk(self.s, T0 + 0.1, 25)
        self.s.observe(op25(DISP, "MCFR 7A2 Disp", UNIT_A), t + 0.01)
        self.assertEqual(self.s.observe(op25(), t + 0.015), [])    # terminal already cleared; audio still arriving
        more, t = talk(self.s, t + 0.02, 10, first=26)
        done = self.s.feed(DRAIN, t + 0.02)
        self.assertEqual(more, [])
        self.assertEqual([(x.tgid, x.tag, x.srcaddr, x.srcaddrs, x.samples) for x in done],
                         [(DISP, "MCFR 7A2 Disp", UNIT_A, [UNIT_A], 35 * FRAME_SAMPLES)])

    def test_empty_reply_is_no_news(self):
        # the terminal answers [] when nothing changed within 0.2 s; that is not "idle"
        self.s.observe(op25(DISP, "MCFR 7A2 Disp", UNIT_A), T0)
        self.s.observe([], T0 + 0.25)
        _, t = talk(self.s, T0 + 0.3, 25)
        for k in range(5):
            self.assertEqual(self.s.observe([], t + 0.01 * k), [])
        self.assertEqual([x.tgid for x in self.s.feed(DRAIN, t + 0.1)], [DISP])

    def test_label_seen_just_before_the_first_frame_labels_the_segment(self):
        # OP25 sets tgid when it tunes, usually before the first audio frame
        self.s.observe(op25(DISP, "MCFR 7A2 Disp", UNIT_A), T0)
        _, t = talk(self.s, T0 + 0.3, 25)
        done = self.s.feed(DRAIN, t + 0.02)
        self.assertEqual([(x.tgid, x.tag, x.srcaddr, x.start) for x in done], [(DISP, "MCFR 7A2 Disp", UNIT_A, T0 + 0.3)])

    def test_label_seen_long_before_the_audio_is_not_used(self):
        self.s.observe(op25(DISP, "MCFR 7A2 Disp", UNIT_A), T0)
        _, t = talk(self.s, T0 + 5.0, 25)
        self.assertEqual(self.s.feed(DRAIN, t + 0.02), [])
        self.assertEqual(dict(self.s.dropped), {"unlabelled": 1})

    def test_null_talkgroup_between_transmissions_is_not_carried_into_the_next(self):
        self.s.observe(op25(DISP, "MCFR 7A2 Disp", UNIT_A), T0)
        self.s.observe(op25(), T0 + 0.25)                 # back on the control channel
        _, t = talk(self.s, T0 + 0.5, 25)
        self.assertEqual(self.s.feed(DRAIN, t + 0.02), [])
        self.assertEqual(dict(self.s.dropped), {"unlabelled": 1})

    def test_a_stale_pre_audio_label_is_corrected_not_cut(self):
        # After a DRAIN the lagging terminal can still show the previous talkgroup
        # when the next transmission's audio starts.
        self.s.observe(op25(OPS1, "MCFR 7A1 Ops 1", UNIT_A), T0)
        _, t = talk(self.s, T0 + 0.1, 25)
        self.s.observe(op25(OPS1, "MCFR 7A1 Ops 1", UNIT_A), t)
        first = self.s.feed(DRAIN, t + 0.02)
        self.s.observe(op25(OPS1, "MCFR 7A1 Ops 1", UNIT_A), t + 0.05)   # lagging view
        out, t2 = talk(self.s, t + 0.3, 25, first=100)
        out += self.s.observe(op25(DISP, "MCFR 7A2 Disp", UNIT_B), t2 + 0.01)
        more, t3 = talk(self.s, t2 + 0.02, 10, first=125)
        done = self.s.feed(DRAIN, t3 + 0.02)
        self.assertEqual([x.tgid for x in first], [OPS1])
        self.assertEqual(out + more, [])
        self.assertEqual([(x.tgid, x.tag, x.srcaddr, x.srcaddrs, x.label_conflict, x.start, x.pcm) for x in done],
                         [(DISP, "MCFR 7A2 Disp", UNIT_B, [UNIT_B], [OPS1], t + 0.3, pcm(100, 35))])

    def test_radio_ids_seen_partway_are_all_kept_and_the_first_is_primary(self):
        _, t = talk(self.s, T0, 10)
        self.s.observe(op25(DISP, "MCFR 7A2 Disp", 0), t + 0.01)          # radio ID not decoded yet
        _, t = talk(self.s, t + 0.02, 10, first=11)
        self.s.observe(op25(DISP, "MCFR 7A2 Disp", UNIT_A), t + 0.01)
        _, t = talk(self.s, t + 0.02, 10, first=21)
        self.s.observe(op25(DISP, "MCFR 7A2 Disp", UNIT_B), t + 0.01)
        self.s.observe(op25(DISP, "MCFR 7A2 Disp", UNIT_A), t + 0.015)
        done = self.s.feed(DRAIN, t + 0.02)
        self.assertEqual([(x.srcaddr, x.srcaddrs) for x in done], [(UNIT_A, [UNIT_A, UNIT_B])])

    def test_radio_id_heard_during_the_audio_beats_one_seen_only_before_it(self):
        # a quick reply on the same talkgroup: the pre-audio view may still show the previous speaker
        self.s.observe(op25(DISP, "MCFR 7A2 Disp", UNIT_A), T0)
        _, t = talk(self.s, T0 + 0.2, 25)
        self.s.observe(op25(DISP, "MCFR 7A2 Disp", UNIT_B), t + 0.01)
        done = self.s.feed(DRAIN, t + 0.02)
        self.assertEqual([(x.srcaddr, x.srcaddrs) for x in done], [(UNIT_B, [UNIT_B])])

    # --- what is not kept -------------------------------------------------

    def call(self, reply, frames, start=T0):
        """A transmission: frames, `reply` observed after the 5th, then DRAIN."""
        out, t = [], start
        for i, f in enumerate(frames):
            t = start + i * 0.02
            out += self.s.feed(f, t)
            if i == 4 and reply is not None:
                out += self.s.observe(reply, t + 0.01)
        return out + self.s.feed(DRAIN, t + 0.02)

    def frames(self, n, first=1):
        return [frame(first + i) for i in range(n)]

    def test_unlabelled_segment_is_dropped_and_counted(self):
        self.assertEqual(self.call(None, self.frames(25)), [])
        self.assertEqual(dict(self.s.dropped), {"unlabelled": 1})

    def test_encrypted_segment_is_dropped_and_counted(self):
        self.assertEqual(self.call(op25(DISP, "MCFR 7A2 Disp", UNIT_A, encrypted=1), self.frames(25)), [])
        self.assertEqual(dict(self.s.dropped), {"encrypted": 1})

    def test_unlisted_talkgroup_is_dropped_and_counted(self):
        self.assertEqual(self.call(op25(EMRC, "MCFR 7H1 EMRC", UNIT_A), self.frames(25)), [])
        self.assertEqual(dict(self.s.dropped), {"unlisted": 1})

    def test_segment_shorter_than_the_minimum_is_dropped(self):
        self.assertEqual(self.call(op25(DISP, "MCFR 7A2 Disp", UNIT_A), self.frames(19)), [])   # 0.38 s
        self.assertEqual(dict(self.s.dropped), {"short": 1})
        kept = self.call(op25(DISP, "MCFR 7A2 Disp", UNIT_A), self.frames(20, first=50))        # 0.40 s
        self.assertEqual([x.samples for x in kept], [20 * FRAME_SAMPLES])

    def test_all_zero_segment_is_dropped_but_one_real_sample_keeps_it(self):
        silence = [bytes(2 * FRAME_SAMPLES)] * 25          # every frame failed error correction
        self.assertEqual(self.call(op25(DISP, "MCFR 7A2 Disp", UNIT_A), silence), [])
        self.assertEqual(dict(self.s.dropped), {"silent": 1})
        nearly = silence[:24] + [bytes(2 * FRAME_SAMPLES - 2) + struct.pack("<h", 3)]
        self.assertEqual(len(self.call(op25(DISP, "MCFR 7A2 Disp", UNIT_A), nearly)), 1)

    def test_short_is_checked_first_so_a_fragment_counts_as_short_whatever_its_label(self):
        # Step 4 (ADR 0004): 0.08 s fragments with no label were counted as unlabelled,
        # so the counts did not separate fragments from lost transmissions.
        for name, reply in (("no label", None),
                            ("encrypted", op25(DISP, "MCFR 7A2 Disp", UNIT_A, encrypted=1)),
                            ("unlisted", op25(EMRC, "MCFR 7H1 EMRC", UNIT_A))):
            with self.subTest(name):
                self.s = self.m.Segmenter(TGS, timeout_s=1.0, min_s=0.4, seed_s=1.0)
                self.assertEqual(self.call(reply, self.frames(19)), [])                   # 0.38 s
                self.assertEqual(dict(self.s.dropped), {"short": 1})

    def test_an_unlabelled_segment_of_the_minimum_length_is_still_unlabelled(self):
        self.assertEqual(self.call(None, self.frames(20)), [])                            # 0.40 s
        self.assertEqual(dict(self.s.dropped), {"unlabelled": 1})

    def taken(self):
        """The drop records the segmenter hands the I/O loop (none if it hands none over)."""
        return list(getattr(self.s, "take_drops", lambda: [])())

    def test_every_drop_is_recorded_with_reason_length_talkgroup_and_end_reason(self):
        _, t = talk(self.s, T0, 4)                         # step 4's fragment: 4 frames, no label, no DRAIN
        self.s.tick(t + 1.0)
        start = t + 2.0
        for reply, frames in ((op25(EMRC, "MCFR 7H1 EMRC", UNIT_A), self.frames(25)),
                              (op25(DISP, "MCFR 7A2 Disp", UNIT_A, encrypted=1), self.frames(25)),
                              (None, self.frames(25)),
                              (op25(DISP, "MCFR 7A2 Disp", UNIT_A), [bytes(2 * FRAME_SAMPLES)] * 25),
                              (op25(DISP, "MCFR 7A2 Disp", UNIT_A), self.frames(19)),
                              (op25(DISP, "MCFR 7A2 Disp", UNIT_A), self.frames(25))):   # the last one is kept
            self.call(reply, frames, start=start)
            start += 2.0
        drops = self.taken()
        self.assertEqual([(d.reason, round(d.duration_s, 3), d.tgid, d.end_reason) for d in drops], [
            ("short", 0.08, None, "timeout"),
            ("unlisted", 0.5, EMRC, "drain"),
            ("encrypted", 0.5, DISP, "drain"),
            ("unlabelled", 0.5, None, "drain"),
            ("silent", 0.5, DISP, "drain"),
            ("short", 0.38, DISP, "drain")])
        for d in drops:
            self.assertNotIn(UNIT_A, tuple(d))             # never a radio ID
        self.assertEqual(sum(self.s.dropped.values()), len(drops))   # the counts still add up
        self.assertEqual(self.taken(), [])                 # taking empties the list

    def test_duration_comes_from_samples_not_arrival_times(self):
        # Phase II frames arrive in bursts: here 2 s of audio inside 0.1 s
        self.s.observe(op25(DISP, "MCFR 7A2 Disp", UNIT_A), T0)
        for i in range(100):
            self.s.feed(frame(i), T0 + 0.1 + (i // 25) * 0.03)
        done = self.s.feed(DRAIN, T0 + 0.25)
        self.assertEqual([(x.start, x.samples) for x in done], [(T0 + 0.1, 100 * FRAME_SAMPLES)])
        seg = done[0]
        self.assertAlmostEqual(seg.duration_s, 2.0)
        self.assertAlmostEqual(seg.end, T0 + 2.1)

    def test_minimum_length_is_judged_on_samples_too(self):
        self.s.observe(op25(DISP, "MCFR 7A2 Disp", UNIT_A), T0)
        for i in range(25):                                # 0.5 s of audio arriving at one instant
            self.s.feed(frame(i), T0 + 0.1)
        self.assertEqual([x.samples for x in self.s.feed(DRAIN, T0 + 0.1)], [25 * FRAME_SAMPLES])

    # --- noise on the inputs ------------------------------------------------

    def test_flags_with_no_open_segment_are_ignored(self):
        for k, flag in enumerate([DRAIN, DROP, DRAIN]):
            self.assertEqual(self.s.feed(flag, T0 + 0.01 * k), [])
        self.assertNoDrops()
        self.s.observe(op25(DISP, "MCFR 7A2 Disp", UNIT_A), T0 + 0.1)
        _, t = talk(self.s, T0 + 0.2, 25)
        self.assertEqual([(x.pcm, x.end_reason) for x in self.s.feed(DRAIN, t + 0.02)], [(pcm(1, 25), "drain")])

    def test_only_even_datagrams_longer_than_a_flag_are_audio(self):
        self.s.observe(op25(DISP, "MCFR 7A2 Disp", UNIT_A), T0)
        self.assertEqual(self.s.feed(b"", T0 + 0.1) + self.s.feed(b"\x01\x02\x03", T0 + 0.1), [])
        _, t = talk(self.s, T0 + 0.2, 25)
        self.s.feed(b"\x05" * 321, t + 0.005)              # odd length: not whole samples
        self.s.feed(struct.pack("<h", 7), t + 0.006)       # unknown flag value: neither audio nor boundary
        self.s.feed(struct.pack("<2h", 7, 8), t + 0.01)    # any even length > 2 is audio
        done = self.s.feed(DRAIN, t + 0.02)
        self.assertEqual([(x.start, x.pcm) for x in done], [(T0 + 0.2, pcm(1, 25) + struct.pack("<2h", 7, 8))])

    def test_malformed_reply_objects_are_ignored(self):
        _, t = talk(self.s, T0, 10)
        junk = [None, "x", 3, {}, {"json_type": "change_freq", "tgid": "abc"},
                {"json_type": "trunk_update", "srcaddr": "zz", "encrypted": None}]
        self.assertEqual(self.s.observe(junk, t + 0.005), [])
        self.assertEqual(self.s.observe(None, t + 0.006), [])
        self.s.observe(op25(DISP, "MCFR 7A2 Disp", UNIT_A), t + 0.01)
        _, t = talk(self.s, t + 0.02, 15, first=11)
        self.assertEqual([(x.tgid, x.srcaddrs) for x in self.s.feed(DRAIN, t + 0.02)], [(DISP, [UNIT_A])])


# -------------------------------------------------------- talkgroup list ----

class TalkgroupListTests(unittest.TestCase):
    def setUp(self):
        self.m = load()

    def test_parses_ids_skipping_comments_blanks_and_extra_columns(self):
        lines = ["# header\n", "\n", "4005\n", "  4000  # inline comment\n", "4010\tMCFR 7A3 Ops 3\n", "   \n"]
        self.assertEqual(self.m.load_talkgroups(lines), {4000, 4005, 4010})

    def test_a_line_that_is_not_a_talkgroup_id_is_an_error(self):
        with self.assertRaises(ValueError) as cm:
            self.m.load_talkgroups(["4005\n", "7A2\n"])
        self.assertIn("line 2", str(cm.exception))

    def test_shipped_list_is_7A1_to_7A4(self):
        # Frank, 2026-11-30. The IDs are looked up in config/mcfrs.tsv, not restated here.
        with open(REPO / "config" / "mcfrs-calltap.tsv") as f:
            ids = self.m.load_talkgroups(f)
        tags = {}
        with open(REPO / "config" / "mcfrs.tsv") as f:
            for line in f:
                if line.strip() and not line.startswith("#"):
                    k, v = line.rstrip("\n").split("\t", 1)
                    tags[int(k)] = v
        self.assertEqual(sorted(tags[i].split()[1] for i in ids), ["7A1", "7A2", "7A3", "7A4"])
        self.assertEqual(len(ids), 4)


# ---------------------------------------------------------------- writer ----

def record(m, start=T0, tgid=DISP, tag="MCFR 7A2 Disp", src=UNIT_A, n=25, first=1):
    """A finished segment, made the way the recorder makes one."""
    s = m.Segmenter(TGS)
    s.observe(op25(tgid, tag, src), start - 0.1)
    out, t = talk(s, start, n, first=first)
    out += s.feed(DRAIN, t + 0.02)
    assert len(out) == 1, (out, dict(s.dropped))
    return out[0]


STEM = "20261130T120000Z_4005_2501234"


class WriterTests(unittest.TestCase):
    def setUp(self):
        self.m = load()
        self.tmp = tempfile.TemporaryDirectory()
        self.spool = pathlib.Path(self.tmp.name) / "calls"

    def tearDown(self):
        self.tmp.cleanup()

    def files(self):
        """Every file under the spool, hidden and temporary ones included."""
        found = []
        for root, _, names in os.walk(self.spool):
            found += [str(pathlib.Path(root, n).relative_to(self.spool)) for n in names]
        return sorted(found)

    def test_writes_a_wav_and_its_json_sidecar(self):
        seg = record(self.m, start=T0 + 0.25)
        wav_path, json_path = self.m.write_segment(self.spool, seg)
        self.assertEqual(self.files(), ["2026-11-30/%s.json" % STEM, "2026-11-30/%s.wav" % STEM])
        self.assertEqual((pathlib.Path(wav_path).name, pathlib.Path(json_path).name), (STEM + ".wav", STEM + ".json"))
        with wave.open(str(wav_path), "rb") as w:
            self.assertEqual((w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()),
                             (1, 2, 8000, 25 * FRAME_SAMPLES))
            self.assertEqual(w.readframes(25 * FRAME_SAMPLES), pcm(1, 25))   # exactly as OP25 sent it
        self.assertEqual(json.loads(pathlib.Path(json_path).read_text()), {
            "version": 1, "tgid": DISP, "tag": "MCFR 7A2 Disp", "srcaddr": UNIT_A, "srcaddrs": [UNIT_A],
            "start": "2026-11-30T12:00:00.250Z", "end": "2026-11-30T12:00:00.750Z", "duration_s": 0.5,
            "samples": 25 * FRAME_SAMPLES, "end_reason": "drain", "label_conflict": []})

    def test_day_folder_and_name_are_utc_whatever_the_local_zone(self):
        old = os.environ.get("TZ")
        os.environ["TZ"] = "America/New_York"
        time.tzset()
        try:
            seg = record(self.m, start=1796090400.0)    # 2026-12-01T02:00:00Z = 2026-11-30 21:00 local
            wav_path, _ = self.m.write_segment(self.spool, seg)
        finally:
            if old is None:
                del os.environ["TZ"]
            else:
                os.environ["TZ"] = old
            time.tzset()
        self.assertEqual(pathlib.Path(wav_path).parent.name, "2026-12-01")
        self.assertEqual(pathlib.Path(wav_path).name, "20261201T020000Z_4005_2501234.wav")

    def test_monotonic_start_is_mapped_to_the_wall_clock(self):
        seg = record(self.m, start=1000.0)
        wav_path, json_path = self.m.write_segment(self.spool, seg, clock_offset=T0 - 1000.0)
        self.assertEqual(pathlib.Path(wav_path).name, STEM + ".wav")
        self.assertEqual(json.loads(pathlib.Path(json_path).read_text())["start"], "2026-11-30T12:00:00.000Z")

    def test_unknown_radio_id_is_0_in_the_name_and_the_sidecar(self):
        wav_path, json_path = self.m.write_segment(self.spool, record(self.m, src=0))
        self.assertEqual(pathlib.Path(wav_path).name, "20261130T120000Z_4005_0.wav")
        meta = json.loads(pathlib.Path(json_path).read_text())
        self.assertEqual((meta["srcaddr"], meta["srcaddrs"]), (0, []))

    def test_the_json_ready_marker_appears_only_after_the_wav_is_in_place(self):
        seg = record(self.m)
        real_replace = os.replace
        seen = []

        def spy(src, dst):
            dst = pathlib.Path(dst)
            visible = sorted(p.name for p in dst.parent.iterdir() if p.suffix in (".wav", ".json"))
            seen.append((dst.name, visible))
            return real_replace(src, dst)

        with unittest.mock.patch.object(self.m.os, "replace", side_effect=spy):
            self.m.write_segment(self.spool, seg)
        self.assertEqual(seen, [(STEM + ".wav", []), (STEM + ".json", [STEM + ".wav"])])

    def test_a_failed_wav_write_leaves_no_json_and_no_partial_files(self):
        seg = record(self.m)
        with unittest.mock.patch.object(self.m.os, "fsync", side_effect=OSError(5, "Input/output error")):
            with self.assertRaises(OSError):
                self.m.write_segment(self.spool, seg)
        self.assertEqual(self.files(), [])

    def test_a_failed_json_write_removes_the_wav_too(self):
        seg = record(self.m)
        real_replace = os.replace

        def full_disk_on_json(src, dst):
            if str(dst).endswith(".json"):
                raise OSError(28, "No space left on device")
            return real_replace(src, dst)

        with unittest.mock.patch.object(self.m.os, "replace", side_effect=full_disk_on_json):
            with self.assertRaises(OSError):
                self.m.write_segment(self.spool, seg)
        self.assertEqual(self.files(), [])

    def test_two_segments_in_the_same_second_get_distinct_names(self):
        a = record(self.m, start=T0 + 0.1, n=25)
        b = record(self.m, start=T0 + 0.7, n=30, first=50)
        wav_a, json_a = self.m.write_segment(self.spool, a)
        wav_b, json_b = self.m.write_segment(self.spool, b)
        self.assertEqual(self.files(), sorted("2026-11-30/" + STEM + x for x in (".wav", ".json", "-1.wav", "-1.json")))
        self.assertEqual((pathlib.Path(wav_b).name, pathlib.Path(json_b).name), (STEM + "-1.wav", STEM + "-1.json"))
        with wave.open(str(wav_a), "rb") as w:
            self.assertEqual(w.readframes(10 ** 6), pcm(1, 25))
        with wave.open(str(wav_b), "rb") as w:
            self.assertEqual(w.readframes(10 ** 6), pcm(50, 30))
        self.assertEqual(json.loads(pathlib.Path(json_b).read_text())["start"], "2026-11-30T12:00:00.700Z")


# ------------------------------------------------------------- retention ----

class PruneTests(unittest.TestCase):
    def setUp(self):
        self.m = load()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.spool = self.root / "calls"
        self.spool.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def day(self, name):
        d = self.spool / name
        d.mkdir()
        for f in ("x.wav", "x.json"):
            (d / f).write_bytes(b"synthetic")
        return d

    def test_keeps_the_last_7_days_by_default_and_deletes_older_ones(self):
        for day in range(15, 31):
            self.day("2026-11-%02d" % day)
        removed = self.m.prune(self.spool, T0)           # 2026-11-30T12:00Z
        # 2026-11-23 still holds files younger than 7 days (after 12:00), so it stays
        self.assertEqual(sorted(p.name for p in self.spool.iterdir()), ["2026-11-%02d" % d for d in range(23, 31)])
        self.assertEqual(removed, 8)

    def test_retention_is_a_parameter(self):
        for day in (27, 28, 29, 30):
            self.day("2026-11-%02d" % day)
        self.m.prune(self.spool, T0, days=1)
        self.assertEqual(sorted(p.name for p in self.spool.iterdir()), ["2026-11-29", "2026-11-30"])

    def test_touches_nothing_but_expired_day_folders_in_the_spool(self):
        expired = self.day("2026-11-01")
        outside = self.root / "elsewhere" / "2026-11-02"
        outside.mkdir(parents=True)
        (outside / "keep.wav").write_bytes(b"x")
        os.symlink(outside, self.spool / "2026-11-02")             # a day-named link out of the spool
        (self.spool / "README").write_text("not a day")
        scratch = self.spool / "scratch"
        scratch.mkdir()
        (scratch / "old.wav").write_bytes(b"x")
        bad = self.spool / "2026-13-45"
        bad.mkdir()
        (bad / "x.wav").write_bytes(b"x")
        sibling = self.root / "2026-10-01"                         # day-named, but beside the spool
        sibling.mkdir()
        (sibling / "x.wav").write_bytes(b"x")
        ancient = T0 - 90 * 86400                                  # so an mtime-based prune would bite too
        for p in (outside / "keep.wav", self.spool / "README", scratch / "old.wav", bad / "x.wav", sibling / "x.wav"):
            os.utime(p, (ancient, ancient))
        self.m.prune(self.spool, T0)
        self.assertFalse(expired.exists())
        for p in (outside / "keep.wav", self.spool / "README", scratch / "old.wav", bad / "x.wav", sibling / "x.wav"):
            self.assertTrue(p.exists(), p)
        self.assertTrue((self.spool / "2026-11-02").is_symlink())

    def test_missing_spool_is_not_an_error(self):
        self.assertEqual(self.m.prune(self.root / "absent", T0), 0)

    def test_a_day_folder_another_pruner_removes_meanwhile_is_not_an_error(self):
        # The recorder's hourly prune and the timer's (--prune-only) can overlap.
        raced, other, fresh = self.day("2026-11-01"), self.day("2026-11-02"), self.day("2026-11-30")
        real_scandir = os.scandir

        def the_other_pruner_wins(path):
            if pathlib.Path(path) == raced and raced.exists():   # between listing the spool and scanning the day
                for name in os.listdir(raced):
                    os.unlink(raced / name)
                os.rmdir(raced)
            return real_scandir(path)

        with unittest.mock.patch.object(self.m.os, "scandir", side_effect=the_other_pruner_wins):
            try:
                removed = self.m.prune(self.spool, T0)
            except FileNotFoundError as e:
                self.fail("a folder another pruner removed raised: %s" % e)
        self.assertEqual(removed, 1)                       # counts only what this call removed
        self.assertEqual((raced.exists(), other.exists(), fresh.exists()), (False, False, True))


class PruneOnlyTests(unittest.TestCase):
    """`mcfrs-calltap --prune-only`: what the timer runs, scanner on or off (ADR 0004 decision 4)."""

    def setUp(self):
        self.m = load()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.spool = pathlib.Path(tmp.name) / "calls"
        self.spool.mkdir()

    def day(self, days_ago):
        d = self.spool / time.strftime("%Y-%m-%d", time.gmtime(time.time() - days_ago * 86400))
        d.mkdir()
        (d / "x.wav").write_bytes(b"synthetic")
        return d

    def main(self, *argv):
        """main(argv) -> (exit code, stderr). Opening a socket or polling OP25 fails the test."""
        err = io.StringIO()
        with unittest.mock.patch.object(self.m.socket, "socket", side_effect=AssertionError("opened a socket")), \
                unittest.mock.patch.object(self.m, "poll_op25", side_effect=AssertionError("polled OP25")), \
                contextlib.redirect_stderr(err):
            try:
                rc = self.m.main(list(argv))
            except SystemExit as e:
                rc = e.code
        return rc or 0, err.getvalue()

    def test_deletes_expired_day_folders_without_a_listen_port_or_talkgroup_file(self):
        old, today = self.day(9), self.day(0)
        rc, err = self.main("--prune-only", "--spool", str(self.spool), "--talkgroups", str(self.spool / "absent.tsv"))
        self.assertEqual(rc, 0, err)
        self.assertEqual((old.exists(), today.exists()), (False, True))
        self.assertRegex(err, r"\bpruned 1 day folders?\b")

    def test_retention_days_applies(self):
        kept = self.day(9)
        rc, err = self.main("--prune-only", "--spool", str(self.spool), "--retention-days", "30")
        self.assertEqual(rc, 0, err)
        self.assertTrue(kept.exists())
        self.assertRegex(err, r"\bpruned 0 day folders?\b")

    def test_a_missing_spool_is_nothing_to_prune(self):
        rc, err = self.main("--prune-only", "--spool", str(self.spool / "absent"))
        self.assertEqual(rc, 0, err)
        self.assertRegex(err, r"\bpruned 0 day folders?\b")

    def test_an_unreadable_spool_fails_the_run(self):
        # a oneshot that exits non-zero shows in `systemctl --failed`
        with unittest.mock.patch.object(self.m, "prune", side_effect=PermissionError(13, "Permission denied")):
            rc, err = self.main("--prune-only", "--spool", str(self.spool))
        self.assertEqual(rc, 1, err)
        self.assertIn("prune failed", err)


# ---------------------------------------------------------- recorder loop ----

class Stop(Exception):
    """Ends record_forever, which otherwise loops until the service stops."""


class FakeSocket:
    """The tee socket: hands out queued datagrams, then would block."""

    def __init__(self, datagrams):
        self.datagrams = list(datagrams)

    def recv(self, n):
        if not self.datagrams:
            raise BlockingIOError
        return self.datagrams.pop(0)


class RecorderLoopTests(unittest.TestCase):
    """record_forever, the I/O loop, for one pass over real datagrams (select stubbed)."""

    def setUp(self):
        self.m = load()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.args = argparse.Namespace(spool=os.path.join(tmp.name, "calls"), retention_days=7)

    def run_once(self, replies, datagrams):
        """Queued terminal replies, then every datagram, in one pass. Returns (stderr lines, segmenter)."""
        q = queue.Queue()
        for objs in replies:
            q.put((time.monotonic(), objs))
        sock = FakeSocket(datagrams)
        seg = self.m.Segmenter(TGS)
        err = io.StringIO()
        with unittest.mock.patch.object(self.m.select, "select", side_effect=[([sock], [], []), Stop()]):
            with contextlib.redirect_stderr(err):
                with self.assertRaises(Stop):
                    self.m.record_forever(self.args, seg, sock, q, collections.Counter())
        return err.getvalue().splitlines(), seg

    def test_each_dropped_segment_is_logged_with_reason_length_talkgroup_and_end_reason(self):
        lines, seg = self.run_once(
            [op25(DISP, "MCFR 7A2 Disp", UNIT_A)],
            [pcm(1, 8), DRAIN,                             # 0.16 s on 7A2: short
             pcm(100, 25), DRAIN])                         # 0.5 s, no label left after the DRAIN: unlabelled
        drops = [x for x in lines if x.startswith("mcfrs-calltap: dropped ")]
        self.assertEqual(len(drops), 2, lines)
        short, unlabelled = drops
        for line, words in ((short, (r"\bshort\b", r"\b0\.16 s\b", r"\btg 4005\b", r"\bdrain\b")),
                            (unlabelled, (r"\bunlabelled\b", r"\b0\.50 s\b", r"\btg none\b", r"\bdrain\b"))):
            for w in words:
                self.assertRegex(line, w)
        self.assertNotIn(str(UNIT_A), "\n".join(lines))     # radio IDs are never logged
        self.assertIn("dropped: short 1, unlabelled 1", self.m.summary(seg, collections.Counter()))


# ------------------------------------------------------------------- cli ----

PORT = "49999"   # any port: the real tee port is chosen in ADR 0004 build step 1


class ArgTests(unittest.TestCase):
    def setUp(self):
        self.m = load()

    def test_defaults(self):
        a = self.m.parse_args(["--listen-port", PORT])
        expected = {"listen_port": int(PORT), "host": "127.0.0.1",
                    "talkgroups": "/etc/mcfrs-scanner/mcfrs-calltap.tsv", "spool": "/var/lib/mcfrs-scanner/calls",
                    "poll_ms": 250, "timeout_ms": 1000, "min_ms": 400, "retention_days": 7, "prune_only": False}
        self.assertEqual({k: getattr(a, k, None) for k in expected}, expected)

    def test_prune_only_needs_no_listen_port(self):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            try:
                a = self.m.parse_args(["--prune-only"])
            except SystemExit:
                self.fail("--prune-only rejected: %s" % err.getvalue().strip())
        self.assertEqual({k: getattr(a, k, None) for k in ("prune_only", "listen_port", "spool", "retention_days")},
                         {"prune_only": True, "listen_port": None, "spool": "/var/lib/mcfrs-scanner/calls",
                          "retention_days": 7})

    def test_default_op25_url_matches_the_scanner_unit(self):
        unit = (REPO / "systemd" / "mcfrs-scanner.service").read_text()
        port = re.search(r"-l http:[\d.]+:(\d+)", unit).group(1)
        self.assertEqual(getattr(self.m.parse_args(["--listen-port", PORT]), "op25_url", None),
                         "http://127.0.0.1:%s/" % port)

    def test_bad_arguments_are_rejected(self):
        for argv in ([], ["--listen-port", "abc"], ["--listen-port", "0"], ["--listen-port", "65536"],
                     ["--listen-port", PORT, "--poll-ms", "0"], ["--listen-port", PORT, "--timeout-ms", "-5"],
                     ["--listen-port", PORT, "--min-ms", "-1"], ["--listen-port", PORT, "--retention-days", "0"],
                     ["--listen-port", PORT, "--bogus"],
                     ["--prune-only", "--listen-port", PORT],          # one job per run: record or prune
                     ["--prune-only", "--retention-days", "0"]):
            with self.subTest(argv=argv):
                with contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as cm:
                        self.m.parse_args(argv)
                self.assertEqual(cm.exception.code, 2)


# --------------------------------------------------------- units, install ----

def directives(name):
    """A systemd/ file's directive lines, comments and blanks dropped; None if it is missing."""
    path = REPO / "systemd" / name
    if not path.exists():
        return None
    return [x.strip() for x in path.read_text().splitlines() if x.strip() and not x.lstrip().startswith(("#", ";"))]


def exec_argv(lines):
    starts = [x for x in lines if x.startswith("ExecStart=")]
    assert len(starts) == 1, starts
    return starts[0][len("ExecStart="):].split()


def option(argv, name):
    return argv[argv.index(name) + 1] if name in argv else None


class PruneUnitTests(unittest.TestCase):
    """The timer that keeps the 7 days while the scanner is off. systemd itself only runs on the box."""

    def test_prune_service_is_a_oneshot_on_the_recorders_spool_not_bound_to_the_scanner(self):
        prune, rec = directives("mcfrs-calltap-prune.service"), directives("mcfrs-calltap.service")
        self.assertIsNotNone(prune, "systemd/mcfrs-calltap-prune.service is missing")
        self.assertIn("Type=oneshot", prune)
        self.assertIn("User=rocketman", prune)
        argv, rec_argv = exec_argv(prune), exec_argv(rec)
        self.assertEqual(argv[:2], ["/usr/local/bin/mcfrs-calltap", "--prune-only"])
        for name in ("--spool", "--retention-days"):       # the recorder's unit is the authority
            self.assertEqual(option(argv, name), option(rec_argv, name), name)
        same = ("StateDirectory=", "StateDirectoryMode=", "UMask=", "ProtectSystem=", "ProtectHome=",
                "PrivateTmp=", "NoNewPrivileges=")
        self.assertEqual([x for x in prune if x.startswith(same)], [x for x in rec if x.startswith(same)])
        self.assertEqual([x for x in prune if "mcfrs-scanner.service" in x], [])

    def test_prune_timer_runs_it_on_a_calendar_and_catches_up_a_missed_run(self):
        timer = directives("mcfrs-calltap-prune.timer")
        self.assertIsNotNone(timer, "systemd/mcfrs-calltap-prune.timer is missing")
        self.assertEqual(len([x for x in timer if x.startswith("OnCalendar=")]), 1)   # Persistent= needs OnCalendar=
        self.assertIn("Persistent=true", timer)
        self.assertIn([x for x in timer if x.startswith("Unit=")], ([], ["Unit=mcfrs-calltap-prune.service"]))
        self.assertIn("WantedBy=timers.target", timer)
        self.assertEqual([x for x in timer if "mcfrs-scanner" in x], [])

    def test_install_script_installs_both_and_enables_the_timer_in_every_mode(self):
        script = (REPO / "bin" / "install-on-box.sh").read_text().replace("\\\n", " ")
        commands = [x.strip() for x in script.splitlines() if x.strip() and not x.lstrip().startswith("#")]
        units = [x for x in commands if x.startswith("install ") and x.endswith("/etc/systemd/system/")]
        self.assertEqual(len(units), 1, units)
        for name in ("systemd/mcfrs-calltap-prune.service", "systemd/mcfrs-calltap-prune.timer"):
            self.assertIn(name, units[0].split())
        enable = "systemctl enable --now mcfrs-calltap-prune.timer"
        self.assertIn(enable, commands)
        self.assertLess(commands.index("systemctl daemon-reload"), commands.index(enable))


if __name__ == "__main__":
    unittest.main()
