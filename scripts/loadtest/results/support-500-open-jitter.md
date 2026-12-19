## support: 4 workers x 1,250 slots, 500 runs kept open for 90 s, model calls take 1 s ± 50%

| | |
|---|---|
| Runs | 14,365 started: 14,365 completed |
| Throughput | 157.4 runs/s, 472.8 model calls/s, 4,253 journal events/s (steady 70 s) |
| Run latency | p50 3.11 s, p95 3.94 s, p99 4.22 s (of which waiting for the model 3.0 s) |
| Queue wait | p50 0.02 s, p95 0.04 s, p99 0.05 s |
| Framework time per superstep | p50 8 ms, p95 27 ms, p99 39 ms |
| Per run | 3.0 supersteps, 3.0 model calls, 27.0 journal events, 16,689 journal bytes |
| Database | 3,155 transactions/s, 4,435 rows inserted/s, 6.09 MB/s WAL, 85 connections |
| CPU, % of one core | Postgres 83, workers 130, load generator 10; whole machine 57% busy |
| Runs in flight | 488 executing, 2 queued (mean) |
| Correctness | runs completed twice 0 |

| calls | total s | mean ms | statement |
|---:|---:|---:|---|
| 287,300 | 12.3 | 0.043 | `WITH bump AS ( UPDATE hg_runs SET next_seq = next_seq + $8, updated_at = $1 WHERE run_id = $2 AND lease_owner ` |
| 28,730 | 2.4 | 0.084 | `WITH cur AS ( SELECT pins FROM hg_runs WHERE run_id = $1 AND lease_owner = $2 AND lease_token = $3 FOR UPDATE ` |
| 28,730 | 2.4 | 0.082 | `WITH bump AS ( UPDATE hg_runs SET next_seq = next_seq + $10, updated_at = $1, checkpoint = jsonb_set($2::jsonb` |
| 14,365 | 2.1 | 0.145 | `WITH bump AS ( UPDATE hg_runs SET next_seq = next_seq + $1, updated_at = $2, checkpoint = COALESCE(jsonb_set($` |
| 14,365 | 1.6 | 0.112 | `INSERT INTO hg_runs ( run_id, tenant_id, principal, account_id, workflow, workflow_version, status, mode, inpu` |
| 28,730 | 1.0 | 0.035 | `SELECT run_id, tenant_id, principal, account_id, workflow, workflow_version, status, mode, input, checkpoint, ` |
| 8,191 | 0.8 | 0.098 | `WITH cand AS ( SELECT r.run_id, r.tenant_id, r.priority, r.created_at, ROW_NUMBER() OVER ( PARTITION BY r.tena` |
| 14,365 | 0.6 | 0.042 | `INSERT INTO hg_journal (run_id, seq, ts, type, visit, payload) VALUES ($1, $5, $2, $3, $6, $4)` |
