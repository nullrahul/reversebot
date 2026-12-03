-- Migration v0018: Store opposing/reversal-side depth & slippage in signals and active-side liquidity in profile_positions
ALTER TABLE signals ADD COLUMN opposing_sim_slippage_bps REAL DEFAULT 0.0;
ALTER TABLE signals ADD COLUMN opposing_depth_usd_5c REAL DEFAULT 0.0;
ALTER TABLE signals ADD COLUMN opposing_ask_depth_usd_1c REAL DEFAULT 0.0;
ALTER TABLE signals ADD COLUMN opposing_bid_depth_usd_1c REAL DEFAULT 0.0;

ALTER TABLE profile_positions ADD COLUMN ask_depth_usd_1c REAL DEFAULT 0.0;
ALTER TABLE profile_positions ADD COLUMN depth_usd_5c REAL DEFAULT 0.0;
ALTER TABLE profile_positions ADD COLUMN sim_slippage_bps REAL DEFAULT 0.0;
