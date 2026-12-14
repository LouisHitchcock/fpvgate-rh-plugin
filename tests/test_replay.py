"""Recovering passes missed while the event stream was down; mocked gate."""
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]
RH_SOURCE = Path(os.environ['RH_SOURCE'])
sys.path[:0] = [str(ROOT), str(RH_SOURCE / 'src/server'), str(RH_SOURCE / 'src/server/util'),
               str(RH_SOURCE / 'src/interface')]

from flask import Flask
import FlaskAppObj
FlaskAppObj.APP = Flask('mock-rh-plugin-tests')
import Results  # RH initializes Results before the mutually dependent race/UI modules.
from custom_plugins.fpvgate import interface


def record(boot, latest, seqs, truncated=False):
    return {'bootId': boot, 'latestSeq': latest, 'truncated': truncated,
            'passes': [{'seq': s, 'node': 0, 'us': s * 10_000_000, 'levelUs': s * 10_000_000, 'peak': 0}
                       for s in seqs]}


class ReplayTest(unittest.TestCase):
    def gate(self):
        gate = interface.FPVGateInterface('mock-only', 1)
        gate._offset = 0.0
        self.records = []
        self.asked = []

        def get(url, params=None, timeout=None):
            self.asked.append(params['since'])
            body = self.records.pop(0)
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: body)
        gate._session.get = Mock(side_effect=get)
        gate._resync_clock = Mock()
        return gate

    def handed(self, gate):
        out = []
        while not gate._passes.empty():
            out.append(gate._passes.get_nowait()[1])
        return out

    def test_first_connection_only_notes_the_numbering(self):
        gate = self.gate()
        self.records = [record('aa', 7, range(1, 8))]
        gate._replay_missed()
        self.assertEqual(self.handed(gate), [])
        # A pass from before the baseline still arrives on the stream.
        gate._on_pass({'seq': 7, 'node': 0, 'us': 70_000_000})
        self.assertEqual(self.handed(gate), [70.0])

    def test_reconnect_recovers_missed_passes_once(self):
        gate = self.gate()
        self.records = [record('aa', 2, [1, 2])]
        gate._replay_missed()
        gate._on_pass({'seq': 3, 'node': 0, 'us': 30_000_000})
        self.handed(gate)
        self.records = [record('aa', 5, [4, 5])]
        gate._replay_missed()
        self.assertEqual(self.asked[-1], 3)
        # The stream then repeats 5, sent after it opened.
        gate._on_pass({'seq': 5, 'node': 0, 'us': 50_000_000})
        gate._on_pass({'seq': 6, 'node': 0, 'us': 60_000_000})
        self.assertEqual(self.handed(gate), [40.0, 50.0, 60.0])
        self.assertEqual(gate.passes_replayed, 2)

    def test_reboot_recovers_from_the_new_boot_start(self):
        gate = self.gate()
        self.records = [record('aa', 9, [])]
        gate._replay_missed()
        self.records = [record('bb', 2, []), record('bb', 2, [1, 2])]
        gate._replay_missed()
        self.assertEqual(self.asked[-2:], [9, 0])
        self.assertEqual(self.handed(gate), [10.0, 20.0])

    def test_stream_gap_triggers_replay_before_the_live_pass(self):
        gate = self.gate()
        self.records = [record('aa', 2, []), record('aa', 4, [3, 4])]
        gate._replay_missed()
        gate._handle_event('rhPass', '{"seq":4,"node":0,"us":40000000}')
        self.assertEqual(self.handed(gate), [30.0, 40.0])
        self.assertEqual(self.asked[-1], 2)

    def test_passes_beyond_the_gate_record_are_counted(self):
        gate = self.gate()
        self.records = [record('aa', 1, [1])]
        gate._replay_missed()
        self.records = [record('aa', 80, range(17, 81), truncated=True)]
        gate._replay_missed()
        self.assertEqual(gate.passes_missed, 15)
        self.assertEqual(len(self.handed(gate)), 64)

    def test_unreachable_record_leaves_the_stream_running(self):
        gate = self.gate()
        gate._session.get = Mock(side_effect=OSError('refused'))
        self.assertFalse(gate._replay_missed())
        self.assertIsNone(gate._boot_id)


if __name__ == '__main__':
    unittest.main()
