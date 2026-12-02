-- Migration v0017: Add signals indexes to eliminate full-table scans in recalculate_win_rates and resolution checks
CREATE INDEX IF NOT EXISTS idx_signals_timestamp ON signals(signal_timestamp);
CREATE INDEX IF NOT EXISTS idx_signals_unresolved_ts ON signals(signal_timestamp) WHERE eventual_resolution IS NULL;
