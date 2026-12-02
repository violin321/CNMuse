import unittest

from app.emby_audit import build_reconciliation_audit


class EmbyAuditTests(unittest.TestCase):
    def test_short_code_without_alias_is_reviewed_when_emby_candidate_is_missing(self):
        report = build_reconciliation_audit(
            [{"code": "m70", "mdc_status": "success", "in_emby": 0, "mdc_parser_code": None}],
            [],
        )
        self.assertEqual([row["code"] for row in report["short_code_review"]], ["m70"])
        self.assertEqual(report["mdc_success_not_uniquely_in_emby"][0]["reason"], "未找到唯一 Emby 条目")

    def test_multi_file_emby_identity_is_not_auto_claimed(self):
        report = build_reconciliation_audit(
            [{"code": "xb4224", "mdc_status": "success", "in_emby": 0, "mdc_parser_code": None}],
            [
                {"Id": "one", "Name": "XB-4224", "Path": "/media/XB-4224/XB-4224.strm"},
                {"Id": "two", "Name": "XB-4224-cd2", "Path": "/media/XB-4224/XB-4224-cd2.strm"},
            ],
        )
        self.assertEqual(len(report["ambiguous_emby_identities"]), 1)
        self.assertEqual(report["mdc_success_not_uniquely_in_emby"][0]["candidate_count"], 2)

    def test_unique_parser_alias_is_a_safe_match(self):
        report = build_reconciliation_audit(
            [{"code": "m70", "mdc_parser_code": "M-070", "mdc_status": "success", "in_emby": 0}],
            [{"Id": "m70-item", "Name": "M-070", "Path": "/media/M-070/M-070.strm"}],
        )
        self.assertEqual(report["mdc_success_not_uniquely_in_emby"], [])
        self.assertEqual(report["shared_local_aliases"], [])

    def test_shared_alias_is_reported(self):
        report = build_reconciliation_audit(
            [
                {"code": "m70", "mdc_parser_code": "M-070", "mdc_status": "success", "in_emby": 1},
                {"code": "m071", "mdc_parser_code": "M-070", "mdc_status": "success", "in_emby": 1},
            ],
            [],
        )
        self.assertEqual(report["shared_local_aliases"][0]["codes"], ["m071", "m70"])


if __name__ == "__main__":
    unittest.main()
