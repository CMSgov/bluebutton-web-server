from datetime import date, datetime, timedelta

import pytest


def d(s):
    return datetime.strptime(s, "%Y-%m-%d").date()


@pytest.mark.parametrize(
    "target, report, start, end",
    [
        # monday target = its own report date
        ("2026-11-23", "2026-11-23", "2026-11-16", "2026-11-22"),
        # mid-week rolls back to that week's monday
        ("2026-11-25", "2026-11-23", "2026-11-16", "2026-11-22"),
        # sunday belongs to the week that started 6 days earlier
        ("2026-11-29", "2026-11-23", "2026-11-16", "2026-11-22"),
        # cross-month week
        ("2026-12-09", "2026-12-07", "2026-11-30", "2026-12-06"),
        # cross-year week
        ("2027-01-04", "2027-01-04", "2026-12-28", "2027-01-03"),
    ],
)
def test_report_window(utils, target, report, start, end):
    r = utils.get_report_dates_from_target_date(target)
    assert (r["report_date"], r["start_date"], r["end_date"]) == (report, start, end)


def test_same_month_partition_sql(utils):
    r = utils.get_report_dates_from_target_date("2026-11-23")
    assert r["partition_limit_sql"] == (
        "(dt = '2026' AND partition_1 = '11' AND partition_2 >= '16')"
        " AND (dt = '2026' AND partition_1 = '11' AND partition_2 <= '23')"
    )


def test_cross_month_partition_sql_is_wrapped(utils):
    # templates do "... AND ${PARTITION_LIMIT_SQL}". the OR has to be inside parens
    # or the second month skips every filter before it
    r = utils.get_report_dates_from_target_date("2026-12-09")
    assert r["partition_limit_sql"] == (
        "( (dt = '2026' AND partition_1 = '11' AND partition_2 >= '30')"
        " OR (dt = '2026' AND partition_1 = '12' AND partition_2 <= '07') )"
    )


def test_cross_year_partition_sql(utils):
    r = utils.get_report_dates_from_target_date("2027-01-04")
    assert r["partition_limit_sql"] == (
        "( (dt = '2026' AND partition_1 = '12' AND partition_2 >= '28')"
        " OR (dt = '2027' AND partition_1 = '01' AND partition_2 <= '04') )"
    )


def _wrapped(sql):
    """true when the whole string is one parenthesized group"""
    depth = 0
    for i, ch in enumerate(sql):
        depth += ch == "("
        depth -= ch == ")"
        if depth == 0 and i < len(sql) - 1:
            return False
    return depth == 0


def test_every_day_for_years(utils):
    # sweep a few years so every month/year boundary gets hit
    day = date(2025, 1, 1)
    while day < date(2031, 1, 1):
        r = utils.get_report_dates_from_target_date(day.isoformat())
        report, start, end = d(r["report_date"]), d(r["start_date"]), d(r["end_date"])
        assert report.weekday() == 0
        assert 0 <= (day - report).days <= 6
        assert start == report - timedelta(days=7)
        assert end == report - timedelta(days=1)

        sql = r["partition_limit_sql"]
        if " OR " in sql:
            assert _wrapped(sql), f"{day}: OR not wrapped: {sql}"
        assert f"partition_2 >= '{start:%d}'" in sql
        assert f"partition_2 <= '{report:%d}'" in sql
        day += timedelta(days=1)


def test_blank_target_means_today(utils):
    r = utils.get_report_dates_from_target_date("")
    report = d(r["report_date"])
    assert report.weekday() == 0
    assert 0 <= (datetime.utcnow().date() - report).days <= 6
