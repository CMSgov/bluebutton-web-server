import pytest


@pytest.mark.parametrize(
    "value, expected",
    [(True, True), (False, False), (None, False), ("true", True), ("True", True),
     ("false", False), ("False", False), ("0", False), ("1", True), ("", False)],
)
def test_as_bool(weekly, value, expected):
    assert weekly.as_bool(value) is expected


class FakeAthena:
    def __init__(self, states, reason="boom"):
        self.states = list(states)
        self.reason = reason
        self.stopped = False

    def start_query_execution(self, **kw):
        return {"QueryExecutionId": "q1"}

    def get_query_execution(self, QueryExecutionId):
        state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        status = {"State": state}
        if state in ("FAILED", "CANCELLED"):
            status["StateChangeReason"] = self.reason
        return {"QueryExecution": {"Status": status, "ResultConfiguration": {"OutputLocation": "s3://b/k.csv"}}}

    def stop_query_execution(self, QueryExecutionId):
        self.stopped = True


class FakeSession:
    def __init__(self, client):
        self._client = client

    def client(self, *a, **kw):
        return self._client


def params(**kw):
    p = {"region": "us-east-1", "database": "bb2", "workgroup": "bb2", "query": "select 1"}
    p.update(kw)
    return p


@pytest.fixture(autouse=True)
def no_sleep(utils, monkeypatch):
    monkeypatch.setattr(utils.time, "sleep", lambda s: None)


def test_athena_success(utils):
    s = FakeSession(FakeAthena(["QUEUED", "RUNNING", "SUCCEEDED"]))
    assert utils.run_athena_query_result_to_s3(s, params()) == "s3://b/k.csv"


def test_athena_failure_has_reason(utils):
    s = FakeSession(FakeAthena(["RUNNING", "FAILED"], reason="COLUMN_NOT_FOUND: line 3"))
    with pytest.raises(utils.AthenaQueryError, match="COLUMN_NOT_FOUND"):
        utils.run_athena_query_result_to_s3(s, params())


def test_athena_timeout_stops_query(utils):
    client = FakeAthena(["RUNNING"])
    with pytest.raises(utils.AthenaQueryTimeout):
        utils.run_athena_query_result_to_s3(FakeSession(client), params(), max_execution=0)
    assert client.stopped


def test_athena_respects_lambda_deadline(utils):
    # plenty of query budget but the lambda is already out of time
    client = FakeAthena(["RUNNING"])
    p = params(deadline=utils.time.monotonic() - 1)
    with pytest.raises(utils.AthenaQueryTimeout):
        utils.run_athena_query_result_to_s3(FakeSession(client), p, max_execution=1000)


def _event(**kw):
    e = {
        "REGION": "us-east-1", "WORKGROUP": "bb2", "DATABASE": "bb2", "ENV": "impl",
        "BASENAME_MAIN": "global_state", "BASENAME_PER_APP": "global_state_per_app",
        "TARGET_DATE": "2026-11-23",
    }
    e.update(kw)
    return e


@pytest.fixture
def export_calls(weekly, monkeypatch):
    calls = []
    monkeypatch.setattr(weekly, "update_or_create_metrics_table", lambda *a, **k: True)
    monkeypatch.setattr(weekly, "send_metrics_data_csvs_to_bcda_bucket", lambda *a, **k: calls.append(a))
    monkeypatch.setattr(weekly.boto3, "Session", lambda: None, raising=False)
    return calls


def test_export_skipped_without_bucket(weekly, export_calls, monkeypatch):
    monkeypatch.delenv("BCDA_BUCKET_NAME", raising=False)
    weekly.lambda_handler(_event(EXPORT_TABLES=["impl_global_state"]), None)  # no IS_LOCAL at all
    assert export_calls == []


def test_export_skipped_without_tables(weekly, export_calls, monkeypatch):
    # bucket configured, hand-run forgot IS_LOCAL and EXPORT_TABLES -> still no export
    monkeypatch.setenv("BCDA_BUCKET_NAME", "bucket")
    weekly.lambda_handler(_event(), None)
    assert export_calls == []


def test_export_skipped_when_is_local_string_true(weekly, export_calls, monkeypatch):
    monkeypatch.setenv("BCDA_BUCKET_NAME", "bucket")
    weekly.lambda_handler(_event(IS_LOCAL="true"), None)
    assert export_calls == []


def test_export_runs_when_configured(weekly, export_calls, monkeypatch):
    monkeypatch.setenv("BCDA_BUCKET_NAME", "bucket")
    weekly.lambda_handler(_event(IS_LOCAL="false", EXPORT_TABLES="impl_global_state"), None)
    assert len(export_calls) == 1


def test_export_tables_missing_means_none(utils):
    assert utils.parse_export_tables(None) == []
    assert utils.parse_export_tables("") == []


def test_export_tables_list_and_string(utils):
    assert utils.parse_export_tables(["impl_global_state"]) == ["impl_global_state"]
    assert utils.parse_export_tables(" impl_global_state , prod_global_state") == [
        "impl_global_state", "prod_global_state"]


def test_export_tables_rejects_unknown(utils):
    with pytest.raises(ValueError):
        utils.parse_export_tables(["impl_global_state; drop table x"])


def test_sandbox_exports_only_impl(weekly, export_calls, monkeypatch):
    monkeypatch.setenv("BCDA_BUCKET_NAME", "bucket")
    weekly.lambda_handler(_event(IS_LOCAL=False, EXPORT_TABLES=["impl_global_state"]), None)
    assert export_calls[0][4] == ["impl_global_state"]
