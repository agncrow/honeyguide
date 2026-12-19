## support: 4 workers x 1,250 slots, 2,000 runs kept open for 160 s (reached over 30 s), model calls take 10 s, 2 worker(s) killed

| | |
|---|---|
| Runs | 9,460 started: 9,460 completed |
| Throughput | 55.8 runs/s, 175.4 model calls/s, 1,538 journal events/s (steady 110.1 s) |
| Run latency | p50 30.11 s, p95 65.30 s, p99 69.27 s (of which waiting for the model 30.0 s) |
| Queue wait | p50 0.01 s, p95 0.05 s, p99 0.09 s |
| Framework time per superstep | p50 10 ms, p95 33 ms, p99 78 ms |
| Per run | 3.0 supersteps, 3.0 model calls, 27.0 journal events, 16,784 journal bytes |
| Database | 685 transactions/s, 1,584 rows inserted/s, 2.59 MB/s WAL, 108 connections |
| CPU, % of one core | Postgres 26, workers 28, load generator 4; whole machine 16% busy |
| Runs in flight | 1,995 executing, 1 queued (mean) |
| Correctness | runs completed twice 0 |
| Worker 0 killed at 70 s | held 459 runs; taken over after p50 29.9 s, p95 30.3 s, p99 30.4 s; final status 459 completed; in-flight calls made again 459 |
| Worker 1 killed at 110 s | held 458 runs; taken over after p50 30.8 s, p95 31.3 s, p99 31.3 s; final status 458 completed; in-flight calls made again 458 |

| calls | total s | mean ms | statement |
|---:|---:|---:|---|
| 269 | 5.7 | 21.193 | `WITH cand AS ( SELECT r.run_id, r.tenant_id, r.priority, r.created_at, ROW_NUMBER() OVER ( PARTITION BY r.tena` |
| 192,868 | 4.7 | 0.024 | `WITH bump AS ( UPDATE hg_runs SET next_seq = next_seq + $8, updated_at = $1 WHERE run_id = $2 AND lease_owner ` |
| 18,920 | 1.9 | 0.101 | `WITH cur AS ( SELECT pins FROM hg_runs WHERE run_id = $1 AND lease_owner = $2 AND lease_token = $3 FOR UPDATE ` |
| 14,571 | 0.9 | 0.059 | `WITH cand AS ( SELECT r.run_id, r.tenant_id, r.priority, r.created_at, ROW_NUMBER() OVER ( PARTITION BY r.tena` |
| 9,460 | 0.8 | 0.083 | `WITH bump AS ( UPDATE hg_runs SET next_seq = next_seq + $1, updated_at = $2, checkpoint = COALESCE(jsonb_set($` |
| 18,920 | 0.8 | 0.041 | `WITH bump AS ( UPDATE hg_runs SET next_seq = next_seq + $10, updated_at = $1, checkpoint = jsonb_set($2::jsonb` |
| 74 | 0.6 | 8.657 | `WITH mine AS ( SELECT run_id FROM hg_runs WHERE lease_owner = $1 AND status = $3 ORDER BY run_id FOR UPDATE ) ` |
| 9,460 | 0.6 | 0.064 | `INSERT INTO hg_runs ( run_id, tenant_id, principal, account_id, workflow, workflow_version, status, mode, inpu` |
