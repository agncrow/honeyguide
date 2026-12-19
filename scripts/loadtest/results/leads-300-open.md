## leads: 4 workers x 1,250 slots, 300 runs kept open for 90 s, model calls take 1 s

| | |
|---|---|
| Runs | 3,055 started: 3,055 completed |
| Throughput | 36.1 runs/s, 127.8 model calls/s, 2,054 journal events/s (steady 70 s) |
| Run latency | p50 7.66 s, p95 13.09 s, p99 14.37 s (of which waiting for the model 3.55 s) |
| Queue wait | p50 0.08 s, p95 0.32 s, p99 0.41 s |
| Framework time per superstep | p50 604 ms, p95 3511 ms, p99 4462 ms |
| Per run | 4.0 supersteps, 3.6 model calls, 57.2 journal events, 45,974 journal bytes |
| Database | 8,160 transactions/s, 2,948 rows inserted/s, 4.53 MB/s WAL, 113 connections |
| CPU, % of one core | Postgres 162, workers 219, load generator 6; whole machine 98% busy |
| Runs in flight | 292 executing, 5 queued (mean) |
| Correctness | runs completed twice 0, completed runs checked 3,055, runs that assigned their lead 1,681, crm writes 4,736, leads written more than once 0, leads missing a write 0 |

| calls | total s | mean ms | statement |
|---:|---:|---:|---|
| 150,163 | 13.4 | 0.089 | `WITH bump AS ( UPDATE hg_runs SET next_seq = next_seq + $8, updated_at = $1 WHERE run_id = $2 AND lease_owner ` |
| 9,488 | 9.6 | 1.011 | `SELECT pg_advisory_xact_lock($1)` |
| 9,472 | 6.4 | 0.678 | `SELECT COUNT(*) FROM hg_actions WHERE tenant_id = $1 AND workflow = $2 AND reserved_at >= $3 AND state IN ($4,` |
| 9,472 | 5.6 | 0.587 | `SELECT COUNT(*) FROM hg_actions WHERE tenant_id = $1 AND reserved_at >= $2 AND state IN ($3, $4, $5, $6, $7, $` |
| 42,624 | 1.7 | 0.04 | `INSERT INTO hg_action_events (action_id, ts, stage, data) VALUES ($1, $2, $3, $4)` |
| 33,152 | 1.6 | 0.049 | `SELECT * FROM hg_actions WHERE action_id = $1` |
| 9,165 | 1.3 | 0.141 | `UPDATE hg_runs SET checkpoint = $1, usage = $2 WHERE run_id = $3` |
| 10,846 | 1.3 | 0.116 | `INSERT INTO hg_routing_spend (tenant_id, workflow, model, bucket, cost_usd, tokens, calls) VALUES ($1, $2, $3,` |
