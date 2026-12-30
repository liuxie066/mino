"""Stateless Futu source-boundary 8dp cost quantization and final transaction proof."""
from dataclasses import asdict, replace
from decimal import Decimal, Inexact, Rounded, Underflow, localcontext
import json
import math
import os
import sqlite3
import stat
from types import SimpleNamespace

import pytest

from src.app import futu_cost_basis
from src.app.futu_balance_sync_service import (
    FutuBalanceSyncService,
    FutuOpenApiBalanceProvider,
    FutuPortfolioSnapshot,
    FutuPositionSnapshot,
)
from src.app.futu_cost_basis import (
    FUTU_FLOAT_QUANTIZE_REASON,
    quantize_futu_float_cost,
)
from src.app.futu_sync_evidence import FutuSyncEvidenceStore, futu_holdings_digest
from src.app.futu_sync_reconciler import FutuSyncReconciler
from src.domain.holding_values import canonical_holding_number
from src.domain.holdings import ProviderNumericFact, ProviderValueState
from src.domain.quality_artifact import EXACT_COST_POLICY_VERSION
from src.domain.snapshot_contracts import SnapshotSetActions
from src.models import Holding
from src.snapshot_models import HoldingSnapshot
from tests.test_futu_sync_evidence import _Provider, _fx
from tests.test_sqlite_storage_contract import _make_sqlite_storage


def _setup(
    tmp_path,
    *,
    kind='DRVT',
    market='HK',
    cost=None,
    qty=2.0,
    side='LONG',
    seed_existing=True,
    existing_qty=Decimal('2'),
    existing_cost=Decimal('1.25'),
    backend='sqlite',
    account='lx',
    source='futu-openapi',
    code=None,
    multiplier=None,
):
    if backend == 'sqlite':
        storage = _make_sqlite_storage(tmp_path)
    else:
        from src.feishu_storage import FeishuStorage
        from tests.test_shadow_cost_precision_regression import MemoryFeishu
        storage = FeishuStorage(client=MemoryFeishu())
    currency = 'HKD' if market == 'HK' else 'USD'
    option = kind in {'DRVT', 'OPTION'}
    raw_code = code or f'{market}.SYNTH128'
    resolved_multiplier = (
        (multiplier if multiplier is not None else 500) if option else None
    )
    row = dict(
        code=raw_code,
        stock_name='Synthetic',
        qty=qty,
        average_cost=cost if cost is not None else math.nextafter(1.25, math.inf),
        currency=currency,
        position_side=side,
    )
    position = FutuOpenApiBalanceProvider(acc_id=123)._position_snapshot(
        row, kind, contract_multiplier=resolved_multiplier,
    )
    if seed_existing:
        holding = Holding(
            asset_id=position.asset_id,
            asset_name='Synthetic',
            asset_type=(
                'option'
                if option
                else (
                    'exchange_fund'
                    if kind == 'ETF'
                    else ('hk_stock' if market == 'HK' else 'us_stock')
                )
            ),
            account=account,
            broker='富途',
            quantity=existing_qty,
            avg_cost=existing_cost,
            contract_multiplier=position.contract_multiplier,
            currency=currency,
        )
        storage.upsert_holdings_bulk([holding], mode='replace')
    payload = asdict(_Provider().fetch_balances())
    payload.update(
        source=source,
        mmf=20,
        pending_asset=7,
        pending_asset_currency='CNH',
        account_assets=dict(
            currency='CNH',
            cash=236,
            fund_assets=20,
            market_val=10,
            pending_asset=7,
            total_assets=273,
        ),
    )
    snapshot = FutuPortfolioSnapshot(
        **payload,
        positions=(position,),
        complete_option_markets=frozenset({market}),
    )
    store = FutuSyncEvidenceStore(tmp_path / 'receipts')
    service = FutuBalanceSyncService(
        storage,
        SimpleNamespace(fetch_portfolio=lambda: snapshot),
        fx_loader=_fx,
        evidence_store=store,
        reconciler=FutuSyncReconciler(storage, wait=lambda _: None),
    )
    return storage, service, snapshot, store


def test_legacy_can_adopt_shell_is_removed_and_policy_version_unchanged():
    assert EXACT_COST_POLICY_VERSION == 'quality-policy-v2-exact-cost'
    assert not hasattr(futu_cost_basis, 'can_adopt_cost')
    assert not hasattr(futu_cost_basis, 'adopt_position')
    assert not hasattr(futu_cost_basis, 'AdoptedPosition')
    assert 'trade_activity' not in FutuPositionSnapshot.__dataclass_fields__
    assert 'known_cost_adjustment' not in FutuPositionSnapshot.__dataclass_fields__


def test_production_repro_new_short_hk_option_nextafter_694_full_pipeline_and_next_day_snapshot(tmp_path):
    """Reproduce new short HK option with average_cost=nextafter(6.94, -inf) and current=None."""
    from src.app.futu_sync_evidence import futu_holdings_digest_matches

    raw_cost = math.nextafter(6.94, -math.inf)
    assert repr(raw_cost) == '6.9399999999999995'
    storage, service, snapshot, store = _setup(
        tmp_path,
        kind='DRVT',
        market='HK',
        code='HK.SYNTH260629P500000',
        qty=-1.0,
        side='SHORT',
        cost=raw_cost,
        seed_existing=False,
        multiplier=100,
    )
    original_hash = service._snapshot_payload_sha256(snapshot)

    # Dry-run succeeds with zero writes and zero raw cost leakage.
    seq_before = storage.get_write_seq()
    dry = service.sync_portfolio(account='lx', dry_run=True)
    assert dry['success'] is True, dry
    assert dry['summary']['created'] == 1
    assert dry['cost_basis_exception_count'] == 1
    assert storage.get_write_seq() == seq_before
    assert store.latest('lx') is None
    assert repr(raw_cost) not in str(dry)

    # Full write succeeds across positions, CNY-CASH, CNY-MMF, and CNY-FUTU-PENDING.
    result = service.sync_portfolio(account='lx', dry_run=False, confirm=True)
    assert result['success'] is True, result
    assert result['summary']['created'] == 1
    assert result['cost_basis_exception_count'] == 1
    assert snapshot.positions[0].exact_average_cost == Decimal('6.9399999999999995')
    assert result['source_metadata']['payload_sha256'] == original_hash
    assert repr(raw_cost) not in str(result)
    assert all(
        result['stages'][stage]['status'] == 'succeeded'
        for stage in ('positions', 'securities_cash', 'fund_mmf', 'pending_asset')
    )
    datasets = result['reconciliation']['datasets']
    assert datasets['pm.cost_basis']['status'] == 'trusted'
    assert datasets['pm.holdings_quantity']['status'] == 'trusted'
    assert datasets['pm.fund_mmf']['status'] == 'trusted'
    assert datasets['pm.pending_asset']['status'] == 'trusted'

    stored_opt = storage.get_holding_fresh('HK.SYNTH260629P500000', 'lx', '富途')
    assert stored_opt is not None
    assert stored_opt.exact_quantity == Decimal('-1')
    assert stored_opt.exact_avg_cost == Decimal('6.94')
    assert storage.get_holding_fresh('CNY-CASH', 'lx', '富途') is not None
    assert storage.get_holding_fresh('CNY-MMF', 'lx', '富途').exact_quantity == Decimal('20')
    assert storage.get_holding_fresh('CNY-FUTU-PENDING', 'lx', '富途').exact_quantity == Decimal('7')

    # Private receipt (mode 0600) records observed/adopted cost and digest v3 matches.
    latest_path = store.root / 'lx' / 'latest.json'
    assert stat.S_IMODE(os.stat(latest_path).st_mode) == 0o600
    latest = store.latest('lx')
    assert latest['holdings_digest_version'] == 'pm.futu_holdings_digest.v3'
    assert latest['cost_basis_decisions'] == [{
        'account': 'lx',
        'broker': '富途',
        'asset_id': 'HK.SYNTH260629P500000',
        'observed_cost': '6.9399999999999995',
        'adopted_cost': '6.94',
        'reason': FUTU_FLOAT_QUANTIZE_REASON,
        'scale': 8,
        'rounding': 'ROUND_HALF_UP',
    }]
    fresh_holdings = storage.get_holdings_fresh(account='lx')
    assert futu_holdings_digest_matches(latest, fresh_holdings, require_cost_proof=True)

    # Next-day holdings_snapshot persistence succeeds cleanly with quantized avg_cost.
    snap_row = HoldingSnapshot(
        as_of='2026-12-31',
        account='lx',
        asset_id=stored_opt.asset_id,
        asset_name=stored_opt.asset_name,
        broker=stored_opt.broker,
        quantity=stored_opt.exact_quantity,
        currency=stored_opt.currency,
        price=Decimal('7.10'),
        cny_price=Decimal('6.50'),
        market_value_cny=Decimal('-650.00'),
        avg_cost=stored_opt.exact_avg_cost,
        contract_multiplier=stored_opt.contract_multiplier,
        dedup_key=f'lx:2026-12-31:富途:{stored_opt.asset_id}',
    )
    storage.apply_holding_snapshot_actions(
        actions=SnapshotSetActions(creates=(snap_row,), updates=(), deletes=(), unchanged=0),
        current=(),
    )
    persisted_snaps = storage.list_holding_snapshots_fresh(account='lx', as_of='2026-12-31')
    assert len(persisted_snaps) == 1
    assert persisted_snaps[0].exact_avg_cost == Decimal('6.94')


def test_source_quantized_cost_resolves_once_before_diff_and_is_stateless(tmp_path, monkeypatch):
    storage, service, snapshot, store = _setup(tmp_path)
    original_hash = service._snapshot_payload_sha256(snapshot)

    # Verify _resolve_position_costs performs zero storage reads.
    monkeypatch.setattr(
        storage,
        'get_holdings_fresh',
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError('must not read storage')),
    )
    resolved = service._resolve_position_costs(snapshot, account='lx', broker='富途')
    assert resolved.positions[0].exact_average_cost == Decimal('1.25')
    assert resolved.cost_basis_decisions[0]['adopted_cost'] == '1.25'
    assert resolved.cost_basis_decisions[0]['observed_cost'] == '1.2500000000000002'
    assert resolved.cost_basis_decisions[0]['reason'] == FUTU_FLOAT_QUANTIZE_REASON
    assert service._snapshot_payload_sha256(resolved) == original_hash

    monkeypatch.undo()
    result = service.sync_portfolio(account='lx', dry_run=False, confirm=True)
    assert result['success'], result
    assert result['summary']['unchanged'] == 1
    assert snapshot.positions[0].exact_average_cost == Decimal('1.2500000000000002')
    assert result['source_metadata']['payload_sha256'] == original_hash
    assert storage.get_holding_fresh(snapshot.positions[0].asset_id, 'lx', '富途').exact_avg_cost == Decimal('1.25')
    assert store.latest('lx')['cost_basis_decisions'][0]['adopted_cost'] == '1.25'


def test_sqlite_final_cost_mismatch_rolls_back(tmp_path):
    storage, service, snapshot, store = _setup(tmp_path, cost=1.251)
    before = storage.get_write_seq()
    with sqlite3.connect(storage.db_path) as conn:
        conn.execute(
            "CREATE TRIGGER corrupt AFTER UPDATE OF avg_cost ON holdings "
            "BEGIN UPDATE holdings SET avg_cost='1.249' WHERE record_id=NEW.record_id; END"
        )
    result = service.sync_portfolio(account='lx', dry_run=False, confirm=True)
    assert result['success'] is False
    assert result['positions_transaction_rolled_back'] is True
    assert result['partial_write_possible'] is False
    assert storage.get_write_seq() == before
    assert storage.get_holding_fresh(snapshot.positions[0].asset_id, 'lx', '富途').exact_avg_cost == Decimal('1.25')


def test_new_digest_binds_cost(tmp_path):
    storage, service, snapshot, store = _setup(tmp_path, cost=1.251)
    old = storage.get_holdings_fresh(account='lx')
    changed = [Holding(**{**old[0].model_dump(), 'avg_cost': Decimal('1.251')})]
    assert futu_holdings_digest(old) != futu_holdings_digest(changed)


@pytest.mark.parametrize('backend', ['feishu', 'sqlite'])
@pytest.mark.parametrize('account', ['lx', 'sy'])
@pytest.mark.parametrize(
    'kind,market',
    [('DRVT', 'HK'), ('OPTION', 'US'), ('STOCK', 'HK'), ('STOCK', 'US'), ('ETF', 'HK'), ('ETF', 'US')],
)
@pytest.mark.parametrize('direction', [-math.inf, math.inf])
def test_both_backends_source_decision_and_idempotence(
    tmp_path, backend, account, kind, market, direction,
):
    cost = math.nextafter(1.25, direction)
    storage, service, source, store = _setup(
        tmp_path, kind=kind, market=market, cost=cost, backend=backend, account=account,
    )
    before = service._snapshot_payload_sha256(source)
    for _ in range(2):
        result = service.sync_portfolio(account=account, dry_run=False, confirm=True)
        assert result['success'], result
        assert result['summary']['unchanged'] == 1 and not result['summary']['updated']
        assert result['source_metadata']['payload_sha256'] == before
        assert result['cost_basis_exception_count'] == 1
        assert storage.get_holding_fresh(source.positions[0].asset_id, account, '富途').exact_avg_cost == Decimal('1.25')
        assert str(cost) not in str(result)
        assert store.latest(account)['cost_basis_decisions'][0]['observed_cost'] == str(cost)


@pytest.mark.parametrize(
    'kind,market,side,qty',
    [
        ('STOCK', 'HK', 'LONG', 5.0),
        ('STOCK', 'US', 'LONG', 3.0),
        ('ETF', 'HK', 'LONG', 10.0),
        ('ETF', 'US', 'LONG', 4.0),
        ('DRVT', 'HK', 'LONG', 2.0),
        ('DRVT', 'HK', 'SHORT', -1.0),
        ('OPTION', 'US', 'LONG', 2.0),
        ('OPTION', 'US', 'SHORT', -3.0),
    ],
)
@pytest.mark.parametrize(
    'raw_cost,expected_cost',
    [
        (10 / 3, Decimal('3.33333333')),
        (3002 / 300, Decimal('10.00666667')),
        (100 / 7, Decimal('14.28571429')),
        (math.nextafter(0.0001, math.inf), Decimal('0.0001')),
        (math.nextafter(1e7, -math.inf), Decimal('10000000')),
        (math.nextafter(1e7, math.inf), Decimal('10000000')),
        (math.nextafter(9999999.99, -math.inf), Decimal('9999999.99')),
        (math.nextafter(6.94, -math.inf), Decimal('6.94')),
        (5e-9, Decimal('0.00000001')),
    ],
)
@pytest.mark.parametrize('scenario', ['new_open', 'add_or_reduce'])
def test_same_day_trade_repeating_decimals_and_ulp_jitter_idempotence(
    tmp_path, kind, market, side, qty, raw_cost, expected_cost, scenario,
):
    """New opens, add/reduce trades, repeating decimals, 20dp, large 1-ULP, and ±1 ULP idempotence."""
    seed_existing = scenario == 'add_or_reduce'
    existing_qty = Decimal('-2') if side == 'SHORT' else Decimal('1')
    storage, service, source, store = _setup(
        tmp_path,
        kind=kind,
        market=market,
        side=side,
        qty=qty,
        cost=raw_cost,
        seed_existing=seed_existing,
        existing_qty=existing_qty,
        existing_cost=Decimal('1.25'),
    )
    first = service.sync_portfolio(account='lx', dry_run=False, confirm=True)
    assert first['success'] is True, first
    assert first['cost_basis_exception_count'] == 1
    assert first['summary']['created' if not seed_existing else 'updated'] == 1
    assert first['reconciliation']['datasets']['pm.cost_basis']['status'] == 'trusted'
    stored = storage.get_holding_fresh(source.positions[0].asset_id, 'lx', '富途')
    assert stored.exact_avg_cost == expected_cost
    assert store.latest('lx')['cost_basis_decisions'][0]['adopted_cost'] == canonical_holding_number(expected_cost)

    # Repeat with ±1 ULP jitter around raw_cost (skip 5e-9 downward where nextafter crosses <5e-9 fail-closed).
    jitter_dirs = (math.inf,) if raw_cost == 5e-9 else (-math.inf, math.inf)
    for direction in jitter_dirs:
        jittered_cost = math.nextafter(raw_cost, direction)
        jittered_pos = replace(
            source.positions[0],
            average_cost=jittered_cost,
        )
        jittered_snap = replace(source, positions=(jittered_pos,))
        service.provider = SimpleNamespace(fetch_portfolio=lambda s=jittered_snap: s)
        second = service.sync_portfolio(account='lx', dry_run=False, confirm=True)
        assert second['success'] is True, second
        assert second['summary']['unchanged'] == 1
        assert second['summary']['updated'] == 0
        assert second['summary']['cost_changed'] == 0
        assert second['reconciliation']['datasets']['pm.cost_basis']['status'] == 'trusted'
        assert storage.get_holding_fresh(source.positions[0].asset_id, 'lx', '富途').exact_avg_cost == expected_cost


def test_real_provider_with_nonzero_today_trade_activity_still_quantizes_statelessly(
    tmp_path, monkeypatch,
):
    """Nonzero today_buy_qty/today_trd_val on open/add trade no longer blocks 8dp quantization."""
    storage, service, _, store = _setup(tmp_path, seed_existing=False, kind='STOCK', market='US')
    rows = [dict(
        code='US.SYNTH128',
        stock_name='Synthetic',
        qty=3.0,
        average_cost=10 / 3,
        currency='USD',
        position_side='LONG',
        today_buy_qty=3.0,
        today_sell_qty=0.0,
        today_buy_val=10.0,
        today_sell_val=0.0,
        today_trd_val=10.0,
    )]

    class Trade:
        def get_acc_list(self):
            return 0, [dict(acc_id=123, trd_env='REAL')]

        def accinfo_query(self, **kwargs):
            return 0, [dict(
                currency='CNH', cn_cash=100, us_cash=20, hk_cash=-10,
                cash=236, fund_assets=20, market_val=10, pending_asset=7, total_assets=273,
            )]

        def position_list_query(self, **kwargs):
            assert kwargs['refresh_cache'] is True
            return 0, rows

        def close(self):
            pass

    class Quote:
        def get_stock_basicinfo(self, *, code_list, **kwargs):
            return 0, [dict(code=code, stock_type='STOCK') for code in code_list]

        def close(self):
            pass

    sdk = SimpleNamespace(
        RET_OK=0,
        OpenSecTradeContext=lambda **kwargs: Trade(),
        OpenQuoteContext=lambda **kwargs: Quote(),
        TrdEnv=SimpleNamespace(REAL='REAL'),
        Currency=SimpleNamespace(CNH='CNH', NONE='NONE'),
        TrdMarket=SimpleNamespace(US='US'),
        Market=SimpleNamespace(HK='HK', US='US'),
        SecurityType=SimpleNamespace(NONE='NONE'),
    )
    provider = FutuOpenApiBalanceProvider(acc_id=123, trd_market='US', verify_account=True)
    monkeypatch.setattr(provider, '_import_sdk', lambda: sdk)
    service.provider = provider

    result = service.sync_portfolio(account='lx', dry_run=False, confirm=True)
    assert result['success'] is True, result
    assert result['summary']['created'] == 1
    assert result['cost_basis_exception_count'] == 1
    assert storage.get_holding_fresh('SYNTH128', 'lx', '富途').exact_avg_cost == Decimal('3.33333333')
    assert store.latest('lx')['cost_basis_decisions'][0]['adopted_cost'] == '3.33333333'


def test_quantize_is_independent_of_caller_decimal_context_precision_and_traps(tmp_path):
    """R1-5: caller prec and non-error traps (Inexact/Rounded/Underflow) never disrupt quantization."""
    storage, service, source_big, store = _setup(tmp_path, cost=math.nextafter(1e7, -math.inf))
    _, _, source_third, _ = _setup(tmp_path / 'third', cost=10 / 3)
    _, _, source_tiny, _ = _setup(tmp_path / 'tiny', cost=1e-9)
    with localcontext() as ctx:
        ctx.prec = 6
        ctx.traps[Inexact] = True
        ctx.traps[Rounded] = True
        ctx.traps[Underflow] = True
        resolved_big = service._resolve_position_costs(source_big, account='lx', broker='富途')
        resolved_third = service._resolve_position_costs(source_third, account='lx', broker='富途')
        resolved_tiny = service._resolve_position_costs(source_tiny, account='lx', broker='富途')
    assert resolved_big.positions[0].exact_average_cost == Decimal('10000000')
    assert resolved_big.cost_basis_decisions[0]['adopted_cost'] == '10000000'
    assert resolved_third.positions[0].exact_average_cost == Decimal('3.33333333')
    assert resolved_third.cost_basis_decisions[0]['adopted_cost'] == '3.33333333'
    assert resolved_tiny.positions[0] is source_tiny.positions[0]
    assert not resolved_tiny.cost_basis_decisions


@pytest.mark.parametrize(
    'ctx_mode',
    ['inexact', 'rounded', 'underflow', 'prec6', 'all_combined'],
)
@pytest.mark.parametrize(
    'raw_cost,expected_cost',
    [
        (10 / 3, Decimal('3.33333333')),
        (math.nextafter(1e7, -math.inf), Decimal('10000000')),
        (1e-9, None),
    ],
)
def test_full_dry_run_path_isolated_from_outer_decimal_context_and_traps(
    tmp_path, ctx_mode, raw_cost, expected_cost,
):
    """R2-P1-1: full dry_run=True sync_portfolio path resists outer prec=6 and Inexact/Rounded/Underflow traps."""
    storage, service, source, store = _setup(
        tmp_path,
        cost=raw_cost,
        seed_existing=False,
    )
    seq_before = storage.get_write_seq()
    with localcontext() as ctx:
        if ctx_mode in {'prec6', 'all_combined'}:
            ctx.prec = 6
        if ctx_mode in {'inexact', 'all_combined'}:
            ctx.traps[Inexact] = True
        if ctx_mode in {'rounded', 'all_combined'}:
            ctx.traps[Rounded] = True
        if ctx_mode in {'underflow', 'all_combined'}:
            ctx.traps[Underflow] = True
        result = service.sync_portfolio(account='lx', dry_run=True)

    assert storage.get_write_seq() == seq_before
    assert store.latest('lx') is None
    if expected_cost is not None:
        assert result['success'] is True, (ctx_mode, raw_cost, result)
        assert result['cost_basis_exception_count'] == 1
        assert result['summary']['created'] == 1
        assert Decimal(str(result['positions'][0]['target_avg_cost'])) == expected_cost
    else:
        assert result['success'] is False, (ctx_mode, raw_cost, result)
        assert result['write_stage'] == 'positions'
        assert 'NUMERIC_PRECISION_EXCEEDED' in result['error']
        assert result['cost_basis_exception_count'] == 0
        assert result['positions'][0]['target_avg_cost'] is None


def test_large_magnitude_and_midpoint_1ulp_cross_bucket_deterministic_behavior(tmp_path):
    """R1-4 & R2-P2-1: verify guaranteed 1-ULP recovery in [1e-8, 2^22), 0.0 passthrough vs nextafter(0, ±inf) reject."""
    # Positive lower/upper safe zone [1e-8, 2^22): 1.5 ULP < 5e-9 -> ±1 ULP recovers exact 8dp decimal.
    for safe_base, expected_dec in (
        (1e-8, Decimal('0.00000001')),
        (4194303.12345678, Decimal('4194303.12345678')),
    ):
        case_dir = tmp_path / f'safe_{expected_dec}'
        storage, service, source, store = _setup(
            case_dir,
            cost=math.nextafter(safe_base, -math.inf),
            seed_existing=False,
        )
        first = service.sync_portfolio(account='lx', dry_run=False, confirm=True)
        assert first['success'] is True, first
        assert storage.get_holding_fresh(source.positions[0].asset_id, 'lx', '富途').exact_avg_cost == expected_dec
        up_snap = replace(source, positions=(replace(source.positions[0], average_cost=math.nextafter(safe_base, math.inf)),))
        service.provider = SimpleNamespace(fetch_portfolio=lambda s=up_snap: s)
        second = service.sync_portfolio(account='lx', dry_run=False, confirm=True)
        assert second['success'] is True, second
        assert second['summary']['unchanged'] == 1 and second['summary']['updated'] == 0

    # Zero itself passes through untouched without decisions; nextafter(0.0, ±inf) both fail closed.
    _, _, zero_snap, _ = _setup(tmp_path / 'zero_exact', cost=0.0, seed_existing=False)
    assert quantize_futu_float_cost(zero_snap.positions[0]) is None
    for direction in (-math.inf, math.inf):
        _, _, next_zero, _ = _setup(
            tmp_path / f'next_zero_{"pos" if direction > 0 else "neg"}',
            cost=math.nextafter(0.0, direction),
            seed_existing=False,
        )
        assert quantize_futu_float_cost(next_zero.positions[0]) is None

    # Large magnitude outside safe zone (20000000.01, 1.5 ULP > 5e-9):
    # upward 1 ULP crosses into 20000000.01000001; downward 1 ULP stays at 20000000.01.
    _, _, big_up, _ = _setup(tmp_path / 'big_up', cost=math.nextafter(20000000.01, math.inf), seed_existing=False)
    _, _, big_dn, _ = _setup(tmp_path / 'big_dn', cost=math.nextafter(20000000.01, -math.inf), seed_existing=False)
    assert quantize_futu_float_cost(big_up.positions[0]) == Decimal('20000000.01000001')
    assert quantize_futu_float_cost(big_dn.positions[0]) == Decimal('20000000.01')

    # Exact ...5e-9 midpoint (1.234567895): exact/upward round half-up to 1.2345679;
    # downward 1 ULP deterministically crosses to 1.23456789.
    _, _, mid_exact, _ = _setup(tmp_path / 'mid_ex', cost=1.234567895, seed_existing=False)
    _, _, mid_up, _ = _setup(tmp_path / 'mid_up', cost=math.nextafter(1.234567895, math.inf), seed_existing=False)
    _, _, mid_dn, _ = _setup(tmp_path / 'mid_dn', cost=math.nextafter(1.234567895, -math.inf), seed_existing=False)
    assert quantize_futu_float_cost(mid_exact.positions[0]) == Decimal('1.2345679')
    assert quantize_futu_float_cost(mid_up.positions[0]) == Decimal('1.2345679')
    assert quantize_futu_float_cost(mid_dn.positions[0]) == Decimal('1.23456789')


@pytest.mark.parametrize('dry_run', [True, False])
def test_mixed_batch_unchanged_invalid_cost_and_new_valid_position_blocked_equally(tmp_path, dry_run):
    """R1-1 & R1-2 & R1-3: mixed batch (unchanged 9dp row + new valid row) blocks equally on dry_run and write."""
    storage, service, base_snap, store = _setup(
        tmp_path,
        code='HK.OLD9DP',
        cost=Decimal('1.123456789'),
        seed_existing=True,
    )
    with sqlite3.connect(storage.db_path) as conn:
        conn.execute("UPDATE holdings SET avg_cost='1.123456789' WHERE asset_id='HK.OLD9DP'")
    new_pos = FutuOpenApiBalanceProvider(acc_id=123)._position_snapshot(
        dict(
            code='HK.NEWOK',
            stock_name='New Valid Option',
            qty=-1.0,
            average_cost=math.nextafter(6.94, -math.inf),
            currency='HKD',
            position_side='SHORT',
        ),
        'DRVT',
        contract_multiplier=100,
    )
    mixed_snap = replace(base_snap, positions=(base_snap.positions[0], new_pos))
    service.provider = SimpleNamespace(fetch_portfolio=lambda: mixed_snap)

    seq_before = storage.get_write_seq()
    result = service.sync_portfolio(account='lx', dry_run=dry_run, confirm=not dry_run)
    serialized = json.dumps(result, ensure_ascii=False)

    assert result['success'] is False, result
    assert result['write_stage'] == 'positions'
    assert 'NUMERIC_PRECISION_EXCEEDED' in result['error']
    assert result['partial_write_possible'] is False
    assert not result.get('positions_transaction_rolled_back')
    assert storage.get_write_seq() == seq_before
    assert storage.get_holding_fresh('HK.NEWOK', 'lx', '富途') is None
    assert '1.123456789' not in serialized
    assert '6.9399999999999995' not in serialized
    by_id = {row['asset_id']: row for row in result['positions']}
    assert by_id['HK.OLD9DP']['current_avg_cost'] is None
    assert by_id['HK.OLD9DP']['target_avg_cost'] is None
    assert by_id['HK.NEWOK']['target_avg_cost'] == 6.94
    if dry_run:
        assert store.latest('lx') is None
    else:
        latest = store.latest('lx')
        assert latest is not None
        assert latest['partial_write_possible'] is False
        assert latest['reconciliation']['status'] != 'trusted'
        cost_verdict = latest['reconciliation']['datasets']['pm.cost_basis']
        assert cost_verdict['status'] == 'untrusted'
        assert 'HK.OLD9DP' in cost_verdict['diff_subjects']
        assert '1.123456789' not in json.dumps(latest, ensure_ascii=False)


@pytest.mark.parametrize('preseed_cash_mmf', [False, True])
def test_single_unchanged_invalid_cost_pre_write_failure_not_partial_and_cost_basis_untrusted(
    tmp_path, preseed_cash_mmf,
):
    """R1-3: pre-write cost validation failure never becomes partial_write_possible=True or pm.cost_basis=trusted."""
    storage, service, valid_snap, store = _setup(
        tmp_path,
        cost=1.25,
        seed_existing=True,
    )
    if preseed_cash_mmf:
        # Establish matching cash/mmf/pending rows so reconciler would otherwise return trusted everywhere.
        seed_res = service.sync_portfolio(account='lx', dry_run=False, confirm=True)
        assert seed_res['success'] is True, seed_res

    with sqlite3.connect(storage.db_path) as conn:
        conn.execute(
            "UPDATE holdings SET avg_cost='1.123456789' WHERE asset_id=?",
            (valid_snap.positions[0].asset_id,),
        )
    bad_pos = replace(valid_snap.positions[0], average_cost=Decimal('1.123456789'))
    bad_snap = replace(valid_snap, positions=(bad_pos,))
    service.provider = SimpleNamespace(fetch_portfolio=lambda: bad_snap)

    seq_before = storage.get_write_seq()
    result = service.sync_portfolio(account='lx', dry_run=False, confirm=True)
    assert result['success'] is False
    assert result['write_stage'] == 'positions'
    assert 'NUMERIC_PRECISION_EXCEEDED' in result['error']
    assert storage.get_write_seq() == seq_before
    assert result['partial_write_possible'] is False
    assert not result.get('positions_transaction_rolled_back')
    assert result['reconciliation']['status'] == 'untrusted'
    cost_verdict = result['reconciliation']['datasets']['pm.cost_basis']
    assert cost_verdict['status'] == 'untrusted'
    assert cost_verdict['reason_code'] == 'NUMERIC_PRECISION_EXCEEDED'
    assert valid_snap.positions[0].asset_id in cost_verdict['diff_subjects']
    assert '1.123456789' not in json.dumps(result, ensure_ascii=False)

    latest = store.latest('lx')
    assert latest is not None
    assert latest['partial_write_possible'] is False
    assert latest['reconciliation']['status'] == 'untrusted'
    assert latest['reconciliation']['datasets']['pm.cost_basis']['status'] == 'untrusted'


@pytest.mark.parametrize('dry_run', [True, False])
def test_failed_sync_public_serialization_redacts_out_of_domain_cost_across_cli_http_and_receipt(
    tmp_path, monkeypatch, capsys, dry_run,
):
    """R1-2: new position with Decimal('6.9399999999999995') must leak zero raw digits across all public outputs."""
    from argparse import Namespace
    from src.app.futu_sync_receipt_service import FutuSyncReceiptService
    from src.cli import admin_ops as pm
    from src.service.http import create_app
    from src.service.lynx_http import _lossless_futu_sync_payload, _snapshot_sqlite_futu_decimal_rows
    from tests.test_service_http import _client

    raw_str = '6.9399999999999995'
    storage, service, source, store = _setup(
        tmp_path,
        cost=Decimal(raw_str),
        seed_existing=False,
    )
    before = _snapshot_sqlite_futu_decimal_rows(storage, 'lx')
    result = service.sync_portfolio(account='lx', dry_run=dry_run, confirm=not dry_run)
    after = _snapshot_sqlite_futu_decimal_rows(storage, 'lx')

    assert result['success'] is False
    assert 'NUMERIC_PRECISION_EXCEEDED' in result['error']
    assert result['positions'][0]['target_avg_cost'] is None
    assert raw_str not in json.dumps(result, ensure_ascii=False)
    if not dry_run:
        diffs = result['reconciliation']['datasets']['pm.cost_basis'].get('differences') or []
        assert diffs
        assert 'requested' not in diffs[0]
        assert raw_str not in json.dumps(store.latest('lx'), ensure_ascii=False)

    monkeypatch.setattr(pm, '_service_or_fallback', lambda *args, **kwargs: result)
    pm.cmd_futu_sync(Namespace(
        account='lx', dry_run=dry_run, confirm=not dry_run, allow_empty_stock_snapshot=False, json=True,
    ))
    cli_out = capsys.readouterr().out
    assert json.loads(cli_out)['success'] is False
    assert raw_str not in cli_out

    response = _client(create_app(service=SimpleNamespace(sync_futu_holdings=lambda **kwargs: result))).post(
        '/api/v1/futu/holdings/sync', json=dict(account='lx', dry_run=dry_run, confirm=not dry_run),
    )
    assert response.status_code == 503, response.text
    assert raw_str not in response.text

    lynx = _lossless_futu_sync_payload(result, before_rows=before, after_rows=after)
    assert raw_str not in json.dumps(lynx, ensure_ascii=False)
    assert raw_str not in FutuSyncReceiptService.build_message(result)


@pytest.mark.parametrize(
    'cost',
    [
        0.0,
        1.25,
        6.94,
        0.12345678,
        99999999.99999999,
        math.nextafter(1e9, -math.inf),
        7,
        Decimal('1.23456789'),
        '1.23456789',
    ],
)
def test_scale_le_8_valid_nonnegative_values_pass_exact_without_decisions(tmp_path, cost):
    storage, service, source, store = _setup(tmp_path, cost=cost)
    resolved = service._resolve_position_costs(source, account='lx', broker='富途')
    assert resolved.positions[0] is source.positions[0]
    assert not resolved.cost_basis_decisions
    dry = service.sync_portfolio(account='lx', dry_run=True)
    assert dry['success'] is True, dry
    assert dry['cost_basis_exception_count'] == 0
    written = service.sync_portfolio(account='lx', dry_run=False, confirm=True)
    assert written['success'] is True, written
    assert written['cost_basis_exception_count'] == 0
    assert store.latest('lx')['cost_basis_decisions'] == []


class _FloatSubclass(float):
    pass


@pytest.mark.parametrize(
    'label,cost,source_name,broker',
    [
        # Positive collapse-to-zero guard (0 < raw < 5e-9)
        ('collapse_1e_9', 1e-9, 'futu-openapi', '富途'),
        ('collapse_below_5e_9', math.nextafter(5e-9, -math.inf), 'futu-openapi', '富途'),
        ('collapse_min_subnormal', math.nextafter(0.0, math.inf), 'futu-openapi', '富途'),
        ('collapse_1e_300', 1e-300, 'futu-openapi', '富途'),
        # Upper bound >= 10^9 (and literal rounding to 10^9)
        ('upper_1e9', 1e9, 'futu-openapi', '富途'),
        ('upper_carry_literal', 999999999.999999996, 'futu-openapi', '富途'),
        ('upper_1e12', 1e12, 'futu-openapi', '富途'),
        # Negative values on option (caught by SQLite numeric domain)
        ('negative_subnormal', math.nextafter(0.0, -math.inf), 'futu-openapi', '富途'),
        ('negative_value', -1.25, 'futu-openapi', '富途'),
        # Non-native float with scale > 8
        ('decimal_over_scale', Decimal('6.9399999999999995'), 'futu-openapi', '富途'),
        ('decimal_9dp', Decimal('1.123456789'), 'futu-openapi', '富途'),
        ('str_over_scale', '6.9399999999999995', 'futu-openapi', '富途'),
        ('str_9dp', '1.123456789', 'futu-openapi', '富途'),
        ('float_subclass', _FloatSubclass(10 / 3), 'futu-openapi', '富途'),
        # Non-futu-openapi source with over-scale float
        ('non_futu_source_manual', 10 / 3, 'manual-observation', '富途'),
        ('non_futu_source_other', math.nextafter(6.94, -math.inf), 'other', '富途'),
        # Non-Futu broker with over-scale float
        ('non_futu_broker', 10 / 3, 'futu-openapi', 'other'),
    ],
)
@pytest.mark.parametrize('dry_run', [True, False])
def test_fail_closed_guardrails_block_both_dry_run_and_write_on_sqlite(
    tmp_path, label, cost, source_name, broker, dry_run,
):
    storage, service, source, store = _setup(
        tmp_path,
        cost=cost,
        source=source_name,
        seed_existing=(broker == '富途'),
    )
    resolved = service._resolve_position_costs(source, account='lx', broker=broker)
    assert not getattr(resolved, 'cost_basis_decisions', ()), label

    seq_before = storage.get_write_seq()
    result = service.sync_portfolio(
        account='lx',
        broker=broker,
        dry_run=dry_run,
        confirm=not dry_run,
    )
    assert result['success'] is False, (label, dry_run, result)
    assert result['cost_basis_exception_count'] == 0
    assert result['write_stage'] == 'positions'
    assert 'NUMERIC_PRECISION_EXCEEDED' in result['error']
    assert 'avg_cost violates the exact numeric domain' in result['error']
    serialized = json.dumps(result, ensure_ascii=False)
    assert str(cost) not in result['error']
    assert str(cost) not in serialized
    assert result['positions'][0]['target_avg_cost'] is None
    assert storage.get_write_seq() == seq_before
    if dry_run:
        assert result['partial_write_possible'] is False
        assert not result.get('positions_transaction_rolled_back')
        assert store.latest('lx') is None
    else:
        assert result['positions_transaction_rolled_back'] is True
        assert result['partial_write_possible'] is False
    if broker == '富途':
        assert storage.get_holding_fresh(source.positions[0].asset_id, 'lx', '富途').exact_avg_cost == Decimal('1.25')


def test_quantize_carry_to_10_pow_9_guard_fail_closed_on_dry_run_and_write(tmp_path):
    """Explicitly exercise quantized >= 10^9 carry guard when exact < 10^9 rounds up to 10^9."""
    storage, service, source, store = _setup(tmp_path, cost=999999999.9999999)
    pos = source.positions[0]
    carry_fact = ProviderNumericFact(
        ProviderValueState.VALID,
        999999999.9999999,
        raw=999999999.9999999,
        decimal_value=Decimal('999999999.999999996'),
    )
    object.__setattr__(pos, 'average_cost_fact', carry_fact)
    assert quantize_futu_float_cost(pos) is None

    for dry_run in (True, False):
        seq_before = storage.get_write_seq()
        result = service.sync_portfolio(account='lx', dry_run=dry_run, confirm=not dry_run)
        assert result['success'] is False
        assert result['cost_basis_exception_count'] == 0
        assert result['write_stage'] == 'positions'
        assert 'NUMERIC_PRECISION_EXCEEDED' in result['error']
        assert storage.get_write_seq() == seq_before
        if dry_run:
            assert store.latest('lx') is None
        else:
            assert result['positions_transaction_rolled_back'] is True


@pytest.mark.parametrize('bad_cost', [float('nan'), float('inf'), float('-inf'), True, False])
@pytest.mark.parametrize('dry_run', [True, False])
def test_nonfinite_and_bool_costs_fail_closed_in_both_dry_run_and_write(tmp_path, bad_cost, dry_run):
    storage, service, source, store = _setup(tmp_path, cost=bad_cost)
    assert quantize_futu_float_cost(source.positions[0]) is None
    seq_before = storage.get_write_seq()
    result = service.sync_portfolio(account='lx', dry_run=dry_run, confirm=not dry_run)
    assert result['success'] is False
    assert 'average_cost_invalid' in result['error']
    assert storage.get_write_seq() == seq_before
    if dry_run:
        assert store.latest('lx') is None


def test_non_eligible_security_type_does_not_quantize_or_emit_decision(tmp_path):
    storage, service, source, store = _setup(tmp_path, kind='BOND', cost=10 / 3)
    resolved = service._resolve_position_costs(source, account='lx', broker='富途')
    assert resolved.positions[0] is source.positions[0]
    assert not resolved.cost_basis_decisions


@pytest.mark.parametrize('kind,market', [('DRVT', 'HK'), ('OPTION', 'US')])
def test_signed_short_and_zero_boundary(tmp_path, kind, market):
    storage, service, source, store = _setup(tmp_path, kind=kind, market=market)
    row = storage.get_holding_fresh(source.positions[0].asset_id, 'lx', '富途')
    row.quantity = Decimal('-2')
    storage.upsert_holdings_bulk([row], mode='replace')
    object.__setattr__(source.positions[0], 'position_side', 'SHORT')
    result = service.sync_portfolio(account='lx', dry_run=False, confirm=True)
    assert result['success'], result
    assert result['cost_basis_exception_count'] == 1
    assert result['reconciliation']['datasets']['pm.cost_basis']['status'] == 'trusted'
    assert result['reconciliation']['datasets']['pm.holdings_quantity']['status'] == 'trusted'


def test_negative_new_cost_below_zero_is_never_quantized(tmp_path):
    storage, service, source, store = _setup(tmp_path, cost=math.nextafter(0.0, -math.inf))
    row = storage.get_holding_fresh(source.positions[0].asset_id, 'lx', '富途')
    row.avg_cost = Decimal('0')
    storage.upsert_holdings_bulk([row], mode='replace')
    assert not service._resolve_position_costs(source, account='lx', broker='富途').cost_basis_decisions


@pytest.mark.parametrize(
    'field,bad',
    [
        ('avg_cost', '1.249'),
        ('avg_cost', repr(math.nextafter(1.251, math.inf))),
        ('quantity', '3'),
        ('contract_multiplier', '100'),
        ('asset_id', 'OTHER'),
        ('record_id', 'other_record'),
    ],
)
def test_late_row_trigger_cannot_change_earlier_target(tmp_path, field, bad):
    storage, service, source, store = _setup(tmp_path, cost=1.251)
    primary = source.positions[0].asset_id
    base = storage.get_holding_fresh(primary, 'lx', '富途')
    later = Holding(**{**base.model_dump(), 'record_id': None, 'asset_id': 'ZZ_LAST', 'avg_cost': Decimal('1.25')})
    storage.upsert_holdings_bulk([later], mode='replace')
    seq = storage.get_write_seq()
    with sqlite3.connect(storage.db_path) as conn:
        before = conn.execute('SELECT * FROM holdings ORDER BY record_id').fetchall()
        conn.execute(
            f"CREATE TRIGGER corrupt_previous AFTER UPDATE ON holdings "
            f"WHEN NEW.asset_id='ZZ_LAST' "
            f"BEGIN UPDATE holdings SET {field}='{bad}' WHERE asset_id='{primary}'; END"
        )
    requested = [
        Holding(**{**base.model_dump(), 'avg_cost': Decimal('1.251')}),
        Holding(**{**later.model_dump(), 'avg_cost': Decimal('1.251')}),
    ]
    with pytest.raises(Exception) as caught:
        storage.upsert_holdings_bulk(requested, mode='replace')
    assert caught.value.holdings_batch_rolled_back is True
    assert storage.get_write_seq() == seq
    with sqlite3.connect(storage.db_path) as conn:
        assert conn.execute('SELECT * FROM holdings ORDER BY record_id').fetchall() == before


def test_after_commit_cost_failure_is_not_reported_as_rollback(tmp_path, monkeypatch):
    storage, service, source, store = _setup(tmp_path, cost=1.251)
    original = storage.get_holdings_fresh
    calls = 0

    def changed_after_commit(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            with sqlite3.connect(storage.db_path) as conn:
                conn.execute("UPDATE holdings SET avg_cost='1.249'")
        return original(**kwargs)

    monkeypatch.setattr(storage, 'get_holdings_fresh', changed_after_commit)
    result = service.sync_portfolio(account='lx', dry_run=False, confirm=True)
    assert result['success'] is False
    assert result['partial_write_possible'] is True
    assert not result.get('positions_transaction_rolled_back')
    assert result['reconciliation']['datasets']['pm.cost_basis']['status'] == 'untrusted'
    assert store.latest('lx')['success'] is False


@pytest.mark.parametrize('backend', ['feishu', 'sqlite'])
@pytest.mark.parametrize('account', ['lx', 'sy'])
@pytest.mark.parametrize('count', [1, 7])
@pytest.mark.parametrize(
    'kind,market,side',
    [
        ('DRVT', 'HK', 'LONG'),
        ('DRVT', 'HK', 'SHORT'),
        ('OPTION', 'US', 'LONG'),
        ('OPTION', 'US', 'SHORT'),
        ('STOCK', 'HK', 'LONG'),
        ('STOCK', 'US', 'LONG'),
        ('ETF', 'HK', 'LONG'),
        ('ETF', 'US', 'LONG'),
    ],
)
def test_real_provider_entry_morning_seven_evening_one(
    tmp_path, monkeypatch, backend, account, count, kind, market, side,
):
    storage, service, _, store = _setup(
        tmp_path, backend=backend, account=account, kind=kind, market=market,
    )
    option = kind in {'DRVT', 'OPTION'}
    primary = f'{market}.SYNTH128'
    rows = [dict(
        code=primary,
        stock_name='Synthetic',
        qty=2.0,
        average_cost=math.nextafter(1.25, math.inf),
        currency='HKD' if market == 'HK' else 'USD',
        position_side=side,
    )]
    kinds = {primary: kind}
    if side == 'SHORT':
        current = storage.get_holding_fresh(primary, account, '富途')
        current.quantity = Decimal('-2')
        storage.upsert_holdings_bulk([current], mode='replace')
    for i in range(count - 1):
        code = f'US.EXTRA{i}'
        kinds[code] = 'STOCK'
        rows.append(dict(
            code=code,
            stock_name='Synthetic',
            qty=2.0,
            average_cost=float(Decimal('1.251') + Decimal(i) / 1000),
            currency='USD',
            position_side='LONG',
        ))
        storage.upsert_holdings_bulk([Holding(
            asset_id=f'EXTRA{i}',
            asset_name='Synthetic',
            asset_type='us_stock',
            account=account,
            broker='富途',
            currency='USD',
            quantity=2,
            avg_cost=Decimal('1.25'),
        )], mode='replace')

    class Trade:
        def get_acc_list(self):
            return 0, [dict(acc_id=123, trd_env='REAL')]

        def accinfo_query(self, **kwargs):
            return 0, [dict(
                currency='CNH', cn_cash=100, us_cash=20, hk_cash=-10, cash=236,
                fund_assets=20, market_val=10, pending_asset=7, total_assets=273,
            )]

        def position_list_query(self, **kwargs):
            assert kwargs['refresh_cache'] is True
            return 0, rows

        def close(self):
            pass

    class Quote:
        def get_stock_basicinfo(self, *, code_list, **kwargs):
            return 0, [dict(code=code, stock_type=kinds[code]) for code in code_list]

        def get_market_snapshot(self, codes):
            return 0, [dict(code=code, option_contract_multiplier=500) for code in codes]

        def close(self):
            pass

    sdk = SimpleNamespace(
        RET_OK=0,
        OpenSecTradeContext=lambda **kwargs: Trade(),
        OpenQuoteContext=lambda **kwargs: Quote(),
        TrdEnv=SimpleNamespace(REAL='REAL'),
        Currency=SimpleNamespace(CNH='CNH', NONE='NONE'),
        TrdMarket=SimpleNamespace(US='US'),
        Market=SimpleNamespace(HK='HK', US='US'),
        SecurityType=SimpleNamespace(NONE='NONE'),
    )
    provider = FutuOpenApiBalanceProvider(acc_id=123, trd_market='US', verify_account=True)
    monkeypatch.setattr(provider, '_import_sdk', lambda: sdk)
    service.provider = provider
    for attempt in range(2):
        result = service.sync_portfolio(account=account, dry_run=False, confirm=True)
        assert result['success'], result
        assert result['cost_basis_exception_count'] == 1
        assert result['summary']['updated'] == (count - 1 if attempt == 0 else 0)
        assert result['summary']['quantity_changed'] == 0
        assert store.latest(account)['cost_basis_decisions'][0]['adopted_cost'] == '1.25'
        assert all(
            result['stages'][stage]['status'] == 'succeeded'
            for stage in ('positions', 'securities_cash', 'fund_mmf', 'pending_asset')
        )
        assert result['reconciliation']['datasets']['pm.cost_basis']['status'] == 'trusted'
        actual = storage.get_holding_fresh(primary if option else 'SYNTH128', account, '富途')
        assert actual.exact_avg_cost == Decimal('1.25')
        assert actual.exact_quantity == Decimal('-2' if side == 'SHORT' else '2')


def test_adopted_unchanged_row_still_requires_exact_readback(tmp_path, monkeypatch):
    storage, service, source, store = _setup(tmp_path)
    original = storage.get_holdings_fresh
    calls = 0

    def drift(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            with sqlite3.connect(storage.db_path) as conn:
                conn.execute("UPDATE holdings SET avg_cost='1.2500000000000002'")
        return original(**kwargs)

    monkeypatch.setattr(storage, 'get_holdings_fresh', drift)
    result = service.sync_portfolio(account='lx', dry_run=False, confirm=True)
    assert result['success'] is False
    assert result['reconciliation']['datasets']['pm.cost_basis']['status'] == 'untrusted'
    assert not result.get('positions_transaction_rolled_back')
    assert result['partial_write_possible']
    assert store.latest('lx')['cost_basis_decisions'][0]['adopted_cost'] == '1.25'


def test_receipt_failure_after_commit_retains_partial_write_warning(tmp_path, monkeypatch):
    storage, service, source, store = _setup(tmp_path, cost=1.251)

    def fail(*args, **kwargs):
        raise OSError('synthetic receipt write failure')

    monkeypatch.setattr(store, 'save', fail)
    result = service.sync_portfolio(account='lx', dry_run=False, confirm=True)
    assert result['success'] is False
    assert result['receipt_persisted'] is False
    assert result['partial_write_possible'] is True
    assert not result.get('positions_transaction_rolled_back')
    assert storage.get_holding_fresh(source.positions[0].asset_id, 'lx', '富途').exact_avg_cost == Decimal('1.251')


def test_history_versions_do_not_become_cost_proof(tmp_path):
    from src.app.futu_sync_evidence import (
        futu_holdings_digest_legacy_v1,
        futu_holdings_digest_legacy_v2,
        futu_holdings_digest_matches,
    )

    storage, service, source, store = _setup(tmp_path)
    rows = storage.get_holdings_fresh(account='lx')
    for version, digest in [
        (None, futu_holdings_digest_legacy_v1(rows)),
        (None, futu_holdings_digest_legacy_v2(rows)),
        ('pm.futu_holdings_digest.v2', futu_holdings_digest_legacy_v2(rows)),
    ]:
        receipt = dict(holdings_digest=digest)
        if version:
            receipt['holdings_digest_version'] = version
        assert futu_holdings_digest_matches(receipt, rows)
        assert not futu_holdings_digest_matches(receipt, rows, require_cost_proof=True)
    assert not futu_holdings_digest_matches(
        dict(holdings_digest=futu_holdings_digest(rows), holdings_digest_version='unknown'),
        rows,
    )


@pytest.mark.parametrize('direction', [-math.inf, math.inf])
def test_power_of_two_step_sizes(tmp_path, direction):
    storage, service, source, store = _setup(tmp_path, cost=math.nextafter(2.0, direction))
    row = storage.get_holding_fresh(source.positions[0].asset_id, 'lx', '富途')
    row.avg_cost = Decimal('2.0000000000')
    storage.upsert_holdings_bulk([row], mode='replace')
    result = service.sync_portfolio(account='lx', dry_run=False, confirm=True)
    assert result['success'] and result['cost_basis_exception_count'] == 1
    assert storage.get_holding_fresh(source.positions[0].asset_id, 'lx', '富途').exact_avg_cost == Decimal('2')


def test_source_hash_is_independent_of_quantization(tmp_path):
    storage, service, source, store = _setup(tmp_path)
    digest = service._snapshot_payload_sha256(source)
    chosen = service._resolve_position_costs(source, account='lx', broker='富途')
    assert chosen.cost_basis_decisions
    assert service._snapshot_payload_sha256(chosen) == digest
    non_futu = replace(source, source='manual-observation')
    unquantized = service._resolve_position_costs(non_futu, account='lx', broker='富途')
    assert not getattr(unquantized, 'cost_basis_decisions', ())
    assert service._snapshot_payload_sha256(unquantized) == digest


def test_commit_outcome_error_is_not_a_confirmed_rollback(tmp_path, monkeypatch):
    from contextlib import contextmanager

    storage, service, source, store = _setup(tmp_path, cost=1.251)
    original = storage.connection_manager.write_transaction

    @contextmanager
    def commit_then_fail():
        with original() as conn:
            yield conn
        raise RuntimeError('synthetic unknown commit outcome')

    monkeypatch.setattr(storage.connection_manager, 'write_transaction', commit_then_fail)
    result = service.sync_portfolio(account='lx', dry_run=False, confirm=True)
    assert not result['success'] and result['partial_write_possible']
    assert not result.get('positions_transaction_rolled_back')
    assert storage.get_holding_fresh(source.positions[0].asset_id, 'lx', '富途').exact_avg_cost == Decimal('1.251')


def test_fixed_historical_v2_is_not_a_new_cost_proof(tmp_path):
    from src.app.futu_sync_evidence import futu_holdings_digest_matches

    storage, service, source, store = _setup(tmp_path)
    rows = storage.get_holdings_fresh(account='lx')
    # Captured from the unchanged v0.2.38 algorithm for this synthetic row.
    receipt = dict(
        holdings_digest='6eca644dd2b7461031917f48c2ca178ca1e16f6691b83e01e2374ae778474dae',
        holdings_digest_version='pm.futu_holdings_digest.v2',
    )
    assert futu_holdings_digest_matches(receipt, rows)
    rows[0].avg_cost = Decimal('1.251')
    assert futu_holdings_digest_matches(receipt, rows)
    assert not futu_holdings_digest_matches(receipt, rows, require_cost_proof=True)


def test_digest_distinguishes_none_zero_and_exact_low_digits(tmp_path):
    storage, service, source, store = _setup(tmp_path)
    row = storage.get_holdings_fresh(account='lx')[0]
    digests = []
    for cost in (None, Decimal('0'), Decimal('1.25'), Decimal('1.2500000000000002')):
        current = Holding(**{**row.model_dump(), 'avg_cost': cost})
        digests.append(futu_holdings_digest([current]))
    assert len(set(digests)) == 4


@pytest.mark.parametrize('backend', ['sqlite', 'feishu'])
def test_negative_cost_excludes_quantization_without_expanding_source_rejection(tmp_path, backend):
    storage, service, source, store = _setup(
        tmp_path, backend=backend, cost=math.nextafter(0.0, -math.inf),
    )
    result = service.sync_portfolio(account='lx', dry_run=False, confirm=True)
    assert result['cost_basis_exception_count'] == 0
    if backend == 'sqlite':
        assert not result['success'] and result['positions_transaction_rolled_back']
        assert result['write_stage'] == 'positions'
        assert 'NUMERIC_PRECISION_EXCEEDED' in result['error']
        assert storage.get_holding_fresh(source.positions[0].asset_id, 'lx', '富途').exact_avg_cost == Decimal('1.25')
    else:
        assert result['success'], result
        assert storage.get_holding_fresh(source.positions[0].asset_id, 'lx', '富途').exact_avg_cost == source.positions[0].exact_average_cost


def test_non_float_over_scale_error_does_not_expose_source_cost(tmp_path):
    storage, service, source, store = _setup(tmp_path, cost=Decimal('1.2500000000000002'))
    for dry_run in (True, False):
        result = service.sync_portfolio(account='lx', dry_run=dry_run, confirm=not dry_run)
        assert not result['success']
        assert result['cost_basis_exception_count'] == 0
        assert '1.2500000000000002' not in result['error']
        if not dry_run:
            assert result['positions_transaction_rolled_back']


def test_dry_run_decisions_do_not_persist_or_expose_raw_digits(tmp_path):
    storage, service, source, store = _setup(tmp_path)
    seq = storage.get_write_seq()
    result = service.sync_portfolio(account='lx', dry_run=True)
    assert result['success'] and result['cost_basis_exception_count'] == 1
    assert storage.get_write_seq() == seq
    assert store.latest('lx') is None
    assert '1.2500000000000002' not in str(result)


def test_feishu_inexact_readback_never_claims_rollback(tmp_path):
    storage, service, source, store = _setup(tmp_path, backend='feishu', cost=1.251)
    original = storage.client.batch_update_records

    def stale(table, records):
        result = original(table, records)
        for row in storage.client.rows.values():
            if row['fields']['asset_id'] == source.positions[0].asset_id:
                row['fields']['avg_cost'] = '1.25'
        return result

    storage.client.batch_update_records = stale
    result = service.sync_portfolio(account='lx', dry_run=False, confirm=True)
    assert not result['success'] and result['partial_write_possible']
    assert not result.get('positions_transaction_rolled_back')
    assert result['stages']['securities_cash']['status'] == 'pending'


@pytest.mark.parametrize('kind,market', [('DRVT', 'HK'), ('OPTION', 'US'), ('STOCK', 'HK'), ('STOCK', 'US')])
def test_cleared_and_no_row_zero_targets(tmp_path, kind, market):
    storage, service, source, store = _setup(tmp_path, kind=kind, market=market)
    old = source.positions[0]
    zero = FutuOpenApiBalanceProvider(acc_id=123)._position_snapshot(
        dict(
            code=old.raw_code,
            stock_name='Synthetic',
            qty=0,
            average_cost=10 / 3,
            currency=old.currency,
            position_side='LONG',
        ),
        kind,
        contract_multiplier=old.contract_multiplier,
    )
    empty_source = replace(source, positions=(zero,))
    service.provider = SimpleNamespace(fetch_portfolio=lambda: empty_source)
    result = service.sync_portfolio(account='lx', dry_run=False, confirm=True)
    assert result['success'], result
    assert result['cost_basis_exception_count'] == 0
    actual = storage.get_holding_fresh(old.asset_id, 'lx', '富途')
    assert actual.exact_quantity == 0 and actual.exact_avg_cost is None
    with sqlite3.connect(storage.db_path) as conn:
        conn.execute('DELETE FROM holdings WHERE asset_id=?', (old.asset_id,))
    result = service.sync_portfolio(account='lx', dry_run=False, confirm=True)
    assert result['success'], result
    assert result['cost_basis_exception_count'] == 0


@pytest.mark.parametrize('read_number', [3, 4])
def test_reconcile_and_final_read_reject_one_step_drift_without_raw_leak(
    tmp_path, monkeypatch, read_number,
):
    storage, service, source, store = _setup(tmp_path)
    original = storage.get_holdings_fresh
    calls = 0

    def drift(**kwargs):
        nonlocal calls
        calls += 1
        if calls == read_number:
            with sqlite3.connect(storage.db_path) as conn:
                conn.execute(
                    "UPDATE holdings SET avg_cost='1.2500000000000002' WHERE asset_id=?",
                    (source.positions[0].asset_id,),
                )
        return original(**kwargs)

    monkeypatch.setattr(storage, 'get_holdings_fresh', drift)
    result = service.sync_portfolio(account='lx', dry_run=False, confirm=True)
    assert not result['success'] and result['partial_write_possible']
    assert not result.get('positions_transaction_rolled_back')
    assert result['reconciliation']['datasets']['pm.cost_basis']['status'] == 'untrusted'
    assert '1.2500000000000002' not in str(result)
    assert result['write_stage'] == ('reconciliation' if read_number == 3 else 'final_readback')
    assert store.latest('lx')['cost_basis_decisions'][0]['observed_cost'] == '1.2500000000000002'


def test_null_is_not_zero_in_final_sqlite_cost_proof(tmp_path):
    storage, service, source, store = _setup(tmp_path, cost=1.251)
    base = storage.get_holding_fresh(source.positions[0].asset_id, 'lx', '富途')
    seq = storage.get_write_seq()
    with sqlite3.connect(storage.db_path) as conn:
        conn.execute(
            "CREATE TRIGGER null_to_zero AFTER UPDATE OF avg_cost ON holdings "
            "BEGIN UPDATE holdings SET avg_cost='0' WHERE record_id=NEW.record_id; END"
        )
    with pytest.raises(Exception) as caught:
        storage.upsert_holdings_bulk([Holding(**{**base.model_dump(), 'avg_cost': None})], mode='replace')
    assert caught.value.holdings_batch_rolled_back
    assert storage.get_write_seq() == seq
    assert storage.get_holding_fresh(base.asset_id, 'lx', '富途').exact_avg_cost == Decimal('1.25')


def test_insert_trigger_cannot_rewrite_updated_row_and_batch_rolls_back(tmp_path):
    storage, service, source, store = _setup(tmp_path, cost=1.251)
    base = storage.get_holding_fresh(source.positions[0].asset_id, 'lx', '富途')
    seq = storage.get_write_seq()
    with sqlite3.connect(storage.db_path) as conn:
        conn.execute(
            f"CREATE TRIGGER insert_rewrites_previous AFTER INSERT ON holdings "
            f"BEGIN UPDATE holdings SET avg_cost='1.249' WHERE asset_id='{base.asset_id}'; END"
        )
    new = Holding(**{**base.model_dump(), 'record_id': None, 'asset_id': 'ZZ_NEW', 'avg_cost': Decimal('1.251')})
    updated = Holding(**{**base.model_dump(), 'avg_cost': Decimal('1.251')})
    with pytest.raises(Exception) as caught:
        storage.upsert_holdings_bulk([updated, new], mode='replace')
    assert caught.value.holdings_batch_rolled_back
    assert storage.get_write_seq() == seq
    assert storage.get_holding_fresh('ZZ_NEW', 'lx', '富途') is None
    assert storage.get_holding_fresh(base.asset_id, 'lx', '富途').exact_avg_cost == Decimal('1.25')


def test_additive_duplicate_exact_overrides_are_proven(tmp_path):
    storage, service, source, store = _setup(tmp_path)
    base = storage.get_holding_fresh(source.positions[0].asset_id, 'lx', '富途')
    inputs = [
        Holding(
            asset_id=base.asset_id,
            asset_name='Synthetic',
            asset_type='option',
            account='lx',
            broker='富途',
            quantity=Decimal('0.000000000001'),
            currency='HKD',
        )
        for _ in range(3)
    ]
    with localcontext() as ctx:
        ctx.prec = 6
        storage.upsert_holdings_bulk(inputs, mode='additive')
    actual = storage.get_holding_fresh(base.asset_id, 'lx', '富途')
    assert actual.exact_quantity == Decimal('2.000000000003')
    assert actual.exact_avg_cost == Decimal('1.25')


def test_cash_transaction_failure_keeps_committed_positions_and_warning(tmp_path):
    storage, service, source, store = _setup(tmp_path, cost=1.251)
    with sqlite3.connect(storage.db_path) as conn:
        conn.execute(
            "CREATE TRIGGER bad_cash AFTER INSERT ON holdings WHEN NEW.asset_id='CNY-CASH' "
            "BEGIN UPDATE holdings SET quantity='bad' WHERE record_id=NEW.record_id; END"
        )
    result = service.sync_portfolio(account='lx', dry_run=False, confirm=True)
    assert not result['success'] and result['partial_write_possible']
    assert result['stages']['positions']['status'] == 'succeeded'
    assert result['stages']['securities_cash']['status'] == 'failed'
    assert result['stages']['fund_mmf']['status'] == 'not_run'
    assert not result.get('positions_transaction_rolled_back')
    assert storage.get_holding_fresh(source.positions[0].asset_id, 'lx', '富途').exact_avg_cost == Decimal('1.251')
    assert store.latest('lx')['partial_write_possible']


def test_cli_http_lynx_and_receipt_do_not_export_private_cost_decisions(tmp_path, monkeypatch, capsys):
    from argparse import Namespace
    from src.app.futu_sync_receipt_service import FutuSyncReceiptService
    from src.cli import admin_ops as pm
    from src.service.http import create_app
    from src.service.lynx_http import _lossless_futu_sync_payload, _snapshot_sqlite_futu_decimal_rows
    from tests.test_service_http import _client

    storage, service, source, store = _setup(tmp_path)
    before = _snapshot_sqlite_futu_decimal_rows(storage, 'lx')
    result = service.sync_portfolio(account='lx', dry_run=False, confirm=True)
    after = _snapshot_sqlite_futu_decimal_rows(storage, 'lx')
    assert result['success']
    raw = '1.2500000000000002'
    monkeypatch.setattr(pm, '_service_or_fallback', lambda *args, **kwargs: result)
    pm.cmd_futu_sync(Namespace(account='lx', dry_run=False, confirm=True, allow_empty_stock_snapshot=False, json=True))
    assert raw not in capsys.readouterr().out
    response = _client(create_app(service=SimpleNamespace(sync_futu_holdings=lambda **kwargs: result))).post(
        '/api/v1/futu/holdings/sync', json=dict(account='lx', dry_run=False, confirm=True),
    )
    assert response.status_code == 200, response.text
    assert raw not in response.text and 'cost_basis_decisions' not in response.text
    lynx = _lossless_futu_sync_payload(result, before_rows=before, after_rows=after)
    assert raw not in str(lynx) and 'cost_basis_decisions' not in lynx
    feishu_msg = FutuSyncReceiptService.build_message(result)
    assert raw not in feishu_msg
    assert '1 项富途原生浮点成本已按 8 位小数确定性量化' in feishu_msg
    assert store.latest('lx')['cost_basis_decisions'][0]['observed_cost'] == raw


def _r2_quality_source(tmp_path, monkeypatch, service, snapshot):
    from src import config
    from tests.test_pm_quality import _configure, _receipt

    monkeypatch.setattr(config, '_cached_config', None)
    _configure(monkeypatch, tmp_path)
    metadata = _receipt()['source_metadata']
    snapshot = replace(
        snapshot,
        account_id=123456,
        account_fingerprint=metadata['account_fingerprint'],
        profile_fingerprint=metadata['profile_fingerprint'],
        observed_at_utc='2026-07-26T09:59:00Z',
        cash_read_started_at='2026-07-26T09:58:59Z',
    )
    service.provider = SimpleNamespace(fetch_portfolio=lambda: snapshot)
    return snapshot


def _r2_assert_rejected_views(tmp_path, storage, store, result, failed_datasets):
    from datetime import UTC, datetime
    import json
    from src.app.futu_sync_receipt_service import FutuSyncReceiptService
    from src.app.quality.artifact import QualityArtifactStore
    from src.app.quality.service import PMQualityService

    assert not result['success'] and result['partial_write_possible']
    assert not result.get('positions_transaction_rolled_back')
    latest = store.latest('lx')
    history = json.loads((store.root / 'lx' / 'history' / f"{result['sync_run_id']}.json").read_text())
    for view in (result, latest, history):
        assert not view['success'] and view['reconciliation']['status'] == 'untrusted'
        assert all(view['reconciliation']['datasets'][key]['status'] == 'untrusted' for key in failed_datasets)
    quality = PMQualityService(
        storage,
        receipt_store=store,
        artifact_store=QualityArtifactStore(tmp_path / 'quality.json'),
        now_fn=lambda: datetime(2026, 7, 26, 10, tzinfo=UTC),
    ).refresh(accounts=['lx'])
    datasets = {item['dataset_id']: item for item in quality['datasets']}
    assert all(datasets[key]['status'] == 'untrusted' for key in failed_datasets)
    for key in failed_datasets:
        dataset = datasets[key]
        assert dataset['required_evidence_complete'] is False and dataset['usable_for'] == []
        assert dataset['blocked_by'] and dataset['blocked_consumers']
        assert all(check['status'] == 'fail' and check['severity'] == 'blocking' for check in dataset['checks'])
        assert set(dataset['blocked_consumers']) <= set(quality['summary']['blocking_consumers'])
        incident = next(item for item in quality['incidents'] if item['subject_id'] == key)
        assert incident['blocked_consumers'] == dataset['blocked_consumers']
    assert '可能已部分写入' in FutuSyncReceiptService.build_message(result)
    assert '已证实回滚' not in FutuSyncReceiptService.build_message(result)


@pytest.mark.parametrize(
    'changes,failed',
    [
        ({'quantity': '3'}, ['pm.holdings_quantity']),
        ({'contract_multiplier': 100}, ['pm.holdings_quantity']),
        ({'quantity': '3', 'avg_cost': '1.249'}, ['pm.holdings_quantity', 'pm.cost_basis']),
        ({'quantity': '3', 'avg_cost': '1.249', 'contract_multiplier': 100}, ['pm.holdings_quantity', 'pm.cost_basis']),
    ],
)
def test_r2_final_batch_mismatches_reject_all_corresponding_views(tmp_path, monkeypatch, changes, failed):
    storage, service, source, store = _setup(tmp_path, cost=1.251)
    source = _r2_quality_source(tmp_path, monkeypatch, service, source)
    original = storage.get_holdings_fresh
    calls = 0

    def drift(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 4:
            with sqlite3.connect(storage.db_path) as conn:
                for field, value in changes.items():
                    conn.execute(f'UPDATE holdings SET {field}=? WHERE asset_id=?', (value, source.positions[0].asset_id))
        return original(**kwargs)

    monkeypatch.setattr(storage, 'get_holdings_fresh', drift)
    result = service.sync_portfolio(account='lx', dry_run=False, confirm=True)
    fields = {
        field
        for verdict in result['reconciliation']['datasets'].values()
        for difference in verdict.get('differences', ())
        for field in difference.get('fields', ())
    }
    assert set(changes) <= fields
    _r2_assert_rejected_views(tmp_path, storage, store, result, failed)


@pytest.mark.parametrize('backend', ['sqlite', 'feishu'])
@pytest.mark.parametrize('drift', [None, '0', '1.249', 'delete'])
def test_r2_absent_existing_zero_contract_has_independent_final_target(tmp_path, monkeypatch, backend, drift):
    storage, service, source, store = _setup(tmp_path, cost=1.251, backend=backend)
    source = _r2_quality_source(tmp_path, monkeypatch, service, source)
    zero = Holding(
        asset_id='HK.GONE128',
        asset_name='Synthetic zero',
        asset_type='option',
        account='lx',
        broker='富途',
        quantity=0,
        avg_cost=None,
        contract_multiplier=500,
        currency='HKD',
    )
    storage.upsert_holdings_bulk([zero], mode='replace')
    original = storage.get_holdings_fresh
    calls = 0

    def changed(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 4 and drift is not None:
            if backend == 'sqlite':
                with sqlite3.connect(storage.db_path) as conn:
                    if drift == 'delete':
                        conn.execute("DELETE FROM holdings WHERE asset_id='HK.GONE128'")
                    else:
                        conn.execute("UPDATE holdings SET avg_cost=? WHERE asset_id='HK.GONE128'", (drift,))
            else:
                for record_id, row in list(storage.client.rows.items()):
                    if row['fields']['asset_id'] == 'HK.GONE128':
                        if drift == 'delete':
                            del storage.client.rows[record_id]
                        else:
                            row['fields']['avg_cost'] = drift
        return original(**kwargs)

    monkeypatch.setattr(storage, 'get_holdings_fresh', changed)
    result = service.sync_portfolio(account='lx', dry_run=False, confirm=True)
    if drift is None:
        assert result['success'], result
    else:
        failed = ['pm.cost_basis'] if drift != 'delete' else ['pm.cost_basis', 'pm.holdings_quantity']
        _r2_assert_rejected_views(tmp_path, storage, store, result, failed)


def test_r2_collects_multiple_managed_rows_not_just_first_failure(tmp_path, monkeypatch):
    storage, service, source, store = _setup(tmp_path, cost=1.251)
    zero = Holding(
        asset_id='HK.GONE128',
        asset_name='Synthetic',
        asset_type='option',
        account='lx',
        broker='富途',
        quantity=0,
        avg_cost=None,
        contract_multiplier=500,
        currency='HKD',
    )
    storage.upsert_holdings_bulk([zero], mode='replace')
    original = storage.get_holdings_fresh
    calls = 0

    def drift(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 4:
            with sqlite3.connect(storage.db_path) as conn:
                conn.execute("UPDATE holdings SET quantity='3' WHERE asset_id=?", (source.positions[0].asset_id,))
                conn.execute("UPDATE holdings SET avg_cost='0' WHERE asset_id='HK.GONE128'")
        return original(**kwargs)

    monkeypatch.setattr(storage, 'get_holdings_fresh', drift)
    result = service.sync_portfolio(account='lx', dry_run=False, confirm=True)
    assert result['reconciliation']['datasets']['pm.holdings_quantity']['status'] == 'untrusted'
    assert result['reconciliation']['datasets']['pm.cost_basis']['status'] == 'untrusted'
    assert 'HK.GONE128' in result['reconciliation']['datasets']['pm.cost_basis']['diff_subjects']


@pytest.mark.parametrize(
    'kind,market,quantity,side',
    [('DRVT', 'HK', 2, 'LONG'), ('OPTION', 'US', -2, 'SHORT'), ('STOCK', 'US', 0, 'LONG'), ('STOCK', 'HK', 0, 'LONG')],
)
def test_r2_negative_values_keep_v038_source_validation(kind, market, quantity, side):
    cost = -1.25
    provider = FutuOpenApiBalanceProvider(acc_id=123)
    position = provider._position_snapshot(
        dict(
            code=f'{market}.SYNTH128',
            stock_name='Synthetic',
            qty=quantity,
            average_cost=cost,
            currency='HKD' if market == 'HK' else 'USD',
            position_side=side,
        ),
        kind,
        contract_multiplier=500 if kind in {'DRVT', 'OPTION'} else None,
    )
    FutuBalanceSyncService._validate_authoritative_positions(SimpleNamespace(positions=(position,)))


@pytest.mark.parametrize('backend', ['sqlite', 'feishu'])
@pytest.mark.parametrize(
    'kind,market,quantity,side',
    [('DRVT', 'HK', 0, 'LONG'), ('OPTION', 'US', 0, 'SHORT'), ('STOCK', 'HK', 0, 'LONG'), ('STOCK', 'US', 0, 'LONG')],
)
def test_r2_negative_zero_cost_keeps_original_clear_semantics(tmp_path, backend, kind, market, quantity, side):
    storage, service, source, store = _setup(tmp_path, backend=backend, kind=kind, market=market)
    previous = source.positions[0]
    zero = FutuOpenApiBalanceProvider(acc_id=123)._position_snapshot(
        dict(
            code=previous.raw_code,
            stock_name='Synthetic',
            qty=quantity,
            average_cost=math.nextafter(0.0, -math.inf),
            currency=previous.currency,
            position_side=side,
        ),
        kind,
        contract_multiplier=previous.contract_multiplier,
    )
    source = replace(source, positions=(zero,))
    service.provider = SimpleNamespace(fetch_portfolio=lambda: source)
    result = service.sync_portfolio(account='lx', dry_run=False, confirm=True)
    assert result['success'], result
    assert result['cost_basis_exception_count'] == 0
    row = storage.get_holding_fresh(zero.asset_id, 'lx', '富途')
    assert row.exact_quantity == 0 and row.exact_avg_cost is None
    if backend == 'sqlite':
        with sqlite3.connect(storage.db_path) as conn:
            conn.execute('DELETE FROM holdings WHERE asset_id=?', (zero.asset_id,))
    else:
        for rid, record in list(storage.client.rows.items()):
            if record['fields']['asset_id'] == zero.asset_id:
                del storage.client.rows[rid]
    result = service.sync_portfolio(account='lx', dry_run=False, confirm=True)
    assert result['success'], result


@pytest.mark.parametrize(
    'kind,quantity,cost,reason',
    [
        ('STOCK', 2, -1.25, 'average_cost_negative'),
        ('STOCK', 2, None, 'average_cost_missing'),
        ('STOCK', 0, float('nan'), 'average_cost_invalid'),
        ('OPTION', 0, float('inf'), 'average_cost_invalid'),
        ('DRVT', 0, True, 'average_cost_invalid'),
        ('OPTION', 2, False, 'average_cost_invalid'),
    ],
)
def test_r2_original_source_invalid_cost_checks_remain(kind, quantity, cost, reason):
    provider = FutuOpenApiBalanceProvider(acc_id=123)
    position = provider._position_snapshot(
        dict(
            code='HK.SYNTH128',
            stock_name='Synthetic',
            qty=quantity,
            average_cost=cost,
            currency='HKD',
            position_side='LONG',
        ),
        kind,
        contract_multiplier=500 if kind in {'OPTION', 'DRVT'} else None,
    )
    with pytest.raises(ValueError, match=reason):
        FutuBalanceSyncService._validate_authoritative_positions(SimpleNamespace(positions=(position,)))


@pytest.mark.parametrize('quantity', [0, 1])
def test_r2_unknown_option_market_scope_is_not_expanded(tmp_path, monkeypatch, quantity):
    storage, service, source, store = _setup(tmp_path, cost=1.251)
    outside = Holding(
        asset_id='US.OUTSIDE128',
        asset_name='Synthetic',
        asset_type='option',
        account='lx',
        broker='富途',
        quantity=quantity,
        avg_cost=None,
        contract_multiplier=100,
        currency='USD',
    )
    storage.upsert_holdings_bulk([outside], mode='replace')
    original = storage.get_holdings_fresh
    calls = 0

    def drift_outside(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 4:
            with sqlite3.connect(storage.db_path) as conn:
                conn.execute("UPDATE holdings SET avg_cost='0' WHERE asset_id='US.OUTSIDE128'")
        return original(**kwargs)

    monkeypatch.setattr(storage, 'get_holdings_fresh', drift_outside)
    result = service.sync_portfolio(account='lx', dry_run=False, confirm=True)
    if quantity == 0:
        assert result['success'], result
    else:
        assert not result['success'] and not result['partial_write_possible']
        assert 'cannot prove complete option position slice' in result['error']
        assert storage.get_holding_fresh(source.positions[0].asset_id, 'lx', '富途').exact_avg_cost == Decimal('1.25')


@pytest.mark.parametrize('failure', ['timeout', 'invalid_row'])
def test_r2_unavailable_final_position_read_cannot_reuse_prior_trust(tmp_path, monkeypatch, failure):
    storage, service, source, store = _setup(tmp_path, cost=1.251)
    _r2_quality_source(tmp_path, monkeypatch, service, source)
    original = storage.get_holdings_fresh
    calls = 0

    def fail_final(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 4:
            if failure == 'timeout':
                raise TimeoutError('synthetic final read unavailable')
            with sqlite3.connect(storage.db_path) as conn:
                conn.execute("UPDATE holdings SET quantity='bad' WHERE asset_id=?", (source.positions[0].asset_id,))
        return original(**kwargs)

    monkeypatch.setattr(storage, 'get_holdings_fresh', fail_final)
    result = service.sync_portfolio(account='lx', dry_run=False, confirm=True)
    assert not result['success'] and result['partial_write_possible']
    assert not result.get('positions_transaction_rolled_back')
    for view in (result, store.latest('lx')):
        assert view['reconciliation']['status'] == 'unavailable'
        assert all(
            view['reconciliation']['datasets'][key]['status'] == 'unavailable'
            for key in ('pm.holdings_quantity', 'pm.cost_basis')
        )
