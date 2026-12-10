"""Optional process bootstrap using the same local DB/config and discovery."""
import os
from pathlib import Path
from ati_shared_sdk.common.env_shared import parse_env_file
from ati_shared_sdk.common.change_signals import ChangeSignals
from ati_shared_sdk.common.discovery import RedisServiceDiscovery
from ati_shared_sdk.shared import ServiceConfigResolver
from ati_shared_sdk.database import DatabaseSettings,create_async_engine
from ati_shared_sdk.redis_client import PubSubChannel,RedisClientManager,RedisSettings
from ati_shared_sdk.redis_client.service_registry import ServiceRegistrar,ServiceRegistrationConfig
from urllib.parse import urlparse
from src.copilot_notifications import CopilotNotifications
from src.copilot_conditional_events import CHANGE_STREAM
from .repository import CopilotRepository
from .authorization import ProductAuthority
from .core_ai import CoreAiClient
from .service import CopilotService
from .application import create_app


def create_runtime():
    env=dict(os.environ)
    root=Path(__file__).resolve().parents[2]
    for path in (root/'.env',root/'config'/'copilot_service.env'):
        if path.exists():
            for key,value in parse_env_file(path).items():
                env.setdefault(key,value)
    for key in ('REDIS_URL','ATI_PRODUCT_GRANT_PUBLIC_KEYS','ATI_CONNECTOR_RUNTIME_GRANT','ATI_ENVIRONMENT_DIR'):
        if key in env:
            os.environ.setdefault(key,env[key])
    if env.get('ATI_COPILOT_ENABLED','false').lower()!='true':
        raise RuntimeError('COPILOT_DISABLED')
    if not env.get('JWT_SECRET'):
        raise RuntimeError('COPILOT_USER_AUTH_UNCONFIGURED')
    db=create_async_engine(DatabaseSettings.from_env(env=env))
    url=urlparse(env['REDIS_URL'])
    redis=RedisClientManager(RedisSettings(host=url.hostname,port=url.port or 6379,db=int(url.path.lstrip('/') or 0),password=url.password,use_ssl=url.scheme=='rediss'))
    discovery=RedisServiceDiscovery(redis)
    resolver=ServiceConfigResolver('api',discovery=discovery)
    client=CoreAiClient(resolver.endpoint.resolve,tokens=env.get('ATI_OPTIONS_SERVICE_TOKENS','{}'))
    from .native_spec import NativeSpecClient
    from .context import NativeContextClient
    from .market_research import ExternalNewsClient
    from .native_agent import NativeAgentClient
    from .assessment_evidence import AssessmentEvidence
    from .assessments import AssessmentService
    from ati_shared_sdk.common.copilot_assessments import AssessmentRepository
    authority=ProductAuthority()
    signals = ChangeSignals(redis, key=CHANGE_STREAM)
    notifications=CopilotNotifications(PubSubChannel(redis))
    assessments=AssessmentService(AssessmentRepository(db.session_factory()),client,authority,AssessmentEvidence(resolver.endpoint.resolve,env['JWT_SECRET']),tokens=env.get('ATI_OPTIONS_SERVICE_TOKENS'),notifications=notifications)
    context=NativeContextClient(resolver.endpoint.resolve,env['JWT_SECRET'],news=ExternalNewsClient())
    service=CopilotService(CopilotRepository(db.session_factory(), signals=signals),client,authority,native=NativeSpecClient(resolver.endpoint.resolve,env['JWT_SECRET']),context=context,agent=NativeAgentClient(resolver.endpoint.resolve,env['JWT_SECRET']),assessments=assessments,notifications=notifications,signals=signals)
    registrar=ServiceRegistrar(redis,ServiceRegistrationConfig(name='copilot',registry_key=env.get('SERVICE_REGISTRY_KEY','services:registry'),
        url=env.get('COPILOT_SERVICE_ADVERTISE_URL','http://copilot-service:8119'),metadata={'health_path':'/health','protocol':'copilot/1'}),retry_attempts=1)
    return create_app(service,jwt_secret=env['JWT_SECRET'],start_callbacks=(redis.init_pool,registrar.start),close_callbacks=(notifications.close,signals.close,registrar.stop,db.dispose,redis.close))
