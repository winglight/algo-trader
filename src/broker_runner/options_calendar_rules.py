"""Apply reviewed broker cutoffs only to matching native option sessions."""
from dataclasses import replace
from datetime import datetime, timezone
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import Field, field_validator, model_validator

from algo_trader_broker_sdk.options_calendar import OptionCalendarSource, calendar_date
from ati_shared_sdk.common.options.symbols import UnderlyingSymbol
from ati_shared_sdk.common.options.account_evidence import EvidenceModel, Identifier
from ati_shared_sdk.common.options.canonical import digest, strict_json_loads, utc_datetime, utc_string
from ati_shared_sdk.common.options.errors import require

NY = ZoneInfo("America/New_York")


class BrokerCalendarRule(EvidenceModel):
    schema_version: Literal["option-broker-calendar-rule/1"]
    broker: Identifier
    environment: Literal["PAPER", "LIVE"]
    account_id: str = Field(min_length=1, max_length=128)
    adapter_version: str = Field(min_length=1, max_length=128)
    underlying: UnderlyingSymbol
    on_expiry: bool
    date_from: str
    date_until: str
    session_open: str
    session_close: str
    entry_cutoff: str
    close_cutoff: str
    exercise_cutoff: str
    source_url: str
    checked_at: str
    valid_from: str
    valid_until: str
    rule_revision: str = Field(min_length=1, max_length=128)
    rule_hash: str = Field(pattern=r"^[0-9a-f]{64}$")

    @field_validator("date_from", "date_until")
    @classmethod
    def date(cls, value):
        calendar_date(value)
        return value

    @field_validator("session_open", "session_close", "entry_cutoff", "close_cutoff", "exercise_cutoff")
    @classmethod
    def time(cls, value):
        require(len(value) == 5 and datetime.strptime(value, "%H:%M").strftime("%H:%M") == value,
            "CALENDAR_RULE_INVALID", "Rule times must use exact New York HH:MM.")
        return value

    @model_validator(mode="after")
    def valid(self):
        self.source()
        require(self.date_from <= self.date_until and self.session_open < self.session_close
            and self.session_open <= self.entry_cutoff <= self.session_close
            and self.session_open <= self.close_cutoff <= self.session_close
            and self.session_open <= self.exercise_cutoff,
            "CALENDAR_RULE_INVALID", "Rule dates or cutoff intervals are invalid.")
        require(digest(self.model_dump(mode="json", exclude={"rule_hash"})) == self.rule_hash,
            "CALENDAR_RULE_INVALID", "Calendar rule differs from its pinned hash.")
        return self

    def source(self):
        return OptionCalendarSource(self.source_url, self.checked_at, self.valid_from, self.valid_until, self.rule_revision)


def local_time(day, value):
    return utc_string(datetime.fromisoformat(day + "T" + value).replace(tzinfo=NY).astimezone(timezone.utc))


class BrokerCalendarRules:
    def __init__(self, records=()):
        self.records = tuple(BrokerCalendarRule.model_validate(record) for record in records)
        require(len({r.rule_hash for r in self.records}) == len(self.records), "CALENDAR_RULE_INVALID", "Duplicate calendar rules.")

    @classmethod
    def from_json(cls, value):
        require(type(value) is str and len(value.encode()) <= 8 * 1024 * 1024, "CALENDAR_RULE_INVALID", "Calendar configuration is too large.")
        records = strict_json_loads(value)
        require(type(records) is list and len(records) <= 100, "CALENDAR_RULE_INVALID", "Calendar rules must be a bounded list.")
        return cls(records)

    def has_scope(self, provider_id, account_id, environment):
        return any((r.broker,r.account_id,r.environment)==(provider_id,account_id,environment) for r in self.records)

    def apply(self, query, native, capabilities, contracts, *, provider_id):
        require(native.scope == capabilities.scope,
            "CALENDAR_RULE_INVALID", "Calendar rules require the current adapter capability scope.")
        sessions, applied = [], {}
        observed = utc_datetime(native.observed_at)
        now = datetime.now(timezone.utc)
        for row in native.sessions:
            if not row.is_trading_day:
                sessions.append(row)
                continue
            key = contracts[row.canonical_id].key
            matches = [r for r in self.records if
                (r.broker, r.account_id, r.environment, r.adapter_version, r.underlying, r.on_expiry) ==
                (provider_id, query.account, query.environment.upper(), capabilities.adapter_version, key.underlying, key.expiry == query.trade_date)
                and key.expiry >= query.trade_date and r.date_from <= query.trade_date <= r.date_until
                and utc_datetime(r.checked_at) <= observed
                and utc_datetime(r.valid_from) <= observed < utc_datetime(r.valid_until)
                and utc_datetime(r.valid_from) <= now < utc_datetime(r.valid_until)
                and row.session_open_at == local_time(query.trade_date, r.session_open)
                and row.session_close_at == local_time(query.trade_date, r.session_close)
                and utc_datetime(r.valid_from) <= utc_datetime(row.session_open_at)
                and utc_datetime(row.session_close_at) < utc_datetime(r.valid_until)
                and utc_datetime(local_time(query.trade_date, r.exercise_cutoff)) < utc_datetime(r.valid_until)]
            if len(matches) != 1:
                sessions.append(replace(row, reason_codes=tuple(sorted(set(row.reason_codes +
                    (("CALENDAR_RULE_AMBIGUOUS",) if matches else ("CALENDAR_RULE_NOT_MATCHED",)))))))
                continue
            rule = matches[0]
            reasons = tuple(reason for reason in row.reason_codes if reason not in {
                "BROKER_ENTRY_CUTOFF_UNKNOWN", "BROKER_CLOSE_CUTOFF_UNKNOWN", "EXERCISE_CUTOFF_UNKNOWN"})
            sessions.append(replace(row, broker_entry_cutoff_at=local_time(query.trade_date, rule.entry_cutoff),
                broker_close_cutoff_at=local_time(query.trade_date, rule.close_cutoff),
                exercise_cutoff_at=local_time(query.trade_date, rule.exercise_cutoff), reason_codes=reasons))
            applied[rule.rule_hash] = rule
        expires = min([utc_datetime(native.expires_at), utc_datetime(capabilities.expires_at)] +
            [utc_datetime(rule.valid_until) for rule in applied.values()])
        return replace(native, sessions=tuple(sessions), expires_at=utc_string(expires),
            revision=digest([native.revision, sorted(applied)]),
            sources=native.sources + tuple(rule.source() for rule in applied.values())), tuple(applied.values())
