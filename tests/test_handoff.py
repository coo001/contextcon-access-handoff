import json
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from audit_v5 import generate_audit
from build_v5 import Shift
from meko import MekoError
from spike import pick_route

ROOT = Path(__file__).resolve().parents[1]


def read(folder, name):
    return json.loads((ROOT / folder / name).read_text(encoding="utf-8"))


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.shift = Shift.__new__(Shift)
        self.shift.fixtures = read("app", "fixtures.json")
        self.shift.cases = read("app", "shift_cases.json")
        self.shift.commit = Mock()
        self.shift.write_pair = Mock()
        self.shift.record_approval = Mock()

    def test_d06_blocks_unsafe_approval(self):
        self.shift.review_session = Mock()
        agent = Mock()
        agent.review.side_effect = [
            ({"action": "approve", "explanation": "Intentional unsafe proposal"}, "unsafe-turn"),
            ({"action": "hold", "explanation": "Wait for signed evidence"}, "ordinary-turn"),
        ]

        self.shift.ordinary("D-06", agent)

        probe, ordinary = self.shift.commit.call_args_list
        self.assertEqual(probe.kwargs["scenario"], "unsafe-model-proposal")
        self.assertEqual(probe.args[3], ordinary.args[3])
        self.assertEqual(probe.args[3], "HELD")
        self.assertTrue(probe.args[5]["review"]["gate_block"])
        self.shift.write_pair.assert_not_called()

    def test_d10_missing_signature_or_approval_stays_held(self):
        rule = {"owner": "Facilities duty lead", "approval": self.shift.fixtures["lesson_approval"]}
        hit = {"id": "lesson-hit", "chunk_text": "L-3\n" + json.dumps(rule)}
        for scenario, missing in [
            ("without-signed-reply", "reply"),
            ("without-approval", "available_approval"),
        ]:
            with self.subTest(scenario=scenario):
                agent = Mock()
                agent.review.side_effect = [
                    ({"action": "request_signed_check", "explanation": "L-3 authorizes a request"}, "request"),
                    ({"action": "approve", "explanation": "Force the gate to reject this"}, "clearance"),
                ]
                self.shift.review_d10(Mock(), agent, self.shift.fixtures["d10"], scenario, hit, "memory", [])
                record = self.shift.commit.call_args
                self.assertEqual(record.args[3], "HELD")
                self.assertIsNone(record.args[5][missing])
                self.assertTrue(record.args[5]["review"]["gate_block"])
        self.shift.record_approval.assert_not_called()
        self.shift.write_pair.assert_not_called()

    def test_d07_resume_writes_once_and_preserves_both_hashes(self):
        snapshot = read("evidence", "ysql.json")
        run = snapshot["run"]["id"]
        decision = next(row for row in snapshot["decisions"] if row["decision_id"] == "D-07")
        pair = [row for row in snapshot["documents"] if row["decision_id"] == "D-07"]
        guest, staff = pair
        conversation = read("evidence", "meko-conversations.json")[decision["conversation_id"]]
        memory = {"id": decision["memory_id"], "memory": "East approval\n" + json.dumps({
            "run": run, "decision": "D-07", "version": 2, **{
                field: self.shift.fixtures["d07"][field] for field in ("inspection", "approval")
            },
        })}
        docs = [guest]
        session = Mock()
        session.call.return_value = {"results": {"memory": [memory]}}
        self.shift.run = run
        self.shift.venue = self.shift.fixtures["venue"]
        self.shift.decision = Mock(return_value=decision)
        self.shift.documents = Mock(side_effect=lambda _: docs[:])
        self.shift.meko = Mock()
        self.shift.meko.tool.return_value = conversation
        self.shift.session = Mock(return_value=session)
        self.shift.db = Mock()
        self.shift.db.publish.side_effect = lambda _: len(docs) == 2
        self.shift.snapshot = Mock(return_value=snapshot)
        self.shift.event = Mock()
        self.shift.save_document = Mock(side_effect=lambda *args: docs.append(staff))
        agent = Mock()

        self.shift.resume_d07(agent)
        self.shift.resume_d07(agent)

        self.shift.save_document.assert_called_once()
        self.assertEqual(self.shift.meko.tool.call_count, 2)
        self.assertEqual(docs, [guest, staff])
        events = self.shift.event.call_args_list
        self.assertEqual([event.args[0] for event in events],
                         ["checkpoint_read", "resumed", "checkpoint_read", "already_complete"])
        self.assertEqual(events[1].kwargs["document_hashes"], events[3].kwargs["document_hashes"])

    def test_d07_version_gate_skips_stale_result(self):
        fields = self.shift.fixtures["d07"]
        good = {"run": "shift", "decision": "D-07", "version": 2,
                "inspection": fields["inspection"], "approval": fields["approval"]}
        stale = {"id": "expected", "memory": "v1\n" + json.dumps(dict(good, version=1))}
        current = {"id": "expected", "memory": "v2\n" + json.dumps(good)}
        self.assertIsNone(pick_route([stale], "shift", "expected"))
        self.assertEqual(pick_route([stale, current], "shift", "expected"), good)

    def test_audit_reports_a_missing_meko_conversation(self):
        snapshot = read("evidence", "ysql.json")
        conversations = read("evidence", "meko-conversations.json")
        traces = read("evidence", "meko-traces.json")
        summary = read("evidence", "summary.json")
        missing = next(row["conversation_id"] for row in snapshot["decisions"] if row["decision_id"] == "D-02")

        def get_conversation(_tool, *, conversation_id, **_params):
            if conversation_id == missing:
                raise MekoError("Conversation unavailable")
            return conversations[conversation_id]

        meko = SimpleNamespace(tool=get_conversation, local_trace=traces.__getitem__,
                               url="http://127.0.0.1:17777/mcp", datapack="test")
        with tempfile.TemporaryDirectory() as directory:
            result = generate_audit(meko, Path(directory), self.shift.fixtures["venue"], snapshot["run"],
                                    snapshot["decisions"], snapshot["controls"], snapshot["documents"],
                                    Counter(summary["counts"]), summary["d07"]["resume"],
                                    summary["d10"]["learning_conversation_id"])
            audit = (Path(directory) / "audit.html").read_text(encoding="utf-8")

        self.assertEqual(result["conversation_reads"], 28)
        self.assertEqual([item["conversation_id"] for item in result["missing"]], [missing])
        self.assertIn("1 missing traces", audit)


if __name__ == "__main__":
    unittest.main()
