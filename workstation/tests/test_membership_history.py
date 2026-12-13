"""Local data canaries. Check reconstructed membership, not announcement proof."""

import unittest
from pathlib import Path

import duckdb

from workstation import data


class MembershipHistory(unittest.TestCase):
    def test_replacements(self):
        path = Path(data.ROOT) / "focus.duckdb"
        if not path.exists():
            self.skipTest("Requires local historical panel")
        with duckdb.connect(str(path), read_only=True) as db:
            for before, after, removed, added in [
                ("2023-06-30", "2023-07-14", "HDFC", "LTM"),
                ("2024-03-27", "2024-03-28", "UPL", "SHRIRAMFIN"),
                ("2024-09-27", "2024-09-30", "DIVISLAB", "TRENT"),
                ("2024-09-27", "2024-09-30", "LTM", "BEL"),
            ]:
                for day, present, absent in [
                    (before, removed, added),
                    (after, added, removed),
                ]:
                    with self.subTest(day=day, present=present):
                        roster = {
                            r[0]
                            for r in db.execute(
                                "select symbol from panel where day=?", [day]
                            ).fetchall()
                        }
                        self.assertEqual(len(roster), 50)
                        self.assertIn(present, roster)
                        self.assertNotIn(absent, roster)
