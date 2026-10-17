"""Independent AST consumer tests: execute real adapter methods without service I/O."""
import ast, math
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Mapping
import pytest
from ati_shared_sdk.common.pretrade_risk import resolve_pretrade_risk_distance, bind_pretrade_risk_rule
from ati_shared_sdk.common.risk_ee_spec import resolve_ee_rule_semantic
from ati_shared_sdk.common.risk_runtime import evaluate_runtime_risk_rule
ROOT=Path(__file__).resolve().parents[2]
def nodes(path): return ast.parse(path.read_text())
def extract_class(path, name):
 tree=nodes(path); wanted={'_resolve_pretrade_risk_distance','_resolve_signal_price','_number_or_none','_ee_rule_params','_mapping','_mapping_list'}
 methods=[n for n in ast.walk(tree) if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef)) and n.name in wanted]
 module=ast.Module(body=[ast.ImportFrom(module='__future__',names=[ast.alias(name='annotations')],level=0),ast.ClassDef(name=name,bases=[],keywords=[],body=methods,decorator_list=[])],type_ignores=[])
 ns=dict(math=math,Any=Any,Mapping=Mapping,resolve_ee_rule_semantic=resolve_ee_rule_semantic,resolve_pretrade_risk_distance=resolve_pretrade_risk_distance)
 exec(compile(ast.fix_missing_locations(module),str(path),'exec'),ns);return ns[name]
class Old:
 @staticmethod
 def _resolve_pretrade_risk_distance(signal,spec,atr):
  value=(signal or {}).get('riskDistance')
  try: declared=float(value)
  except (TypeError,ValueError): declared=0
  if declared>0:return declared
  if spec is None or spec.exit_engine_spec is None:return None
  rules=spec.exit_engine_spec.model_dump()['strategyEESpec']['layers']['risk']
  def first(kind):
   for rule in rules:
    if rule.get('enabled') is not False and resolve_ee_rule_semantic(rule['type'],rule.get('params',{}))==kind:
     try:value=float(rule['params'].get('value'))
     except (TypeError,ValueError):return None
     return value if math.isfinite(value) else None
   return None
  fixed=first('hard_stop.fixed_points')
  if fixed is not None and fixed>0:return fixed
  multiple=first('hard_stop.atr_multiple')
  return atr*multiple if atr is not None and atr>0 and multiple is not None and multiple>0 else None
New=extract_class(ROOT/'src/strategy_spec_service/service.py','New')
class EE:
 def __init__(self,rules): self.payload={'enabled':True,'strategyEESpec':{'layers':{'risk':rules}}};self.strategy_ee_spec=SimpleNamespace(layers=SimpleNamespace(risk=[SimpleNamespace(enabled=r.get('enabled',True),type=r['type'],params=r['params']) for r in rules]))
 def model_dump(self,**kw):return self.payload
def rule(kind,value,enabled=True):return {'type':kind,'params':{'value':value},'enabled':enabled}
@pytest.mark.parametrize('signal',[{}, {'riskDistance':7},{'riskDistance':'8'},{'riskDistance':0},{'riskDistance':-1}])
@pytest.mark.parametrize('rules',[[],[rule('hard_stop.fixed_points',2)],[rule('hard_stop.atr_multiple',3)],[rule('hard_stop.atr_multiple',3),rule('hard_stop.fixed_points',2)],[rule('hard_stop.fixed_points',2,False),rule('hard_stop.atr_multiple',3)]])
def test_live_distance_precedence(signal,rules):
 spec=SimpleNamespace(exit_engine_spec=EE(rules))
 assert New._resolve_pretrade_risk_distance(signal,spec,4)==Old._resolve_pretrade_risk_distance(signal,spec,4)
def test_live_adapter_really_delegates():
 method=next(n for n in ast.walk(nodes(ROOT/'src/strategy_spec_service/service.py')) if isinstance(n,ast.FunctionDef) and n.name=='_resolve_pretrade_risk_distance')
 assert len(method.body)==1 and isinstance(method.body[0],ast.Return)
 assert method.body[0].value.func.id=='resolve_pretrade_risk_distance'
 tree=nodes(ROOT/'src/risk_service/spec_runtime.py')
 calls=[n for n in ast.walk(tree) if isinstance(n,ast.Call) and isinstance(n.func,ast.Name) and n.func.id=='bind_pretrade_risk_rule']
 assert len(calls)==1 and calls[0].args[0].id=='rule'
 assert {k.arg:ast.unparse(k.value) for k in calls[0].keywords}=={'scope':'scope','exit_engine_spec':'record.exit_engine_spec'}
def old_bind(rule,scope,ee):
 # Pure reference of the pre-extraction live adapter for valid inputs.
 params=dict(rule.get('params') or {})
 if scope!='order' or rule['type']!='max_risk_per_trade':return dict(rule)
 for key in ('atrMultiple','atr_multiple'):
  if params.get(key) is not None:return dict(rule)
 for stop in ee.strategy_ee_spec.layers.risk:
  if stop.enabled and resolve_ee_rule_semantic(stop.type,stop.params)=='hard_stop.atr_multiple':
   return {**rule,'params':{**params,'atrMultiple':float(stop.params['value'])}}
 return dict(rule)
@pytest.mark.parametrize('override',[None,0,1,4,'2'])
def test_risk_binding_consumer_priority(override):
 r={'type':'max_risk_per_trade','params':{'maxRiskPerTrade':100}}
 if override is not None:r['params']['atrMultiple']=override
 ee=EE([rule('hard_stop.atr_multiple',3)])
 assert bind_pretrade_risk_rule(r,scope='order',exit_engine_spec=ee)==old_bind(r,'order',ee)
def test_missing_stop_blocks():
 r=bind_pretrade_risk_rule({'type':'max_risk_per_trade','params':{'maxRiskPerTrade':100}},scope='order',exit_engine_spec=EE([]))
 assert evaluate_runtime_risk_rule(r,scope='order',signal={'symbol':'SPY','atr':2},point_value_resolver=lambda _:1)['decision']=='block'
@pytest.mark.parametrize('bad',[float('nan'),float('inf')])
def test_invalid_explicit_atr_override_cannot_be_replaced(bad):
 r=bind_pretrade_risk_rule({'type':'max_risk_per_trade','params':{'maxRiskPerTrade':100,'atrMultiple':bad}},scope='order',exit_engine_spec=EE([rule('hard_stop.atr_multiple',3)]))
 assert evaluate_runtime_risk_rule(r,scope='order',signal={'symbol':'SPY','atr':2},point_value_resolver=lambda _:1)['decision']=='block'
