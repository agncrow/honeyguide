## leads: 4 workers x 1,250 slots, 400 runs kept open for 150 s (reached over 30 s), model calls take 10 s, 2 worker(s) killed

| | |
|---|---|
| Runs | 1,497 started: 1,497 completed |
| Throughput | 9.4 runs/s, 34.7 model calls/s, 539 journal events/s (steady 105 s) |
| Run latency | p50 40.10 s, p95 75.72 s, p99 79.90 s (of which waiting for the model 35.468 s) |
| Queue wait | p50 0.01 s, p95 0.03 s, p99 0.05 s |
| Framework time per superstep | p50 19 ms, p95 78 ms, p99 182 ms |
| Per run | 4.0 supersteps, 3.5 model calls, 57.1 journal events, 46,257 journal bytes |
| Database | 1,003 transactions/s, 764 rows inserted/s, 1.08 MB/s WAL, 89 connections |
| CPU, % of one core | Postgres 20, workers 36, load generator 2; whole machine 16% busy |
| Runs in flight | 399 executing, 0 queued (mean) |
| Correctness | runs completed twice 0, completed runs checked 1,497, runs that assigned their lead 824, crm writes 2,321, leads written more than once 0, leads missing a write 0 |
| Worker 0 killed at 70 s | held 111 runs; taken over after p50 31.6 s, p95 31.7 s, p99 31.7 s; final status 111 completed; in-flight calls made again 111 |
| Worker 2 killed at 100 s | held 79 runs; taken over after p50 29.5 s, p95 29.5 s, p99 29.8 s; final status 79 completed; in-flight calls made again 79 |

| calls | total s | mean ms | statement |
|---:|---:|---:|---|
| 74,346 | 3.0 | 0.041 | `WITH bump AS ( UPDATE hg_runs SET next_seq = next_seq + $8, updated_at = $1 WHERE run_id = $2 AND lease_owner ` |
| 4,642 | 1.0 | 0.216 | `SELECT COUNT(*) FROM hg_actions WHERE tenant_id = $1 AND reserved_at >= $2 AND state IN ($3, $4, $5, $6, $7, $` |
| 4,666 | 0.9 | 0.184 | `SELECT pg_advisory_xact_lock($1)` |
| 4,642 | 0.8 | 0.166 | `SELECT COUNT(*) FROM hg_actions WHERE tenant_id = $1 AND workflow = $2 AND reserved_at >= $3 AND state IN ($4,` |
| 4,491 | 0.6 | 0.144 | `WITH bump AS ( UPDATE hg_runs SET next_seq = next_seq + $10, updated_at = $1, checkpoint = jsonb_set($2::jsonb` |
| 16,247 | 0.5 | 0.03 | `SELECT * FROM hg_actions WHERE action_id = $1` |
| 1,497 | 0.4 | 0.277 | `WITH bump AS ( UPDATE hg_runs SET next_seq = next_seq + $1, updated_at = $2, checkpoint = COALESCE(jsonb_set($` |
| 14,447 | 0.4 | 0.028 | `WITH cand AS ( SELECT r.run_id, r.tenant_id, r.priority, r.created_at, ROW_NUMBER() OVER ( PARTITION BY r.tena` |
