## support: 4 workers x 1,250 slots, 1 runs kept open for 60 s, model calls take 1 s

| | |
|---|---|
| Runs | 20 started: 20 completed |
| Throughput | 0.3 runs/s, 1.0 model calls/s, 9 journal events/s (steady 50 s) |
| Run latency | p50 3.08 s, p95 3.10 s, p99 3.11 s (of which waiting for the model 3.0 s) |
| Queue wait | p50 0.01 s, p95 0.03 s, p99 0.03 s |
| Framework time per superstep | p50 6 ms, p95 13 ms, p99 16 ms |
| Per run | 3.0 supersteps, 3.0 model calls, 27.0 journal events, 20,480 journal bytes |
| Database | 103 transactions/s, 10 rows inserted/s, 0.04 MB/s WAL, 11 connections |
| CPU, % of one core | Postgres 2, workers 5, load generator 1; whole machine 2% busy |
| Runs in flight | 1 executing, 0 queued (mean) |
| Correctness | runs completed twice 0 |

| calls | total s | mean ms | statement |
|---:|---:|---:|---|
| 4,911 | 0.1 | 0.029 | `WITH cand AS ( SELECT r.run_id, r.tenant_id, r.priority, r.created_at, ROW_NUMBER() OVER ( PARTITION BY r.tena` |
| 400 | 0.0 | 0.051 | `WITH bump AS ( UPDATE hg_runs SET next_seq = next_seq + $8, updated_at = $1 WHERE run_id = $2 AND lease_owner ` |
| 40 | 0.0 | 0.082 | `WITH cur AS ( SELECT pins FROM hg_runs WHERE run_id = $1 AND lease_owner = $2 AND lease_token = $3 FOR UPDATE ` |
| 7 | 0.0 | 0.458 | `WITH RECURSIVE typeinfo_tree( oid, ns, name, kind, basetype, elemtype, elemdelim, range_subtype, attrtypoids, ` |
| 40 | 0.0 | 0.076 | `WITH bump AS ( UPDATE hg_runs SET next_seq = next_seq + $10, updated_at = $1, checkpoint = jsonb_set($2::jsonb` |
| 20 | 0.0 | 0.113 | `WITH bump AS ( UPDATE hg_runs SET next_seq = next_seq + $1, updated_at = $2, checkpoint = COALESCE(jsonb_set($` |
| 250 | 0.0 | 0.009 | `SELECT * FROM hg_schedules WHERE enabled = $3 AND next_fire_at <= $1 ORDER BY next_fire_at LIMIT $2` |
| 54 | 0.0 | 0.028 | `WITH cand AS ( SELECT r.run_id, r.tenant_id, r.priority, r.created_at, ROW_NUMBER() OVER ( PARTITION BY r.tena` |
