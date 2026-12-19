## support: 4 workers x 1250 slots, 5000 runs open for 200.0s, model latency 20.0s

- Runs started 16407, by final status {'completed': 16354, 'running': 53}, start errors 0
- Throughput (steady 100.0s): {'runs_completed_per_s': 81.6, 'supersteps_per_s': 244.8, 'journal_events_per_s': 2201.1, 'model_calls_per_s': 244.6}
- Run latency (s): {'n': 8120, 'mean': 60.5816, 'p50': 60.5695, 'p95': 60.9187, 'p99': 61.1504, 'max': 61.5432}
- Queue wait (s): {'n': 8120, 'mean': 0.1952, 'p50': 0.1889, 'p95': 0.415, 'p99': 0.5102, 'max': 0.5414}
- Framework time per superstep (ms): {'n': 24360, 'mean': 84.9541, 'p50': 61.4688, 'p95': 236.732, 'p99': 338.7308, 'max': 626.4088}
- Per run: {'journal_events': 27.0, 'model_calls': 3.0, 'supersteps': 3.0, 'model_wait_s': 60.0}
- Correctness: {'runs_completed_twice': 0}
- Database steady state: {'transactions_per_s': 4775.6, 'rows_inserted_per_s': 2284.0, 'rows_updated_per_s': 3073.2, 'wal_mb_per_s': 3.91, 'connections': 114, 'cpu_percent_postgres': 98.9, 'cpu_percent_machine': 59.0, 'cpu_percent_load_generator': 8.7, 'cpu_percent_workers': 123.3, 'running_runs': 4977, 'queued_runs': 17, 'worker_loop_lag_p50_ms': 3.5, 'worker_rss_mb_max': 135.4}
- Largest tables (MB): {'hg_journal': 257.2, 'hg_runs': 137.8, 'hg_signals': 0.0, 'hg_migrations': 0.0, 'hg_graph_versions': 0.0, 'hg_schedules': 0.0, 'hg_quality_observations': 0.0, 'hg_tenant_limits': 0.0}, journal bytes per run 16439

| calls | total s | mean ms | statement |
|---:|---:|---:|---|
| 327122 | 24.1 | 0.074 | `WITH bump AS ( UPDATE hg_runs SET next_seq = next_seq + $8, updated_at = $1 WHERE run_id = $2 AND lease_owner ` |
| 3726 | 20.0 | 5.379 | `WITH running AS ( SELECT tenant_id, COUNT(*) AS c FROM hg_runs WHERE status = $5 AND lease_expires_at >= $1 GR` |
| 2313 | 6.0 | 2.575 | `SELECT count(*) FROM hg_runs WHERE status IN ($1, $2, $3)` |
| 81770 | 4.3 | 0.052 | `UPDATE hg_runs SET next_seq = next_seq + $1, updated_at = $2 WHERE run_id = $3 AND lease_owner = $4 AND lease_` |
| 200 | 2.0 | 10.158 | `UPDATE hg_runs SET lease_expires_at = $1 WHERE lease_owner = $2 AND status = $3 RETURNING run_id, lease_token,` |
| 98124 | 1.9 | 0.02 | `INSERT INTO hg_journal (run_id, seq, ts, type, visit, payload) VALUES ($1, $2, $3, $4, $5, $6)` |
| 484182 | 1.9 | 0.004 | `RESET ALL` |
| 32708 | 1.5 | 0.047 | `UPDATE hg_runs SET checkpoint = $1, usage = $2 WHERE run_id = $3` |
