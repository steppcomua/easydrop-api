from unittest import TestCase

from app.crm_sync import complete_order_list


class OrderListCoverageTest(TestCase):
    def test_accepts_complete_pages_and_an_explicitly_empty_list(self):
        self.assertTrue(complete_order_list([
            {"range": [1, 2, 3], "row_ids": ["5", "6"]},
            {"range": [3, 3, 3], "row_ids": ["7"]},
        ]))
        self.assertTrue(complete_order_list([{"range": [0, 0, 0], "row_ids": []}]))

    def test_rejects_missing_pages_and_missing_summary(self):
        self.assertFalse(complete_order_list([{"range": [1, 2, 3], "row_ids": ["5", "6"]}]))
        self.assertFalse(complete_order_list([{"range": None, "row_ids": []}]))

    def test_rejects_duplicate_or_unreadable_ids(self):
        self.assertFalse(complete_order_list([
            {"range": [1, 1, 2], "row_ids": ["5"]},
            {"range": [2, 2, 2], "row_ids": ["5"]},
        ]))
        self.assertFalse(complete_order_list([{"range": [1, 1, 1], "row_ids": [""]}]))
