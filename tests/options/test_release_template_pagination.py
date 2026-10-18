from contextlib import asynccontextmanager
from datetime import date,datetime,timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest

from src.options_service.installed_templates import TemplateQuery,template_records,template_export,template_detail
from ati_shared_sdk.common.options.plan_profiles import PLAN_PROFILES,profile_pin


@pytest.mark.asyncio
async def test_local_release_templates_paginate_and_filter_without_dates_or_signed_package_collisions(monkeypatch):
    class Result:
        def mappings(self):return self
        def all(self):return []
    class Session:
        async def execute(self,*args):return Result()
    @asynccontextmanager
    async def sessions():yield Session()
    repository=N(sessions=sessions,now=AsyncMock(return_value=datetime(2026,10,18,tzinfo=timezone.utc)))
    monkeypatch.setattr('src.options_service.installed_templates.row',AsyncMock(return_value=None))
    monkeypatch.setattr('src.options_service.installed_templates.references',AsyncMock(return_value=dict(confirmed_versions=0,current_baskets=0)))
    found=[];cursor=None
    while True:
        page=await template_records(repository,'owner',TemplateQuery(limit=1,cursor=cursor))
        found.extend(item['template_id'] for item in page['items'])
        assert len(page['items'])==1
        cursor=page['next_cursor']
        if cursor is None:break
    expected={'T01',*(profile_pin(key)['template_id'] for key in PLAN_PROFILES)}
    assert set(found)==expected and len(found)==len(expected)
    page=await template_records(repository,'owner',TemplateQuery(kind='EXIT'))
    assert {item['template_id'] for item in page['items']}=={profile_pin(key)['template_id'] for key,value in PLAN_PROFILES.items() if value['kind']=='EXIT'}
    page=await template_records(repository,'owner',TemplateQuery(from_date=date(2026,10,18)))
    assert page['items']==[] # A release has no invented installation timestamp.
    text,headers=await template_export(repository,'owner',TemplateQuery())
    assert headers['X-Options-Row-Count']==str(len(expected)) and all(identity in text for identity in expected)
    for key in PLAN_PROFILES:
        detail=await template_detail(repository,'owner',profile_pin(key)['template_id'],1)
        assert detail['source']=='LOCAL_RELEASE' and detail['content_hash']==profile_pin(key)['content_hash']
