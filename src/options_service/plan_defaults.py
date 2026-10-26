"""Editable policy tolerances; these values are not broker Greeks or market prices."""
from ati_shared_sdk.common.options.errors import OptionDomainError,require


async def plan_defaults(service,basket_id,subject):
    current=await service.repository.read(basket_id,subject)
    target=await service.guard.current()
    await service.guard.guard(target)
    limits=None
    limits_reason=None
    try:
        limits=await service.risk.account_limits(target)
    except OptionDomainError as exc:
        # These are editable preparation defaults, not an admission decision.
        # Unavailable or stale execution limits must not block the draft.
        limits_reason=exc.code
    retained=current.get('draft') or current.get('plan') or {}
    spec=retained.get('spec') or {}
    legs=spec.get('legs') or (current.get('origin') or {}).get('selection',{}).get('legs',[])
    groups=spec.get('groups',1)
    exposure=sum(abs(leg['ratio'])*leg['contract']['multiplier'] for leg in legs)*groups
    exposure=max(exposure,1)
    risk=spec.get('risk_policy') or {}
    budget=risk.get('max_loss_cash') or (limits.max_open_risk_cash if limits else '500')
    bp=risk.get('max_bp_claim') or (limits.bp_limit_cash if limits else '10000')
    defaults=dict(max_loss_cash=budget,max_bp_claim=bp,assignment_cash_bound=risk.get('assignment_cash_bound',bp),
        max_abs_net_delta_shares=risk.get('max_abs_net_delta_shares',str(exposure)),
        max_abs_gamma_shares_per_dollar=risk.get('max_abs_gamma_shares_per_dollar',str(exposure)),
        max_abs_vega_cash_per_vol_point=risk.get('max_abs_vega_cash_per_vol_point',budget),
        max_contracts=risk.get('max_contracts',sum(abs(leg['ratio']) for leg in legs)*groups or 1),
        account_snapshot_max_age_ms=risk.get('account_snapshot_max_age_ms',3000),allow_naked_short=False)
    await service.guard.guard(target)
    require(await service.guard.current()==target,'EXECUTION_TARGET_CHANGED','Account changed during defaults read.')
    result=dict(basket_id=basket_id,resource_version=current['resource_version'],context=target.model_dump(mode='json'),
        groups=groups,risk_policy=defaults,execution_authority=False,
        account_limits=dict(available=limits is not None,reason_code=limits_reason),
        explanation=dict(max_loss_cash='组合允许损失的现金上限，优先沿用已保存设置或账户预算',
            max_bp_claim='允许占用的购买力上限，不是实际冻结金额',assignment_cash_bound='允许承担的交割资金需求上限',
            max_abs_net_delta_shares='按各腿比例绝对值、合约乘数与组数计算的风险上限建议，不是实时 Delta',
            max_abs_gamma_shares_per_dollar='按标的每变动 1 USD、Delta 变化不超过等效股数的尺度建议，不是实时 Gamma',
            max_abs_vega_cash_per_vol_point='按 IV 变动 1 个百分点的价值变化不超过组合预算的尺度建议，不是实时 Vega'))

    for name in risk:
        if name in result['explanation']:
            result['explanation'][name]='沿用已保存的本组合风险上限，可修改；不是实际行情观测值'
    return result
