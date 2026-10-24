const assert = require('node:assert/strict'), path = require('node:path'), fs = require('node:fs'), os = require('node:os');
const modules = process.env.ATI_NODE_MODULES || path.resolve(__dirname, '../node_modules');
const {JSDOM} = require(path.join(modules, 'jsdom')), esbuild = require(path.join(modules, 'esbuild'));
const output = path.join(os.tmpdir(), 'ati-plan-field-defaults-' + process.pid + '.cjs');
(async () => {
  await esbuild.build({entryPoints: [path.resolve(__dirname, '../src/plan-field-defaults.ts')], bundle: true, platform: 'node', format: 'cjs', outfile: output});
  const {applyPlanFieldDefaults,applyAccountPlanDefaults} = require(output), dom = new JSDOM('<section id="panel"></section>');
  const panel = dom.window.document.querySelector('#panel');
  const names = ['groups', 'adverse_buffer', 'total_fee_bound_cash', 'entry_policy.max_quote_age_ms', 'entry_policy.max_leg_skew_ms', 'order_policy.max_attempts', 'order_policy.cancel_timeout_ms', 'order_policy.max_adverse_slippage', 'exit_policy.max_exit_slippage', 'risk_policy.max_loss_cash', 'risk_policy.max_bp_claim', 'risk_policy.assignment_cash_bound', 'risk_policy.max_abs_net_delta_shares', 'risk_policy.max_abs_gamma_shares_per_dollar', 'risk_policy.max_abs_vega_cash_per_vol_point', 'risk_policy.max_contracts'];
  function reset() {
    panel.innerHTML = names.map(name => `<label>${name}<input name="${name}" required></label>`).join('') + '<select name="exit_profile" required><option value=""></option><option value="T09">固定</option><option value="T07">追踪</option></select><select id="exit-rule"><option value=""></option><option value="net">净价</option><option value="any">任一腿</option></select><input name="schedule.valid_to" type="date" value="2099-12-01"><input name="schedule.close_buffer_minutes" value="15"><input name="exit_policy.due_at" type="datetime-local" required><article data-leg="L1"><header>SPY 看涨</header><input name="leg-entry" required><input name="leg-stop" required><input name="leg-take_profit" required></article>';
  }
  const get = name => panel.querySelector(`[name="${name}"]`) || panel.querySelector('#' + name);
  const legs = [{ratio: 1, contract: {expiry: '2099-12-18'}}, {ratio: -2, contract: {expiry: '2099-12-18'}}];
  reset(); get('groups').value = '3';
  const source = {origin: {selection: {legs, parameters: {max_expiry_loss_usd_per_group: '123.456789', max_cash_collateral_usd_per_group: '500'}}}}, copy = JSON.stringify(source);
  const result = applyPlanFieldDefaults(panel, source);
  assert.equal(get('risk_policy.max_loss_cash').value, '370.370367');
  assert.equal(get('risk_policy.max_bp_claim').value, '1500');
  assert.equal(get('risk_policy.assignment_cash_bound').value, '1500');
  assert.equal(get('risk_policy.max_contracts').value, '9');
  assert.equal(get('exit_profile').value, 'T09'); assert.equal(get('exit-rule').value, 'net');
  assert.equal(get('exit_policy.due_at').value, '2099-12-01T15:45');
  assert.match(get('total_fee_bound_cash').dataset.planDefaultSource, /待核对/);
  assert.equal(get('total_fee_bound_cash').dataset.planDefaultEstimate, 'true');
  assert.equal(get('risk_policy.max_abs_net_delta_shares').value, '900');
  assert.equal(get('risk_policy.max_abs_gamma_shares_per_dollar').value,'900');assert.equal(get('risk_policy.max_abs_vega_cash_per_vol_point').value,'370.370367');assert.match(get('risk_policy.max_abs_gamma_shares_per_dollar').dataset.planDefaultSource,/不是实时/);
  assert.ok(result.missing.some(field => field.name === 'leg-stop' && field.label.includes('SPY')));
  assert.equal(JSON.stringify(source), copy, 'Defaults never mutate source facts or adopt a plan');
  assert.equal(applyPlanFieldDefaults(panel, source).applied.length, 0, 'Repeated application preserves user and applied values');

  reset(); get('risk_policy.max_loss_cash').value = '275'; get('adverse_buffer').value = '0.05';
  applyPlanFieldDefaults(panel, {draft: {spec: {plan_profile: 'T03', risk_policy: {max_loss_cash: '400', max_bp_claim: '700', assignment_cash_bound: '0', max_abs_net_delta_shares: '25'}, exit_policy: {due_at: '2026-12-01T20:45:00Z'}}, adverse_buffer: '0.2'}, account: {option_buying_power: '100000'}});
  assert.equal(get('risk_policy.max_loss_cash').value, '275'); assert.equal(get('adverse_buffer').value, '0.05');
  assert.equal(get('risk_policy.max_bp_claim').value, '700'); assert.equal(get('risk_policy.assignment_cash_bound').value, '0');
  assert.equal(get('risk_policy.max_abs_net_delta_shares').value, '25');
  assert.equal(get('exit_profile').value, '', 'Model adoption is not replaced by a default exit profile');
  assert.equal(get('exit_policy.due_at').value, '2026-12-01T15:45', 'Stored UTC deadline is displayed in NY time');

  reset(); get('schedule.valid_to').value = '2000-01-01';
  applyPlanFieldDefaults(panel, {origin: {selection: {legs, parameters: {max_expiry_loss_usd_per_group: '250'}}}, account: {cash_available: '99999', option_buying_power: '100000'}});
  assert.equal(get('risk_policy.max_loss_cash').value, '250');
  assert.equal(get('risk_policy.max_bp_claim').value, '10000', 'Use a declared policy suggestion rather than missing mandatory input');
  assert.equal(get('risk_policy.assignment_cash_bound').value, '10000', 'Default is an editable tolerance, not account equity');
  assert.equal(get('exit_policy.due_at').value, '', 'Do not create a past deadline');
  reset(); get('schedule.valid_to').value = '2099-12-25';
  applyPlanFieldDefaults(panel, {origin: {selection: {legs}}});
  assert.equal(get('exit_policy.due_at').value, '', 'Do not create a deadline beyond earliest leg expiry');
  reset();
  const context={account_id:'paper',broker:'ALPACA',environment:'PAPER',profile_id:'paper',expected_generation:1},limits={context,max_open_risk_cash:'500',bp_limit_cash:'10000'};
  applyAccountPlanDefaults(panel,{execution_target:context},limits);
  assert.equal(get('risk_policy.max_loss_cash').value,'500');assert.equal(get('risk_policy.max_bp_claim').value,'10000');assert.equal(get('risk_policy.assignment_cash_bound').value,'10000');
  get('risk_policy.max_loss_cash').value='200';applyAccountPlanDefaults(panel,{execution_target:context},limits);assert.equal(get('risk_policy.max_loss_cash').value,'200','Never overwrite user edits');
  reset();applyAccountPlanDefaults(panel,{execution_target:{...context,expected_generation:2}},limits);assert.equal(get('risk_policy.max_loss_cash').value,'','Reject stale account target');
  dom.window.close(); fs.rmSync(output, {force: true});
  console.log('PASS plan defaults: exact sourced budgets, preserved saved/model/user values, NY/expiry-aware deadline, no fabricated quotes/Greeks/account-wide limits.');
})().catch(error => {console.error(error); process.exitCode = 1;});
