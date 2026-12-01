"""GlueX Liquidity Module for the Base Uniswap v4 Aerodrome Slipstream xStocks Aggregator Hook.

Hook contract (Base Mainnet, chainId 8453, verified on BaseScan):
    0x3d6389e9f02afe379763b83ab619585c83582888

Uniswap v4 PoolManager (Base Mainnet):
    0x498581fF718922c3f8e6A244956aF099B2652b2b

The hook exposes 4 Base Aerodrome Slipstream CLMM xStocks pools (USDC/AMDc, USDC/ORCLc,
USDC/NFLXc, USDC/CRCLc) through Uniswap v4 with zero native v4 liquidity
(`beforeSwapReturnDelta`), empty `hookData`, and an immutable 5 bp (500 pips) author fee
taken from the gross swap output.
"""

from bisect import bisect_left, bisect_right
from decimal import Decimal
from typing import Dict, List, Optional, Tuple

from templates.liquidity_module import LiquidityModule, Token

Q96 = 1 << 96
MAX_UINT160 = (1 << 160) - 1
MAX_UINT256 = (1 << 256) - 1
MAX_INPUT = (1 << 127) - 1
MIN_TICK = -887272
MAX_TICK = 887272
MIN_SQRT_RATIO = 4295128739
MAX_SQRT_RATIO = 1461446703485210103287273052203988822378723970342
MIN_SQRT_RATIO_ADJ = MIN_SQRT_RATIO + 1
MAX_SQRT_RATIO_ADJ = MAX_SQRT_RATIO - 1
PIPS = 1_000_000
DEFAULT_AUTHOR_FEE_PIPS = 500
MAX_AUTHOR_FEE_PIPS = 500

BASE_CHAIN_ID = 8453
BASE_POOL_MANAGER = "0x498581fF718922c3f8e6A244956aF099B2652b2b"
BASE_AERO_SLIPSTREAM_XSTOCKS_HOOK = "0x3d6389e9f02afe379763b83ab619585c83582888"

_TICK_RATIOS = (
    (0x1, 0xFFFCB933BD6FAD37AA2D162D1A594001),
    (0x2, 0xFFF97272373D413259A46990580E213A),
    (0x4, 0xFFF2E50F5F656932EF12357CF3C7FDCC),
    (0x8, 0xFFE5CACA7E10E4E61C3624EAA0941CD0),
    (0x10, 0xFFCB9843D60F6159C9DB58835C926644),
    (0x20, 0xFF973B41FA98C081472E6896DFB254C0),
    (0x40, 0xFF2EA16466C96A3843EC78B326B52861),
    (0x80, 0xFE5DEE046A99A2A811C461F1969C3053),
    (0x100, 0xFCBE86C7900A88AEDCFFC83B479AA3A4),
    (0x200, 0xF987A7253AC413176F2B074CF7815E54),
    (0x400, 0xF3392B0822B70005940C7A398E4B70F3),
    (0x800, 0xE7159475A2C29B7443B29C7FA6E889D9),
    (0x1000, 0xD097F3BDFD2022B8845AD8F792AA5825),
    (0x2000, 0xA9F746462D870FDF8A65DC1F90E061E5),
    (0x4000, 0x70D869A156D2A1B890BB3DF62BAF32F7),
    (0x8000, 0x31BE135F97D08FD981231505542FCFA6),
    (0x10000, 0x9AA508B5B7A84E1C677DE54F3E99BC9),
    (0x20000, 0x5D6AF8DEDB81196699C329225EE604),
    (0x40000, 0x2216E584F5FA1EA926041BEDFE98),
    (0x80000, 0x48A170391F7DC42444E8FA2),
)


def _mul_div(a: int, b: int, denominator: int) -> int:
    return (a * b) // denominator


def _mul_div_rounding_up(a: int, b: int, denominator: int) -> int:
    prod = a * b
    return (prod + denominator - 1) // denominator


def _div_rounding_up(a: int, b: int) -> int:
    return (a + b - 1) // b


def get_sqrt_ratio_at_tick(tick: int) -> int:
    """Exact port of Uniswap V3 / Slipstream TickMath.getSqrtRatioAtTick."""
    if tick < MIN_TICK or tick > MAX_TICK:
        raise ValueError(f"Tick out of range: {tick}")
    abs_tick = -tick if tick < 0 else tick
    ratio = (
        0xFFFCB933BD6FAD37AA2D162D1A594001
        if (abs_tick & 0x1) != 0
        else 0x100000000000000000000000000000000
    )
    for bit, factor in _TICK_RATIOS[1:]:
        if (abs_tick & bit) != 0:
            ratio = (ratio * factor) >> 128
    if tick > 0:
        ratio = MAX_UINT256 // ratio
    return (ratio >> 32) + (1 if (ratio % (1 << 32)) != 0 else 0)


def _get_amount0_delta(sqrt_a: int, sqrt_b: int, liquidity: int, round_up: bool) -> int:
    if sqrt_a > sqrt_b:
        sqrt_a, sqrt_b = sqrt_b, sqrt_a
    numerator1 = liquidity << 96
    numerator2 = sqrt_b - sqrt_a
    if round_up:
        return _div_rounding_up(_mul_div_rounding_up(numerator1, numerator2, sqrt_b), sqrt_a)
    return _mul_div(numerator1, numerator2, sqrt_b) // sqrt_a


def _get_amount1_delta(sqrt_a: int, sqrt_b: int, liquidity: int, round_up: bool) -> int:
    if sqrt_a > sqrt_b:
        sqrt_a, sqrt_b = sqrt_b, sqrt_a
    if round_up:
        return _mul_div_rounding_up(liquidity, sqrt_b - sqrt_a, Q96)
    return _mul_div(liquidity, sqrt_b - sqrt_a, Q96)


def _get_next_sqrt_price_from_amount0_rounding_up(
    sqrt_p: int, liquidity: int, amount: int
) -> int:
    if amount == 0:
        return sqrt_p
    numerator1 = liquidity << 96
    product = amount * sqrt_p
    if product <= MAX_UINT256 and product // amount == sqrt_p:
        denominator = numerator1 + product
        if denominator <= MAX_UINT256 and denominator >= numerator1:
            return _mul_div_rounding_up(numerator1, sqrt_p, denominator)
    return _div_rounding_up(numerator1, (numerator1 // sqrt_p) + amount)


def _get_next_sqrt_price_from_amount1_rounding_down(
    sqrt_p: int, liquidity: int, amount: int
) -> int:
    if amount <= MAX_UINT160:
        quotient = (amount << 96) // liquidity
    else:
        quotient = _mul_div(amount, Q96, liquidity)
    return sqrt_p + quotient


def _get_next_sqrt_price_from_input(
    sqrt_p: int, liquidity: int, amount_in: int, zero_for_one: bool
) -> int:
    if zero_for_one:
        return _get_next_sqrt_price_from_amount0_rounding_up(sqrt_p, liquidity, amount_in)
    return _get_next_sqrt_price_from_amount1_rounding_down(sqrt_p, liquidity, amount_in)


def _compute_swap_step_exact_in(
    sqrt_ratio_current: int,
    sqrt_ratio_target: int,
    liquidity: int,
    amount_remaining: int,
    fee_pips: int,
) -> Tuple[int, int, int, int]:
    """Exact port of Uniswap V3 / Slipstream SwapMath.computeSwapStep for exact-in."""
    zero_for_one = sqrt_ratio_current >= sqrt_ratio_target
    amount_remaining_less_fee = _mul_div(amount_remaining, PIPS - fee_pips, PIPS)

    amount_in = (
        _get_amount0_delta(sqrt_ratio_target, sqrt_ratio_current, liquidity, True)
        if zero_for_one
        else _get_amount1_delta(sqrt_ratio_current, sqrt_ratio_target, liquidity, True)
    )

    if amount_remaining_less_fee >= amount_in:
        sqrt_ratio_next = sqrt_ratio_target
    else:
        sqrt_ratio_next = _get_next_sqrt_price_from_input(
            sqrt_ratio_current, liquidity, amount_remaining_less_fee, zero_for_one
        )

    max_reached = sqrt_ratio_target == sqrt_ratio_next
    if zero_for_one:
        amount_in = (
            amount_in
            if max_reached
            else _get_amount0_delta(sqrt_ratio_next, sqrt_ratio_current, liquidity, True)
        )
        amount_out = _get_amount1_delta(sqrt_ratio_next, sqrt_ratio_current, liquidity, False)
    else:
        amount_in = (
            amount_in
            if max_reached
            else _get_amount1_delta(sqrt_ratio_current, sqrt_ratio_next, liquidity, True)
        )
        amount_out = _get_amount0_delta(sqrt_ratio_current, sqrt_ratio_next, liquidity, False)

    if not max_reached:
        fee_amount = amount_remaining - amount_in
    else:
        fee_amount = _mul_div_rounding_up(amount_in, fee_pips, PIPS - fee_pips)

    return sqrt_ratio_next, amount_in, amount_out, fee_amount


def _next_initialized_tick_within_one_word(
    sorted_compressed_ticks: List[int],
    tick: int,
    tick_spacing: int,
    lte: bool,
) -> Tuple[int, bool]:
    """Exact port of Uniswap V3 / Slipstream TickBitmap.nextInitializedTickWithinOneWord."""
    # Python floor division matches Solidity's `tick / tickSpacing - (tick < 0 && tick % tickSpacing != 0 ? 1 : 0)`.
    compressed = tick // tick_spacing
    if lte:
        word_pos = compressed >> 8
        word_min = word_pos << 8
        # Highest initialized compressed tick <= compressed
        idx = bisect_right(sorted_compressed_ticks, compressed) - 1
        if idx >= 0 and sorted_compressed_ticks[idx] >= word_min:
            return sorted_compressed_ticks[idx] * tick_spacing, True
        return word_min * tick_spacing, False
    else:
        compressed_next = compressed + 1
        word_pos = compressed_next >> 8
        word_max = (word_pos << 8) + 255
        # Lowest initialized compressed tick >= compressed_next
        idx = bisect_left(sorted_compressed_ticks, compressed_next)
        if idx < len(sorted_compressed_ticks) and sorted_compressed_ticks[idx] <= word_max:
            return sorted_compressed_ticks[idx] * tick_spacing, True
        return word_max * tick_spacing, False


def quote_exact_input(
    pool_state: Dict,
    zero_for_one: bool,
    input_amount: int,
    author_fee_pips: int = DEFAULT_AUTHOR_FEE_PIPS,
) -> Optional[Tuple[int, int]]:
    """Simulate exact-input `AeroSlipstreamAggregator.quote(zeroForOne, -inputAmount, poolId)`.

    Returns `(gross_out, net_out)` or `None` if the swap would revert (e.g. PartialFill,
    invalid parameters, or zero output).
    """
    if input_amount <= 0 or input_amount > MAX_INPUT:
        return None
    if author_fee_pips < 0 or author_fee_pips > MAX_AUTHOR_FEE_PIPS:
        return None

    sqrt_price = int(pool_state["sqrt_price_x96"])
    tick = int(pool_state["tick"])
    liquidity = int(pool_state["liquidity"])
    fee_pips = int(pool_state["fee"])
    tick_spacing = int(pool_state["tick_spacing"])
    if fee_pips < 0 or fee_pips >= PIPS or tick_spacing <= 0:
        return None

    raw_ticks = pool_state.get("ticks", {})
    tick_map: Dict[int, int] = {int(k): int(v) for k, v in raw_ticks.items()}
    sorted_compressed = sorted(k // tick_spacing for k in tick_map.keys())

    protocol_fees = pool_state.get("protocol_fees", [0, 0])
    proto_fee_pips = int(protocol_fees[0] if zero_for_one else protocol_fees[1])
    if proto_fee_pips < 0 or proto_fee_pips >= PIPS:
        return None

    sqrt_price_limit = MIN_SQRT_RATIO_ADJ if zero_for_one else MAX_SQRT_RATIO_ADJ
    if zero_for_one and not (sqrt_price_limit < sqrt_price):
        return None
    if not zero_for_one and not (sqrt_price_limit > sqrt_price):
        return None

    amount_remaining = input_amount
    amount_calculated = 0
    max_steps = 4096

    for _ in range(max_steps):
        if amount_remaining == 0 or sqrt_price == sqrt_price_limit:
            break

        tick_next, initialized = _next_initialized_tick_within_one_word(
            sorted_compressed, tick, tick_spacing, zero_for_one
        )
        if tick_next < MIN_TICK:
            tick_next = MIN_TICK
        elif tick_next > MAX_TICK:
            tick_next = MAX_TICK

        sqrt_price_next_tick = get_sqrt_ratio_at_tick(tick_next)
        if zero_for_one:
            sqrt_price_target = (
                sqrt_price_limit
                if sqrt_price_next_tick < sqrt_price_limit
                else sqrt_price_next_tick
            )
        else:
            sqrt_price_target = (
                sqrt_price_limit
                if sqrt_price_next_tick > sqrt_price_limit
                else sqrt_price_next_tick
            )

        if liquidity > 0:
            sqrt_price_new, step_in, step_out, step_fee = _compute_swap_step_exact_in(
                sqrt_price, sqrt_price_target, liquidity, amount_remaining, fee_pips
            )
            amount_remaining -= step_in + step_fee
            amount_calculated += step_out
            sqrt_price = sqrt_price_new
        else:
            sqrt_price = sqrt_price_target

        if sqrt_price == sqrt_price_next_tick:
            if initialized:
                liq_net = tick_map.get(tick_next, 0)
                if zero_for_one:
                    liq_net = -liq_net
                liquidity += liq_net
                if liquidity < 0:
                    return None
            tick = tick_next - 1 if zero_for_one else tick_next
        else:
            # Swap finished inside the current tick range.
            break

    # AeroSlipstreamAggregator reverts with PartialFill() if the pool couldn't consume all input.
    if amount_remaining != 0:
        return None

    gross_out = amount_calculated
    if gross_out <= 0:
        return None

    after_author = gross_out - _mul_div(gross_out, author_fee_pips, PIPS)
    if proto_fee_pips > 0:
        net_out = after_author - _mul_div_rounding_up(after_author, proto_fee_pips, PIPS)
    else:
        net_out = after_author

    if net_out <= 0:
        return None
    return gross_out, net_out


class UniswapV4AeroSlipstreamXStocksLiquidityModule(LiquidityModule):
    """Exact 0-wei off-chain quote simulator for AeroSlipstreamAggregator v1.1 on Base."""

    @staticmethod
    def _resolve_direction(
        fixed_parameters: Dict, input_token: Token, output_token: Token
    ) -> Optional[bool]:
        t0 = fixed_parameters.get("token0", "").lower()
        t1 = fixed_parameters.get("token1", "").lower()
        in_addr = input_token.address.lower()
        out_addr = output_token.address.lower()
        if in_addr == t0 and out_addr == t1:
            return True
        if in_addr == t1 and out_addr == t0:
            return False
        return None

    def get_amount_out(
        self,
        pool_state: Dict,
        fixed_parameters: Dict,
        input_token: Token,
        output_token: Token,
        input_amount: int,
    ) -> tuple[int | None, int | None]:
        zero_for_one = self._resolve_direction(fixed_parameters, input_token, output_token)
        if zero_for_one is None or input_amount <= 0:
            return None, None

        author_fee_pips = int(fixed_parameters.get("author_fee_pips", DEFAULT_AUTHOR_FEE_PIPS))
        res = quote_exact_input(pool_state, zero_for_one, input_amount, author_fee_pips)
        if res is None:
            return None, None

        _, net_out = res
        pool_fee_pips = int(pool_state["fee"])
        total_fee_pips = pool_fee_pips + author_fee_pips
        fee_in_input = _mul_div_rounding_up(input_amount, total_fee_pips, PIPS)
        return fee_in_input, net_out

    def get_amount_in(
        self,
        pool_state: Dict,
        fixed_parameters: Dict,
        input_token: Token,
        output_token: Token,
        output_amount: int,
    ) -> tuple[int | None, int | None]:
        zero_for_one = self._resolve_direction(fixed_parameters, input_token, output_token)
        if zero_for_one is None or output_amount <= 0:
            return None, None

        out_idx = 1 if zero_for_one else 0
        reserves = pool_state.get("reserves")
        if reserves and len(reserves) == 2 and output_amount >= int(reserves[out_idx]):
            return None, None

        author_fee_pips = int(fixed_parameters.get("author_fee_pips", DEFAULT_AUTHOR_FEE_PIPS))

        # Exponential bracketing followed by binary search for exact minimum input.
        lo = 1
        hi = 1
        while hi <= MAX_INPUT:
            res = quote_exact_input(pool_state, zero_for_one, hi, author_fee_pips)
            if res is not None and res[1] >= output_amount:
                break
            lo = hi + 1
            if hi == MAX_INPUT:
                return None, None
            hi = min(hi * 2, MAX_INPUT)
        else:
            return None, None

        best: Optional[int] = None
        while lo <= hi:
            mid = (lo + hi) // 2
            res = quote_exact_input(pool_state, zero_for_one, mid, author_fee_pips)
            if res is not None and res[1] >= output_amount:
                best = mid
                hi = mid - 1
            else:
                lo = mid + 1

        if best is None:
            return None, None

        pool_fee_pips = int(pool_state["fee"])
        fee_in_input = _mul_div_rounding_up(best, pool_fee_pips + author_fee_pips, PIPS)
        return fee_in_input, best

    def get_apy(self, pool_state: Dict) -> Decimal:
        tvl = self.get_tvl(pool_state)
        volume_24h = Decimal(str(pool_state.get("volume_24h_native", "0")))
        if tvl <= 0 or volume_24h <= 0:
            return Decimal("0")
        fee_rate = Decimal(int(pool_state["fee"])) / Decimal(PIPS)
        return (volume_24h * fee_rate * Decimal("365")) / tvl

    def get_tvl(self, pool_state: Dict, token: Optional[Token] = None) -> Decimal:
        tokens = pool_state.get("tokens")
        reserves = pool_state.get("reserves")
        if not tokens or len(tokens) != 2 or not reserves or len(reserves) != 2:
            return Decimal("0")

        total = Decimal("0")
        for idx, tok in enumerate(tokens):
            if token is not None and tok.address.lower() != token.address.lower():
                continue
            amount_human = Decimal(int(reserves[idx])) / (Decimal(10) ** tok.decimals)
            total += amount_human * tok.reference_price
        return total
