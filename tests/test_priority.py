"""Talkgroup priority in config/mcfrs.tsv: the recorded talkgroups win the one receiver.

OP25 follows one voice channel at a time. Its tags file takes an optional third column,
a priority: the lower number wins when two whitelisted talkgroups are active at once,
and cuts into a call already being followed (trunking.py, find_talkgroup and "voice
preempt"). A row without the column gets OP25's default, 3. The reader below mirrors
OP25's: tab-separated, comment lines dropped, a third field that is not an integer
falls back to the default.
"""
import csv
import pathlib
import unittest

REPO = pathlib.Path(__file__).resolve().parent.parent
OP25_DEFAULT = 3


def rows(path):
    with open(path, newline="") as f:
        return [r for r in csv.reader((l for l in f if not l.lstrip().startswith("#")), delimiter="\t") if r]


def priorities():
    out = {}
    for row in rows(REPO / "config" / "mcfrs.tsv"):
        try:
            out[int(row[0])] = int(row[2]) if len(row) >= 3 else OP25_DEFAULT
        except ValueError:
            out[int(row[0])] = OP25_DEFAULT
    return out


def tgid_named(fragment):
    hits = [int(r[0]) for r in rows(REPO / "config" / "mcfrs.tsv") if fragment in r[1]]
    assert len(hits) == 1, (fragment, hits)
    return hits[0]


def listed(name):
    return {int(r[0]) for r in rows(REPO / "config" / name)}


class Priority(unittest.TestCase):
    def setUp(self):
        self.prio = priorities()
        self.dispatch = tgid_named("7A2 ")
        self.tactical = {tgid_named("7A3 "), tgid_named("7A4 ")}

    def test_dispatch_outranks_every_other_talkgroup(self):
        others = [p for t, p in self.prio.items() if t != self.dispatch]
        self.assertLess(self.prio[self.dispatch], min(others))

    def test_the_tactical_talkgroups_come_next_and_are_equal(self):
        ranks = {self.prio[t] for t in self.tactical}
        self.assertEqual(len(ranks), 1)
        rest = [p for t, p in self.prio.items() if t != self.dispatch and t not in self.tactical]
        self.assertLess(ranks.pop(), min(rest))

    def test_7a1_and_everything_else_followed_only_for_listening_stay_at_the_default(self):
        for tgid in listed("mcfrs-whitelist.tsv") - {self.dispatch} - self.tactical:
            self.assertEqual(self.prio[tgid], OP25_DEFAULT, tgid)

    def test_only_recorded_talkgroups_are_raised(self):
        raised = {t for t, p in self.prio.items() if p < OP25_DEFAULT}
        self.assertEqual(raised, {self.dispatch} | self.tactical)
        self.assertLessEqual(raised, listed("mcfrs-calltap.tsv"))

    def test_a_priority_is_its_own_column_and_never_part_of_the_tag(self):
        # The listening page and the recorder show the tag as OP25 reports it.
        for row in rows(REPO / "config" / "mcfrs.tsv"):
            self.assertLessEqual(len(row), 3, row)
            self.assertEqual(row[1], row[1].strip(), row)


if __name__ == "__main__":
    unittest.main()
