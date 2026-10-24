"""Account feed choices remain distinct all the way into the native adapter."""
import asyncio
import pytest
from src.broker_runner.account_service import BrokerAccountProfileService, BrokerAccountManagementError
from src.broker_runner.catalog_manifest import reviewed_adapter_types
from algo_trader_broker_adapter_alpaca_paper.settings import AlpacaPaperSettings
from .test_database_account_profiles import _Repository


def test_account_stock_and_option_feeds_round_trip_independently():
    async def scenario():
        catalog = reviewed_adapter_types()['alpaca_paper']
        service = BrokerAccountProfileService(_Repository(catalog))
        config = dict(alpaca_data_feed='iex', alpaca_options_feed='OPRA')
        created = await service.create_profile(dict(profile_id='alpaca_feeds', adapter_type='alpaca_paper',
            config=config, secrets=dict(alpaca_api_key_id='fixture', alpaca_secret_key='fixture')), actor='admin')
        assert created['config'] == config
        updated = await service.update_profile('alpaca_feeds', dict(config={**config, 'alpaca_options_feed':'INDICATIVE'}),
            expected_revision=created['revision'], actor='admin')
        assert updated['config'] == dict(alpaca_data_feed='iex', alpaca_options_feed='INDICATIVE')
        native = AlpacaPaperSettings.from_mapping(dict(**updated['config'], alpaca_api_key_id='fixture', alpaca_secret_key='fixture'))
        assert native.data_feed == 'iex' and native.options_feed == 'INDICATIVE'
        for invalid in (dict(alpaca_data_feed='indicative'), dict(alpaca_options_feed='sip')):
            with pytest.raises(BrokerAccountManagementError) as error:
                await service.update_profile('alpaca_feeds', dict(config={**updated['config'], **invalid}),
                    expected_revision=updated['revision'], actor='admin')
            assert error.value.code == 'BROKER_PROFILE_CONFIG_INVALID'
    asyncio.run(scenario())
