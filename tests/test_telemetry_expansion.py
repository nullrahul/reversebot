"""
Unit tests for Phase 28 Telemetry Expansion Engine & Microstructure Math.
"""

import math
import os
import sqlite3
import pytest
from src.strategy.math_utils import calculate_bs_binary_prob
from scratch.apply_telemetry_migration_vps import apply_migration


def test_black_scholes_binary_prob_at_expiry():
    # Spot > Strike at expiry (ttl=0) -> P_BS should be 1.0
    assert calculate_bs_binary_prob(spot=65050.0, strike=65000.0, ttl_secs=0.0, vol_5m=0.001) == 1.0
    
    # Spot < Strike at expiry (ttl=0) -> P_BS should be 0.0
    assert calculate_bs_binary_prob(spot=64950.0, strike=65000.0, ttl_secs=0.0, vol_5m=0.001) == 0.0
    
    # Spot == Strike at expiry (ttl=0) -> P_BS should be 0.5
    assert calculate_bs_binary_prob(spot=65000.0, strike=65000.0, ttl_secs=0.0, vol_5m=0.001) == 0.5


def test_black_scholes_binary_prob_in_the_money():
    # ITM position with 120 seconds left -> prob should be > 0.5
    prob = calculate_bs_binary_prob(spot=65040.0, strike=65000.0, ttl_secs=120.0, vol_5m=0.001)
    assert 0.5 < prob <= 1.0


def test_black_scholes_binary_prob_out_of_the_money():
    # OTM position with 120 seconds left -> prob should be < 0.5
    prob = calculate_bs_binary_prob(spot=64960.0, strike=65000.0, ttl_secs=120.0, vol_5m=0.001)
    assert 0.0 <= prob < 0.5


def test_black_scholes_invalid_inputs():
    # Invalid spot or strike should return neutral fallback (0.5)
    assert calculate_bs_binary_prob(spot=-10.0, strike=65000.0, ttl_secs=100.0, vol_5m=0.001) == 0.5
    assert calculate_bs_binary_prob(spot=65000.0, strike=0.0, ttl_secs=100.0, vol_5m=0.001) == 0.5


def test_telemetry_migration_idempotency(tmp_path):
    db_file = str(tmp_path / "test_migration.db")
    conn = sqlite3.connect(db_file)
    conn.execute("""
        CREATE TABLE signals (
            signal_id INTEGER PRIMARY KEY AUTOINCREMENT,
            market_id TEXT NOT NULL,
            symbol TEXT NOT NULL
        );
    """)
    conn.execute("""
        CREATE TABLE positions (
            position_id TEXT PRIMARY KEY,
            market_id TEXT NOT NULL
        );
    """)
    conn.execute("""
        CREATE TABLE paper_positions (
            position_id TEXT PRIMARY KEY,
            market_id TEXT NOT NULL
        );
    """)
    conn.execute("""
        CREATE TABLE profile_positions (
            position_id TEXT PRIMARY KEY,
            market_id TEXT NOT NULL
        );
    """)
    conn.commit()
    conn.close()

    # First run: should apply all columns
    res1 = apply_migration(db_file)
    assert res1 is True

    # Second run: should be idempotent and skip existing columns
    res2 = apply_migration(db_file)
    assert res2 is True

    # Verify column existence in signals
    conn = sqlite3.connect(db_file)
    cursor = conn.cursor()
    cursor.execute("PRAGMA table_info(signals);")
    cols = [r[1] for r in cursor.fetchall()]
    assert "underlying_strike_price" in cols
    assert "underlying_spot_price" in cols
    assert "bs_implied_probability" in cols
    assert "depth_usd_1c" in cols
    assert "resolution_latency_seconds" in cols
    conn.close()


def test_decision_engine_imports_calculate_bs_binary_prob():
    from src.strategy.decision import calculate_bs_binary_prob as fn
    assert callable(fn)


def test_scanner_spot_price_and_horizon_scaled_volatility():
    """Verify scanner reads binance_ws.get_last_price cleanly for BTC/ETH and scales 1s ticks to 5m horizon vol."""
    from unittest.mock import MagicMock
    from src.strategy.scanner import MarketScanner

    config = MagicMock()
    config.target_crypto_symbols = ["BTC", "ETH"]
    config.position_size_usdc = 10.0

    bws = MagicMock(spec=["is_connected", "get_last_price"])
    bws.is_connected = True
    bws.get_last_price = MagicMock(side_effect=lambda sym: {"BTC": 96500.0, "ETH": 3420.0}.get(sym, 0.0))
    scanner = MarketScanner(config, MagicMock(), MagicMock(), MagicMock(), MagicMock(), binance_ws=bws)

    assert scanner._get_spot_price("BTC") == 96500.0
    assert scanner._get_spot_price("ETH") == 3420.0

    # Feed 20 alternating 1-second ticks (±0.005% per 1s step) -> 5m vol (~sqrt(300)*step) must exceed 1s step std
    import time
    now = time.time()
    for i in range(20):
        px = 96500.0 * (1.00005 if i % 2 == 0 else 0.99995)
        scanner._update_spot_tick("BTC", px, now - 20 + i)

    vol_5m = scanner._get_realized_volatility("BTC", 300)
    assert vol_5m > 0.001, f"Expected horizon-scaled 5m vol > 0.001, got {vol_5m}"


@pytest.mark.asyncio
async def test_dual_sided_depth_and_bs_telemetry_end_to_end(tmp_path):
    """
    Verify end-to-end telemetry fix:
    1) Spot price & strike propagate non-default underlying_distance_bps & bs_implied_probability into signals, profile_positions, and paper_positions.
    2) REVERSAL signals align ask_depth/slippage with the executed reversal side while keeping original side in opposing_*.
    3) Virtual reversal profile (cheap_reversal) receives its own opposing-side depth & slippage cleanly.
    """
    import time
    from unittest.mock import AsyncMock, MagicMock
    from src.db.queries import init_db, close_db, upsert_market
    from src.strategy.scanner import MarketScanner
    from src.strategy.validator import SignalValidator
    from src.strategy.position_mgr import PositionManager
    from src.strategy.decision import DecisionEngine

    db_path = str(tmp_path / "e2e_telemetry.db")
    db = await init_db(db_path)
    try:
        closes_at = int(time.time()) + 240
        market = {
            "market_id": "mkt_eth_telemetry_e2e",
            "question": "Ethereum Up or Down - 5 Minutes?",
            "slug": "eth-updown-5m-test",
            "category": "Crypto",
            "yes_price": 0.40,
            "no_price": 0.60,
            "yes_volume_24h": 10000.0,
            "total_volume": 50000.0,
            "yes_token_id": "yes_tid_e2e",
            "no_token_id": "no_tid_e2e",
            "window_minutes": 5,
            "closes_at": closes_at,
            "accepting_orders": True,
            "active": True,
            "btc_price_at_market_open": 3000.0,
        }
        await upsert_market(db, market)

        config = MagicMock()
        config.paper_trade = True
        config.bot_version = "v5.57-test"
        config.target_crypto_symbols = ["ETH"]
        config.category_whitelist = ["Crypto"]
        config.position_size_usdc = 10.0
        config.max_total_exposure_usdc = 100.0
        config.max_daily_loss_usdc = 100.0
        config.max_open_positions = 5
        config.min_volume_24h_usdc = 500.0
        config.min_ev_threshold = 0.01
        config.kelly_sizing_enabled = False
        config.reversal_toggling_enabled = True
        config.regime_filter_enabled = False
        config.lossmomentum_skip_enabled = False
        config.timeframe_15m_enabled = True
        config.streak_quality_window = 7
        config.min_persistence_score = 0.0
        config.max_position_size_usdc = 50.0
        config.tp1_shares_count = 8
        config.tp1_multiplier = 1.5
        config.tp2_multiplier = 2.5
        config.short_window_min_seconds_to_close = 60
        config.max_no_ask_multiplier = 1.08
        config.high_vol_assets = []
        config.high_vol_ask_multiplier = 1.15
        config.min_streak_quality_score = 0.45
        config.max_price_ceiling_yes = 0.85
        config.min_price_floor_yes = 0.10
        config.max_entry_price = 0.85
        config.min_no_entry_price = 0.10
        config.max_exposure_per_asset = 100.0
        config.streak_cooldown_seconds = 0
        config.max_spread_pct_of_ask = 0.25
        config.target_market_mode = "crypto_short_window"
        config.hold_to_resolution = True

        ws = MagicMock()
        ws.is_connected = True
        ws.subscribe_market = AsyncMock()
        ws.bid_cache = {"yes_tid_e2e": 0.39, "no_tid_e2e": 0.59}
        ws.ask_cache = {"yes_tid_e2e": 0.40, "no_tid_e2e": 0.60}
        ws.price_cache = {"yes_tid_e2e": 0.39, "no_tid_e2e": 0.59}
        ws.get_best_ask = MagicMock(side_effect=lambda tid: {"yes_tid_e2e": 0.40, "no_tid_e2e": 0.60}.get(tid))
        ws.get_best_bid = MagicMock(side_effect=lambda tid: {"yes_tid_e2e": 0.39, "no_tid_e2e": 0.59}.get(tid))
        # YES ask depth within +1c = $40 (100*0.40); NO ask depth within +1c = $6 + $61*10 = $616 (causes 0.94c slippage on $10 sweep!)
        ws.book_cache = {
            "yes_tid_e2e": {"asks": {0.40: 100.0}, "bids": {0.39: 100.0}},
            "no_tid_e2e": {"asks": {0.60: 10.0, 0.62: 50.0}, "bids": {0.59: 100.0}},
        }
        ws.get_full_book = MagicMock(return_value={
            "bids": [{"price": "0.39", "size": "10"}],
            "asks": [{"price": "0.40", "size": "40"}],  # imbalance = -0.60 (< -0.15, triggers cheap_reversal!)
        })

        bws = MagicMock(spec=["is_connected", "get_last_price", "get_cvd_metrics", "get_spot_velocity_z_score"])
        bws.is_connected = True
        bws.get_last_price = MagicMock(return_value=3030.0)  # +100 bps above strike 3000.0
        bws.get_cvd_metrics = MagicMock(return_value=(-80000.0, -80000.0))
        bws.get_spot_velocity_z_score = MagicMock(return_value=0.0)

        scanner = MarketScanner(config, MagicMock(), ws, MagicMock(), db)
        scanner.binance_ws = bws
        scanner.tracked_markets[market["market_id"]] = dict(market)
        scanner._get_historical_outcomes = AsyncMock(return_value={
            "source": "GAMMA", "out1": "UP", "out2": "UP", "out3": "DOWN",
            "delta1": 12.0, "delta2": 10.0,
        })

        confirmed = await scanner.get_entry_signals()
        assert len(confirmed) == 1
        sig = confirmed[0]
        assert sig["target_side"] == "YES"
        assert sig["underlying_spot_price"] == 3030.0
        assert sig["underlying_strike_price"] == 3000.0
        assert round(sig["underlying_distance_bps"], 2) == 100.0
        assert sig["ask_depth_usd_1c"] == 40.0
        assert sig["opposing_ask_depth_usd_1c"] == 6.0
        assert sig["sim_slippage_bps_at_target"] == 0.0
        assert sig["opposing_sim_slippage_bps"] > 0.0

        clob = AsyncMock()
        clob.is_paper = True
        clob.get_synced_time = MagicMock(return_value=int(time.time()))
        clob.place_order = AsyncMock(return_value={"orderID": "ord_e2e", "status": "MATCHED", "sizeMatched": "16"})
        clob.get_order_status = AsyncMock(return_value={"status": "FILLED", "orderID": "ord_e2e", "sizeMatched": "16", "price": "0.60"})
        clob.get_orderbook = AsyncMock(return_value={
            "bids": [{"price": "0.59", "size": "100"}],
            "asks": [{"price": "0.60", "size": "10"}, {"price": "0.62", "size": "50"}],
        })

        pos_mgr = PositionManager(config, clob, db)
        pos_mgr.ws = ws
        validator = SignalValidator(config, clob, db, ws_client=ws)
        decision = DecisionEngine(config, validator, pos_mgr, clob, db, scanner=scanner, binance_ws=bws)
        decision._get_active_strategy_mode = AsyncMock(return_value="REVERSAL")
        await decision.profile_mgr._init_opened_list()

        # Patch open_position ws price lookup so paper trade opens cleanly
        success, reason = await decision.process_signal(sig, target_token_id="yes_tid_e2e", side="YES")
        assert success is True, f"Expected execution success, got {reason}"

        # 1) Main signals row flipped to NO -> ask_depth_usd_1c must now equal NO's $6.00 (and YES's $40.00 moves to opposing)
        sig_row = await (await db.execute("SELECT * FROM signals ORDER BY signal_id DESC LIMIT 1")).fetchone()
        assert sig_row["side"] == "NO"
        assert sig_row["strategy_mode"] == "REVERSAL"
        assert sig_row["underlying_spot_price"] == 3030.0
        assert sig_row["underlying_strike_price"] == 3000.0
        assert round(sig_row["underlying_distance_bps"], 2) == 100.0
        assert sig_row["bs_implied_probability"] > 0.5
        assert sig_row["ask_depth_usd_1c"] == 6.0
        assert sig_row["opposing_ask_depth_usd_1c"] == 40.0
        assert sig_row["sim_slippage_bps_at_target"] > 0.0
        assert sig_row["opposing_sim_slippage_bps"] == 0.0

        # 2) cheap_reversal virtual profile row (NO) must carry opposing NO depth ($6.00), slippage (> 0), and live BS/dist
        cr_row = await (await db.execute(
            "SELECT * FROM profile_positions WHERE profile_name = 'cheap_reversal' ORDER BY opened_at DESC LIMIT 1"
        )).fetchone()
        assert cr_row is not None
        assert cr_row["side"] == "NO"
        assert cr_row["ask_depth_usd_1c"] == 6.0
        assert cr_row["sim_slippage_bps"] > 0.0
        assert round(cr_row["underlying_distance_bps"], 2) == 100.0
        assert cr_row["bs_implied_probability"] > 0.5

        # 3) paper_positions row also stores real BS fair odds & spot distance
        pp_row = await (await db.execute("SELECT * FROM paper_positions ORDER BY opened_at DESC LIMIT 1")).fetchone()
        assert round(pp_row["underlying_distance_bps"], 2) == 100.0
        assert pp_row["bs_implied_probability"] > 0.5
    finally:
        await close_db(db)


@pytest.mark.asyncio
async def test_candle_open_price_isolates_btc_and_eth():
    """Verify open strike lookup caches BTC and ETH separately by (symbol, duration, start_time)."""
    from unittest.mock import AsyncMock, MagicMock
    from src.strategy.scanner import MarketScanner

    scanner = MarketScanner(MagicMock(), MagicMock(), MagicMock(), MagicMock(), MagicMock())
    scanner._get_binance_candle_data = AsyncMock(side_effect=[
        (95000.0, 95100.0, "UP", 10.5),
        (3350.0, 3360.0, "UP", 29.8),
    ])

    btc_px, btc_exact = await scanner._fetch_candle_open_price("BTC", 5, 1700000000)
    eth_px, eth_exact = await scanner._fetch_candle_open_price("ETH", 5, 1700000000)
    assert btc_px == 95000.0 and btc_exact is True
    assert eth_px == 3350.0 and eth_exact is True

    # Cached hits should not trigger extra API calls
    btc_cached, _ = await scanner._fetch_candle_open_price("BTC", 5, 1700000000)
    assert btc_cached == 95000.0
    assert scanner._get_binance_candle_data.call_count == 2

    # Fallback lookup by (symbol, duration, start_time) works even if a fresh Gamma dict omits btc_price_at_market_open
    assert scanner._candle_open_prices.get(("ETH", 5, 1700000000)) == 3350.0


@pytest.mark.asyncio
async def test_v0018_migration_adds_opposing_columns_on_existing_db(tmp_path):
    """Verify v0018 cleanly alters an existing schema that lacks opposing depth & profile liquidity columns."""
    from src.db.queries import init_db, close_db

    db_path = str(tmp_path / "legacy_pre_v18.db")
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE markets (market_id TEXT PRIMARY KEY, category TEXT, is_flagged INTEGER DEFAULT 0)")
    conn.execute("CREATE TABLE positions (position_id TEXT PRIMARY KEY, market_id TEXT NOT NULL, order_status TEXT NOT NULL DEFAULT 'PENDING')")
    conn.execute("CREATE TABLE paper_positions (position_id TEXT PRIMARY KEY, market_id TEXT NOT NULL, order_status TEXT NOT NULL DEFAULT 'PENDING', closed_at INTEGER)")
    conn.execute("CREATE TABLE signals (signal_id INTEGER PRIMARY KEY AUTOINCREMENT, market_id TEXT NOT NULL, signal_timestamp TEXT NOT NULL, eventual_resolution TEXT)")
    conn.execute(
        "CREATE TABLE profile_positions ("
        "position_id TEXT PRIMARY KEY, market_id TEXT NOT NULL, profile_name TEXT NOT NULL, "
        "order_status TEXT NOT NULL DEFAULT 'PENDING', opened_at INTEGER, closed_at INTEGER, realised_pnl REAL)"
    )
    conn.execute("CREATE TABLE schema_migrations (version TEXT PRIMARY KEY, applied_at INTEGER NOT NULL, description TEXT)")
    for ver in (
        "v0001", "v0001_initial", "v0002_add_token_ids", "v0003_track_min_max_prices",
        "v0004_add_resolution_delay", "v0004_create_spread_logs", "v0005_add_fok_simulation_columns",
        "v0006_v3_upgrades", "v0007_v3_missing_columns", "v0008_signals_eventual_resolution",
        "v0009_streak_audit_telemetry", "v0010_correlated_signals", "v0011_btc_price_at_market_open",
        "v0012_consolidated_telemetry", "v0012_depth_snapshots", "v0013_persistence_score",
        "v0014_add_strategy_mode", "v0015_create_profile_positions", "v0016_create_wick_events",
        "v0017_add_signals_indexes",
    ):
        conn.execute("INSERT INTO schema_migrations VALUES (?, 1, 'prior')", (ver,))
    conn.commit()
    conn.close()

    db = await init_db(db_path)
    try:
        sig_cols = {r[1] for r in await (await db.execute("PRAGMA table_info(signals)")).fetchall()}
        pp_cols = {r[1] for r in await (await db.execute("PRAGMA table_info(profile_positions)")).fetchall()}
        assert {"opposing_sim_slippage_bps", "opposing_depth_usd_5c", "opposing_ask_depth_usd_1c", "opposing_bid_depth_usd_1c"}.issubset(sig_cols)
        assert {"ask_depth_usd_1c", "depth_usd_5c", "sim_slippage_bps"}.issubset(pp_cols)
    finally:
        await close_db(db)

