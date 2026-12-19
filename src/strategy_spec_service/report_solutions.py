"""Report-only views of installed versions, effective deployments and Studio receipts."""
from __future__ import annotations

import copy
from typing import Literal

from pydantic import Field

from .combination_jobs import input_digest
from .report_optimization import Strict, native_data, now


class LocalSelection(Strict):
    deploymentId: int = Field(gt=0)
    versionId: int = Field(gt=0)
    deploymentVersion: int = Field(gt=0)
    overlays: Literal["retain", "version"]
    reviewMonths: int = Field(ge=1, le=120)
    requestId: str = Field(min_length=16, max_length=64, pattern=r'^[a-zA-Z0-9-]+$')


async def installed(service):
    rows = []
    packages = {p['id']: p['name'] for p in await service.spec_repo.list_packages()}
    versions = {}
    for d in await service.spec_repo.list_deployments():
        package = d['package_id']
        if package not in packages:
            continue
        if package not in versions:
            versions[package] = [
                {'id': v['id'], 'label': v['version_label']}
                for v in await service.spec_repo.list_versions_for_package(package)
            ]
        rows.append(dict(name=packages[package], deploymentId=d['deployment_id'],
                         versionId=d['version_id'], deploymentVersion=d['deployment_version'],
                         status=d['status'], versions=versions[package]))
    return {'items': rows}


def diff(left, right, path=''):
    if isinstance(left, dict) and isinstance(right, dict):
        for key in sorted(left.keys() | right.keys()):
            child = path + '/' + key.replace('~','~0').replace('/','~1')
            if key not in left:
                yield {'path': child, 'after': right[key]}
            elif key not in right:
                yield {'path': child, 'before': left[key]}
            else:
                yield from diff(left[key], right[key], child)
    elif left != right or type(left) != type(right):
        yield {'path': path, 'before': left, 'after': right}


async def configuration(service, d, version, override, spec=None):
    from ati_shared_sdk.common.schemas import StrategySpecDocument
    bundle = await service.spec._get_version_bundle_or_raise(version)
    if spec is not None:
        bundle = bundle.model_copy(update={'normalized_spec': StrategySpecDocument.model_validate(spec)})
    effective = service.spec._effective_spec_for_deployment(
        bundle, {**d, 'version_id': version, 'runtime_override': override})
    doc = effective.model_dump(mode='json', by_alias=True, exclude_none=True)
    # Package import updates generated metadata, not executable parameters.
    for key in ('metadata','specHash','strategyV3Projection'):
        doc.pop(key,None)
    # Registration adds internal cutover metadata, which has no strategy semantics.
    return dict(spec=doc, overrides={k:v for k,v in override.items() if k != '_reportOptimization'},
                symbol=d.get('symbol_override'), profile=d.get('runtime_profile_key'))


async def preview_content(service, d, target, overrides, spec=None):
    current = await configuration(service, d, d['version_id'], d.get('runtime_override', {}))
    proposed = await configuration(service, d, target or d['version_id'], overrides, spec)
    return dict(currentHash=input_digest(current), targetHash=input_digest(proposed),
                changes=list(diff(current, proposed)))


async def manual_task(service, selection):
    # A manual task is independent of any cloud assessment or qualification.
    # The caller cannot attach a study candidate, arbitrary spec or override.
    d = await service.spec_repo.get_deployment(selection.deploymentId)
    if not d or d['deployment_version'] != selection.deploymentVersion:
        raise ValueError('APPLICATION_DEPLOYMENT_CHANGED')
    version = await service.spec_repo.get_version(selection.versionId)
    if not version or version['package_id'] != d['package_id']:
        raise ValueError('DEPLOYMENT_PACKAGE_MISMATCH')
    old = copy.deepcopy(d.get('runtime_override', {}))
    target = copy.deepcopy(old)
    if selection.overlays == 'version':
        target.pop('riskEeOverlay', None)
        target.pop('quantity', None)
    if selection.versionId == d['version_id'] and old == target:
        raise ValueError('LOCAL_SOLUTION_UNCHANGED')
    content = await preview_content(service, d, selection.versionId, target)
    package = await service.spec_repo.get_package(d['package_id'])
    evidence = dict(packageId=d['package_id'], scope={'from':now(),'toExclusive':now()},
                    ledger={'metrics':{}, 'quality':{}, 'events':[]},
                    configurations=[{'deploymentId':selection.deploymentId,'versionId':d['version_id'],
                                     'deploymentVersion':selection.deploymentVersion}])
    candidate = dict(deploymentId=selection.deploymentId, deploymentVersion=d['deployment_version'],
                     oldVersionId=d['version_id'], oldRuntimeOverride=old, versionId=selection.versionId,
                     targetOverride=target, targetHash=content['targetHash'], currentHash=content['currentHash'])
    candidate['candidateHash'] = input_digest(candidate)
    identity = 'manual-' + input_digest(selection.model_dump())[:48]
    await service.repo.create_review_task(identity, dict(
        route='local', name=package['name'], packageId=d['package_id'], createdAt=now(),
        sourceReviewId=selection.requestId, evidence=evidence, evidenceHash=input_digest(evidence),
        candidate=candidate, state='LOCAL_SELECTED', plan={'reviewMonths':selection.reviewMonths}))
    return await service.get(identity)


async def candidates(client, study_id):
    study = native_data(await client.call('research_study_get', {'studyId': study_id}))['study']
    if study['id'] != study_id:
        raise ValueError('STUDIO_STUDY_NOT_VERIFIED')
    receipt_id = study['body'].get('qualificationReceiptId')
    if not receipt_id:
        return {'items': [], 'state':study['state']}
    receipt = native_data(await client.call('research_item_get', {
        'kind':'QUALIFICATION', 'itemId':receipt_id}))['item']
    q = receipt['body']
    if (receipt['id'] != receipt_id or q['studyId'] != study_id or
            not q.get('freezeHash') or q['freezeHash'] != study['body'].get('freezeHash')):
        raise ValueError('NATIVE_QUALIFICATION_REQUIRED')
    return {'items':[{'configurationHash':key,'status':value['status']}
                     for key,value in q['candidates'].items()], 'state':study['state']}
