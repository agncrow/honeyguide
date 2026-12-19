## support: 4 workers x 1,250 slots, 5,000 runs kept open for 200 s (reached over 60 s), model calls take 20 s

| | |
|---|---|
| Runs | 16,613 started: 16,613 completed |
| Throughput | 83.0 runs/s, 249.2 model calls/s, 2,242 journal events/s (steady 100 s) |
| Run latency | p50 60.12 s, p95 60.18 s, p99 60.30 s (of which waiting for the model 60.0 s) |
| Queue wait | p50 0.03 s, p95 0.07 s, p99 0.10 s |
| Framework time per superstep | p50 10 ms, p95 25 ms, p99 92 ms |
| Per run | 3.0 supersteps, 3.0 model calls, 27.0 journal events, 16,478 journal bytes |
| Database | 1,029 transactions/s, 2,319 rows inserted/s, 3.99 MB/s WAL, 102 connections |
| CPU, % of one core | Postgres 38, workers 63, load generator 6; whole machine 28% busy |
| Runs in flight | 4,992 executing, 2 queued (mean) |
| Correctness | runs completed twice 0 |

| calls | total s | mean ms | statement |
|---:|---:|---:|---|
| 216 | 13.8 | 64.014 | `WITH cand AS ( SELECT r.run_id, r.tenant_id, r.priority, r.created_at, ROW_NUMBER() OVER ( PARTITION BY r.tena` |
| 332,260 | 9.1 | 0.028 | `WITH bump AS ( UPDATE hg_runs SET next_seq = next_seq + $8, updated_at = $1 WHERE run_id = $2 AND lease_owner ` |
| 33,226 | 3.6 | 0.108 | `WITH cur AS ( SELECT pins FROM hg_runs WHERE run_id = $1 AND lease_owner = $2 AND lease_token = $3 FOR UPDATE ` |
| 104 | 1.9 | 18.283 | `WITH mine AS ( SELECT run_id FROM hg_runs WHERE lease_owner = $1 AND status = $3 ORDER BY run_id FOR UPDATE ) ` |
| 33,226 | 1.6 | 0.047 | `WITH bump AS ( UPDATE hg_runs SET next_seq = next_seq + $10, updated_at = $1, checkpoint = jsonb_set($2::jsonb` |
| 16,613 | 1.5 | 0.092 | `WITH bump AS ( UPDATE hg_runs SET next_seq = next_seq + $1, updated_at = $2, checkpoint = COALESCE(jsonb_set($` |
| 16,613 | 1.2 | 0.069 | `INSERT INTO hg_runs ( run_id, tenant_id, principal, account_id, workflow, workflow_version, status, mode, inpu` |
| 15,198 | 1.1 | 0.073 | `WITH cand AS ( SELECT r.run_id, r.tenant_id, r.priority, r.created_at, ROW_NUMBER() OVER ( PARTITION BY r.tena` |
