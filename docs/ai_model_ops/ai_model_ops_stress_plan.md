# AI Model Ops Stress Testing Plan

## Objectives
- Validate the resilience and scalability of AI model operations under peak demand.
- Detect bottlenecks across training and optimisation pipelines before they impact production SLAs.
- Establish repeatable procedures for continuous optimisation readiness.

## Load Scenarios

### Training Queue Saturation
- **Baseline Load:** Replay the average hourly training request volume multiplied by 1.5× to confirm headroom under normal growth.
- **Burst Load:** Inject 5× spikes over a 10-minute window to mimic retraining storms triggered by data drift events.
- **Sustained Peak:** Maintain a 3× increase for at least 2 hours to surface memory leaks, queue starvation, or checkpoint contention.
- **Degraded Mode:** Simulate upstream feature store latency by adding 250–500 ms of artificial delay and observe queue backpressure behaviour.

### Optimisation Queue Pressure
- **Mixed Workload:** Combine hyperparameter sweeps and incremental fine-tunes to assess scheduler fairness under heterogeneous job sizes.
- **Long-Running Jobs:** Launch optimisation jobs exceeding the typical 95th percentile runtime to evaluate preemption and checkpoint recovery.
- **Priority Inversion:** Submit low-priority jobs first, then high-priority urgent fixes to ensure priority-aware dispatch remains responsive.

### Worker Concurrency Tuning
- **Concurrency Ramp:** Gradually scale worker pools from current baseline to +200 % while measuring GPU/CPU utilisation and job throughput.
- **Contention Profiling:** Enable per-worker tracing to capture lock contention or resource starvation when concurrency exceeds hardware limits.
- **Autoscaler Validation:** Trigger scale-out/down events by manipulating queue depth thresholds to verify responsive and stable adjustments.

### Integration Load Testing (`loadtest_integration.py`)
- Execute end-to-end runs that replay production event sequences through `loadtest_integration.py`.
- Parameterise the script with staged load profiles (baseline, burst, sustained) to validate orchestration, messaging, and result ingestion.
- Assert message ordering, idempotency safeguards, and downstream metric ingestion under elevated traffic.

## Metrics to Capture
- **Latency:**
  - End-to-end job completion time (submission to artifact registration).
  - Queue wait time percentiles (p50, p95, p99) for training and optimisation pipelines.
- **Throughput:**
  - Jobs processed per minute per queue and per worker pool.
  - Resource-specific throughput (GPU hours, CPU hours) to highlight saturation points.
- **Event Lag:**
  - Difference between data ingestion timestamps and processing completion, highlighting backlog growth.
  - Monitoring backlog size and time-to-drain projections under sustained load.
- Instrument dashboards to trigger alerts when metrics exceed established SLOs.

## Fallback Strategies Beyond Single Host Scaling
- **Horizontal Sharding:** Split queues by model family or priority class across multiple hosts to isolate contention domains.
- **Centralised Coordination:** Use a distributed lock manager (e.g., Redis, etcd) for job assignment when scaling worker pools across nodes.
- **Stateless Workers:** Externalise checkpoints and intermediate artifacts to shared storage, enabling rapid worker replacement.
- **Graceful Degradation:** Implement admission control that defers non-critical optimisation jobs when capacity is constrained, reserving slots for high-impact retrains.
- **Disaster Recovery:** Maintain warm standby hosts with pre-pulled containers and synced model artifacts to cut failover time.

## Periodic Stress Run Guidance
- **Cadence:** Schedule comprehensive stress exercises quarterly, with lighter smoke stress runs monthly to validate readiness.
- **Change-Driven Runs:** Trigger ad-hoc stress tests after major infrastructure changes (autoscaler logic, queue schema, dependency upgrades).
- **Runbook Ownership:** Assign a rotation responsible for executing the stress plan, collecting metrics, and filing remediation tasks.
- **Post-Mortem Process:** Document observed bottlenecks, remediation owners, and timelines. Track completion before the next scheduled run.
- **Continuous Improvement:** Review stress results alongside production incidents to refine load scenarios and thresholds.

## Deliverables
- Updated dashboards capturing the required metrics with alert thresholds.
- Stress test reports summarising findings, regressions, and mitigation status.
- Automated scripts or CI jobs to seed queues and orchestrate stress workloads reproducibly.
