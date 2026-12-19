## support: 4 workers x 1,250 slots, 500 runs kept open for 90 s, model calls take 1 s

| | |
|---|---|
| Runs | 10,430 started: 10,430 completed |
| Throughput | 112.8 runs/s, 339.8 model calls/s, 3,052 journal events/s (steady 70.1 s) |
| Run latency | p50 4.08 s, p95 5.86 s, p99 6.79 s (of which waiting for the model 3.0 s) |
| Queue wait | p50 0.12 s, p95 0.40 s, p99 0.45 s |
| Framework time per superstep | p50 209 ms, p95 854 ms, p99 1331 ms |
| Per run | 3.0 supersteps, 3.0 model calls, 27.0 journal events, 16,498 journal bytes |
| Database | 6,600 transactions/s, 3,167 rows inserted/s, 5.02 MB/s WAL, 114 connections |
| CPU, % of one core | Postgres 144, workers 170, load generator 12; whole machine 83% busy |
| Runs in flight | 471 executing, 16 queued (mean) |
| Correctness | runs completed twice 0 |

| calls | total s | mean ms | statement |
|---:|---:|---:|---|
| 208,600 | 17.5 | 0.084 | `WITH bump AS ( UPDATE hg_runs SET next_seq = next_seq + $8, updated_at = $1 WHERE run_id = $2 AND lease_owner ` |
| 694 | 8.9 | 12.829 | `WITH running AS ( SELECT tenant_id, COUNT(*) AS c FROM hg_runs WHERE status = $5 AND lease_expires_at >= $1 GR` |
| 52,150 | 3.2 | 0.06 | `UPDATE hg_runs SET next_seq = next_seq + $1, updated_at = $2 WHERE run_id = $3 AND lease_owner = $4 AND lease_` |
| 62,580 | 1.6 | 0.025 | `INSERT INTO hg_journal (run_id, seq, ts, type, visit, payload) VALUES ($1, $2, $3, $4, $5, $6)` |
| 20,860 | 1.3 | 0.062 | `UPDATE hg_runs SET checkpoint = $1, usage = $2 WHERE run_id = $3` |
| 304,507 | 1.3 | 0.004 | `RESET ALL` |
| 10,430 | 1.2 | 0.115 | `INSERT INTO hg_runs ( run_id, tenant_id, principal, account_id, workflow, workflow_version, status, mode, inpu` |
| 20,860 | 1.2 | 0.055 | `UPDATE hg_runs SET pins = $1 WHERE run_id = $2` |
