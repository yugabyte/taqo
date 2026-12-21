import hashlib
import logging
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import utils
from actions.collect import CollectAction


def measure(rows, query_str="SELECT a, b FROM t", has_order_by=False):
    config = SimpleNamespace(num_warmup=1, yugabyte_collect_stats=False,
                             logger=logging.getLogger(__name__))
    query = SimpleNamespace(has_order_by=has_order_by, get_query=lambda: query_str, query=query_str,
                            execution_plan=None, explain_hints="",
                            optimizer_tips=SimpleNamespace(tags=[]), optimizations=[])
    cur = Mock()
    cur.fetchmany.side_effect = [rows[:1], rows[1:], []] if len(rows) > 1 else [rows, []]
    with patch.object(utils, "Config", return_value=config), \
            patch.object(utils, "evaluate_sql"), \
            patch.object(utils, "drain_result"), \
            patch.object(utils, "collect_execution_plan"):
        utils.calculate_avg_execution_time(cur, query, Mock(), num_retries=2, connection=Mock())
    return query


def reports_inconsistency(default_rows, hinted_rows):
    original = measure(default_rows)
    original.optimizations = [measure(hinted_rows)]
    action = SimpleNamespace(config=SimpleNamespace(has_failures=False, exit_on_fail=False), logger=Mock())
    CollectAction.validate_result_hash(action, original)
    return action.config.has_failures


class ResultHashTest(unittest.TestCase):
    def test_values_paired_differently_are_inconsistent(self):
        self.assertTrue(reports_inconsistency([(1, 2), (3, 4)], [(1, 4), (3, 2)]))

    def test_swapped_columns_are_inconsistent(self):
        self.assertTrue(reports_inconsistency([(1, 2)], [(2, 1)]))

    def test_cell_boundaries_matter(self):
        self.assertTrue(reports_inconsistency([(1, 23)], [(12, 3)]))

    def test_row_boundaries_matter(self):
        self.assertTrue(reports_inconsistency([(1, 2), (34, 5)], [(1, 23), (4, 5)]))
        self.assertTrue(reports_inconsistency([(1,), (23,)], [(12,), (3,)]))

    def test_row_order_does_not_matter(self):
        self.assertFalse(reports_inconsistency([(1, 2), (3, None), (3, 4)], [(3, 4), (1, 2), (3, None)]))

    def test_ordered_hash_is_unchanged(self):
        ordered = measure([(2, "b"), (1, "a")], "SELECT a, b FROM t ORDER BY a DESC", has_order_by=True)
        self.assertEqual(ordered.result_hash, hashlib.md5(b"2b1a").hexdigest())


if __name__ == "__main__":
    unittest.main()
