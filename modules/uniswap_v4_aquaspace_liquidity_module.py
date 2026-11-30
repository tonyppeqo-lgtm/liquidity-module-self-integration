"""GlueX Liquidity Module for the Avalanche Uniswap v4 AquaSpace Aggregator Hook.

Hook contract (Avalanche C-Chain, chainId 43114, verified on Snowtrace/Routescan):
    0x39de8ff9e31e3df654870c14526e7d250ee82888

Uniswap v4 PoolManager (Avalanche C-Chain):
    0x06380C0e0912312B5150364B9DC4542BA0DbBc85

The hook exposes 8 Avalanche AquaSpace CLMM pools through Uniswap v4 with zero native
v4 liquidity (`beforeSwapReturnDelta`), empty `hookData`, and a fixed 3 bp (300 pips)
author fee taken from the gross swap output.
"""

from decimal import Decimal
from typing import Dict, Optional, Tuple

from templates.liquidity_module import LiquidityModule, Token

Q96 = 1 << 96
MAX_UINT128 = (1 << 128) - 1
MAX_UINT256 = (1 << 256) - 1
MAX_INPUT = (1 << 127) - 1
MIN_TICK = -887272
MAX_TICK = 887272
MAX_CROSSES = 16
PIPS = 1_000_000
DEFAULT_AUTHOR_FEE_PIPS = 300

AVALANCHE_CHAIN_ID = 43114
AVALANCHE_POOL_MANAGER = "0x06380C0e0912312B5150364B9DC4542BA0DbBc85"
AVALANCHE_AQUASPACE_HOOK = "0x39de8ff9e31e3df654870c14526e7d250ee82888"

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
    if amount <= (1 << 160) - 1:
        quotient = (amount << 96) // liquidity
    else:
        quotient = _mul_div(amount, Q96, liquidity)
    return sqrt_p + quotient


def _lower_price(price: int, liquidity: int, amount: int, boundary: int) -> int:
    padded = liquidity << 96
    if amount <= (MAX_UINT256 - padded) // price:
        nxt = _get_next_sqrt_price_from_amount0_rounding_up(price, liquidity, amount)
        if boundary <= nxt < price:
            return nxt
    return _div_rounding_up(padded, (padded // price) + amount)


def quote_exact_input(
    pool_state: Dict,
    zero_for_one: bool,
    amount_in: int,
    author_fee_pips: int = DEFAULT_AUTHOR_FEE_PIPS,
) -> Optional[Tuple[int, int]]:
    """Exact 0-wei simulation of `AquaSpaceAggregator.quote(zeroForOne, -amountIn, poolId)`.

    Returns `(gross_out, net_out)` or `None` if the swap reverts/exceeds bounds.
    """
    price = int(pool_state["sqrt_price_x96"])
    liquidity = int(pool_state["liquidity"])
    nearest = int(pool_state["nearest_tick"])
    fee = int(pool_state["fee"])
    tick_spacing = int(pool_state["tick_spacing"])
    reserves = [int(pool_state["reserves"][0]), int(pool_state["reserves"][1])]
    balances = [int(pool_state["balances"][0]), int(pool_state["balances"][1])]
    protocol_fees = [
        int(pool_state.get("protocol_fees", (0, 0))[0]),
        int(pool_state.get("protocol_fees", (0, 0))[1]),
    ]
    raw_ticks = pool_state["ticks"]

    def get_tick(idx: int) -> Optional[Dict[str, int]]:
        t = raw_ticks.get(idx)
        if t is None:
            t = raw_ticks.get(str(idx))
        return t

    in_idx = 0 if zero_for_one else 1
    out_idx = 1 - in_idx

    if (
        amount_in <= 0
        or amount_in > MAX_INPUT
        or balances[in_idx] != reserves[in_idx]
        or reserves[in_idx] + amount_in > MAX_UINT128
    ):
        return None

    if zero_for_one:
        next_tick = nearest
    else:
        t0 = get_tick(nearest)
        if t0 is None:
            return None
        next_tick = int(t0["next"])

    remaining = amount_in
    gross = 0
    crosses = 0

    while remaining > 0:
        if next_tick < MIN_TICK or next_tick > MAX_TICK:
            return None
        boundary = get_sqrt_ratio_at_tick(next_tick)
        if (zero_for_one and boundary > price) or (not zero_for_one and boundary < price):
            return None

        new_price = boundary
        cross = True
        if liquidity > 0:
            if zero_for_one:
                max_in = _get_amount0_delta(price, boundary, liquidity, False)
            else:
                max_in = _get_amount1_delta(price, boundary, liquidity, False)

            # AquaSpace rounds boundary input down and crosses on equality only price-up.
            cross = remaining > max_in or (not zero_for_one and remaining == max_in)
            if cross:
                remaining -= max_in
            else:
                if zero_for_one:
                    new_price = _lower_price(price, liquidity, remaining, boundary)
                else:
                    new_price = _get_next_sqrt_price_from_amount1_rounding_down(
                        price, liquidity, remaining
                    )
                remaining = 0

            if zero_for_one:
                step_output = _get_amount1_delta(price, new_price, liquidity, False)
            else:
                step_output = _get_amount0_delta(price, new_price, liquidity, False)
            gross += step_output - _mul_div_rounding_up(step_output, fee, PIPS)

        price = new_price
        if not cross:
            break

        crosses += 1
        if crosses > MAX_CROSSES or next_tick == MIN_TICK or next_tick == MAX_TICK:
            return None

        tick_data = get_tick(next_tick)
        if tick_data is None:
            return None
        prev_tick = int(tick_data["previous"])
        nxt_tick = int(tick_data["next"])
        tick_liq = int(tick_data["liquidity"])

        if next_tick % tick_spacing != 0 or prev_tick >= next_tick or nxt_tick <= next_tick:
            return None

        # AquaSpace stores unsigned liquidity; even ticks start ranges, odd ticks end them.
        # Use truncation-toward-zero quotient to match Solidity/JS integer division on negative ticks.
        q = int(next_tick / tick_spacing)
        is_lower = (q % 2) == 0
        liquidity += tick_liq if (is_lower != zero_for_one) else -tick_liq
        if liquidity < 0 or liquidity > MAX_UINT128:
            return None

        next_tick = prev_tick if zero_for_one else nxt_tick

    if (
        gross == 0
        or gross > MAX_INPUT
        or gross > reserves[out_idx]
        or gross > balances[out_idx]
    ):
        return None

    after_author = gross - _mul_div(gross, author_fee_pips, PIPS)
    net = after_author - _mul_div_rounding_up(after_author, protocol_fees[in_idx], PIPS)
    if net <= 0:
        return None
    return gross, net


class UniswapV4AquaSpaceLiquidityModule(LiquidityModule):
    """GlueX LiquidityModule for the Avalanche AquaSpace Uniswap v4 aggregator hook."""

    @staticmethod
    def _resolve_direction(
        fixed_parameters: Dict, input_token: Token, output_token: Token
    ) -> Optional[bool]:
        t0 = fixed_parameters["token0"].lower()
        t1 = fixed_parameters["token1"].lower()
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

        in_idx = 0 if zero_for_one else 1
        out_idx = 1 - in_idx
        reserves = [int(pool_state["reserves"][0]), int(pool_state["reserves"][1])]
        if output_amount >= reserves[out_idx]:
            return None, None

        author_fee_pips = int(fixed_parameters.get("author_fee_pips", DEFAULT_AUTHOR_FEE_PIPS))
        max_allowed = min(MAX_INPUT, MAX_UINT128 - reserves[in_idx])
        if max_allowed <= 0:
            return None, None

        # Exponential bracketing followed by binary search for exact minimum input.
        lo = 1
        hi = 1
        while hi <= max_allowed:
            res = quote_exact_input(pool_state, zero_for_one, hi, author_fee_pips)
            if res is not None and res[1] >= output_amount:
                break
            lo = hi + 1
            if hi == max_allowed:
                return None, None
            hi = min(hi * 2, max_allowed)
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
        reserves = pool_state["reserves"]
        if not tokens or len(tokens) != 2:
            return Decimal("0")

        total = Decimal("0")
        for idx, tok in enumerate(tokens):
            if token is not None and tok.address.lower() != token.address.lower():
                continue
            amount_human = Decimal(int(reserves[idx])) / (Decimal(10) ** tok.decimals)
            total += amount_human * tok.reference_price
        return total
