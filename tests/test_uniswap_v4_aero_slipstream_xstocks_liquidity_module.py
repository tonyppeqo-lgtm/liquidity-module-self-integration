import json
from decimal import Decimal
from pathlib import Path

from modules.uniswap_v4_aero_slipstream_xstocks_liquidity_module import (
    DEFAULT_AUTHOR_FEE_PIPS,
    UniswapV4AeroSlipstreamXStocksLiquidityModule,
)
from templates.liquidity_module import Token

FIXTURE_PATH = (
    Path(__file__).resolve().parent
    / "fixtures"
    / "base_aero_slipstream_xstocks_block_64805137.json"
)


def _load_fixtures():
    return json.loads(FIXTURE_PATH.read_text())


def _build_state_and_params(row):
    st = row["state"]
    t0 = Token(row["tokens"][0], row["symbols"][0], row["decimals"][0], Decimal("1"))
    t1 = Token(row["tokens"][1], row["symbols"][1], row["decimals"][1], Decimal("1"))
    ticks = {int(k): int(v) for k, v in row["ticks"].items()}
    pool_state = {
        "sqrt_price_x96": int(st["sqrt_price_x96"]),
        "tick": int(st["tick"]),
        "liquidity": int(st["liquidity"]),
        "fee": int(st["fee"]),
        "tick_spacing": int(st["tick_spacing"]),
        "reserves": [int(st["reserves"][0]), int(st["reserves"][1])],
        "protocol_fees": [0, 0],
        "ticks": ticks,
        "tokens": [t0, t1],
    }
    fixed_params = {
        "pool_id": row["id"],
        "backing_pool": row["pool"],
        "token0": row["tokens"][0],
        "token1": row["tokens"][1],
        "author_fee_pips": DEFAULT_AUTHOR_FEE_PIPS,
    }
    return pool_state, fixed_params, t0, t1


def test_exact_0wei_parity_all_32_base_quotes_block_64805137():
    """Verify exact 0-wei quote parity across all 4 Aerodrome Slipstream xStocks pools (32 quotes)."""
    data = _load_fixtures()
    module = UniswapV4AeroSlipstreamXStocksLiquidityModule()
    checked = 0

    for row in data["rows"]:
        pool_state, fixed_params, t0, t1 = _build_state_and_params(row)
        for q in row["quotes"]:
            in_tok, out_tok = (t0, t1) if q["zeroForOne"] else (t1, t0)
            amount_in = int(q["amount"])
            expected_out = int(q["output"])

            fee_in, amount_out = module.get_amount_out(
                pool_state, fixed_params, in_tok, out_tok, amount_in
            )
            assert amount_out == expected_out, (
                f"0-wei mismatch on {row['pair']} zfo={q['zeroForOne']} "
                f"in={amount_in}: got {amount_out}, expected {expected_out}"
            )
            assert fee_in is not None and fee_in > 0
            checked += 1

    assert checked == 32


def test_get_amount_in_inverse_consistency():
    data = _load_fixtures()
    module = UniswapV4AeroSlipstreamXStocksLiquidityModule()
    for row in data["rows"]:
        pool_state, fixed_params, t0, t1 = _build_state_and_params(row)
        for idx, (in_tok, out_tok) in ((1, (t0, t1)), (5, (t1, t0))):
            target_out = int(row["quotes"][idx]["output"])
            fee_in, req_in = module.get_amount_in(
                pool_state, fixed_params, in_tok, out_tok, target_out
            )
            assert req_in is not None and fee_in is not None and fee_in > 0

            _, out_at_req = module.get_amount_out(
                pool_state, fixed_params, in_tok, out_tok, req_in
            )
            _, out_below = module.get_amount_out(
                pool_state, fixed_params, in_tok, out_tok, req_in - 1
            )
            assert out_at_req is not None and out_at_req >= target_out
            assert out_below is None or out_below < target_out


def test_tvl_and_apy():
    data = _load_fixtures()
    module = UniswapV4AeroSlipstreamXStocksLiquidityModule()
    row = data["rows"][0]
    pool_state, _, t0, t1 = _build_state_and_params(row)

    tvl_all = module.get_tvl(pool_state)
    tvl_0 = module.get_tvl(pool_state, token=t0)
    tvl_1 = module.get_tvl(pool_state, token=t1)
    assert tvl_all == tvl_0 + tvl_1
    assert tvl_all > Decimal("0")

    assert module.get_apy(pool_state) == Decimal("0")
    pool_state["volume_24h_native"] = "5160000"
    assert module.get_apy(pool_state) > Decimal("0")


def test_edge_cases_and_protocol_fee():
    data = _load_fixtures()
    module = UniswapV4AeroSlipstreamXStocksLiquidityModule()
    row = data["rows"][0]
    pool_state, fixed_params, t0, t1 = _build_state_and_params(row)

    # Zero / negative input
    assert module.get_amount_out(pool_state, fixed_params, t0, t1, 0) == (None, None)
    assert module.get_amount_out(pool_state, fixed_params, t0, t1, -10) == (None, None)
    assert module.get_amount_in(pool_state, fixed_params, t0, t1, 0) == (None, None)
    assert module.get_amount_in(pool_state, fixed_params, t0, t1, -10) == (None, None)

    # Unknown token
    unknown = Token("0x000000000000000000000000000000000000dead", "DEAD", 18, Decimal("1"))
    assert module.get_amount_out(pool_state, fixed_params, unknown, t1, 1_000_000) == (None, None)
    assert module.get_amount_in(pool_state, fixed_params, unknown, t1, 1_000_000) == (None, None)

    # Output exceeding reserves returns (None, None)
    assert module.get_amount_in(
        pool_state, fixed_params, t0, t1, pool_state["reserves"][1]
    ) == (None, None)

    # Positive v4 protocol fee reduces net output monotonically
    _, base_out = module.get_amount_out(pool_state, fixed_params, t0, t1, 1_000_000_000)
    fee_state = dict(pool_state)
    fee_state["protocol_fees"] = [1000, 0]
    _, pf_out = module.get_amount_out(fee_state, fixed_params, t0, t1, 1_000_000_000)
    assert base_out is not None and pf_out is not None and pf_out < base_out
