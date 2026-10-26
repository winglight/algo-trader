"""Financial report validation runs after SQL closes, off the HTTP event loop."""
import asyncio
from threading import get_ident

from src.options_service import performance
from tests.options.test_performance_position_legs import Repository, record


def test_report_formatting_is_off_loop_and_outside_database_session(monkeypatch):
    class ScopedRepository(Repository):
        active=False
        async def __aenter__(self):
            self.active=True
            return self
        async def __aexit__(self,*args):
            self.active=False
            return False
    repository=ScopedRepository([record()]);main_thread=get_ident();threads=[]
    original=performance._performance_result
    def validate(*args):
        assert not repository.active,'No SQL transaction spans report aggregation'
        assert get_ident()!=main_thread,'A large report cannot block all HTTP requests'
        threads.append(get_ident())
        return original(*args)
    monkeypatch.setattr(performance,'_performance_result',validate)
    result=asyncio.run(performance.performance_page(repository,'owner-test',
        performance.PerformanceQuery(view='rounds',environment='PAPER',account_id='paper-test',
            broker='IBKR',include_position_legs=True)))
    assert threads and len(result['items'])==1
    assert result['items'][0]['position_legs']
