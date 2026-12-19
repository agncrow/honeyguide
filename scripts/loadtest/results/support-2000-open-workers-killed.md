## support: 4 workers x 1,250 slots, 2,000 runs kept open for 160 s (reached over 30 s), model calls take 10 s, 2 worker(s) killed

| | |
|---|---|
| Runs | 8,902 started: 8,902 completed |
| Throughput | 50.9 runs/s, 163.8 model calls/s, 1,422 journal events/s (steady 110.1 s) |
| Run latency | p50 30.44 s, p95 98.97 s, p99 110.12 s (of which waiting for the model 30.0 s) |
| Queue wait | p50 0.11 s, p95 0.43 s, p99 0.48 s |
| Framework time per superstep | p50 50 ms, p95 202 ms, p99 931 ms |
| Per run | 3.0 supersteps, 3.0 model calls, 27.0 journal events, 16,756 journal bytes |
| Database | 3,152 transactions/s, 1,477 rows inserted/s, 2.34 MB/s WAL, 114 connections |
| CPU, % of one core | Postgres 55, workers 71, load generator 6; whole machine 34% busy |
| Runs in flight | 1,987 executing, 9 queued (mean) |
| Correctness | runs completed twice 0 |
| Worker 0 killed at 70 s | held 581 runs; taken over after p50 29.4 s, p95 30.1 s, p99 30.4 s; final status 581 completed; in-flight calls made again 1034 |
| Worker 1 killed at 110 s | held 701 runs; taken over after p50 29.5 s, p95 30.9 s, p99 31.4 s; final status 701 completed; in-flight calls made again 1149 |

| calls | total s | mean ms | statement |
|---:|---:|---:|---|
| 183,002 | 12.0 | 0.066 | `WITH bump AS ( UPDATE hg_runs SET next_seq = next_seq + $8, updated_at = $1 WHERE run_id = $2 AND lease_owner ` |
| 1,476 | 5.2 | 3.512 | `WITH running AS ( SELECT tenant_id, COUNT(*) AS c FROM hg_runs WHERE status = $5 AND lease_expires_at >= $1 GR` |
| 44,511 | 2.0 | 0.044 | `UPDATE hg_runs SET next_seq = next_seq + $1, updated_at = $2 WHERE run_id = $3 AND lease_owner = $4 AND lease_` |
| 270,064 | 1.0 | 0.004 | `RESET ALL` |
| 53,413 | 1.0 | 0.018 | `INSERT INTO hg_journal (run_id, seq, ts, type, visit, payload) VALUES ($1, $2, $3, $4, $5, $6)` |
| 17,805 | 0.8 | 0.045 | `UPDATE hg_runs SET checkpoint = $1, usage = $2 WHERE run_id = $3` |
| 8,902 | 0.7 | 0.08 | `INSERT INTO hg_runs ( run_id, tenant_id, principal, account_id, workflow, workflow_version, status, mode, inpu` |
| 17,804 | 0.7 | 0.039 | `UPDATE hg_runs SET pins = $1 WHERE run_id = $2` |
