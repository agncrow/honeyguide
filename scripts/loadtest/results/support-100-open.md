## support: 4 workers x 1,250 slots, 100 runs kept open for 75 s, model calls take 1 s

| | |
|---|---|
| Runs | 2,151 started: 2,151 completed |
| Throughput | 27.5 runs/s, 84.6 model calls/s, 752 journal events/s (steady 60.1 s) |
| Run latency | p50 3.48 s, p95 3.73 s, p99 3.92 s (of which waiting for the model 3.0 s) |
| Queue wait | p50 0.16 s, p95 0.38 s, p99 0.50 s |
| Framework time per superstep | p50 58 ms, p95 157 ms, p99 208 ms |
| Per run | 3.0 supersteps, 3.0 model calls, 27.0 journal events, 16,654 journal bytes |
| Database | 1,706 transactions/s, 801 rows inserted/s, 1.17 MB/s WAL, 114 connections |
| CPU, % of one core | Postgres 30, workers 38, load generator 4; whole machine 19% busy |
| Runs in flight | 91 executing, 6 queued (mean) |
| Correctness | runs completed twice 0 |

| calls | total s | mean ms | statement |
|---:|---:|---:|---|
| 43,020 | 2.5 | 0.058 | `WITH bump AS ( UPDATE hg_runs SET next_seq = next_seq + $8, updated_at = $1 WHERE run_id = $2 AND lease_owner ` |
| 10,755 | 0.4 | 0.039 | `UPDATE hg_runs SET next_seq = next_seq + $1, updated_at = $2 WHERE run_id = $3 AND lease_owner = $4 AND lease_` |
| 64,358 | 0.2 | 0.004 | `RESET ALL` |
| 12,906 | 0.2 | 0.017 | `INSERT INTO hg_journal (run_id, seq, ts, type, visit, payload) VALUES ($1, $2, $3, $4, $5, $6)` |
| 4,302 | 0.2 | 0.039 | `UPDATE hg_runs SET checkpoint = $1, usage = $2 WHERE run_id = $3` |
| 636 | 0.2 | 0.263 | `WITH running AS ( SELECT tenant_id, COUNT(*) AS c FROM hg_runs WHERE status = $5 AND lease_expires_at >= $1 GR` |
| 4,302 | 0.2 | 0.035 | `UPDATE hg_runs SET pins = $1 WHERE run_id = $2` |
| 2,151 | 0.1 | 0.068 | `INSERT INTO hg_runs ( run_id, tenant_id, principal, account_id, workflow, workflow_version, status, mode, inpu` |
