"""Immutable candidate editing/validation; no model or native service is invoked."""
from copy import deepcopy
import hashlib
from .generation import StrategyGenerator,canonical
from .compiler import compile_workflow


def differences(before,after,path=''):
    if before==after:
        return []
    if isinstance(before,dict) and isinstance(after,dict):
        rows=[]
        for key in sorted(set(before)|set(after)):
            child=path+'/'+key.replace('~','~0').replace('/','~1')
            if key not in after:rows.append(dict(op='remove',path=child))
            elif key not in before:rows.append(dict(op='add',path=child,value=after[key]))
            else:rows.extend(differences(before[key],after[key],child))
        return rows
    return [dict(op='replace',path=path,value=after)]


def edited_candidate(original,workflow,parent_version):
    async def no_model(**kwargs):
        raise RuntimeError('Editing never invokes a model')
    generator=StrategyGenerator(no_model)
    normalized,issues=generator.validate(workflow,original['workflow']['workflowId'])
    valid=normalized is not None and not any(item['severity']=='error' for item in issues)
    result=deepcopy(original)
    for key in ('artifactHash','normalizedSpec','adoptionEligible','adoptionBlockers','version','versionHash','currentVersion','id','sessionId','versions','diff'):
        result.pop(key,None)
    result.update(workflow=normalized,state='valid_candidate' if valid else 'invalid_candidate',source='user_edit',
                  parentVersion=parent_version,validationIssues=issues,executionAuthority=False,executionReady=False,
                  diff=differences(original['workflow'],normalized))
    if valid:result.update(compile_workflow(normalized,engine=generator.engine))
    result['artifactHash']=hashlib.sha256(canonical(result).encode()).hexdigest()
    return result
