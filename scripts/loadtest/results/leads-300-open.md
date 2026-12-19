## leads: 4 workers x 1,250 slots, 300 runs kept open for 90 s, model calls take 1 s

| | |
|---|---|
| Runs | 5,577 started: 5,577 completed |
| Throughput | 60.9 runs/s, 215.6 model calls/s, 3,477 journal events/s (steady 70.1 s) |
| Run latency | p50 4.90 s, p95 6.29 s, p99 6.75 s (of which waiting for the model 3.55 s) |
| Queue wait | p50 0.02 s, p95 0.06 s, p99 0.08 s |
| Framework time per superstep | p50 202 ms, p95 948 ms, p99 1339 ms |
| Per run | 4.0 supersteps, 3.5 model calls, 57.1 journal events, 45,628 journal bytes |
| Database | 4,530 transactions/s, 5,024 rows inserted/s, 7.58 MB/s WAL, 113 connections |
| CPU, % of one core | Postgres 168, workers 204, load generator 6; whole machine 95% busy |
| Runs in flight | 294 executing, 1 queued (mean) |
| Correctness | runs completed twice 0, completed runs checked 5,577, runs that assigned their lead 3,068, crm writes 8,645, leads written more than once 0, leads missing a write 0 |

| calls | total s | mean ms | statement |
|---:|---:|---:|---|
| 17,306 | 49.3 | 2.847 | `SELECT pg_advisory_xact_lock($1)` |
| 17,290 | 22.8 | 1.319 | `SELECT COUNT(*) FROM hg_actions WHERE tenant_id = $1 AND workflow = $2 AND reserved_at >= $3 AND state IN ($4,` |
| 17,290 | 19.2 | 1.109 | `SELECT COUNT(*) FROM hg_actions WHERE tenant_id = $1 AND reserved_at >= $2 AND state IN ($3, $4, $5, $6, $7, $` |
| 274,118 | 15.2 | 0.056 | `WITH bump AS ( UPDATE hg_runs SET next_seq = next_seq + $8, updated_at = $1 WHERE run_id = $2 AND lease_owner ` |
| 16,731 | 3.5 | 0.207 | `WITH bump AS ( UPDATE hg_runs SET next_seq = next_seq + $10, updated_at = $1, checkpoint = jsonb_set($2::jsonb` |
| 77,805 | 3.3 | 0.042 | `INSERT INTO hg_action_events (action_id, ts, stage, data) VALUES ($1, $2, $3, $4)` |
| 60,515 | 3.1 | 0.051 | `SELECT * FROM hg_actions WHERE action_id = $1` |
| 5,577 | 2.3 | 0.417 | `WITH bump AS ( UPDATE hg_runs SET next_seq = next_seq + $1, updated_at = $2, checkpoint = COALESCE(jsonb_set($` |
