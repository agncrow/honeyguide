## support: 4 workers x 1,250 slots, a burst of 5,000 runs, model calls take 1 s

| | |
|---|---|
| Runs | 5,000 started: 5,000 completed |
| Throughput | 130.7 runs/s, 392.2 model calls/s, 3,530 journal events/s (steady 38.2 s) |
| Run latency | p50 27.84 s, p95 33.18 s, p99 34.76 s (of which waiting for the model 3.0 s) |
| Queue wait | p50 0.13 s, p95 0.64 s, p99 2.59 s |
| Framework time per superstep | p50 6139 ms, p95 15231 ms, p99 19280 ms |
| Per run | 3.0 supersteps, 3.0 model calls, 27.0 journal events, 16,559 journal bytes |
| Database | 7,524 transactions/s, 3,618 rows inserted/s, 5.56 MB/s WAL, 113 connections |
| CPU, % of one core | Postgres 151, workers 208, load generator 10; whole machine 95% busy |
| Runs in flight | 3,556 executing, 111 queued (mean) |
| Correctness | runs completed twice 0 |

| calls | total s | mean ms | statement |
|---:|---:|---:|---|
| 100,000 | 12.4 | 0.124 | `WITH bump AS ( UPDATE hg_runs SET next_seq = next_seq + $8, updated_at = $1 WHERE run_id = $2 AND lease_owner ` |
| 25,000 | 2.5 | 0.101 | `UPDATE hg_runs SET next_seq = next_seq + $1, updated_at = $2 WHERE run_id = $3 AND lease_owner = $4 AND lease_` |
| 95 | 1.1 | 11.778 | `WITH running AS ( SELECT tenant_id, COUNT(*) AS c FROM hg_runs WHERE status = $5 AND lease_expires_at >= $1 GR` |
| 30,000 | 0.9 | 0.029 | `INSERT INTO hg_journal (run_id, seq, ts, type, visit, payload) VALUES ($1, $2, $3, $4, $5, $6)` |
| 10,000 | 0.8 | 0.081 | `UPDATE hg_runs SET pins = $1 WHERE run_id = $2` |
| 10,000 | 0.6 | 0.064 | `UPDATE hg_runs SET checkpoint = $1, usage = $2 WHERE run_id = $3` |
| 12 | 0.6 | 49.422 | `UPDATE hg_runs SET lease_expires_at = $1 WHERE lease_owner = $2 AND status = $3 RETURNING run_id, lease_token,` |
| 145,390 | 0.6 | 0.004 | `RESET ALL` |
