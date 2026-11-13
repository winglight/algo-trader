"""Server-configured, immutable fee sources. Empty by default; no broker calls."""
from ati_shared_sdk.common.options.registered_fee_policy import RegisteredOptionFeePolicy
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, strict_json_loads
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.account_evidence import account_key


class RegisteredOptionFees:
    def __init__(self, definitions=()):
        require(len(definitions) <= 1000, 'FEE_POLICY_INVALID', 'Fee registry is bounded.')
        self.definitions = tuple(RegisteredOptionFeePolicy.model_validate(x) for x in definitions)
        keys = [(account_key(x.context), x.policy_id) for x in self.definitions]
        require(len(keys) == len(set(keys)), 'FEE_POLICY_INVALID', 'An account has one current revision per fee policy.')
        self.initialized = not self.definitions

    @classmethod
    def from_json(cls, raw):
        values = strict_json_loads(raw) if raw else []
        require(type(values) is list, 'FEE_POLICY_INVALID', 'Fee policies must be a server configuration list.')
        return cls(values)

    async def initialize(self, sessions):
        # Reuse the existing immutable policy-definition store, with a disjoint
        # policy identity; no account limit or activation is installed here.
        if not self.definitions:
            return
        async with sessions() as session:
            for definition in self.definitions:
                body = definition.model_dump(mode='json')
                args = dict(key=account_key(definition.context), id='fee-source:'+definition.policy_id,
                    revision=definition.revision, hash=digest(body), payload=canonical_bytes(body).decode())
                await session.execute('''INSERT INTO option_entry_policy_definition
                    (account_key,policy_id,revision,definition_hash,definition)
                    VALUES (:key,:id,:revision,:hash,:payload)
                    ON DUPLICATE KEY UPDATE definition_hash=definition_hash''', args)
                row = (await session.execute('''SELECT definition_hash,definition FROM option_entry_policy_definition
                    WHERE account_key=:key AND policy_id=:id AND revision=:revision''', args)).mappings().first()
                require(row is not None and row['definition_hash'] == args['hash']
                        and strict_json_loads(row['definition']) == body,
                        'FEE_POLICY_CONFLICT', 'A registered fee revision cannot rewrite its source.')
        self.initialized = True

    def resolve(self, spec, *, now):
        require(self.initialized, 'FEE_POLICY_UNAVAILABLE', 'Fee definitions have not been retained.')
        relevant = [x for x in self.definitions if account_key(x.context) == account_key(spec.execution_target)]
        if not relevant:
            return None
        matches = []
        for definition in relevant:
            try:
                definition.fees_for(spec, now=now)
            except OptionDomainError:
                continue
            matches.append(definition)
        require(len(matches) == 1, 'FEE_POLICY_SCOPE_UNAVAILABLE',
                'Exactly one retained fee source must cover this account, plan and time; no silent fallback.')
        return matches[0]

    def validate_current(self, spec, retained, *, now):
        current = self.resolve(spec, now=now)
        require(current is not None and current == retained, 'FEE_POLICY_CHANGED',
                'The original fee source was removed, replaced, expired or no longer covers the plan.')
