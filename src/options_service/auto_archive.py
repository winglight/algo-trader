"""Expire display baskets after their last native session; retain all finance."""
from datetime import datetime, time, timezone
from zoneinfo import ZoneInfo
from pydantic import Field
from ati_shared_sdk.common.options.account_evidence import EvidenceModel
from ati_shared_sdk.common.options.canonical import utc_datetime, utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.market_calendar import OptionMarketCalendarQuery
from .repository import checked

NY = ZoneInfo('America/New_York')


class ArchiveRequest(EvidenceModel):
    expected_version: int = Field(ge=1)
    restore: bool = False


def last_valid_day(current):
    spec = (current.get('draft') or current.get('plan') or {}).get('spec')
    legs = spec['legs'] if spec else (current.get('origin') or {}).get('selection',{}).get('legs',[])
    expiry = min((leg['contract']['expiry'] for leg in legs), default=None)
    if spec:
        policy = spec['entry_policy']
        day = policy['schedule']['valid_to'] if policy.get('schedule') else policy['trade_date']
        return min(day,expiry) if expiry else day
    return expiry


def session_closed(calendar, day, now, contract_ids):
    """Historical native calendar facts retain their real session boundary."""
    if calendar.get('reason_codes') or calendar.get('query',{}).get('trade_date') != day:
        return None
    sessions = calendar.get('calendar',{}).get('sessions',[])
    if {s.get('canonical_id') for s in sessions} != set(contract_ids):
        return None
    closes = [utc_datetime(s['session_close_at']) for s in sessions if s.get('session_close_at')]
    return max(closes) if len(closes)==len(contract_ids) else None


def financially_retired(rounds):
    for record in rounds:
        r,p = record['round'],record.get('performance')
        if r['state'] not in {'CLOSED','CANCELED','BLOCKED'} or r.get('active_basket_id'):
            return False
        if r.get('preparation'):
            if not p or p.get('round_version')!=r['resource_version'] or not p.get('reconciliation_complete'):
                return False
            if p.get('delivery_flat') is not True or any(p.get('quantities',{}).values()):
                return False
    return True


class ExpiredBasketArchiver:
    def __init__(self, service):
        self.service = service
        self.calendars = {}

    async def run_once(self, *, subject=None):
        repo = self.service.repository
        async with repo.sessions() as session:
            now = await repo.now(session)
            candidates = (await session.execute("""SELECT basket_id,subject FROM option_local_basket b
                WHERE b.status<>'ARCHIVED' AND NOT EXISTS(SELECT 1 FROM option_local_round r
                WHERE r.active_basket_id=b.basket_id)""" + (' AND b.subject=:subject' if subject is not None else '') + ' ORDER BY b.basket_id',
                dict(subject=subject))).mappings().all()
        archived,pending,deadlines = [],[],[]
        for candidate in candidates:
            bid,subject = candidate['basket_id'],candidate['subject']
            try:
                current = await repo.read(bid,subject)
                day = last_valid_day(current)
                if day is None or day > now.astimezone(NY).date().isoformat():
                    if day:
                        deadlines.append((bid,datetime.combine(datetime.fromisoformat(day).date(),time(),NY).astimezone(timezone.utc)))
                    continue
                spec = (current.get('draft') or current.get('plan') or {}).get('spec')
                legs = spec['legs'] if spec else current['origin']['selection']['legs']
                ids = {leg['contract']['contract_id'] for leg in legs}
                end = None
                async with repo.sessions() as session:
                    reviews = (await session.execute("""SELECT receipt,receipt_hash FROM option_local_operation
                        WHERE basket_id=:id AND kind='REVIEW'""",dict(id=bid))).mappings().all()
                for saved in reviews:
                    review = checked(saved['receipt'],saved['receipt_hash'])
                    evidence = (review.get('preparation') or review.get('decision') or {}).get('evidence') or {}
                    observed = session_closed(evidence.get('calendar') or {},day,now,ids)
                    if observed is not None:
                        end = max(end,observed) if end else observed
                if end is None:
                    # Calendar-only fallback, with current native bindings. No
                    # quotes/funds reads, policy renewal or trading commands.
                    key = (bid,current['resource_version'],day)
                    if key not in self.calendars:
                        from .analysis_context import current_analysis_target, execution_bindings
                        from ati_shared_sdk.common.options.models import EconomicLeg
                        target = await current_analysis_target(self.service)
                        economic = [EconomicLeg.model_validate(x) for x in legs]
                        bindings,_ = await execution_bindings(self.service,economic,target)
                        observed = await self.service.proposals.market.calendar(OptionMarketCalendarQuery(context=target,legs=economic,bindings=bindings,trade_date=day))
                        self.calendars[key] = observed.model_dump(mode='json')
                    end = session_closed(self.calendars[key],day,now,ids)
                if end is None:
                    pending.append(dict(basket_id=bid,reason='NATIVE_SESSION_CLOSE_UNKNOWN'))
                elif now < end:
                    deadlines.append((bid,end))
                else:
                    result = await repo.archive(bid,ArchiveRequest(expected_version=current['resource_version']),subject,
                        'auto-expired-'+str(current['resource_version']),automatic=True)
                    archived.append(result)
            except OptionDomainError as exc:
                pending.append(dict(basket_id=bid,reason=exc.code))
            except Exception:
                pending.append(dict(basket_id=bid,reason='ARCHIVE_SOURCE_UNAVAILABLE'))
        return dict(archived=archived,pending=pending,deadlines=deadlines,as_of=utc_string(now))
