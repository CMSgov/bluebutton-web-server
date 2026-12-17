import base64
import gzip
import json


def envelope(events, message_type="DATA_MESSAGE"):
    body = {
        "messageType": message_type,
        "owner": "ACCOUNT_ID",
        "logGroup": "/bb/impl/app/perf_mon.log",
        "logStream": "s",
        "subscriptionFilters": ["f"],
        "logEvents": events,
    }
    return base64.b64encode(gzip.compress(json.dumps(body).encode())).decode()


def test_timestamp_format(processor):
    # athena reads this with from_iso8601_timestamp, so no offset and no micros
    assert processor.format_unix_timestamp(1763683200123) == "2025-11-21T00:00:00"


def test_transform_app_event(processor):
    msg = {"env": "impl", "name": "audit.x", "message": {"type": "Authentication", "app_name": "a"}}
    out = json.loads(processor.transformLogEvent({"id": "1", "timestamp": 1763683200000, "message": json.dumps(msg)}))
    assert out["vpc"] == "impl"
    assert out["log_name"] == "audit.x"
    assert out["type"] == "Authentication"
    assert out["app_name"] == "a"
    assert out["time_of_event"] == "2025-11-21T00:00:00"
    assert out["cw_log_event_id"] == "1"


def test_transform_bad_json(processor):
    out = json.loads(processor.transformLogEvent({"id": "2", "timestamp": 0, "message": "not json"}))
    assert out["vpc"] == "UNKNOWN-JSON-DECODE-ERROR"
    assert out["type"] == "bfd-insights-log-lambda-error"


def test_transform_missing_message(processor):
    out = json.loads(processor.transformLogEvent({"id": "3", "timestamp": 0, "message": json.dumps({"env": "impl"})}))
    assert out["vpc"] == "impl"
    assert out["type"] == "bfd-insights-log-lambda-error"


def test_transform_lines_end_with_newline(processor):
    line = processor.transformLogEvent({"id": "4", "timestamp": 0, "message": "{}"})
    assert line.endswith("\n")


def test_process_records(processor):
    events = [
        {"id": "1", "timestamp": 0, "message": json.dumps({"env": "impl", "message": {"type": "a"}})},
        {"id": "2", "timestamp": 0, "message": json.dumps({"env": "impl", "message": {"type": "b"}})},
    ]
    recs = [
        {"recordId": "data", "data": envelope(events)},
        {"recordId": "ctl", "data": envelope([], "CONTROL_MESSAGE")},
    ]
    out = {r["recordId"]: r for r in processor.processRecords(recs)}
    assert out["ctl"]["result"] == "Dropped"
    assert out["data"]["result"] == "Ok"
    lines = base64.b64decode(out["data"]["data"]).decode().splitlines()
    assert [json.loads(x)["type"] for x in lines] == ["a", "b"]
