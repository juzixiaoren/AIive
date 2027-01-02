"""task_runtime.usage 的 Token 累计口径，重点是缓存统计覆盖量。"""
from types import SimpleNamespace

from aiive.task_runtime.usage import merge_tokens, record_tokens


def test_merge_tokens_keeps_existing_totals_and_adds_reported_cache_input():
    totals = merge_tokens({}, {
        "prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120,
        "cache_read_tokens": 40, "cache_write_tokens": 10,
    })
    assert totals == {
        "prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120,
        "cache_read_tokens": 40, "cache_write_tokens": 10, "peak_input_tokens": 100,
        "cache_reported_input_tokens": 100,
    }


def test_explicit_zero_cache_report_is_still_covered():
    totals = merge_tokens({}, {"prompt_tokens": 80, "completion_tokens": 5, "cache_read_tokens": 0})
    assert totals["cache_reported_input_tokens"] == 80
    assert totals["cache_read_tokens"] == 0


def test_unreported_cache_is_not_treated_as_known():
    totals = merge_tokens({}, {"prompt_tokens": 80, "completion_tokens": 5})
    assert "cache_reported_input_tokens" not in totals
    totals = merge_tokens(totals, {"prompt_tokens": 40, "completion_tokens": 2, "cache_read_tokens": None})
    assert "cache_reported_input_tokens" not in totals


def test_sequential_merges_count_each_reported_call_once():
    totals = merge_tokens({}, {"prompt_tokens": 100, "completion_tokens": 10, "cache_read_tokens": 25})
    totals = merge_tokens(totals, {"prompt_tokens": 60, "completion_tokens": 4})
    totals = merge_tokens(totals, {"prompt_tokens": 30, "completion_tokens": 2, "cache_read_tokens": 0})
    assert totals["cache_reported_input_tokens"] == 130
    assert totals["prompt_tokens"] == 190 and totals["completion_tokens"] == 16
    assert totals["cache_read_tokens"] == 25 and totals["peak_input_tokens"] == 100


def test_legacy_aggregate_without_coverage_is_not_backfilled():
    legacy = {"prompt_tokens": 500, "completion_tokens": 50, "cache_read_tokens": 120}
    totals = merge_tokens(legacy, {"prompt_tokens": 40, "completion_tokens": 3})
    assert "cache_reported_input_tokens" not in totals
    totals = merge_tokens(totals, {"prompt_tokens": 20, "completion_tokens": 1, "cache_read_tokens": 5})
    assert totals["cache_reported_input_tokens"] == 20
    assert totals["prompt_tokens"] == 560 and totals["cache_read_tokens"] == 125


def test_already_aggregated_usage_is_not_double_counted():
    aggregated = merge_tokens({}, {"prompt_tokens": 100, "completion_tokens": 5, "cache_read_tokens": 30})
    assert aggregated["cache_reported_input_tokens"] == 100
    copied = merge_tokens({}, aggregated)
    assert copied["cache_reported_input_tokens"] == 100
    assert copied["prompt_tokens"] == 100 and copied["cache_read_tokens"] == 30


def test_record_tokens_updates_task_and_run_with_same_coverage():
    task = SimpleNamespace(usage={})
    run = SimpleNamespace(token_usage={})
    record_tokens(task, {"prompt_tokens": 90, "completion_tokens": 9, "cache_read_tokens": 0}, run=run)
    record_tokens(task, {"prompt_tokens": 10, "completion_tokens": 1}, run=run)
    assert task.usage["cache_reported_input_tokens"] == 90
    assert run.token_usage["cache_reported_input_tokens"] == 90
    assert task.usage["prompt_tokens"] == 100 and run.token_usage["completion_tokens"] == 10
