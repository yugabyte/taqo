import logging
import re
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import psycopg2
import sqlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import utils
from db.postgres import PostgresQuery, PostgresOptimization, with_hints
from objects import EXPLAIN, ExplainFlags, QueryTips

FETCH_ROW_LIMIT = re.compile(r"SET\(yb_fetch_row_limit \d+\)")


def tuning_test_queries():
    queries = []
    for path in sorted((ROOT / "sql/tuning_tests/queries").glob("*.sql")):
        for statement in path.read_text().split(";"):
            cleaned = sqlparse.format(statement.lstrip(), strip_comments=True).strip()
            if cleaned and not cleaned.lower().startswith("set "):
                queries.append((path.name, cleaned))
    return queries


class HintMergeTest(unittest.TestCase):
    def assert_single_block(self, sql, own_hint):
        self.assertEqual(sql.count("/*+"), 1, sql)
        self.assertEqual(sql.count("*/"), 1, sql)
        if own_hint:
            block = sql[sql.index("/*+"):sql.index("*/")]
            self.assertIn(own_hint, block, sql)

    def test_tuning_tests_queries_send_one_hint_block(self):
        queries = tuning_test_queries()
        self.assertTrue(any(FETCH_ROW_LIMIT.search(q) for _, q in queries))

        explain_config = SimpleNamespace(explain_clause="EXPLAIN")
        with patch("objects.Config", return_value=explain_config), \
                patch("db.postgres.Config", return_value=explain_config):
            for name, text in queries:
                own = FETCH_ROW_LIMIT.search(text)
                own_hint = own.group(0) if own else None
                tips = QueryTips(debug_hints="Set(yb_enable_base_scans_cost_model on)")
                original = PostgresQuery(query=text, optimizer_tips=tips,
                                         pinned_hints="SeqScan(t)")
                optimization = PostgresOptimization(query=text, optimizer_tips=tips,
                                                    explain_hints="Leading((a b)) IndexScan(a)")
                for sql in (original.get_query(),
                            original.get_explain(),
                            original.get_explain(EXPLAIN, [ExplainFlags.COSTS_OFF]),
                            optimization.get_query(),
                            optimization.get_explain(),
                            optimization.get_explain(EXPLAIN, [ExplainFlags.COSTS_OFF])):
                    with self.subTest(file=name, sql=sql[:80]):
                        self.assert_single_block(sql, own_hint)

    def test_query_hint_goes_last_and_body_is_kept(self):
        self.assertEqual(
            with_hints("/*+ SET(yb_fetch_row_limit 128) */ SELECT 0 FROM t", "SeqScan(t)"),
            "/*+ SeqScan(t) SET(yb_fetch_row_limit 128) */ SELECT 0 FROM t")

    def test_query_without_hints_is_unchanged(self):
        self.assertEqual(with_hints("SELECT 1", "", None), "SELECT 1")
        self.assertEqual(with_hints("/*+ SeqScan(t) */ SELECT 1"), "/*+ SeqScan(t) */ SELECT 1")


class MeasurementErrorTest(unittest.TestCase):
    def measure(self, cur, num_retries=2):
        config = SimpleNamespace(num_warmup=1, yugabyte_collect_stats=False, parametrized=False,
                                 has_failures=False, has_warnings=False, exit_on_fail=False,
                                 logger=logging.getLogger(__name__))
        query = SimpleNamespace(has_order_by=False, get_query=lambda: "SELECT 1",
                                execution_plan=None, error_message=None,
                                execution_time_ms=0, execution_times=[])
        database = Mock()
        database.get_execution_plan.side_effect = lambda text: text
        with patch.object(utils, "Config", return_value=config):
            success = utils.calculate_avg_execution_time(
                cur, query, database,
                query_str="EXPLAIN (ANALYZE, DIST) SELECT 1",
                num_retries=num_retries, connection=Mock())
        return success, query

    def test_missing_execution_time_is_an_error(self):
        cur = Mock()
        cur.fetchmany.side_effect = [[(1,)], []]
        cur.fetchall.return_value = [("Result  (cost=0.00..0.01 rows=1 width=4) (actual rows=1.00 loops=1)",),
                                     ("Storage Read Requests: 0",)]
        with patch.object(utils, "evaluate_sql"):
            success, query = self.measure(cur)

        self.assertFalse(success)
        self.assertEqual(query.execution_time_ms, -1)
        self.assertEqual(query.error_message, "No Execution Time in EXPLAIN ANALYZE output")
        self.assertIn("actual rows=1.00", query.execution_plan)

    def test_temp_file_limit_is_recorded_without_fetching(self):
        error = psycopg2.errors.ConfigurationLimitExceeded(
            'temporary file size exceeds "temp_file_limit" (8378368kB)')
        cur = Mock()
        cur.fetchmany.side_effect = psycopg2.ProgrammingError("no results to fetch")
        cur.execute.side_effect = error
        with patch.object(utils, "_safe_rollback"):
            success, query = self.measure(cur)

        self.assertFalse(success)
        self.assertEqual(query.execution_time_ms, -1)
        self.assertIn("temp_file_limit", query.error_message)
        self.assertTrue(query.error_message.startswith("ConfigurationLimitExceeded"))
        cur.fetchmany.assert_not_called()

    def test_temp_file_limit_in_measured_run_is_recorded(self):
        error = psycopg2.errors.ConfigurationLimitExceeded(
            'temporary file size exceeds "temp_file_limit" (8378368kB)')
        cur = Mock()
        cur.fetchmany.side_effect = [[(1,)], []]
        cur.execute.side_effect = [None, error]
        with patch.object(utils, "_safe_rollback"):
            success, query = self.measure(cur)

        self.assertFalse(success)
        self.assertEqual(query.execution_time_ms, -1)
        self.assertTrue(query.error_message.startswith("ConfigurationLimitExceeded"))
        cur.fetchall.assert_not_called()

    def test_outlier_rerun_without_execution_time_is_dropped(self):
        def plan(ms):
            lines = [("Result  (actual rows=1.00 loops=1)",)]
            return lines + [(f"Execution Time: {ms}.000 ms",)] if ms else lines

        cur = Mock()
        cur.fetchmany.side_effect = [[(1,)], []]
        cur.fetchall.side_effect = [plan(1000), plan(1000), plan(1000), plan(5000), plan(None)]
        success, query = self.measure(cur, num_retries=4)

        self.assertTrue(success)
        self.assertNotIn(-1, query.execution_times)
        self.assertEqual(query.execution_time_ms, 1000)


if __name__ == "__main__":
    unittest.main()
