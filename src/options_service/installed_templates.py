"""Installed release rules and owner-visible immutable plan references."""
from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError
from .proposals import T01, T01_PIN
from .repository import row, wire


async def installed_templates(repository, subject):
    async with repository.sessions() as session:
        references = await row(session, """SELECT COUNT(*) AS confirmed_versions,
            COALESCE(SUM(p.plan_id=b.current_plan_id),0) AS current_baskets
            FROM option_local_plan p JOIN option_local_basket b ON b.basket_id=p.basket_id
            WHERE b.subject=:subject AND JSON_CONTAINS(p.payload,:pin,'$.spec.template_pins')=1""",
            dict(subject=subject,pin=wire(T01_PIN)))
        now = utc_string(await repository.now(session))
    return dict(items=[dict(**T01_PIN, name='报价边界定价', algorithm=T01['algorithm'], source='LOCAL_RELEASE',
        status='INSTALLED', references=references)], as_of=now)


def template_detail(template_id, version):
    if (template_id,version) != (T01_PIN['template_id'],T01_PIN['version']):
        raise OptionDomainError('TEMPLATE_NOT_INSTALLED','The exact template version is not installed.',status=404)
    return dict(**T01_PIN, name='报价边界定价', definition=T01, source='LOCAL_RELEASE', status='INSTALLED',
        required_inputs=['EXACT_CONTRACTS','EXECUTABLE_BID_ASK','NATIVE_NET_TICK','ACCOUNT_PERMISSIONS','RISK_AND_CALENDAR'],
        changes_confirmed_plans=False)
