"""
CLOB API Client — Order Execution for Polymarket.

Handles:
- FAK order placement (ONLY FAK — assertion enforced)
- Order status polling (never assume fill from 200)
- Cancel all orders (kill switch)
- Orderbook depth (slippage guard)
- Paper trade simulation mode

╔══════════════════════════════════════════════════════════════════════════╗
║ MISTAKE 2 GUARD: GTC ORDERS FORBIDDEN                                    ║
║                                                                          ║
║ Only FAK (Fill-and-Kill) orders are allowed. GTC leaves resting orders   ║
║ that get sniped by HFT bots when news breaks. Market orders cause        ║
║ catastrophic slippage in prediction market orderbooks.                   ║
║                                                                          ║
║ An assertion in place_order() raises if order_type is not FAK or GTC.    ║
╚══════════════════════════════════════════════════════════════════════════╝
"""

import asyncio
import json
import math
import os
import time
from typing import Any, Dict, List, Optional, Tuple

import aiohttp

from src.auth.l1_auth import (
    CTF_EXCHANGE_CONTRACT,
    EXCHANGE_V3_CONTRACT,
    NEG_RISK_CTF_EXCHANGE_CONTRACT,
    L1Auth,
    resolve_domain_version,
)
from src.auth.l2_auth import L2Auth
from src.api.rate_limiter import RateLimiter
from src.exceptions import TransientNetworkError, PermanentApiError
from src.logs.log_config import get_logger

logger = get_logger("clob_client")

# Valid order types — GTC for resting TP, FAK for cascading entries/SL
ALLOWED_ORDER_TYPES = frozenset(["GTC", "FAK"])


def _parse_book_level(price_raw: Any, size_raw: Any, raw_entry: Any = None) -> Optional[Tuple[float, float, Dict[str, Any]]]:
    """Parse an orderbook price level, rejecting non-finite or non-positive prices."""
    try:
        price = float(price_raw)
        size = float(size_raw)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(price) and math.isfinite(size)) or price <= 0.0:
        return None
    if isinstance(raw_entry, dict):
        entry = dict(raw_entry)
        entry.setdefault("price", str(price_raw))
        entry.setdefault("size", str(size_raw))
    else:
        entry = {"price": str(price_raw), "size": str(size_raw)}
    return price, size, entry


def normalize_orderbook_levels(levels: Any, side: str) -> List[Dict[str, Any]]:
    """
    Normalize orderbook levels (REST list or WS dict) into canonical best-first order.
    Bids sort descending (highest bid first); asks sort ascending (lowest ask first).
    """
    parsed: List[Tuple[float, Dict[str, Any]]] = []
    if isinstance(levels, dict):
        for p_raw, s_raw in levels.items():
            item = _parse_book_level(p_raw, s_raw)
            if item is not None:
                parsed.append((item[0], item[2]))
    elif isinstance(levels, list):
        for lvl in levels:
            if isinstance(lvl, dict):
                item = _parse_book_level(lvl.get("price"), lvl.get("size", 0.0), lvl)
                if item is not None:
                    parsed.append((item[0], item[2]))

    reverse = side.lower() in ("bid", "bids", "sell")
    parsed.sort(key=lambda pair: pair[0], reverse=reverse)
    return [entry for _, entry in parsed]


def normalize_orderbook(book: Any) -> Any:
    """Return a copy of an orderbook dict with bids descending and asks ascending."""
    if not isinstance(book, dict):
        return book
    normalized = dict(book)
    if "bids" in normalized:
        normalized["bids"] = normalize_orderbook_levels(normalized["bids"], "bids")
    if "asks" in normalized:
        normalized["asks"] = normalize_orderbook_levels(normalized["asks"], "asks")
    return normalized


def get_best_book_price(levels: Any, side: str) -> Optional[float]:
    """Return highest bid or lowest ask across list or dict book levels regardless of input sort."""
    normalized = normalize_orderbook_levels(levels, side)
    if not normalized:
        return None
    return float(normalized[0]["price"])


class ClobClient:
    """
    Async client for the Polymarket CLOB API.
    Handles authenticated order operations with rate limiting.
    """

    def __init__(
        self,
        auth: L2Auth,
        clob_api_url: str = "https://clob.polymarket.com",
        rate_limiter: Optional[RateLimiter] = None,
        paper_trade: bool = True,
        l1_auth: Optional[L1Auth] = None,
        funder: Optional[str] = None,
        signature_type: Optional[int] = None,
        gamma_api_url: str = "https://gamma-api.polymarket.com",
    ):
        self._auth = auth
        self._base_url = clob_api_url.rstrip("/")
        self._gamma_api_url = gamma_api_url.rstrip("/")
        self._rate_limiter = rate_limiter
        self._paper_trade = paper_trade
        self._l1_auth = l1_auth
        self._funder = funder
        self._signature_type = signature_type if signature_type is not None else (2 if funder else 0)
        self._paper_orders = {}  # Track pending paper trades
        self.ws = None           # Reference for price auditing
        self._session: Optional[aiohttp.ClientSession] = None
        self._cached_balance = None
        self._last_balance_fetch_time = 0.0
        self._token_protocol: Dict[str, Tuple[str, bool]] = {}  # token_id -> (protocol_version, neg_risk)

        mode = "PAPER" if paper_trade else "LIVE"
        logger.info(
            "clob_client_initialized",
            base_url=self._base_url,
            mode=mode,
            message=f"CLOB client ready in {mode} mode",
        )

    @property
    def is_paper(self) -> bool:
        return self._paper_trade

    def get_synced_time(self) -> float:
        """Get current UTC timestamp adjusted for clock drift offset."""
        return self._auth.get_synced_time()

    async def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            connector = aiohttp.TCPConnector(
                limit=100,
                limit_per_host=20,
                keepalive_timeout=75.0,
                ttl_dns_cache=300,
                enable_cleanup_closed=True,
            )
            self._session = aiohttp.ClientSession(
                connector=connector,
                timeout=aiohttp.ClientTimeout(total=10, connect=3)
            )
        return self._session

    def get_cached_balance_sync(self) -> Optional[float]:
        """Returns the in-memory cached wallet balance without blocking on REST calls."""
        if self._cached_balance and isinstance(self._cached_balance, dict):
            try:
                return float(self._cached_balance.get("balance", 0.0))
            except (ValueError, TypeError):
                pass
        return None

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()
            self._session = None

    async def _request(
        self,
        method: str,
        path: str,
        body: Optional[Dict] = None,
        is_order: bool = False,
    ) -> Tuple[int, Any]:
        """
        Make an authenticated, rate-limited request to the CLOB API.
        Returns (status_code, response_data).
        """
        # Rate limit
        if self._rate_limiter:
            if is_order:
                await self._rate_limiter.acquire_order()
            else:
                await self._rate_limiter.acquire_api_call()

        session = await self._ensure_session()

        body_str = json.dumps(body, separators=(",", ":")) if body else ""
        headers = self._auth.build_headers(method, path, body_str)

        url = f"{self._base_url}{path}"

        try:
            if method.upper() == "GET":
                async with session.get(url, headers=headers) as resp:
                    status = resp.status
                    data = await resp.json() if resp.content_type == "application/json" else await resp.text()
            elif method.upper() == "POST":
                async with session.post(url, headers=headers, data=body_str) as resp:
                    status = resp.status
                    data = await resp.json() if resp.content_type == "application/json" else await resp.text()
            elif method.upper() == "DELETE":
                async with session.delete(url, headers=headers, data=body_str) as resp:
                    status = resp.status
                    data = await resp.json() if resp.content_type == "application/json" else await resp.text()
            else:
                raise ValueError(f"Unsupported HTTP method: {method}")

            # Handle 401s with automatic server time resync and 1-time retry
            if status == 401:
                logger.warning("auth_401_detected_attempting_resync", method=method, path=path)
                try:
                    await self._auth.sync_server_time(session)
                    retry_headers = self._auth.build_headers(method, path, body_str)
                    if method.upper() == "GET":
                        async with session.get(url, headers=retry_headers) as retry_resp:
                            status = retry_resp.status
                            data = await retry_resp.json() if retry_resp.content_type == "application/json" else await retry_resp.text()
                    elif method.upper() == "POST":
                        async with session.post(url, headers=retry_headers, data=body_str) as retry_resp:
                            status = retry_resp.status
                            data = await retry_resp.json() if retry_resp.content_type == "application/json" else await retry_resp.text()
                    elif method.upper() == "DELETE":
                        async with session.delete(url, headers=retry_headers, data=body_str) as retry_resp:
                            status = retry_resp.status
                            data = await retry_resp.json() if retry_resp.content_type == "application/json" else await retry_resp.text()
                except Exception as retry_err:
                    logger.warning("auth_401_retry_failed", error=str(retry_err))

                if status == 401:
                    self._auth.record_401()
                    self._auth.log_auth_failure_details(method, path, status, str(data))
                    if self._auth.should_kill:
                        logger.critical(
                            "auth_kill_threshold",
                            consecutive_401s=self._auth.consecutive_401s,
                            message=f"AUTH KILL THRESHOLD REACHED — {self._auth.consecutive_401s} consecutive 401s",
                        )
                else:
                    self._auth.reset_401_counter()
            else:
                self._auth.reset_401_counter()

            return status, data

        except (aiohttp.ClientConnectorError,
                aiohttp.ServerDisconnectedError,
                asyncio.TimeoutError,
                ConnectionResetError,
                BrokenPipeError) as e:
            logger.error(
                "clob_api_transient_error",
                method=method,
                path=path,
                error_type=type(e).__name__,
                error=str(e),
                message=f"CLOB API transient error ({type(e).__name__}): {e}",
            )
            raise TransientNetworkError(str(e)) from e

        except aiohttp.ClientError as e:
            logger.error(
                "clob_api_connection_error",
                method=method,
                path=path,
                error=str(e),
                message=f"CLOB API connection error: {e}",
            )
            return 0, {"error": str(e)}

    # -----------------------------------------------------------------
    # Protocol V1 / V2 Routing Registry
    # -----------------------------------------------------------------

    def register_token_protocol(
        self,
        token_id: Optional[str],
        protocol_version: Optional[str] = None,
        neg_risk: Optional[bool] = None,
    ) -> None:
        """Cache a token's settlement protocol version ('v1'|'v2') and neg_risk flag."""
        if not token_id:
            return
        proto = str(protocol_version or "v1").strip().lower()
        if proto not in ("v1", "v2"):
            proto = "v1"
        self._token_protocol[str(token_id)] = (proto, bool(neg_risk))

    def register_market_protocol(self, market: Optional[Dict[str, Any]]) -> None:
        """Cache protocol routing metadata for both outcome tokens of a market dict."""
        if not isinstance(market, dict):
            return
        proto = market.get("protocol_version") or market.get("version") or "v1"
        neg_risk = bool(market.get("neg_risk") if market.get("neg_risk") is not None else market.get("negRisk", False))
        self.register_token_protocol(market.get("yes_token_id"), proto, neg_risk)
        self.register_token_protocol(market.get("no_token_id"), proto, neg_risk)

    def resolve_exchange_config(
        self,
        token_id: Optional[str] = None,
        verifying_contract: Optional[str] = None,
        domain_version: Optional[str] = None,
        protocol_version: Optional[str] = None,
        neg_risk: Optional[bool] = None,
    ) -> Tuple[str, str, str]:
        """Resolve (verifying_contract, eip712_domain_version, conditional_asset_type) for a token."""
        if verifying_contract is not None:
            resolved_domain = resolve_domain_version(verifying_contract, domain_version)
            asset_type = "CONDITIONAL-V2" if resolved_domain == "3" else "CONDITIONAL"
            return verifying_contract, resolved_domain, asset_type

        cached_proto, cached_neg = (
            self._token_protocol.get(str(token_id), ("v1", False)) if token_id else ("v1", False)
        )
        proto = str(protocol_version or cached_proto or "v1").strip().lower()
        is_neg_risk = bool(cached_neg if neg_risk is None else neg_risk)

        if proto == "v2":
            return EXCHANGE_V3_CONTRACT, resolve_domain_version(EXCHANGE_V3_CONTRACT, domain_version), "CONDITIONAL-V2"
        if is_neg_risk:
            return (
                NEG_RISK_CTF_EXCHANGE_CONTRACT,
                resolve_domain_version(NEG_RISK_CTF_EXCHANGE_CONTRACT, domain_version),
                "CONDITIONAL",
            )
        return CTF_EXCHANGE_CONTRACT, resolve_domain_version(CTF_EXCHANGE_CONTRACT, domain_version), "CONDITIONAL"

    async def _ensure_token_protocol(self, token_id: str) -> None:
        """Fetch and cache missing token protocol metadata in live mode via Gamma."""
        if not token_id or str(token_id) in self._token_protocol:
            return
        if self._paper_trade or "PYTEST_CURRENT_TEST" in os.environ:
            return
        try:
            session = await self._ensure_session()
            url = f"{self._gamma_api_url}/markets?clob_token_ids={token_id}"
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=2.0)) as resp:
                if resp.status == 200:
                    rows = await resp.json()
                    if isinstance(rows, list) and rows:
                        raw = rows[0]
                        proto = str(raw.get("version") or "v1").strip().lower()
                        nr = bool(raw.get("negRisk", False))
                        self.register_token_protocol(str(token_id), proto, nr)
        except Exception as e:
            logger.debug("gamma_protocol_lookup_failed", token_id=token_id, error=str(e))

    # -----------------------------------------------------------------
    # Orderbook
    # -----------------------------------------------------------------

    async def get_orderbook(self, token_id: str) -> Optional[Dict]:
        """
        Fetch the current orderbook for a token, sorted best-first
        (bids descending, asks ascending).
        """
        # 1. Check WebSocket cache first (Zero-latency)
        if hasattr(self, "ws") and self.ws:
            book = self.ws.get_full_book(token_id)
            if book:
                return normalize_orderbook(book)

        status, data = await self._request("GET", f"/book?token_id={token_id}")

        if status == 200 and isinstance(data, dict):
            return normalize_orderbook(data)

        logger.warning(
            "orderbook_fetch_failed",
            token_id=token_id,
            status=status,
            message=f"Failed to fetch orderbook for {token_id}",
        )
        return None

    def get_available_volume_at_ask(self, orderbook: Dict, side: str = "NO") -> float:
        """
        Calculate total available volume at current best (lowest) ask price.
        Used for slippage guard.
        """
        asks = normalize_orderbook_levels(orderbook.get("asks", []), "asks")
        if not asks:
            return 0.0

        best_ask = float(asks[0].get("price", 0))
        if best_ask <= 0:
            return 0.0

        total_volume = 0.0
        for ask in asks:
            price = float(ask.get("price", 0))
            if abs(price - best_ask) < 0.0001:
                size = float(ask.get("size", 0))
                total_volume += price * size
            else:
                break

        return total_volume

    # -----------------------------------------------------------------
    # Order Placement
    # -----------------------------------------------------------------

    async def place_order(
        self,
        token_id: str,
        side: str,
        price: float,
        size: float,
        order_type: str = "FAK",
        verifying_contract: Optional[str] = None,
        domain_version: Optional[str] = None,
        protocol_version: Optional[str] = None,
        neg_risk: Optional[bool] = None,
    ) -> Optional[Dict]:
        """
        Place an order on the CLOB (auto-routing Protocol V2 -> ExchangeV3 and V1 -> CTF Exchange).

        ENFORCED: Only FAK and GTC orders are accepted.
        An assertion will raise if any other order type is attempted.

        Args:
            token_id: The token/position ID to trade
            side: "BUY" or "SELL"
            price: Limit price
            size: Number of shares (NOT USDC amount)
            order_type: Must be FAK or GTC — raises AssertionError otherwise
            verifying_contract: Optional explicit EIP-712 verifyingContract address override
            domain_version: Optional explicit EIP-712 domain version override
            protocol_version: Optional market protocol version override ('v1' or 'v2')
            neg_risk: Optional NegRisk market flag override

        Returns:
            Order response dict if accepted, None if rejected/error
        """
        # ═══════════════════════════════════════════════════════════
        # MISTAKE 2 GUARD: Permitted order types enforced
        # GTC orders get sniped by HFT bots on news breaks (only allowed for TP)
        # Market orders cause catastrophic slippage
        # ═══════════════════════════════════════════════════════════
        assert order_type in ALLOWED_ORDER_TYPES, (
            f"FORBIDDEN: Order type '{order_type}' is not allowed. "
            f"Only {ALLOWED_ORDER_TYPES} are permitted. "
            f"GTC orders get sniped, Market orders cause slippage."
        )

        # Paper trade: simulate the order
        if self._paper_trade:
            return self._simulate_paper_order(token_id, side, price, size, order_type)

        if not self._l1_auth:
            raise ValueError(
                "CRITICAL: L1Auth is required for live order placement. "
                "Initialize ClobClient with l1_auth to sign orders."
            )

        if verifying_contract is None and protocol_version is None and str(token_id) not in self._token_protocol:
            await self._ensure_token_protocol(str(token_id))

        resolved_contract, resolved_domain_version, _ = self.resolve_exchange_config(
            token_id=token_id,
            verifying_contract=verifying_contract,
            domain_version=domain_version,
            protocol_version=protocol_version,
            neg_risk=neg_risk,
        )

        import random
        salt = int(random.randint(1, 2**32 - 1))

        # Checksum addresses
        from eth_utils import to_checksum_address
        maker = to_checksum_address(self._funder if self._funder else self._auth._address)
        signer = to_checksum_address(self._l1_auth.address)

        # Calculate makerAmount and takerAmount in atomic units (6 decimals)
        # USDC (collateral) requires max 2 decimals accuracy (multiple of 10**4 in atomic units)
        # Shares (outcome tokens) require max 4 decimals accuracy (multiple of 10**2 in atomic units)
        usdc_atomic = int(round(size * price * 100)) * 10000
        shares_atomic = int(round(size * 10000)) * 100

        if side.upper() == "BUY":
            maker_amount = usdc_atomic
            taker_amount = shares_atomic
        else:
            maker_amount = shares_atomic
            taker_amount = usdc_atomic

        # Adjust timestamp using server time in seconds, converted to milliseconds
        adjusted_seconds = float(self._auth._get_timestamp())
        timestamp = int(adjusted_seconds * 1000)

        # Determine signatureType
        sig_type = self._signature_type

        # Prepare order message for EIP-712 signing
        order_to_sign = {
            "salt": str(salt),
            "maker": maker,
            "signer": signer,
            "tokenId": token_id,
            "makerAmount": str(maker_amount),
            "takerAmount": str(taker_amount),
            "side": 0 if side.upper() == "BUY" else 1,
            "signatureType": sig_type,
            "timestamp": str(timestamp),
            "metadata": "0x0000000000000000000000000000000000000000000000000000000000000000",
            "builder": "0x0000000000000000000000000000000000000000000000000000000000000000",
        }

        try:
            signature = self._l1_auth.sign_order(
                order_to_sign,
                verifying_contract=resolved_contract,
                domain_version=resolved_domain_version,
            )
        except Exception as e:
            logger.error("order_signing_failed", error=str(e), message="Failed to sign V2/V3 order via L1Auth")
            return None

        order_body = {
            "order": {
                "salt": int(salt),
                "maker": maker,
                "signer": signer,
                "tokenId": token_id,
                "makerAmount": str(maker_amount),
                "takerAmount": str(taker_amount),
                "side": side.upper(),
                "expiration": "0",
                "signatureType": sig_type,
                "timestamp": str(timestamp),
                "metadata": "0x0000000000000000000000000000000000000000000000000000000000000000",
                "builder": "0x0000000000000000000000000000000000000000000000000000000000000000",
                "signature": signature,
            },
            "owner": self._auth._api_key,
            "orderType": order_type,
            "deferExec": False,
            "postOnly": False
        }

        logger.info(
            "placing_order_v2",
            token_id=token_id,
            side=side,
            price=price,
            size=size,
            order_type=order_type,
            verifying_contract=resolved_contract,
            domain_version=resolved_domain_version,
            maker_amount=maker_amount,
            taker_amount=taker_amount,
            timestamp=timestamp,
            message=f"Placing {order_type} {side} order (domain v{resolved_domain_version}): {size} shares @ {price}",
        )

        status, data = await self._request("POST", "/order", body=order_body, is_order=True)

        if status in (200, 201) and isinstance(data, dict):
            self._cached_balance = None
            self._last_balance_fetch_time = 0.0
            order_id = data.get("orderID") or data.get("id")
            logger.info(
                "order_accepted",
                order_id=order_id,
                token_id=token_id,
                status=status,
                message=f"Order accepted — ID: {order_id}",
            )
            return data

        # Check for standard FAK mismatch killed status (HTTP 400 with orderID and match error)
        if status == 400 and isinstance(data, dict) and ("orderID" in data or "id" in data):
            error_msg = data.get("error", "")
            if "no orders found to match" in error_msg.lower() or "partially filled or killed" in error_msg.lower():
                order_id = data.get("orderID") or data.get("id")
                logger.info(
                    "order_killed_no_match",
                    order_id=order_id,
                    token_id=token_id,
                    status=status,
                    message=f"FAK order killed (no match found) — ID: {order_id}",
                )
                data["status"] = "KILLED"
                return data

        logger.error(
            "order_rejected",
            token_id=token_id,
            side=side,
            price=price,
            size=size,
            status=status,
            response=str(data)[:500],
            message=f"Order rejected — status {status}",
        )
        return None

    def restore_paper_order(
        self,
        order_id: str,
        token_id: str,
        side: str,
        price: float,
        size: float,
        order_type: str,
    ) -> None:
        """Rehydrate a paper order across restarts."""
        if self._paper_trade and order_id not in self._paper_orders:
            self._paper_orders[order_id] = {
                "orderID": order_id,
                "status": "PENDING",
                "price": float(price),
                "size": str(int(size)),
                "side": side,
                "type": order_type,
                "token_id": token_id
            }

    def _simulate_paper_order(
        self,
        token_id: str,
        side: str,
        price: float,
        size: float,
        order_type: str,
    ) -> Dict:
        """Simulate an order fill for paper trading mode."""
        import uuid
        if self._paper_trade:
            effective_price = price
            order_id = f"paper_{side.lower()}_{uuid.uuid4().hex[:8]}"
            logger.info("paper_order_placed", side=side, price=round(effective_price, 4), order_id=order_id)
        else:
            order_id = f"paper_{uuid.uuid4().hex[:16]}"
            effective_price = price

        logger.info(
            "paper_order_simulated",
            order_id=order_id,
            token_id=token_id,
            side=side,
            price=price,
            size=size,
            message=f"PAPER: Simulated {side} {size} shares @ {price}",
        )

        actual_shares = int(size)
        
        status = "PENDING" if order_type == "GTC" else "MATCHED"
        fail_reason = None
        available_shares = 0.0
        filled_shares = float(actual_shares)
        
        if order_type == "FAK" and hasattr(self, "ws") and self.ws:
            book = self.ws.book_cache.get(token_id) if hasattr(self.ws, "book_cache") else None
            
            if side == "BUY":
                ask = self.ws.ask_cache.get(token_id)
                if ask is None or price < ask:
                    status = "FAILED"
                    fail_reason = f"price_limit_breach (limit={price:.4f}, best_ask={ask if ask is not None else 'None'})"
                    filled_shares = 0.0
                elif book:
                    # Check real depth from asks
                    asks = book.get("asks", {})
                    valid_asks = {float(p): float(sz) for p, sz in asks.items() if float(p) <= price}
                    available_shares = sum(valid_asks.values())
                    filled_shares = min(float(actual_shares), available_shares)
                    if filled_shares <= 0.0:
                        status = "FAILED"
                        fail_reason = f"insufficient_depth (requested={actual_shares}, available={available_shares:.2f} shares up to limit {price:.4f})"
                    else:
                        # Sweep asks ascending (cheapest first)
                        sorted_asks = sorted(valid_asks.items())
                        remaining = filled_shares
                        total_cost = 0.0
                        for level_p, level_sz in sorted_asks:
                            if remaining <= 0.0:
                                break
                            take_qty = min(level_sz, remaining)
                            total_cost += take_qty * level_p
                            remaining -= take_qty
                        if filled_shares > 0.0:
                            effective_price = total_cost / filled_shares
                else:
                    status = "FAILED"
                    fail_reason = "missing_orderbook_cache"
                    filled_shares = 0.0
            else:  # SELL
                bid = self.ws.bid_cache.get(token_id)
                if bid is None or price > bid:
                    status = "FAILED"
                    fail_reason = f"price_limit_breach (limit={price:.4f}, best_bid={bid if bid is not None else 'None'})"
                    filled_shares = 0.0
                elif book:
                    # Check real depth from bids
                    bids = book.get("bids", {})
                    valid_bids = {float(p): float(sz) for p, sz in bids.items() if float(p) >= price}
                    available_shares = sum(valid_bids.values())
                    filled_shares = min(float(actual_shares), available_shares)
                    if filled_shares <= 0.0:
                        status = "FAILED"
                        fail_reason = f"insufficient_depth (requested={actual_shares}, available={available_shares:.2f} shares up to limit {price:.4f})"
                    else:
                        # Sweep bids descending (highest first)
                        sorted_bids = sorted(valid_bids.items(), reverse=True)
                        remaining = filled_shares
                        total_cost = 0.0
                        for level_p, level_sz in sorted_bids:
                            if remaining <= 0.0:
                                break
                            take_qty = min(level_sz, remaining)
                            total_cost += take_qty * level_p
                            remaining -= take_qty
                        if filled_shares > 0.0:
                            effective_price = total_cost / filled_shares
                else:
                    status = "FAILED"
                    fail_reason = "missing_orderbook_cache"
                    filled_shares = 0.0
                    
        if status == "FAILED":
            logger.warning(
                "paper_order_rejected_by_market",
                side=side,
                price=price,
                size=actual_shares,
                token_id=token_id[-8:],
                reason=fail_reason,
                message=f"PAPER: Simulated {order_type} {side} rejected by market: {fail_reason}"
            )
        else:
            logger.info(
                "paper_order_filled",
                side=side,
                price=price,
                size=filled_shares,
                order_type=order_type,
                token_id=token_id[-8:],
                message=f"PAPER: Simulated {order_type} {side} filled: {filled_shares}/{actual_shares} shares"
            )

        order_data = {
            "orderID": order_id,
            "status": status,
            "price": float(round(effective_price, 4)),
            "size": str(actual_shares - int(filled_shares)) if status != "FAILED" else str(actual_shares),
            "size_matched": str(int(filled_shares)) if status != "FAILED" else "0",
            "original_size": str(actual_shares),
            "side": side,
            "type": order_type,
            "token_id": token_id
        }
        
        # Save to registry for status auditing
        self._paper_orders[order_id] = order_data
        
        return order_data

    # -----------------------------------------------------------------
    # Order Status — NEVER assume fill from placement
    # -----------------------------------------------------------------

    async def get_order_status(self, order_id: str) -> Optional[Dict]:
        """Fetch the current status of an order."""
        if self._paper_trade:
            # Check the in-memory paper order registry
            order = self._paper_orders.get(order_id)
            if not order:
                return {"status": "NOT_FOUND"}
            
            if order["status"] in ("MATCHED", "FAILED", "CANCELLED"):
                return order

            # Audit price via WS cache
            if self.ws:
                side = order["side"]
                token_id = order["token_id"]
                
                if side == "SELL":
                    cur = self.ws.bid_cache.get(token_id) or self.ws.price_cache.get(token_id)
                else:
                    cur = self.ws.ask_cache.get(token_id) or self.ws.price_cache.get(token_id)
                    
                if cur:
                    target = order["price"]
                    # SELL (TP): Fill if price >= target
                    # BUY (Entry): Fill if price <= target
                    if (side == "SELL" and cur >= target) or (side == "BUY" and cur <= target):
                        order["status"] = "MATCHED"
                        logger.info("paper_order_filled_by_market", order_id=order_id, price=cur, target=target)
            
            return order

        status, data = await self._request("GET", f"/data/order/{order_id}")

        if status == 200:
            return data
        
        if status == 404:
            logger.warning("ghost_order_detected", order_id=order_id, message="Order not found (404) — treating as FAILED")
            return {"status": "FAILED", "orderID": order_id}

        logger.warning(
            "order_status_fetch_failed",
            order_id=order_id,
            status=status,
            message=f"Failed to fetch order status for {order_id}",
        )
        return None

    async def wait_for_fill(
        self,
        order_id: str,
        timeout_seconds: float = 5.0,
        poll_interval: float = 0.1,
    ) -> Optional[str]:
        """
        Poll order status until confirmed MATCHED/CANCELLED or timeout.
        Returns the final status string, or None on timeout.

        MISTAKE 12 GUARD: Don't trust API success without verifying state.
        """
        start = time.monotonic()
        while time.monotonic() - start < timeout_seconds:
            order = await self.get_order_status(order_id)
            if order:
                status = order.get("status", "").upper()
                if status in ("MATCHED", "FILLED"):
                    return "MATCHED"
                elif status in ("CANCELLED", "EXPIRED", "FAILED", "NOT_FOUND"):
                    return status
            await asyncio.sleep(poll_interval)

        logger.error(
            "order_fill_timeout",
            order_id=order_id,
            timeout=timeout_seconds,
            message=f"Order fill confirmation timed out after {timeout_seconds}s",
        )
        return None

    # -----------------------------------------------------------------
    # Cancel Operations — Kill Switch Support
    # -----------------------------------------------------------------

    async def cancel_order(self, order_id: str) -> bool:
        """Cancel a single order. Returns True if successful."""
        if self._paper_trade:
            self._paper_orders.pop(order_id, None)
            logger.info("paper_cancel", order_id=order_id, message="PAPER: Order cancelled")
            return True

        body = {"orderID": order_id}
        status, data = await self._request("DELETE", "/order", body=body)
        success = status == 200

        if success:
            logger.info(
                "order_cancelled",
                order_id=order_id,
                message=f"Order {order_id} cancelled",
            )
        else:
            logger.error(
                "cancel_failed",
                order_id=order_id,
                status=status,
                message=f"Failed to cancel order {order_id}",
            )

        return success

    async def cancel_all_orders(self) -> bool:
        """
        Cancel ALL open orders immediately.
        Used by kill switch — this must be the FIRST action in shutdown.
        Uses the bulk cancel-all endpoint, not individual cancels.
        """
        if self._paper_trade:
            self._paper_orders.clear()
            logger.info("paper_cancel_all", message="PAPER: All orders cancelled")
            return True

        logger.critical(
            "cancel_all_initiated",
            message="CANCELLING ALL OPEN ORDERS — kill switch sequence",
        )

        status, data = await self._request("DELETE", "/cancel-all", is_order=True)
        success = status == 200

        if success:
            logger.info(
                "all_orders_cancelled",
                response=str(data)[:500],
                message="All orders cancelled successfully",
            )
        else:
            logger.critical(
                "cancel_all_failed",
                status=status,
                response=str(data)[:500],
                message=f"CRITICAL: Failed to cancel all orders — status {status}",
            )

        return success

    # -----------------------------------------------------------------
    # Price Data
    # -----------------------------------------------------------------

    async def get_current_price(self, token_id: str, side: str = "sell") -> Optional[float]:
        """Get the best executable price ('buy' -> lowest ask, 'sell' -> highest bid)."""
        book = await self.get_orderbook(token_id)
        if not book:
            return None

        if side.lower() == "sell":
            return get_best_book_price(book.get("bids", []), "bids")
        return get_best_book_price(book.get("asks", []), "asks")

    async def get_account_balance(self, protocol_version: Optional[str] = None) -> Optional[Dict]:
        """
        Fetch the account collateral balance and allowance from the CLOB API.
        Defaults to checking ExchangeV3 (Protocol V2) when available, and includes both
        ExchangeV3 (V2) and CTF Exchange (V1) allowances cleanly.
        """
        cache_proto = str(protocol_version or "auto").lower()
        now = time.time()
        if (
            self._cached_balance is not None
            and getattr(self, "_cached_balance_proto", None) == cache_proto
            and now - self._last_balance_fetch_time < 3.0
        ):
            return self._cached_balance

        path = f"/balance-allowance?asset_type=COLLATERAL&signature_type={self._signature_type}"
        if self._funder:
            path += f"&funder={self._funder}"
        status, data = await self._request("GET", path)
        if status == 200 and isinstance(data, dict):
            raw_balance = data.get("balance", "0")
            try:
                balance_usdc = float(raw_balance) / 10**6
            except (ValueError, TypeError):
                balance_usdc = 0.0

            allowances = data.get("allowances", {}) or {}
            allowances_lower = {str(k).lower(): v for k, v in allowances.items()}
            v3_raw = allowances_lower.get(EXCHANGE_V3_CONTRACT.lower())
            v1_raw = allowances_lower.get(CTF_EXCHANGE_CONTRACT.lower())

            if cache_proto == "v2":
                raw_allowance = v3_raw if v3_raw is not None else "0"
            elif cache_proto == "v1":
                raw_allowance = v1_raw if v1_raw is not None else "0"
            elif v3_raw is not None:
                raw_allowance = v3_raw
            elif v1_raw is not None:
                raw_allowance = v1_raw
            else:
                raw_allowance = next(iter(allowances.values()), "0")

            def _to_usdc(raw_val: Any) -> float:
                try:
                    return float(raw_val) / 10**6
                except (ValueError, TypeError):
                    return 0.0

            allowance_usdc = _to_usdc(raw_allowance)
            v3_allowance_usdc = _to_usdc(v3_raw or "0")
            v1_allowance_usdc = _to_usdc(v1_raw or "0")

            result = {
                "balance": f"{balance_usdc:.6f}",
                "allowance": f"{allowance_usdc:.6f}",
                "exchange_v3_allowance": f"{v3_allowance_usdc:.6f}",
                "ctf_allowance": f"{v1_allowance_usdc:.6f}",
                "raw_data": data,
            }
            self._cached_balance = result
            self._cached_balance_proto = cache_proto
            self._last_balance_fetch_time = now
            return result

        logger.warning(
            "balance_fetch_failed",
            status=status,
            message="Failed to fetch account balance from CLOB",
        )
        return None

    async def get_market_info(self, condition_id: str) -> Optional[Dict]:
        """
        Fetch full market details from the CLOB API by condition_id and cache token protocol routing.
        Source of truth for token mappings.
        """
        status, data = await self._request("GET", f"/markets/{condition_id}")
        if status == 200 and isinstance(data, dict):
            proto = data.get("version") or "v1"
            neg_risk = bool(data.get("neg_risk", False))
            for t in data.get("tokens", []) or []:
                tid = t.get("token_id") if isinstance(t, dict) else None
                if tid:
                    self.register_token_protocol(str(tid), proto, neg_risk)
            return data
        
        logger.warning(
            "clob_market_info_failed",
            condition_id=condition_id,
            status=status,
            message="Failed to fetch market info from CLOB"
        )
        return None

    async def get_token_balance(
        self,
        token_id: str,
        protocol_version: Optional[str] = None,
    ) -> Optional[float]:
        """
        Fetch the balance of a specific outcome token from the CLOB API
        using CONDITIONAL-V2 for Protocol V2 positions and CONDITIONAL for CTF.
        """
        if self._paper_trade:
            return 0.0

        if protocol_version is None and str(token_id) not in self._token_protocol:
            await self._ensure_token_protocol(str(token_id))

        _, _, asset_type = self.resolve_exchange_config(
            token_id=token_id,
            protocol_version=protocol_version,
        )

        path = f"/balance-allowance?asset_type={asset_type}&token_id={token_id}&signature_type={self._signature_type}"
        if self._funder:
            path += f"&funder={self._funder}"

        status, data = await self._request("GET", path)
        if status == 200 and isinstance(data, dict):
            raw_balance = data.get("balance", "0")
            try:
                # Outcome tokens have 6 decimal places in atomic units
                balance_shares = float(raw_balance) / 10**6
                return balance_shares
            except ValueError:
                return 0.0

        logger.warning(
            "token_balance_fetch_failed",
            token_id=token_id,
            asset_type=asset_type,
            status=status,
            message=f"Failed to fetch token balance for {token_id}",
        )
        return None

