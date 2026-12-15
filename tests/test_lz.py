import os
import sys
import unittest
from decimal import Decimal

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lambda"))
import athena_ingester as ing  # noqa: E402
import analyzer  # noqa: E402


class TagExpr(unittest.TestCase):
    def test_reads_both_cases(self):
        e = ing.tag_expr("CostCenter")
        self.assertIn("user_CostCenter", e)
        self.assertIn("user_costcenter", e)
        self.assertIn("user_cost_center", e)
        self.assertIn("NULLIF", e)

    def test_reads_the_snake_case_keys_the_cur_writes(self):
        self.assertIn("user_managed_by", ing.tag_expr("ManagedBy"))
        self.assertEqual(ing.tag_expr("Project").count("user_project"), 1)

    def test_lowercase_key_is_not_duplicated(self):
        self.assertEqual(ing.tag_expr("name").count("user_name"), 1)


class Queries(unittest.TestCase):
    def setUp(self):
        self.q = ing.build_queries("2026-11-01")

    def test_every_view_present(self):
        self.assertEqual(set(self.q), {"service", "account", "cost_center", "workload",
                                       "data_transfer", "untagged", "tag_compliance"})

    def test_every_query_prunes_partitions(self):
        for name, sql in self.q.items():
            self.assertIn("billing_period >= '2026-11'", sql, name)
            self.assertIn("finops.cur2", sql, name)

    def test_cost_center_falls_back_to_cost_category(self):
        self.assertIn("element_at(cost_category, 'cost-center')", self.q["cost_center"])
        self.assertIn("'unallocated'", self.q["cost_center"])

    def test_compliance_group_by_positions_skip_the_aggregate(self):
        self.assertIn("GROUP BY 1, 2, 4, 5, 6, 7", self.q["tag_compliance"])


class Mapping(unittest.TestCase):
    def test_service_rows_feed_the_analyzer_contract(self):
        items = ing.to_items("service", [{"day": "2026-12-01", "service": "Amazon S3", "cost": "1.5"}])
        self.assertEqual(items[0]["pk"], "DAILY")
        self.assertEqual(items[0]["sk"], "2026-12-01#Amazon S3")
        self.assertEqual(items[0]["cost"], Decimal("1.5"))
        self.assertEqual(set(items[0]), {"pk", "sk", "date", "service", "cost"})

    def test_zero_cost_rows_are_dropped(self):
        self.assertEqual(ing.to_items("account", [{"day": "d", "account": "1", "cost": "0"}]), [])

    def test_untagged_and_transfer(self):
        u = ing.to_items("untagged", [{"day": "d", "account": "1", "service": "S", "cost": "2"}])
        self.assertEqual(u[0]["pk"], "UNTAGGED")
        t = ing.to_items("data_transfer", [{"day": "d", "account": "1", "kind": "NAT gateway",
                                            "cost": "3", "gb": "10"}])
        self.assertEqual(t[0]["kind"], "NAT gateway")
        self.assertEqual(t[0]["gb"], Decimal("10"))

    def test_compliance_lists_only_missing_tags(self):
        rows = [{"account": "1", "resource": "i-1", "cost": "0.5", "has_environment": "true",
                 "has_project": "false", "has_managedby": "true", "has_costcenter": "false"},
                {"account": "1", "resource": "i-2", "cost": "0.5", "has_environment": "true",
                 "has_project": "true", "has_managedby": "true", "has_costcenter": "true"}]
        items = ing.to_items("tag_compliance", rows)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["missing_tags"], ["Project", "CostCenter"])


class AnalyzerUnchanged(unittest.TestCase):
    def test_zscore_flags_a_spike(self):
        self.assertGreater(analyzer.z_score([1, 1, 1, 1, 1, 1, 1, 1, 1, 20]), analyzer.Z_THRESHOLD)

    def test_forecast_needs_a_week(self):
        self.assertEqual(analyzer.linear_forecast([1, 2, 3]), [])
        self.assertEqual(len(analyzer.linear_forecast([float(i) for i in range(10)])), analyzer.FORECAST_DAYS)



class AnomalyFloor(unittest.TestCase):
    def test_zero_dollar_spike_is_not_an_anomaly(self):
        self.assertFalse(analyzer.is_anomaly(3.3, 0.004, 1.0))

    def test_real_spike_above_floor_alerts(self):
        self.assertTrue(analyzer.is_anomaly(3.3, 12.5, 1.0))

    def test_low_z_never_alerts(self):
        self.assertFalse(analyzer.is_anomaly(1.0, 500.0, 1.0))

    def test_cost_equal_to_floor_alerts(self):
        self.assertTrue(analyzer.is_anomaly(-3.0, 1.0, 1.0))

    def test_env_var_sets_floor_and_bad_value_falls_back(self):
        os.environ["MIN_ANOMALY_USD"] = "5"
        try:
            self.assertEqual(analyzer.min_anomaly_usd(), 5.0)
            os.environ["MIN_ANOMALY_USD"] = "abc"
            self.assertEqual(analyzer.min_anomaly_usd(), 1.0)
        finally:
            del os.environ["MIN_ANOMALY_USD"]


class ApiAuthorization(unittest.TestCase):
    def test_every_route_requires_iam(self):
        # Guard against an anonymous cost API: the route resource must set
        # authorization_type = "AWS_IAM", and nothing may set it to NONE.
        import pathlib, re
        src = pathlib.Path(__file__).resolve().parents[1].joinpath("terraform/lz/main.tf").read_text()
        block = re.search(r'resource "aws_apigatewayv2_route" "r" \{.*?\n\}', src, re.S)
        self.assertIsNotNone(block)
        self.assertIn('authorization_type = "AWS_IAM"', re.sub(r"[ ]+", " ", block.group(0)).replace("authorization_type  =", "authorization_type ="))
        self.assertNotRegex(src, r'authorization_type\s*=\s*"NONE"')


if __name__ == "__main__":
    unittest.main()
