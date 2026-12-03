"""
Tests for Polymarket REST orderbook price normalization (Bug a)
and Polymarket Protocol V2 routing / ExchangeV3 signing / balances (Bug b).
"""

import os
import sys
import sqlite3
import tempfile
import time
from unittest.mock import AsyncMock, MagicMock

import pytest
from eth_account import Account
from eth_account.messages import encode_typed_data

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.api.clob_client import (
    ClobClient,
    get_best_book_price,
    normalize_orderbook,
)
from src.api.gamma_client import GammaClient
from src.auth.l1_auth import (
    CTF_EXCHANGE_CONTRACT,
    EXCHANGE_V3_CONTRACT,
    NEG_RISK_CTF_EXCHANGE_CONTRACT,
    ORDER_EIP712_TYPES,
    L1Auth,
)
from src.db.queries import close_db, get_market, init_db, upsert_market
from src.strategy.decision import DecisionEngine
from src.strategy.position_mgr import PositionManager
from src.strategy.validator import SignalValidator


def _inverted_rest_book():
    """Simulate Polymarket CLOB REST /book ordering: asks desc (0.999 first), bids asc (0.001 first)."""
    return {
        "bids": [
            {"price": "0.001", "size": "5000"},
            {"price": "0.01", "size": "1000"},
            {"price": "0.43", "size": "10"},
            {"price": "0.44", "size": "15"},
            {"price": "0.45", "size": "25"},
        ],
        "asks": [
            {"price": "0.999", "size": "5000"},
            {"price": "0.99", "size": "1000"},
            {"price": "0.48", "size": "20"},
            {"price": "0.47", "size": "10"},
            {"price": "0.46", "size": "30"},
        ],
    }


class TestOrderbookSortingFixes:
    def test_normalize_orderbook_sorts_best_first(self):
        norm = normalize_orderbook(_inverted_rest_book())
        assert [float(b["price"]) for b in norm["bids"]] == [0.45, 0.44, 0.43, 0.01, 0.001]
        assert [float(a["price"]) for a in norm["asks"]] == [0.46, 0.47, 0.48, 0.99, 0.999]

    def test_get_best_book_price_handles_unsorted_list_and_dict(self):
        book = _inverted_rest_book()
        assert get_best_book_price(book["bids"], "bids") == 0.45
        assert get_best_book_price(book["asks"], "asks") == 0.46

        dict_asks = {"0.999": "100", "0.31": "25", "0.50": "10"}
        dict_bids = {"0.001": "100", "0.29": "25", "0.10": "10"}
        assert get_best_book_price(dict_asks, "asks") == 0.31
        assert get_best_book_price(dict_bids, "bids") == 0.29

    @pytest.mark.asyncio
    async def test_clob_client_rest_orderbook_current_price_and_volume(self):
        auth = MagicMock()
        clob = ClobClient(auth=auth, paper_trade=False)
        clob._request = AsyncMock(return_value=(200, _inverted_rest_book()))

        book = await clob.get_orderbook("tok_test")
        assert book["asks"][0]["price"] == "0.46"
        assert book["bids"][0]["price"] == "0.45"

        # Even if get_orderbook itself is mocked to return raw inverted lists, consumers pick best prices
        clob.get_orderbook = AsyncMock(return_value=_inverted_rest_book())
        assert await clob.get_current_price("tok_test", side="buy") == 0.46
        assert await clob.get_current_price("tok_test", side="sell") == 0.45
        assert clob.get_available_volume_at_ask(_inverted_rest_book()) == pytest.approx(0.46 * 30.0)

    @pytest.mark.asyncio
    async def test_decision_rest_fallback_and_top5_imbalance_ignore_0999_trap(self):
        config = MagicMock()
        validator = MagicMock()
        pm = MagicMock()
        pm.ws = MagicMock()
        pm.ws.get_best_ask.return_value = None
        pm.ws.get_best_bid.return_value = None
        pm.ws.ask_cache = {}
        pm.ws.bid_cache = {}

        clob = AsyncMock()
        clob.get_orderbook = AsyncMock(return_value={
            "bids": [
                {"price": "0.001", "size": "9000"},
                {"price": "0.002", "size": "9000"},
                {"price": "0.003", "size": "9000"},
                {"price": "0.004", "size": "9000"},
                {"price": "0.005", "size": "9000"},
                {"price": "0.41", "size": "50"},
                {"price": "0.42", "size": "50"},
            ],
            "asks": [
                {"price": "0.999", "size": "100"},
                {"price": "0.45", "size": "20"},
                {"price": "0.44", "size": "10"},
                {"price": "0.43", "size": "20"},
            ],
        })

        engine = DecisionEngine(config, validator, pm, clob, MagicMock())
        best_ask = await engine._get_live_price_with_fallback("tok_yes")
        assert best_ask == 0.43
        assert pm.ws.ask_cache["tok_yes"] == 0.43

        imb_clean = engine._compute_top5_book_imbalance({
            "bids": [{"price": "0.001", "size": "10000"}] + [{"price": f"0.4{i}", "size": "10"} for i in range(1, 6)],
            "asks": [{"price": "0.999", "size": "10000"}] + [{"price": f"0.5{i}", "size": "10"} for i in range(1, 6)],
        })
        assert abs(imb_clean) < 1e-9

    @pytest.mark.asyncio
    async def test_validator_and_position_mgr_pick_min_ask_from_inverted_rest_book(self):
        cfg = MagicMock()
        cfg.min_volume_24h_usdc = 500.0
        cfg.max_spread_pct_of_ask = 0.05
        cfg.target_market_mode = "crypto_short_window"
        cfg.position_size_usdc = 5.0
        cfg.max_open_positions = 5
        cfg.max_total_exposure_usdc = 50.0
        cfg.max_daily_loss_usdc = 50.0
        cfg.paper_trade = True
        cfg.category_whitelist = ["Crypto"]
        cfg.bot_version = "v_test"

        clob = AsyncMock()
        clob.is_paper = True
        clob.get_synced_time = MagicMock(return_value=time.time())
        clob.get_orderbook = AsyncMock(return_value=_inverted_rest_book())

        tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        tmp.close()
        db = await init_db(tmp.name)
        try:
            market = {
                "market_id": "m_inv_1",
                "question": "Bitcoin Up or Down",
                "slug": "btc-updown-5m-1796222100",
                "category": "Crypto",
                "yes_price": 0.46,
                "no_price": 0.54,
                "yes_token_id": "tok_y",
                "no_token_id": "tok_n",
                "yes_volume_24h": 5000.0,
                "total_volume": 10000.0,
                "closes_at": int(time.time()) + 240,
                "window_minutes": 5,
                "consecutive_cycles_above": 2,
            }
            await upsert_market(db, market)
            validator = SignalValidator(cfg, clob, db)
            res = await validator.validate(market, target_token_id="tok_y")
            # Best bid=0.45, best ask=0.46 => spread=0.01 (not 0.998)
            assert res.no_spread == pytest.approx(0.01)

            # PositionManager._get_live_ask_price must choose 0.46 (not 0.999) and not trigger 2s thin sleep
            clob.place_order = AsyncMock(return_value={"orderID": "o_1", "status": "MATCHED", "sizeMatched": 10, "price": 0.46})
            clob.get_order_status = AsyncMock(return_value={"status": "MATCHED", "sizeMatched": 10, "price": 0.46})
            pm = PositionManager(cfg, clob, db)
            pm.ws = None
            ok = await pm.open_position(
                market_id="m_inv_1",
                target_token_id="tok_y",
                entry_price=0.46,
                size_usdc=4.60,
                shares=10.0,
                side="YES",
            )
            assert ok is True
            assert clob.place_order.call_args[1]["price"] == 0.46
        finally:
            await close_db(db)
            os.unlink(tmp.name)


class TestProtocolV2Support:
    def test_gamma_parse_market_selects_position_ids_for_v2_and_clob_ids_for_v1(self):
        client = GammaClient()
        base = {
            "id": "7503301",
            "conditionId": "0x0119",
            "question": "Bitcoin Up or Down",
            "slug": "btc-updown-5m-1796222100",
            "category": "Crypto",
            "outcomes": ["Up", "Down"],
            "outcomePrices": ["0.35", "0.65"],
            "volume24hr": 1000.0,
            "volume": 2000.0,
            "endDateIso": "2026-12-02T14:40:00Z",
            "clobTokenIds": '["111", "222"]',
            "positionIds": ["497772839346103686", "497772839346103687"],
            "negRisk": False,
        }

        v2 = client._parse_market({**base, "version": "v2"})
        assert v2 is not None
        assert v2["protocol_version"] == "v2"
        assert v2["yes_token_id"] == "497772839346103686"
        assert v2["no_token_id"] == "497772839346103687"
        assert v2["neg_risk"] is False

        v1 = client._parse_market({**base, "version": "v1"})
        assert v1 is not None
        assert v1["protocol_version"] == "v1"
        assert v1["yes_token_id"] == "111"
        assert v1["no_token_id"] == "222"

        # Invalid/missing positionIds on V2 or unsupported version must be rejected
        assert client._parse_market({**base, "version": "v2", "positionIds": []}) is None
        assert client._parse_market({**base, "version": "v2", "positionIds": ["0xabc", "0xdef"]}) is None
        assert client._parse_market({**base, "version": "v99"}) is None

    def test_l1_auth_signs_exchange_v3_with_domain_version_3(self):
        pk = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"
        l1 = L1Auth(pk)
        order_data = {
            "salt": "12345",
            "maker": l1.address,
            "signer": l1.address,
            "tokenId": "497772839346103686",
            "makerAmount": "5000000",
            "takerAmount": "10000000",
            "side": 0,
            "signatureType": 2,
            "timestamp": "1796222100000",
            "metadata": "0x" + "0" * 64,
            "builder": "0x" + "0" * 64,
        }

        sig_v3 = l1.sign_order(order_data, verifying_contract=EXCHANGE_V3_CONTRACT)
        expected_v3_domain = {
            "name": "Polymarket CTF Exchange",
            "version": "3",
            "chainId": 137,
            "verifyingContract": EXCHANGE_V3_CONTRACT,
        }
        msg_typed = {
            "types": ORDER_EIP712_TYPES,
            "primaryType": "Order",
            "domain": expected_v3_domain,
            "message": {
                **order_data,
                "salt": int(order_data["salt"]),
                "tokenId": int(order_data["tokenId"]),
                "makerAmount": int(order_data["makerAmount"]),
                "takerAmount": int(order_data["takerAmount"]),
                "timestamp": int(order_data["timestamp"]),
            },
        }
        recovered = Account.recover_message(encode_typed_data(full_message=msg_typed), signature=sig_v3)
        assert recovered.lower() == l1.address.lower()

        sig_v2 = l1.sign_order(order_data, verifying_contract=CTF_EXCHANGE_CONTRACT)
        assert sig_v2 != sig_v3

    @pytest.mark.asyncio
    async def test_clob_client_routes_v2_orders_and_balance_allowance(self):
        pk = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"
        l1 = L1Auth(pk)
        auth = MagicMock()
        auth._address = l1.address
        auth._api_key = "test_key"
        auth._get_timestamp.return_value = 1796222100.0

        clob = ClobClient(auth=auth, paper_trade=False, l1_auth=l1, funder=l1.address)

        captured = []

        async def fake_request(method, path, body=None, is_order=False):
            captured.append((method, path, body))
            if path.startswith("/markets/"):
                return 200, {
                    "version": "v2",
                    "neg_risk": False,
                    "tokens": [
                        {"token_id": "49777", "outcome": "Up"},
                        {"token_id": "49778", "outcome": "Down"},
                    ],
                }
            if "COLLATERAL" in path:
                return 200, {
                    "balance": "10000000",
                    "allowances": {
                        CTF_EXCHANGE_CONTRACT: "999000000",
                        EXCHANGE_V3_CONTRACT: "50000000",
                    },
                }
            if "asset_type=CONDITIONAL" in path:
                return 200, {"balance": "12000000"}
            if path == "/order":
                return 200, {"orderID": "ord_v3", "status": "matched"}
            return 404, {}

        clob._request = fake_request

        info = await clob.get_market_info("0xcond_v2")
        assert info is not None
        assert clob.resolve_exchange_config("49777") == (EXCHANGE_V3_CONTRACT, "3", "CONDITIONAL-V2")
        assert clob.resolve_exchange_config("v1_tok") == (CTF_EXCHANGE_CONTRACT, "2", "CONDITIONAL")
        clob.register_token_protocol("nr_tok", "v1", True)
        assert clob.resolve_exchange_config("nr_tok") == (NEG_RISK_CTF_EXCHANGE_CONTRACT, "2", "CONDITIONAL")

        # Verify place_order uses ExchangeV3 domain v3 signature on token 49777
        l1.sign_order = MagicMock(side_effect=l1.sign_order)
        res = await clob.place_order("49777", "BUY", 0.50, 10.0, "FAK")
        assert res["orderID"] == "ord_v3"
        assert l1.sign_order.call_args[1]["verifying_contract"] == EXCHANGE_V3_CONTRACT
        assert l1.sign_order.call_args[1]["domain_version"] == "3"

        # Verify token balance uses CONDITIONAL-V2 for V2 and CONDITIONAL for V1
        bal_v2 = await clob.get_token_balance("49777")
        assert bal_v2 == 12.0
        assert "asset_type=CONDITIONAL-V2" in captured[-1][1]

        bal_v1 = await clob.get_token_balance("v1_tok")
        assert bal_v1 == 12.0
        assert "asset_type=CONDITIONAL&" in captured[-1][1]

        # Verify account balance checks ExchangeV3 allowance strictly for v2
        acct = await clob.get_account_balance(protocol_version="v2")
        assert acct["balance"] == "10.000000"
        assert acct["allowance"] == "50.000000"
        assert acct["ctf_allowance"] == "999.000000"

    @pytest.mark.asyncio
    async def test_v0019_migration_and_position_mgr_v2_flow(self):
        tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        tmp.close()
        # Seed legacy DB missing protocol_version & neg_risk columns on markets
        conn = sqlite3.connect(tmp.name)
        conn.execute(
            """
            CREATE TABLE markets (
                market_id TEXT PRIMARY KEY, condition_id TEXT, yes_token_id TEXT, no_token_id TEXT,
                question TEXT NOT NULL, slug TEXT, event_id TEXT, category TEXT, yes_price REAL,
                no_price REAL, yes_volume_24h REAL, total_volume REAL, resolution_source TEXT,
                closes_at INTEGER, last_scanned_at INTEGER, is_flagged INTEGER DEFAULT 0,
                flag_reason TEXT, btc_price_at_market_open REAL,
                last_seen_above_threshold INTEGER, consecutive_cycles_above INTEGER DEFAULT 0
            )
            """
        )
        conn.commit()
        conn.close()

        db = await init_db(tmp.name)
        try:
            await upsert_market(
                db,
                {
                    "market_id": "m_v2_db",
                    "condition_id": "0xcond",
                    "yes_token_id": "9001",
                    "no_token_id": "9002",
                    "question": "Bitcoin Up or Down",
                    "slug": "btc-updown-5m-1796222100",
                    "category": "Crypto",
                    "yes_price": 0.45,
                    "no_price": 0.55,
                    "protocol_version": "v2",
                    "neg_risk": False,
                    "closes_at": int(time.time()) + 240,
                },
            )
            row = await get_market(db, "m_v2_db")
            assert row["protocol_version"] == "v2"
            assert row["neg_risk"] == 0

            # PositionManager registers market protocol onto real ClobClient across open and close paths
            auth = MagicMock()
            auth._address = "0x1111111111111111111111111111111111111111"
            clob = ClobClient(auth=auth, paper_trade=False)
            pm = PositionManager(MagicMock(paper_trade=False), clob, db)
            pm._register_market_protocol_safe(row)
            assert clob.resolve_exchange_config("9002") == (EXCHANGE_V3_CONTRACT, "3", "CONDITIONAL-V2")

            # Also verify live SELL exit registers V2 routing automatically from DB even on fresh ClobClient
            fresh_clob = ClobClient(auth=auth, paper_trade=False)
            fresh_clob.get_token_balance = AsyncMock(return_value=10.0)
            fresh_clob.place_order = AsyncMock(return_value={"orderID": "sell_v2", "status": "MATCHED", "sizeMatched": "10.0"})
            fresh_clob.get_order_status = AsyncMock(return_value={"status": "MATCHED", "sizeMatched": "10.0", "price": "0.80"})
            pm_fresh = PositionManager(MagicMock(paper_trade=False, bot_version="v_test"), fresh_clob, db)
            pm_fresh._get_confirmed_token_balance = AsyncMock(return_value=10.0)
            pm_fresh._get_actual_fills_from_trades = AsyncMock(return_value=(0.80, 10.0))
            from src.db.queries import create_position
            pid = await create_position(db, "m_v2_db", 0.45, 4.5, 10, "v_test", paper=False, side="NO")
            await pm_fresh._close_position(
                {"position_id": pid, "market_id": "m_v2_db", "shares_bought": 10.0, "size_usdc": 4.5, "notes": '{"tid": "9002"}'},
                exit_price=0.81,
                reason="TAKE_PROFIT",
                skip_cancel=True,
            )
            assert fresh_clob.resolve_exchange_config("9002") == (EXCHANGE_V3_CONTRACT, "3", "CONDITIONAL-V2")
        finally:
            await close_db(db)
            os.unlink(tmp.name)
