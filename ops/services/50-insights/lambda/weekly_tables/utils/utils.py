import csv
import re
import time
from datetime import datetime, timedelta, timezone
from io import StringIO
from string import Template

import boto3

"""
Summary:

Utility functions shared by:
  - lambda_update_athena_metric_tables.py
  - test_run_sql_template_on_athena.py
"""


def athena_query(client, params):
    # NOTE: Output files will show up in the location configured for the workgroup.
    response = client.start_query_execution(
        QueryString=params["query"],
        QueryExecutionContext={"Database": params["database"]},
        WorkGroup=params["workgroup"],
    )
    return response


class AthenaQueryError(RuntimeError):
    """Raised when Athena returns FAILED or CANCELLED, including Athena's reason."""


class AthenaQueryTimeout(AthenaQueryError):
    """Raised when a query exceeds its time budget or the Lambda's remaining execution time."""


POLL_SECONDS = 5


def seconds_left(params):
    """Return seconds remaining until params["deadline"] (monotonic clock), or None if unset."""
    deadline = params.get("deadline")
    if deadline is None:
        return None
    return deadline - time.monotonic()


def run_athena_query_result_to_s3(session, params, max_execution=60):
    """
    Execute params["query"] in Athena and return the S3 path of the result CSV.
    Raises AthenaQueryError on query failure or AthenaQueryTimeout when the query budget
    or Lambda deadline is exceeded.
    """
    client = session.client("athena", region_name=params["region"])
    execution = athena_query(client, params)
    execution_id = execution["QueryExecutionId"]
    print("## QueryExecutionId = ", execution_id)

    budget = max_execution
    left = seconds_left(params)
    if left is not None:
        budget = min(budget, left)
    give_up_at = time.monotonic() + budget

    while True:
        response = client.get_query_execution(QueryExecutionId=execution_id)
        status = response.get("QueryExecution", {}).get("Status", {})
        state = status.get("State")

        if state == "SUCCEEDED":
            return response["QueryExecution"]["ResultConfiguration"]["OutputLocation"]
        if state in ("FAILED", "CANCELLED"):
            reason = status.get("StateChangeReason", "no reason given")
            raise AthenaQueryError(f"athena query {execution_id} {state}: {reason}")

        remaining = give_up_at - time.monotonic()
        if remaining <= 0:
            # Cancel the query so it does not keep scanning data after we stop waiting.
            try:
                client.stop_query_execution(QueryExecutionId=execution_id)
            except Exception as e:
                print("## couldn't stop query", execution_id, e)
            raise AthenaQueryTimeout(
                f"athena query {execution_id} still {state} after {int(budget)}s, gave up"
            )
        time.sleep(min(POLL_SECONDS, remaining))


def download_content_from_s3(s3_path, csv_format=True):
    """
    Returns results as a list of dict items if csv_format=True
      else return output value.
    """
    s3 = boto3.resource("s3")
    bucket_name = re.findall(r"^s3://([^/]+)", s3_path)[0]
    key = re.findall(r"^s3://[^/]+[/](.+)", s3_path)[0]

    try:
        response = s3.Object(bucket_name, key).get()
    except s3.meta.client.exceptions.NoSuchKey:
        return None

    f = StringIO(response["Body"].read().decode("utf-8"))
    if csv_format:
        # Load csv in to dictionary
        result_list = []
        for line in csv.DictReader(f):
            result_list.append(line)
        return result_list
    else:
        return f.getvalue()


def check_table_exists(session, params, table_basename):
    """
    Returns True if table for table_basename exists, else False.
    """
    params["query"] = (
        "SELECT count(*) FROM information_schema.tables "
        + "WHERE table_schema = '"
        + params["database"]
        + "' AND table_name = '"
        + params["env"]
        + "_"
        + table_basename
        + "'"
    )

    output_s3_path = run_athena_query_result_to_s3(session, params, 1000)
    result_list = download_content_from_s3(output_s3_path)
    count = result_list[0].get("_col0")

    if count == "0":
        return False
    else:
        return True


def check_table_for_report_date_entry(session, params, table_basename):
    """
    Returns True/False for check of an existing
    entry in the table for the report_date.
    """
    # Setup SQL
    params["query"] = (
        "SELECT count(*) "
        + "FROM "
        + params["database"]
        + "."
        + params["env"]
        + "_"
        + table_basename
        + " "
        + "WHERE report_date = CAST('"
        + params["report_dates"]["report_date"]
        + "' AS Date)"
    )

    output_s3_path = run_athena_query_result_to_s3(session, params, 1000)
    result_list = download_content_from_s3(output_s3_path)
    count = result_list[0].get("_col0")

    if count == "0":
        return False
    else:
        return True


# Internal and monitoring apps excluded from dashboard metrics so they do not skew totals.
# In test, TestApp is kept because Selenium and testclient traffic runs through it.
INTERNAL_APPS = [
    "TestApp",
    "BlueButton Client (Test - Internal Use Only)",
    "MyMedicare PROD",
    "new-relic",
    "datadog",
]


def get_excluded_apps_sql(env):
    apps = [a for a in INTERNAL_APPS if not (env == "test" and a == "TestApp")]
    return ", ".join("'" + a.replace("'", "''") + "'" for a in apps)


def get_sql_from_template_file(filepath, params):
    f = open(filepath, "rt")
    # read file contents to template obj
    template = Template(f.read())
    f.close()

    ret = template.substitute(
        ENV=params["env"],
        BASENAME_PER_APP=params["basename_per_app"],
        START_DATE=params["report_dates"]["start_date"],
        END_DATE=params["report_dates"]["end_date"],
        REPORT_DATE=params["report_dates"]["report_date"],
        PARTITION_LIMIT_SQL=params["report_dates"]["partition_limit_sql"],
        EXCLUDED_APPS=get_excluded_apps_sql(params["env"]),
    )

    if params.get("append_sql", None):
        ret = ret + "\n" + params["append_sql"]

    return ret


def get_table_columns_select_list(session, params, table_basename):
    """
    Returns string with select list of columns for a given table.
    Ex:  "vpc, start_date, end_date, ..."
    """
    params["query"] = (
        "SHOW COLUMNS FROM "
        + params["database"]
        + "."
        + params["env"]
        + "_"
        + table_basename
    )

    output_s3_path = run_athena_query_result_to_s3(session, params, 1000)
    result_list = download_content_from_s3(output_s3_path, csv_format=False)

    items_list = result_list.split()
    return ",".join(items_list)


def run_athena_query_using_template(session, params, template_file):
    """
    Run the athena query using template for the report_date.
    """
    params["query"] = get_sql_from_template_file(template_file, params)

    output_s3_path = run_athena_query_result_to_s3(session, params, 1000)
    result_list = download_content_from_s3(output_s3_path)

    return result_list


def update_or_create_table_for_report_date(
    session, params, table_basename, template_file, table_exists
):
    """
    Update the table with metrics for the report_date.
    """
    if table_exists:
        select_list = get_table_columns_select_list(session, params, table_basename)

        params["query"] = (
            "INSERT INTO "
            + params["database"]
            + "."
            + params["env"]
            + "_"
            + table_basename
            + "\n SELECT "
            + select_list
            + " FROM \n("
            + get_sql_from_template_file(template_file, params)
            + "\n)"
        )
    else:
        params["query"] = (
            "CREATE TABLE "
            + params["database"]
            + "."
            + params["env"]
            + "_"
            + table_basename
            + " AS "
            + get_sql_from_template_file(template_file, params)
        )

    output_s3_path = run_athena_query_result_to_s3(session, params, 1000)
    return download_content_from_s3(output_s3_path)


def update_or_create_metrics_table(session, params, table_basename, template_file):

    print("##")
    print(
        "## --- UPDATE/CREATE TABLE:  "
        + params["database"]
        + "."
        + params["env"]
        + "_"
        + table_basename
    )
    print("##")

    # Update the per_app table if an entry does not already exist.
    success_flag = False
    last_error = None
    for attempt_count in range(3):
        # NOTE: Retry SQL run 3x for random Athena time-out issue.
        print("## SQL RUN ATTEMPT:  ", attempt_count + 1)
        try:
            # Re-check on every attempt: if an earlier CTAS created the table before a retry,
            # subsequent attempts must INSERT rather than failing with TABLE_ALREADY_EXISTS.
            table_exists = check_table_exists(session, params, table_basename)
            print("## table_exists:  ", table_exists)
            if table_exists:
                if check_table_for_report_date_entry(session, params, table_basename):
                    print("## TABLE already has entry for report_date. Skipping...")
                    success_flag = True
                    break
                else:
                    print("## Updating TABLE...")
                    update_or_create_table_for_report_date(
                        session, params, table_basename, template_file, table_exists
                    )
            else:
                print("## Creating new TABLE...")
                update_or_create_table_for_report_date(
                    session, params, table_basename, template_file, table_exists
                )

            # Checking if table was updated with SQL results
            if check_table_for_report_date_entry(session, params, table_basename):
                success_flag = True
                break
        except AthenaQueryTimeout:
            # Stop retrying when out of time so the run does not hit a hard Lambda timeout.
            raise
        except AthenaQueryError as e:
            last_error = e
            print("## ATHENA ERROR: ", e)

        if attempt_count == 2:
            break

        # Sleep between retries, but not past the lambda deadline
        retry_seconds = int(params.get("retry_sleep_seconds", "60"))
        left = seconds_left(params)
        if left is not None and left <= retry_seconds:
            print("## not enough time left for another attempt")
            break
        print("## RETRY SLEEPING FOR: ", retry_seconds)
        time.sleep(retry_seconds)

    if not success_flag and last_error is not None:
        raise RuntimeError(
            f"{params['env']}_{table_basename} build failed after retries. last athena error: {last_error}"
        )
    return success_flag


def get_report_dates_from_target_date(target_date_str=""):
    """
    Given a target date string return dates for the
    report week to be used in queries.

    Use today's date if empty str.

    Returns:
       report_date
       start_date
       end_date
       dt
       partition_1
    """
    if target_date_str == "":
        target_date = datetime.now(timezone.utc)
    else:
        target_date = datetime.strptime(target_date_str, "%Y-%m-%d").replace(
            tzinfo=timezone.utc
        )

    # report_date = the Monday on or before the target date
    report_date = target_date - timedelta(days=target_date.weekday())

    # report week = the Monday before report_date through the Sunday before it
    start_date = report_date - timedelta(days=7)
    end_date = report_date - timedelta(days=1)

    # Get Athena partition values from start/end dates
    partition_min_year = start_date.strftime("%Y")
    partition_max_year = report_date.strftime("%Y")
    partition_min_day = start_date.strftime("%d")
    partition_max_day = report_date.strftime("%d")

    if partition_max_year > partition_min_year:
        """
        TODO: Improve this with the Glue table partitioning.

        The partitioning should be setup using a format that can
        cross end of year dates. For example, dt = "2022-12-31".

        The current partitioning is split a dt = year, partition_1 = month,
        so this causes performance issues in the current setup and EOY.

        The current performance is acceptable, but should revisit
        for future needs.
        """
        partition_min_month = "01"
        partition_max_month = "12"
        partition_limit_sql = (
            "( (dt = '"
            + partition_min_year
            + "' AND partition_1 = '12' AND partition_2 >= '"
            + partition_min_day
            + "') OR (dt = '"
            + partition_max_year
            + "' AND partition_1 = '01' AND partition_2 <= '"
            + partition_max_day
            + "') )"
        )
    else:
        # Set min/max month for partition search.Speeds up query!
        partition_min_month = start_date.strftime("%m")
        partition_max_month = report_date.strftime("%m")
        if partition_max_month > partition_min_month:
            # Keep outer parentheses: SQL templates inject this after "AND", so omitting them
            # would cause the second OR branch to bypass preceding vpc and date filters.
            partition_limit_sql = (
                "( (dt = '"
                + partition_min_year
                + "' AND partition_1 = '"
                + partition_min_month
                + "' AND partition_2 >= '"
                + partition_min_day
                + "') OR (dt = '"
                + partition_max_year
                + "' AND partition_1 = '"
                + partition_max_month
                + "' AND partition_2 <= '"
                + partition_max_day
                + "') )"
            )
        else:
            partition_limit_sql = (
                "(dt = '"
                + partition_min_year
                + "' AND partition_1 = '"
                + partition_min_month
                + "' AND partition_2 >= '"
                + partition_min_day
                + "') AND (dt = '"
                + partition_max_year
                + "' AND partition_1 = '"
                + partition_max_month
                + "' AND partition_2 <= '"
                + partition_max_day
                + "')"
            )

    report_dates = {
        "report_date": report_date.strftime("%Y-%m-%d"),
        "start_date": start_date.strftime("%Y-%m-%d"),
        "end_date": end_date.strftime("%Y-%m-%d"),
        "partition_min_year": partition_min_year,
        "partition_min_month": partition_min_month,
        "partition_min_day": partition_min_day,
        "partition_max_year": partition_max_year,
        "partition_max_month": partition_max_month,
        "partition_max_day": partition_max_day,
        "partition_limit_sql": partition_limit_sql,
    }
    return report_dates


def output_results_list_to_csv_file(result_list, output_file, include_header=True):
    keys = result_list[0].keys()

    with open(output_file, "w", encoding="utf8", newline="") as f:
        dw = csv.DictWriter(f, keys)
        if include_header:
            dw.writeheader()
        dw.writerows(result_list)


# Tables exported to CDAP (impl_global_state_per_app is excluded because no active
# dashboard reads it and it contains 600K+ rows).
DEFAULT_EXPORT_TABLES = [
    "prod_global_state",
    "prod_global_state_per_app",
    "impl_global_state",
]


def parse_export_tables(value):
    """
    Parse EXPORT_TABLES from the Lambda event (list or comma-separated string).
    Returns an empty list when omitted so manual invocations do not export unintentionally.
    """
    if value is None or value == "" or value == []:
        return []
    if isinstance(value, str):
        value = value.split(",")
    tables = [t.strip() for t in value if t and t.strip()]
    unknown = [t for t in tables if t not in DEFAULT_EXPORT_TABLES]
    if unknown:
        # only names we know go into the SELECT below
        raise ValueError(f"unknown EXPORT_TABLES {unknown}, allowed: {DEFAULT_EXPORT_TABLES}")
    return tables


def send_metrics_data_csvs_to_bcda_bucket(
    session, params, bcda_bucket_name, kms_key, table_names=None
):
    """
    Export latest_<table>.csv files to the CDAP/BCDA bucket.
    Each environment passes only the tables it owns (one writer per file).
    """

    s3_client = boto3.client("s3")

    if table_names is None:
        table_names = list(DEFAULT_EXPORT_TABLES)
    for table in table_names:
        query = f"SELECT * FROM {table} ORDER BY report_date DESC;"
        params["query"] = query
        output_s3_path = run_athena_query_result_to_s3(session, params, 1000)

        bucket = output_s3_path.split("//")[1]
        source_bucket_name = bucket.split("/")[0]
        source_bucket_key = bucket.split("/", 1)[-1]

        # Server-side copy directly into the CDAP/BCDA bucket to avoid streaming full history through Lambda memory.
        bcda_file_name = "latest_" + table + ".csv"
        s3_client.copy_object(
            Bucket=bcda_bucket_name,
            Key=bcda_file_name,
            CopySource={"Bucket": source_bucket_name, "Key": source_bucket_key},
            MetadataDirective="REPLACE",
            ContentType="text/csv",
            ServerSideEncryption="aws:kms",
            SSEKMSKeyId=kms_key,
        )
