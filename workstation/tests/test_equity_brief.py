import json
import unittest
from unittest.mock import patch

import duckdb

from workstation.data_layer.equity_brief import financial_evidence
from workstation.data_layer.filing_reader import explain_evidence


class BriefTests(unittest.TestCase):
    def test_reads_selected_issuer_quarterly_only(self):
        with duckdb.connect(":memory:") as db:
            db.execute(
                "CREATE TABLE reference_configs(key VARCHAR, payload_json VARCHAR)"
            )
            bundle = {
                "sections": {
                    "income_statement": {
                        "type": "consolidated",
                        "time_period": "quarterly",
                        "units_in": "crore",
                        "income_statement": [
                            {
                                "category": "net_profit",
                                "history": [{"period": "Mar 2026", "value": -12}],
                            }
                        ],
                        "full_statement": [{"value": 555}],
                    },
                    "key_ratios": [{"name": "P/B", "company_value": "2.1"}],
                }
            }
            db.execute(
                "INSERT INTO reference_configs VALUES (?,?)",
                ["fundamentals:issuer", json.dumps(bundle)],
            )
            facts = financial_evidence(db, None, "issuer")
            self.assertEqual(
                facts["quarterly_inr_crore"], {"Mar 2026": {"net_profit": -12}}
            )
            self.assertEqual(facts["ratios"], {"P/B": "2.1"})
            self.assertFalse(
                financial_evidence(db, None, "other")["quarterly_inr_crore"]
            )

    def test_qwen_recovers_final_answer_after_thinking_consumes_budget(self):
        from contextlib import nullcontext

        import httpx

        def response(chunks):
            return nullcontext(
                httpx.Response(
                    200,
                    request=httpx.Request("POST", "http://localhost"),
                    text="\n".join(json.dumps(c) for c in chunks),
                )
            )

        truncated = response(
            [{"done": True, "done_reason": "length", "message": {"thinking": "hidden"}}]
        )
        completed = response(
            [
                {"message": {"content": "<think>private</think>Final "}},
                {
                    "done": True,
                    "done_reason": "stop",
                    "message": {"content": "answer."},
                },
            ]
        )
        with patch(
            "workstation.data_layer.filing_reader.httpx.stream",
            side_effect=[truncated, completed],
        ) as stream:
            self.assertEqual(explain_evidence("Brief", "Evidence"), "Final answer.")
            self.assertEqual(stream.call_count, 2)
            self.assertTrue(stream.call_args.kwargs["json"]["stream"])
        with (
            patch(
                "workstation.data_layer.filing_reader.httpx.stream",
                return_value=response([{"message": {"content": "partial"}}]),
            ),
            self.assertRaisesRegex(ValueError, "Interrupted"),
        ):
            explain_evidence("Brief", "Evidence")
