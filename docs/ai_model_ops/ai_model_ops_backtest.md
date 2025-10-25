# AI Model Ops Backtesting Guide

This guide describes how to evaluate, persist, and iterate on AI-driven trading models during backtesting. It covers key metrics, artifact inspection, run comparisons, and automation strategies that help maintain performance over long optimisation cycles.

## Evaluation Metrics

### Core performance metrics
- **Directional accuracy**: Proportion of trades where the predicted direction matches the realised move.
- **Volatility-adjusted return**: Standard deviation of returns over the evaluation window. Use to gauge stability and risk exposure.
- **Sharpe-like ratio**: Mean return divided by volatility (or a custom risk proxy). Normalise by the observation period to allow fair comparisons between runs.

Track these metrics per strategy, instrument, and regime (e.g. high/low volatility), and retain rolling windows to detect drift.

### Posterior outputs
- Capture posterior predictive distributions from Bayesian or probabilistic models (e.g. sampled price deltas).
- Store summary statistics (mean, variance, confidence intervals) alongside raw posterior draws when feasible.
- Use posterior diagnostics (calibration curves, PIT histograms) to validate probabilistic forecasts before deployment.

### Reinforcement learning policy score
- Record policy value estimates (expected return) and auxiliary scores (entropy, constraint penalties) at each checkpoint.
- Persist episodic reward traces and advantage signals to debug policy degradation.
- Align RL metrics with risk targets (e.g. volatility caps) to prevent reward hacking.

### Registry persistence
- Register every backtest in the experiment registry with:
  - Code & data version hashes.
  - Hyper-parameter snapshot and random seeds.
  - Serialized model artefacts (weights, posterior samples, policy checkpoints).
- Enforce schema validation on registry entries to ensure downstream automation can query consistently.

## Inspecting Backtest Artefacts

1. **Load the run manifest** from the registry to obtain artefact URIs.
2. **Visualise metrics** using notebooks or dashboards (e.g. accuracy per regime, volatility trends).
3. **Review posterior diagnostics**: overlay predictive intervals on realised prices; inspect PIT histograms for calibration.
4. **Replay RL episodes**: inspect logged trajectories to confirm policy actions match expectations.
5. **Audit persistence**: verify that every artefact has metadata (created-by, checksum, environment) to support reproducibility.

## Comparing Runs

- **Metric comparison**: Aggregate metrics into a comparison table (accuracy, volatility, Sharpe-like, policy score) and compute deltas versus the control run.
- **Distributional tests**: Apply statistical tests (e.g. KS-test on returns, calibration error on posteriors) to ensure improvements are significant.
- **Visual diffing**: Overlay time-series plots of key metrics and RL reward curves to quickly spot divergence.
- **Regression guardrails**: Define acceptance thresholds (e.g. Sharpe delta > 0.05, volatility delta < 0.01) to automate pass/fail decisions.

## Feeding Insights into Hyper-Parameter Tuning

1. **Surface feature importances** (or posterior sensitivities) to identify parameters that most affect metrics.
2. **Annotate the registry** with per-run observations and automated notes (e.g. "volatility spike when learning rate > 1e-3").
3. **Update search spaces** for tuning algorithms (Bayesian optimisation, population-based training) with new bounds or priors informed by run comparisons.
4. **Schedule warm starts** using the best-performing checkpoints while penalising parameter regions linked to instability.

## Automated Regression Comparisons

For long-running optimisation cycles, implement the following automation:

- **Nightly regression suite**: Re-run a curated set of benchmark scenarios with the latest model candidates and compare metrics against the last approved baseline.
- **Continuous artefact diffing**: Trigger alerts when posterior diagnostics or RL policy scores drift beyond defined tolerances.
- **Pipeline gating**: Integrate regression checks into the CI/CD pipeline, blocking promotion unless accuracy and Sharpe-like ratios exceed baseline while volatility remains within limits.
- **Adaptive thresholds**: Periodically recompute thresholds using rolling performance statistics to avoid stale baselines.

By codifying these practices, the backtesting workflow becomes reproducible, auditable, and responsive to performance regressions throughout extended optimisation efforts.
