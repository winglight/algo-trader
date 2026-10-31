"""Optional market-cache namespaces, independent of execution accounts."""
import asyncio
from collections.abc import Mapping


async def cache_namespace(client):
    """Do not reuse vendor contract IDs across data providers or block on metadata."""
    try:
        async with asyncio.timeout(2):
            manifest = await client.manifest()
        native = manifest.get('capabilities', {}).get('native', {})
        screener = native.get('screener', {}) if isinstance(native, Mapping) else {}
        provider = screener.get('provider') or manifest.get('provider_id')
        return 'market-source:' + provider if isinstance(provider, str) and provider else None
    except Exception:
        return None
