"""News sentiment service package."""

from .api import router
from .client import NewsImpactClient, NewsImpactFlag, NewsRepositoryProtocol

__all__ = ["router", "NewsImpactClient", "NewsImpactFlag", "NewsRepositoryProtocol"]
