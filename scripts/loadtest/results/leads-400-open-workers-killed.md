## leads: 4 workers x 1,250 slots, 400 runs kept open for 150 s (reached over 30 s), model calls take 10 s, 2 worker(s) killed

| | |
|---|---|
| Runs | 1,438 started: 1,438 completed |
| Throughput | 8.7 runs/s, 33.2 model calls/s, 506 journal events/s (steady 105 s) |
| Run latency | p50 40.44 s, p95 80.24 s, p99 102.88 s (of which waiting for the model 35.48 s) |
| Queue wait | p50 0.14 s, p95 0.47 s, p99 0.50 s |
| Framework time per superstep | p50 72 ms, p95 344 ms, p99 596 ms |
| Per run | 4.0 supersteps, 3.5 model calls, 57.1 journal events, 46,212 journal bytes |
| Database | 2,030 transactions/s, 719 rows inserted/s, 1.02 MB/s WAL, 102 connections |
| CPU, % of one core | Postgres 31, workers 50, load generator 2; whole machine 22% busy |
| Runs in flight | 397 executing, 2 queued (mean) |
| Correctness | runs completed twice 0, completed runs checked 1,438, runs that assigned their lead 791, crm writes 2,229, leads written more than once 0, leads missing a write 0 |
| Worker 0 killed at 70 s | held 67 runs; taken over after p50 29.3 s, p95 30.2 s, p99 30.2 s; final status 67 completed; in-flight calls made again 123 |
| Worker 2 killed at 100 s | held 174 runs; taken over after p50 29.2 s, p95 29.6 s, p99 29.7 s; final status 174 completed; in-flight calls made again 230 |

| calls | total s | mean ms | statement |
|---:|---:|---:|---|
| 71,643 | 4.5 | 0.063 | `WITH bump AS ( UPDATE hg_runs SET next_seq = next_seq + $8, updated_at = $1 WHERE run_id = $2 AND lease_owner ` |
| 1,488 | 1.2 | 0.778 | `WITH running AS ( SELECT tenant_id, COUNT(*) AS c FROM hg_runs WHERE status = $5 AND lease_expires_at >= $1 GR` |
| 4,458 | 1.0 | 0.213 | `SELECT COUNT(*) FROM hg_actions WHERE tenant_id = $1 AND reserved_at >= $2 AND state IN ($3, $4, $5, $6, $7, $` |
| 4,458 | 0.9 | 0.208 | `SELECT COUNT(*) FROM hg_actions WHERE tenant_id = $1 AND workflow = $2 AND reserved_at >= $3 AND state IN ($4,` |
| 15,603 | 0.6 | 0.036 | `SELECT * FROM hg_actions WHERE action_id = $1` |
| 20,061 | 0.5 | 0.024 | `INSERT INTO hg_action_events (action_id, ts, stage, data) VALUES ($1, $2, $3, $4)` |
| 169,719 | 0.5 | 0.003 | `RESET ALL` |
| 4,314 | 0.4 | 0.099 | `UPDATE hg_runs SET checkpoint = $1, usage = $2 WHERE run_id = $3` |
