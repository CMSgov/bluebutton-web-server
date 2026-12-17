# 50-insights

BB2 Insights metrics pipeline. Used to live in the BFD legacy account (`beneficiary-fhir-data/insights/terraform/projects/bb2`),
moved here because that account is being shut down. Table names, the database name and the ~5k lines of weekly SQL are
kept the same as BFD so nothing downstream has to change.

```
app perf_mon log group ──subscription filter──▶ Firehose ──processor Lambda──▶ S3 raw (gzip json, dt=yyyy/MM/dd/HH)
                                                                                      │
                                         Glue table events_{env}_perf_mon (partition projection, no crawler)
                                                                                      │
                     EventBridge (weekly, Mon) ──▶ weekly Lambda ──Athena CTAS/INSERT──▶ {env}_global_state
                                                                                      {env}_global_state_per_app
                                                         │
                                                         └──(sandbox & prod)──▶ latest_*.csv → CDAP 550-insights bucket
```

## What's shared and what's per env

| | test (test acct) | prod (prod acct) | sandbox (prod acct) |
|---|---|---|---|
| KMS key, bucket `bb-{env}-insights-<acct>` | own | own | **reuses prod's** |
| Glue db `bb2`, Athena workgroup `bb2` | own | own | **reuses prod's** |
| processor + weekly Lambdas | own | own | **reuses prod's** |
| Firehose, Glue table, weekly schedule | own | own | own |
| table env name (`ENV` in the SQL) | `test` | `prod` | `impl` (BFD-era name, kept so the SQL and CSVs don't change) |

Sandbox has `create_shared = false`, so it looks the shared pieces up. **Apply prod before sandbox.**

The perf_mon log group comes from SSM `/bb/{env}/app/nonsensitive/target_env` (same value the app uses), so sandbox
reads `/bb/impl/app/perf_mon.log`. Override with `-var perf_mon_log_group=...` only if you really need to.

## Apply

```bash
cd ops/services/50-insights
export TF_VAR_parent_env=prod          # prod account (prod + sandbox). use test for the test account
tofu init -reconfigure
tofu workspace select prod || tofu workspace new prod
tofu plan -out=prod.tfplan && tofu apply prod.tfplan

tofu workspace select sandbox || tofu workspace new sandbox   # same state bucket, no re-init
tofu plan -out=sandbox.tfplan && tofu apply sandbox.tfplan
```

If `tofu workspace select` complains the backend changed, `TF_VAR_parent_env` doesn't match the account you're in.

Knobs (all in `variables.tf`):

| Variable | Default | What it does |
|---|---|---|
| `subscribe_envs` | `["test","sandbox","prod"]` | Envs that get the subscription filter (see slot check below) |
| `schedule_envs` | `["test","sandbox","prod"]` | Envs whose weekly run is scheduled |
| `incoming_records_alarm_envs` | `["sandbox","prod"]` | Subscribed envs that alarm when the feed goes quiet (`test` is excluded because it shuts off after hours) |
| `cdap_export_envs` | `["sandbox","prod"]` | Envs whose weekly run sends `latest_*.csv` to CDAP (target read from SSM, see below) |
| `cdap_export_tables` | `sandbox`: `impl_global_state`; `prod`: `prod_global_state`, `prod_global_state_per_app` | Which CSVs each env exports (one writer per file) |
| `projection_last_year` | `2035` | Last year in the `dt` partition projection (bump before it expires) |
| `bfd_archive_enabled` | `true` | Prod only: archive bucket and copy role for the one-off BFD audit copy (see below) |

## Subscription filter slot check (do this before adding an env to `subscribe_envs`)

A log group only gets **2** subscription filters. On ours, one is CMS Cloud's `LambdaAutoFilter` (Splunk, don't touch)
and the other was BFD's.

```bash
aws logs describe-subscription-filters --log-group-name /bb/<target_env>/app/perf_mon.log \
  --query 'subscriptionFilters[].[filterName,destinationArn]' --output table
```

If both are taken, swap BFD's out (after the 03:00 ET `log_global_state_metrics` run, so it lands on one side):

```bash
aws logs describe-subscription-filters --log-group-name <LOG_GROUP> > ~/bfd-<env>-filter-backup.json
aws logs delete-subscription-filter --log-group-name <LOG_GROUP> --filter-name <BFD filter, e.g. impl-perf-mon>
tofu plan -out=sub.tfplan && tofu apply sub.tfplan
```

Rollback = delete ours, `put-subscription-filter` BFD's back with the destination ARN from the backup.

| env | log group | BFD filter | status |
|---|---|---|---|
| test | `/bb/test/app/perf_mon.log` | `test-perf-mon` | swapped 2026-11-04 |
| sandbox | `/bb/impl/app/perf_mon.log` | `impl-perf-mon` | swapped 2026-11-23 |
| prod | `/bb/prod/app/perf_mon.log` | `prod-perf-mon` | swapped 2026-12-10 |

## Manual runs and reruns

The weekly run builds the week **before** the report date: `TARGET_DATE` any day → report date = that week's Monday,
window = the 7 days before it. It needs at least one `global_state_metrics` event in the window (logged daily by
`log_global_state_metrics` via scheduled-django-commands.yml).

```bash
aws lambda invoke --function-name bb-prod-insights-weekly-tables --cli-read-timeout 0 \
  --cli-binary-format raw-in-base64-out \
  --payload '{"REGION":"us-east-1","WORKGROUP":"bb2","DATABASE":"bb2","ENV":"impl","BASENAME_MAIN":"global_state","BASENAME_PER_APP":"global_state_per_app","TARGET_DATE":"2026-11-23","RETRY_SLEEP_SECONDS":"60","IS_LOCAL":true}' \
  /tmp/weekly-out.json && cat /tmp/weekly-out.json
```

- **Always `--cli-read-timeout 0`.** Without it the CLI retries after 60s and the Lambda runs twice → duplicate rows.
- Use the test function `bb-test-insights-weekly-tables` with `"ENV":"test"` in the test account.
- `IS_LOCAL` takes `true`/`false` (bool or string). The export only happens when `IS_LOCAL` is false **and** `EXPORT_TABLES` is set **and** the CDAP bucket is configured, so a hand-run without `EXPORT_TABLES` never exports.
- Lambda errors carry Athena's own failure reason. Athena failures get retried 3x; running out of Lambda time doesn't.

**Weeks are sticky.** If a report date already has a row, the run skips it. So a bad or partial week (feed outage,
duplicate replay, a run against half a week) stays until you remove it and rebuild. The CTAS tables aren't Iceberg,
so there's no `DELETE`: recreate the table without that week
(`CREATE TABLE ..._fixed AS SELECT * FROM ... WHERE report_date <> DATE 'X'`, then swap names), or for a fresh env
just `DROP TABLE` both tables and re-invoke per `TARGET_DATE`. Athena runs one statement per query.

**Replaying old logs** (when filling a feed gap): Firehose partitions by **arrival** time, so any replayed CloudWatch Logs envelopes land under today's `dt=`. Replay on the report Monday (UTC) so the weekly query scans the partition, and stop replay at the exact timestamp the live subscription filter took over to avoid duplicate events.

## Alarms (SNS `bb-{env}-api-cloudwatch-alarms`)

- `bb-prod-insights-weekly-tables-errors`: a weekly run failed. Rerun with `TARGET_DATE` for the missed week.
- `bb-{env}-insights-perf-mon-no-records`: no records into the Firehose for 3h. Usually the subscription filter
  is gone or lost its slot. Check the log group's filters first.

## CDAP export

The target bucket and KMS key live in SSM in the prod account, not in this repo:

```bash
aws ssm put-parameter --name /bb/prod/insights/cdap_export/bucket      --type String --value <cdap-export-bucket>
aws ssm put-parameter --name /bb/prod/insights/cdap_export/kms_key_arn --type String --value <cdap-export-kms-key-arn>
```

Both prod and sandbox read `/bb/prod/insights/cdap_export/*` (same account). With nothing there the export is off
everywhere, the lambda just logs that it skipped it. CDAP's 550-insights bucket and KMS key also have to trust
`bb-prod-insights-weekly-tables` (SSM `insights/lambda_role_arn` in cdap `config/prod.yml`).

**Both sandbox and prod export directly to CDAP.** Each environment exports only the files it owns (one writer per file): `sandbox` writes `latest_impl_global_state.csv` (live since 2026-12-02) and `prod` writes `latest_prod_global_state.csv` and `latest_prod_global_state_per_app.csv` (live since 2026-12-14). Weekly runs are currently staggered at 10:30 UTC (`sandbox`) and 10:40 UTC (`prod`) so they land after BFD's legacy 10:10 UTC schedule; once BFD's legacy account is shut down (2026-12-18), move `sandbox` back to 09:10 UTC and `prod` to 10:10 UTC.

Historical `*_global_state*` tables were seeded from BFD's historical exports into Athena before cutover so weekly `INSERT INTO` runs continue seamlessly without gaps.

## BFD archive (prod only, temporary)

`archive.tf` provisions `bb-prod-insights-bfd-archive-<acct>` (encrypted with our insights KMS key, versioned, transitioning objects over 128 KB under `bfd/` to `GLACIER_IR`) and an S3 Batch Operations role `bb-prod-insights-bfd-copy` for the one-off audit copy of BFD's legacy `bfd-insights-bb2-*` bucket before its 2026-12-18 shutdown. Source bucket and KMS key values are read from SSM under `/bb/prod/insights/bfd_archive/*`.

No object expiration rule is set by default. Once audit retention is finalized, either add a lifecycle expiration rule for unneeded prefixes or empty the bucket and set `bfd_archive_enabled = false`.

## Post-shutdown cleanup (after 2026-12-18)

1. Move `weekly_schedules` in `variables.tf` back to `sandbox` = `09:10 UTC` and `prod` = `10:10 UTC`.
2. Remove the temporary `/bb/prod/insights/bfd_archive/writer_role_arn` SSM parameter and re-apply `prod` to drop cross-account write grants.
3. Confirm BFD's legacy role has been removed from CDAP's 550-insights allowlist.

## Tests

```bash
cd ops/services/50-insights
python3 -m pytest lambda/tests
```

Covers report-date windows (same month, across months, across years, every day for several years), the
processor's event transform, Athena error/timeout handling and the export switch.
