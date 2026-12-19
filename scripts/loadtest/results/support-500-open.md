## support: 4 workers x 1,250 slots, 500 runs kept open for 90 s, model calls take 1 s

| | |
|---|---|
| Runs | 14,073 started: 14,073 completed |
| Throughput | 155.4 runs/s, 467.0 model calls/s, 4,199 journal events/s (steady 70.1 s) |
| Run latency | p50 3.14 s, p95 3.18 s, p99 3.20 s (of which waiting for the model 3.0 s) |
| Queue wait | p50 0.03 s, p95 0.07 s, p99 0.09 s |
| Framework time per superstep | p50 14 ms, p95 32 ms, p99 43 ms |
| Per run | 3.0 supersteps, 3.0 model calls, 27.0 journal events, 16,513 journal bytes |
| Database | 1,709 transactions/s, 4,393 rows inserted/s, 6.34 MB/s WAL, 114 connections |
| CPU, % of one core | Postgres 61, workers 70, load generator 10; whole machine 36% busy |
| Runs in flight | 484 executing, 4 queued (mean) |
| Correctness | runs completed twice 0 |

| calls | total s | mean ms | statement |
|---:|---:|---:|---|
| 281,460 | 7.6 | 0.027 | `WITH bump AS ( UPDATE hg_runs SET next_seq = next_seq + $8, updated_at = $1 WHERE run_id = $2 AND lease_owner ` |
| 8,075 | 4.3 | 0.531 | `WITH cand AS ( SELECT r.run_id, r.tenant_id, r.priority, r.created_at, ROW_NUMBER() OVER ( PARTITION BY r.tena` |
| 28,146 | 3.0 | 0.106 | `WITH cur AS ( SELECT pins FROM hg_runs WHERE run_id = $1 AND lease_owner = $2 AND lease_token = $3 FOR UPDATE ` |
| 2,035 | 2.4 | 1.176 | `UPDATE hg_runs SET status = $12, lease_owner = $1, lease_token = lease_token + $13, lease_expires_at = $2, att` |
| 28,146 | 1.4 | 0.05 | `WITH bump AS ( UPDATE hg_runs SET next_seq = next_seq + $10, updated_at = $1, checkpoint = jsonb_set($2::jsonb` |
| 14,073 | 1.4 | 0.097 | `WITH bump AS ( UPDATE hg_runs SET next_seq = next_seq + $1, updated_at = $2, checkpoint = COALESCE(jsonb_set($` |
| 14,073 | 1.3 | 0.094 | `INSERT INTO hg_runs ( run_id, tenant_id, principal, account_id, workflow, workflow_version, status, mode, inpu` |
| 28,146 | 0.9 | 0.033 | `SELECT run_id, tenant_id, principal, account_id, workflow, workflow_version, status, mode, input, checkpoint, ` |
