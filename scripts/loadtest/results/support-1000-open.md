## support: 4 workers x 1,250 slots, 1,000 runs kept open for 90 s, model calls take 1 s

| | |
|---|---|
| Runs | 27,626 started: 27,626 completed |
| Throughput | 307.1 runs/s, 917.5 model calls/s, 8,274 journal events/s (steady 70.1 s) |
| Run latency | p50 3.18 s, p95 3.26 s, p99 3.31 s (of which waiting for the model 3.0 s) |
| Queue wait | p50 0.04 s, p95 0.08 s, p99 0.10 s |
| Framework time per superstep | p50 22 ms, p95 65 ms, p99 95 ms |
| Per run | 3.0 supersteps, 3.0 model calls, 27.0 journal events, 16,510 journal bytes |
| Database | 3,067 transactions/s, 8,586 rows inserted/s, 12.76 MB/s WAL, 114 connections |
| CPU, % of one core | Postgres 97, workers 133, load generator 18; whole machine 63% busy |
| Runs in flight | 961 executing, 11 queued (mean) |
| Correctness | runs completed twice 0 |

| calls | total s | mean ms | statement |
|---:|---:|---:|---|
| 552,520 | 16.4 | 0.03 | `WITH bump AS ( UPDATE hg_runs SET next_seq = next_seq + $8, updated_at = $1 WHERE run_id = $2 AND lease_owner ` |
| 55,252 | 7.0 | 0.127 | `WITH cur AS ( SELECT pins FROM hg_runs WHERE run_id = $1 AND lease_owner = $2 AND lease_token = $3 FOR UPDATE ` |
| 27,626 | 3.0 | 0.11 | `WITH bump AS ( UPDATE hg_runs SET next_seq = next_seq + $1, updated_at = $2, checkpoint = COALESCE(jsonb_set($` |
| 55,252 | 3.0 | 0.054 | `WITH bump AS ( UPDATE hg_runs SET next_seq = next_seq + $10, updated_at = $1, checkpoint = jsonb_set($2::jsonb` |
| 27,626 | 2.9 | 0.105 | `INSERT INTO hg_runs ( run_id, tenant_id, principal, account_id, workflow, workflow_version, status, mode, inpu` |
| 8,993 | 2.8 | 0.309 | `WITH cand AS ( SELECT r.run_id, r.tenant_id, r.priority, r.created_at, ROW_NUMBER() OVER ( PARTITION BY r.tena` |
| 4,077 | 2.3 | 0.571 | `UPDATE hg_runs SET status = $12, lease_owner = $1, lease_token = lease_token + $13, lease_expires_at = $2, att` |
| 55,252 | 1.9 | 0.035 | `SELECT run_id, tenant_id, principal, account_id, workflow, workflow_version, status, mode, input, checkpoint, ` |
