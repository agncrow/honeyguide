## support: 4 workers x 1,250 slots, 5,000 runs kept open for 200 s (reached over 60 s), model calls take 20 s

| | |
|---|---|
| Runs | 16,468 started: 16,468 completed |
| Throughput | 82.1 runs/s, 246.9 model calls/s, 2,219 journal events/s (steady 100.1 s) |
| Run latency | p50 60.69 s, p95 61.05 s, p99 61.32 s (of which waiting for the model 60.0 s) |
| Queue wait | p50 0.29 s, p95 0.49 s, p99 0.63 s |
| Framework time per superstep | p50 65 ms, p95 261 ms, p99 419 ms |
| Per run | 3.0 supersteps, 3.0 model calls, 27.0 journal events, 16,457 journal bytes |
| Database | 4,804 transactions/s, 2,299 rows inserted/s, 3.95 MB/s WAL, 113 connections |
| CPU, % of one core | Postgres 99, workers 127, load generator 9; whole machine 60% busy |
| Runs in flight | 4,972 executing, 24 queued (mean) |
| Correctness | runs completed twice 0 |

| calls | total s | mean ms | statement |
|---:|---:|---:|---|
| 329,360 | 25.2 | 0.077 | `WITH bump AS ( UPDATE hg_runs SET next_seq = next_seq + $8, updated_at = $1 WHERE run_id = $2 AND lease_owner ` |
| 1,776 | 18.1 | 10.165 | `WITH running AS ( SELECT tenant_id, COUNT(*) AS c FROM hg_runs WHERE status = $5 AND lease_expires_at >= $1 GR` |
| 82,340 | 4.2 | 0.05 | `UPDATE hg_runs SET next_seq = next_seq + $1, updated_at = $2 WHERE run_id = $3 AND lease_owner = $4 AND lease_` |
| 98,808 | 2.1 | 0.021 | `INSERT INTO hg_journal (run_id, seq, ts, type, visit, payload) VALUES ($1, $2, $3, $4, $5, $6)` |
| 483,031 | 2.0 | 0.004 | `RESET ALL` |
| 104 | 1.9 | 18.191 | `UPDATE hg_runs SET lease_expires_at = $1 WHERE lease_owner = $2 AND status = $3 RETURNING run_id, lease_token,` |
| 32,936 | 1.9 | 0.057 | `UPDATE hg_runs SET pins = $1 WHERE run_id = $2` |
| 32,936 | 1.6 | 0.049 | `UPDATE hg_runs SET checkpoint = $1, usage = $2 WHERE run_id = $3` |
