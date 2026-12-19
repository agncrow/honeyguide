## support: 4 workers x 1250 slots, 2000 runs open for 160.0s, model latency 10.0s

- Runs started 9576, by final status {'completed': 9385, 'failed': 191}, start errors 0
- Throughput (steady 110.0s): {'runs_completed_per_s': 55.4, 'supersteps_per_s': 166.2, 'journal_events_per_s': 1562.7, 'model_calls_per_s': 178.3}
- Run latency (s): {'n': 6200, 'mean': 33.6232, 'p50': 30.5667, 'p95': 65.4766, 'p99': 69.12, 'max': 70.4772}
- Queue wait (s): {'n': 6200, 'mean': 0.2242, 'p50': 0.2276, 'p95': 0.4143, 'p99': 0.4492, 'max': 0.4993}
- Framework time per superstep (ms): {'n': 17016, 'mean': 86.5909, 'p50': 59.5508, 'p95': 235.3473, 'p99': 541.4445, 'max': 1572.0136}
- Per run: {'journal_events': 27.0, 'model_calls': 3.0, 'supersteps': 3.0, 'model_wait_s': 30.0}
- Correctness: {'runs_completed_twice': 0}
- Killed worker: {'worker': 0, 'at_s': 70.0, 'held': 340, 'final_status': {'completed': 221, 'failed': 119}, 'taken_over_after_s': {'n': 340, 'mean': 29.4904, 'p50': 29.4197, 'p95': 29.9764, 'p99': 30.2301, 'max': 30.3619}, 'completed_after_s': {'n': 221, 'mean': 54.449, 'p50': 51.0389, 'p95': 60.9681, 'p99': 61.1284, 'max': 61.1517}, 'calls_in_flight_made_again': 221}
- Killed worker: {'worker': 1, 'at_s': 110.0, 'held': 379, 'final_status': {'completed': 307, 'failed': 72}, 'taken_over_after_s': {'n': 379, 'mean': 29.3656, 'p50': 29.3356, 'p95': 29.8318, 'p99': 29.9854, 'max': 30.0935}, 'completed_after_s': {'n': 307, 'mean': 56.4555, 'p50': 59.6622, 'p95': 60.859, 'p99': 60.9271, 'max': 60.9294}, 'calls_in_flight_made_again': 307}
- Database steady state: {'transactions_per_s': 3441.4, 'rows_inserted_per_s': 1624.2, 'rows_updated_per_s': 2047.6, 'wal_mb_per_s': 2.58, 'connections': 113, 'cpu_percent_postgres': 55.8, 'cpu_percent_machine': 35.0, 'cpu_percent_load_generator': 5.8, 'cpu_percent_workers': 74.3, 'running_runs': 1982, 'queued_runs': 12, 'worker_loop_lag_p50_ms': 3.1, 'worker_rss_mb_max': 103.7}
- Largest tables (MB): {'hg_journal': 150.1, 'hg_runs': 84.4, 'hg_signals': 0.0, 'hg_migrations': 0.0, 'hg_graph_versions': 0.0, 'hg_schedules': 0.0, 'hg_quality_observations': 0.0, 'hg_tenant_limits': 0.0}, journal bytes per run 16433

| calls | total s | mean ms | statement |
|---:|---:|---:|---|
| 193059 | 10.9 | 0.056 | `WITH bump AS ( UPDATE hg_runs SET next_seq = next_seq + $8, updated_at = $1 WHERE run_id = $2 AND lease_owner ` |
| 1484 | 4.8 | 3.239 | `WITH running AS ( SELECT tenant_id, COUNT(*) AS c FROM hg_runs WHERE status = $5 AND lease_expires_at >= $1 GR` |
| 1528 | 1.9 | 1.269 | `SELECT count(*) FROM hg_runs WHERE status IN ($1, $2, $3)` |
| 47498 | 1.8 | 0.038 | `UPDATE hg_runs SET next_seq = next_seq + $1, updated_at = $2 WHERE run_id = $3 AND lease_owner = $4 AND lease_` |
| 284728 | 0.9 | 0.003 | `RESET ALL` |
| 56883 | 0.9 | 0.016 | `INSERT INTO hg_journal (run_id, seq, ts, type, visit, payload) VALUES ($1, $2, $3, $4, $5, $6)` |
| 18961 | 0.7 | 0.039 | `UPDATE hg_runs SET checkpoint = $1, usage = $2 WHERE run_id = $3` |
| 18961 | 0.7 | 0.038 | `UPDATE hg_runs SET pins = $1 WHERE run_id = $2` |
