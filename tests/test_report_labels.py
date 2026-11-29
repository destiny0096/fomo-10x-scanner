import unittest

from tracker.report import build_report
from tracker.notifications import progress_message


class CohortReportLabelTests(unittest.TestCase):
    def test_test_6_report_uses_test_6_heading(self):
        rows = [{
            "symbol": "SAMPLE6",
            "initial_mc": 100,
            "peak_mc": 600,
            "current_mc": 500,
            "test_number": 6,
        }]
        report = build_report(rows)
        self.assertIn("FOMO 10X TRACKER TEST 6", report)
        self.assertNotIn("FOMO 10X TRACKER TEST 4", report)

    def test_test_4_report_keeps_test_4_heading(self):
        rows = [{
            "symbol": "SAMPLE4",
            "initial_mc": 100,
            "peak_mc": 400,
            "current_mc": 300,
            "test_number": 4,
        }]
        report = build_report(rows)
        self.assertIn("FOMO 10X TRACKER TEST 4", report)

    def test_completion_message_and_report_share_same_test_number(self):
        rows = [{
            "symbol": "SAMPLE6",
            "initial_mc": 100,
            "peak_mc": 600,
            "current_mc": 500,
            "test_number": 6,
        }]
        message = progress_message(100, rows)
        self.assertTrue(message.startswith("🏁 FOMO TRACKER TEST 6 COMPLETE"))
        self.assertIn("FOMO 10X TRACKER TEST 6", message)
        self.assertNotIn("FOMO 10X TRACKER TEST 4", message)


if __name__ == "__main__":
    unittest.main()
