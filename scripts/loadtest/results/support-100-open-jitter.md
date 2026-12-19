## support: 4 workers x 1,250 slots, 100 runs kept open for 75 s, model calls take 1 s ± 50%

| | |
|---|---|
| Runs | 2,441 started: 2,441 completed |
| Throughput | 31.9 runs/s, 95.8 model calls/s, 862 journal events/s (steady 60.1 s) |
| Run latency | p50 3.06 s, p95 3.88 s, p99 4.18 s (of which waiting for the model 3.0 s) |
| Queue wait | p50 0.01 s, p95 0.03 s, p99 0.04 s |
| Framework time per superstep | p50 4 ms, p95 12 ms, p99 14 ms |
| Per run | 3.0 supersteps, 3.0 model calls, 27.0 journal events, 16,616 journal bytes |
| Database | 793 transactions/s, 901 rows inserted/s, 1.26 MB/s WAL, 73 connections |
| CPU, % of one core | Postgres 17, workers 29, load generator 3; whole machine 14% busy |
| Runs in flight | 98 executing, 0 queued (mean) |
| Correctness | runs completed twice 0 |

| calls | total s | mean ms | statement |
|---:|---:|---:|---|
| 48,820 | 1.8 | 0.037 | `WITH bump AS ( UPDATE hg_runs SET next_seq = next_seq + $8, updated_at = $1 WHERE run_id = $2 AND lease_owner ` |
| 6,192 | 0.4 | 0.063 | `WITH cand AS ( SELECT r.run_id, r.tenant_id, r.priority, r.created_at, ROW_NUMBER() OVER ( PARTITION BY r.tena` |
| 4,882 | 0.3 | 0.063 | `WITH cur AS ( SELECT pins FROM hg_runs WHERE run_id = $1 AND lease_owner = $2 AND lease_token = $3 FOR UPDATE ` |
| 4,882 | 0.3 | 0.059 | `WITH bump AS ( UPDATE hg_runs SET next_seq = next_seq + $10, updated_at = $1, checkpoint = jsonb_set($2::jsonb` |
| 2,441 | 0.3 | 0.112 | `WITH bump AS ( UPDATE hg_runs SET next_seq = next_seq + $1, updated_at = $2, checkpoint = COALESCE(jsonb_set($` |
| 2,441 | 0.1 | 0.059 | `INSERT INTO hg_runs ( run_id, tenant_id, principal, account_id, workflow, workflow_version, status, mode, inpu` |
| 4,882 | 0.1 | 0.029 | `SELECT run_id, tenant_id, principal, account_id, workflow, workflow_version, status, mode, input, checkpoint, ` |
| 2,441 | 0.0 | 0.019 | `INSERT INTO hg_journal (run_id, seq, ts, type, visit, payload) VALUES ($1, $5, $2, $3, $6, $4)` |
