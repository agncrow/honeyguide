## support: 4 workers x 1,250 slots, 100 runs kept open for 75 s, model calls take 1 s

| | |
|---|---|
| Runs | 2,402 started: 2,402 completed |
| Throughput | 31.7 runs/s, 94.9 model calls/s, 855 journal events/s (steady 60.1 s) |
| Run latency | p50 3.12 s, p95 3.15 s, p99 3.15 s (of which waiting for the model 3.0 s) |
| Queue wait | p50 0.03 s, p95 0.05 s, p99 0.06 s |
| Framework time per superstep | p50 11 ms, p95 21 ms, p99 26 ms |
| Per run | 3.0 supersteps, 3.0 model calls, 27.0 journal events, 16,561 journal bytes |
| Database | 422 transactions/s, 872 rows inserted/s, 1.21 MB/s WAL, 81 connections |
| CPU, % of one core | Postgres 11, workers 16, load generator 3; whole machine 8% busy |
| Runs in flight | 98 executing, 0 queued (mean) |
| Correctness | runs completed twice 0 |

| calls | total s | mean ms | statement |
|---:|---:|---:|---|
| 48,040 | 1.2 | 0.025 | `WITH bump AS ( UPDATE hg_runs SET next_seq = next_seq + $8, updated_at = $1 WHERE run_id = $2 AND lease_owner ` |
| 4,804 | 0.5 | 0.099 | `WITH cur AS ( SELECT pins FROM hg_runs WHERE run_id = $1 AND lease_owner = $2 AND lease_token = $3 FOR UPDATE ` |
| 6,266 | 0.3 | 0.048 | `WITH cand AS ( SELECT r.run_id, r.tenant_id, r.priority, r.created_at, ROW_NUMBER() OVER ( PARTITION BY r.tena` |
| 2,402 | 0.2 | 0.097 | `WITH bump AS ( UPDATE hg_runs SET next_seq = next_seq + $1, updated_at = $2, checkpoint = COALESCE(jsonb_set($` |
| 4,804 | 0.2 | 0.045 | `WITH bump AS ( UPDATE hg_runs SET next_seq = next_seq + $10, updated_at = $1, checkpoint = jsonb_set($2::jsonb` |
| 2,402 | 0.2 | 0.07 | `INSERT INTO hg_runs ( run_id, tenant_id, principal, account_id, workflow, workflow_version, status, mode, inpu` |
| 4,804 | 0.1 | 0.029 | `SELECT run_id, tenant_id, principal, account_id, workflow, workflow_version, status, mode, input, checkpoint, ` |
| 296 | 0.1 | 0.225 | `UPDATE hg_runs SET status = $12, lease_owner = $1, lease_token = lease_token + $13, lease_expires_at = $2, att` |
