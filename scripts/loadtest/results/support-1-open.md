## support: 4 workers x 1,250 slots, 1 runs kept open for 60 s, model calls take 1 s

| | |
|---|---|
| Runs | 18 started: 18 completed |
| Throughput | 0.3 runs/s, 0.8 model calls/s, 8 journal events/s (steady 50.1 s) |
| Run latency | p50 3.48 s, p95 3.51 s, p99 3.52 s (of which waiting for the model 3.0 s) |
| Queue wait | p50 0.39 s, p95 0.42 s, p99 0.42 s |
| Framework time per superstep | p50 10 ms, p95 22 ms, p99 24 ms |
| Per run | 3.0 supersteps, 3.0 model calls, 27.0 journal events, 21,390 journal bytes |
| Database | 67 transactions/s, 9 rows inserted/s, 0.01 MB/s WAL, 10 connections |
| CPU, % of one core | Postgres 2, workers 2, load generator 1; whole machine 2% busy |
| Runs in flight | 1 executing, 0 queued (mean) |
| Correctness | runs completed twice 0 |

| calls | total s | mean ms | statement |
|---:|---:|---:|---|
| 516 | 0.0 | 0.064 | `WITH running AS ( SELECT tenant_id, COUNT(*) AS c FROM hg_runs WHERE status = $5 AND lease_expires_at >= $1 GR` |
| 360 | 0.0 | 0.056 | `WITH bump AS ( UPDATE hg_runs SET next_seq = next_seq + $8, updated_at = $1 WHERE run_id = $2 AND lease_owner ` |
| 2,118 | 0.0 | 0.005 | `RESET ALL` |
| 2,118 | 0.0 | 0.003 | `SELECT pg_advisory_unlock_all()` |
| 90 | 0.0 | 0.041 | `UPDATE hg_runs SET next_seq = next_seq + $1, updated_at = $2 WHERE run_id = $3 AND lease_owner = $4 AND lease_` |
| 49 | 0.0 | 0.061 | `UPDATE hg_runs SET status = $5, lease_owner = $1, lease_token = lease_token + $6, lease_expires_at = $2, attem` |
| 260 | 0.0 | 0.01 | `SELECT * FROM hg_schedules WHERE enabled = $3 AND next_fire_at <= $1 ORDER BY next_fire_at LIMIT $2` |
| 108 | 0.0 | 0.018 | `INSERT INTO hg_journal (run_id, seq, ts, type, visit, payload) VALUES ($1, $2, $3, $4, $5, $6)` |
