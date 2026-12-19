## support: 4 workers x 1,250 slots, a burst of 5,000 runs, model calls take 1 s

| | |
|---|---|
| Runs | 5,000 started: 5,000 completed |
| Throughput | 364.3 runs/s, 1092.9 model calls/s, 9,836 journal events/s (steady 13.7 s) |
| Run latency | p50 6.83 s, p95 9.02 s, p99 9.14 s (of which waiting for the model 3.0 s) |
| Queue wait | p50 3.70 s, p95 5.91 s, p99 6.04 s |
| Framework time per superstep | p50 33 ms, p95 280 ms, p99 361 ms |
| Per run | 3.0 supersteps, 3.0 model calls, 27.0 journal events, 16,612 journal bytes |
| Database | 3,150 transactions/s, 9,602 rows inserted/s, 13.78 MB/s WAL, 113 connections |
| CPU, % of one core | Postgres 125, workers 130, load generator 15; whole machine 76% busy |
| Runs in flight | 1,229 executing, 1,137 queued (mean) |
| Correctness | runs completed twice 0 |

| calls | total s | mean ms | statement |
|---:|---:|---:|---|
| 1,319 | 5.7 | 4.309 | `WITH cand AS ( SELECT r.run_id, r.tenant_id, r.priority, r.created_at, ROW_NUMBER() OVER ( PARTITION BY r.tena` |
| 100,000 | 2.7 | 0.027 | `WITH bump AS ( UPDATE hg_runs SET next_seq = next_seq + $8, updated_at = $1 WHERE run_id = $2 AND lease_owner ` |
| 10,000 | 1.2 | 0.122 | `WITH cur AS ( SELECT pins FROM hg_runs WHERE run_id = $1 AND lease_owner = $2 AND lease_token = $3 FOR UPDATE ` |
| 1,000 | 1.2 | 1.207 | `UPDATE hg_runs SET status = $12, lease_owner = $1, lease_token = lease_token + $13, lease_expires_at = $2, att` |
| 10,000 | 0.5 | 0.049 | `WITH bump AS ( UPDATE hg_runs SET next_seq = next_seq + $10, updated_at = $1, checkpoint = jsonb_set($2::jsonb` |
| 5,000 | 0.5 | 0.095 | `WITH bump AS ( UPDATE hg_runs SET next_seq = next_seq + $1, updated_at = $2, checkpoint = COALESCE(jsonb_set($` |
| 10,000 | 0.3 | 0.032 | `SELECT run_id, tenant_id, principal, account_id, workflow, workflow_version, status, mode, input, checkpoint, ` |
| 5,000 | 0.3 | 0.055 | `INSERT INTO hg_runs ( run_id, tenant_id, principal, account_id, workflow, workflow_version, status, mode, inpu` |
