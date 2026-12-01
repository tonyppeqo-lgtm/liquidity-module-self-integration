"""GlueX Liquidity Module for the Base Uniswap v4 Aerodrome MetaDEX03 Volatile Aggregator Hook.

Hook contract (Base Mainnet, chainId 8453, verified on BaseScan):
    0x2eA1E1Cdced53281397ED8a7D768B97bBe6b2888

Uniswap v4 PoolManager (Base Mainnet):
    0x498581fF718922c3f8e6A244956aF099B2652b2b

The hook exposes 2 high-liquidity Base Aerodrome MetaDEX03 Volatile pools (AERO/USDC and
WETH/VVV, ~$28.7M TVL, ~$2.42M/day volume) through Uniswap v4 with zero native v4 liquidity
(`beforeSwapReturnDelta`), empty `hookData`, and an immutable 1 bp (100 pips) author fee
taken from the gross swap output.
"""

from decimal import Decimal
from typing import Dict, Optional, Tuple

from templates.liquidity_module import LiquidityModule, Token

PIPS = 1_000_000
FEE_DENOM = 10_000
MAX_INPUT = (1 << 127) - 1
DEFAULT_AUTHOR_FEE_PIPS = 100

BASE_CHAIN_ID = 8453
BASE_POOL_MANAGER = "0x498581fF718922c3f8e6A244956aF099B2652b2b"
BASE_AERO_METADEX03_HOOK = "0x2eA1E1Cdced53281397ED8a7D768B97bBe6b2888"


class UniswapV4AeroMetaDEX03VolatileLiquidityModule(LiquidityModule):
    """Exact 0-wei off-chain quote simulator for AeroMetaDEX03VolatileAggregator on Base."""

    def _resolve_direction(
        self,
        pool_state: Dict,
        fixed_params: Dict,
        input_token: Token,
        output_token: Token,
    ) -> Optional[Tuple[bool, int, int, int, int, int]]:
        t0 = fixed_params.get("token0", "").lower()
        t1 = fixed_params.get("token1", "").lower()
        tin = input_token.address.lower()
        tout = output_token.address.lower()

        if tin == t0 and tout == t1:
            zero_for_one = True
        elif tin == t1 and tout == t0:
            zero_for_one = False
        else:
            return None

        reserves = pool_state.get("reserves")
        if not reserves or len(reserves) != 2:
            return None
        r0, r1 = int(reserves[0]), int(reserves[1])
        if r0 <= 0 or r1 <= 0:
            return None

        r_in, r_out = (r0, r1) if zero_for_one else (r1, r0)
        pool_fee_bps = int(pool_state.get("fee_bps", 30))
        if pool_fee_bps < 0 or pool_fee_bps >= FEE_DENOM:
            return None

        author_fee_pips = int(fixed_params.get("author_fee_pips", DEFAULT_AUTHOR_FEE_PIPS))
        if author_fee_pips < 0 or author_fee_pips > 500:
            return None

        protocol_fees = pool_state.get("protocol_fees", [0, 0])
        proto_fee_pips = int(protocol_fees[0] if zero_for_one else protocol_fees[1])
        if proto_fee_pips < 0 or proto_fee_pips >= PIPS:
            return None

        return zero_for_one, r_in, r_out, pool_fee_bps, author_fee_pips, proto_fee_pips

    @staticmethod
    def _pool_amount_out(amount_in: int, r_in: int, r_out: int, fee_bps: int) -> int:
        amount_in_after_fee = amount_in - (amount_in * fee_bps // FEE_DENOM)
        if amount_in_after_fee <= 0:
            return 0
        return (amount_in_after_fee * r_out) // (r_in + amount_in_after_fee)

    def get_amount_out(
        self,
        pool_state: Dict,
        fixed_params: Dict,
        input_token: Token,
        output_token: Token,
        input_amount: int,
    ) -> Tuple[Optional[int], Optional[int]]:
        if input_amount <= 0 or input_amount > MAX_INPUT:
            return None, None

        resolved = self._resolve_direction(pool_state, fixed_params, input_token, output_token)
        if resolved is None:
            return None, None
        _, r_in, r_out, pool_fee_bps, author_fee_pips, proto_fee_pips = resolved

        gross_out = self._pool_amount_out(input_amount, r_in, r_out, pool_fee_bps)
        if gross_out <= 0:
            return None, None

        author_fee = (gross_out * author_fee_pips) // PIPS
        net_after_author = gross_out - author_fee

        if proto_fee_pips > 0:
            proto_fee = (net_after_author * proto_fee_pips) // PIPS
            net_out = net_after_author - proto_fee
        else:
            net_out = net_after_author

        if net_out <= 0:
            return None, None

        pool_fee_in = (input_amount * pool_fee_bps) // FEE_DENOM
        return max(pool_fee_in, 1), net_out

    def get_amount_in(
        self,
        pool_state: Dict,
        fixed_params: Dict,
        input_token: Token,
        output_token: Token,
        output_amount: int,
    ) -> Tuple[Optional[int], Optional[int]]:
        if output_amount <= 0:
            return None, None

        resolved = self._resolve_direction(pool_state, fixed_params, input_token, output_token)
        if resolved is None:
            return None, None
        _, r_in, r_out, pool_fee_bps, author_fee_pips, proto_fee_pips = resolved

        if output_amount >= r_out:
            return None, None

        # Binary search for the smallest input_amount whose get_amount_out >= output_amount.
        lo = 1
        hi = 1
        while hi <= MAX_INPUT:
            _, out = self.get_amount_out(pool_state, fixed_params, input_token, output_token, hi)
            if out is not None and out >= output_amount:
                break
            hi <<= 1
        if hi > MAX_INPUT:
            hi = MAX_INPUT
            _, out = self.get_amount_out(pool_state, fixed_params, input_token, output_token, hi)
            if out is None or out < output_amount:
                return None, None

        while lo < hi:
            mid = (lo + hi) // 2
            _, out = self.get_amount_out(pool_state, fixed_params, input_token, output_token, mid)
            if out is not None and out >= output_amount:
                hi = mid
            else:
                lo = mid + 1

        pool_fee_in = (lo * pool_fee_bps) // FEE_DENOM
        return max(pool_fee_in, 1), lo

    def get_tvl(self, pool_state: Dict, token: Optional[Token] = None) -> Decimal:
        tokens = pool_state.get("tokens", [])
        reserves = pool_state.get("reserves", [])
        if len(tokens) != 2 or len(reserves) != 2:
            return Decimal("0")

        total = Decimal("0")
        for tok, res in zip(tokens, reserves):
            if token is not None and tok.address.lower() != token.address.lower():
                continue
            amt = Decimal(int(res)) / (Decimal(10) ** tok.decimals)
            total += amt * tok.reference_price
        return total

    def get_apy(self, pool_state: Dict) -> Decimal:
        tvl = self.get_tvl(pool_state)
        if tvl <= 0:
            return Decimal("0")
        vol_24h = Decimal(str(pool_state.get("volume_24h_native", "0")))
        if vol_24h <= 0:
            return Decimal("0")
        fee_bps = Decimal(int(pool_state.get("fee_bps", 30))) / Decimal(FEE_DENOM)
        return (vol_24h * fee_bps * Decimal("365")) / tvl
