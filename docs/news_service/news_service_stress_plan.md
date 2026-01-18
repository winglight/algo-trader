# News Service Stress Test Plan

## Objectives
- Validate the news service can sustain production-scale traffic patterns without breaching latency or availability SLOs.
- Exercise caching, ingestion, and downstream integration paths under adverse, bursty workloads.
- Produce actionable telemetry thresholds that feed alerting dashboards and incident runbooks.

## Stress Scenarios
### Cache Churn
- **Goal:** Ensure cache eviction/repopulation cycles do not degrade prediction latency beyond acceptable bounds.
- **Setup:** Disable warmup seeding; set cache TTL to the minimum supported value and run with a mixed workload of 70% cacheable and 30% cold-news items.
- **Load Pattern:** Ramp request batches from 10 to 80 items over 10 minutes with alternating hot/cold keys, enforcing `cache_bust=true` in every third batch.
- **Success Criteria:** p95 prediction latency remains <200 ms; cache hit rate stays above 82%; no more than 1% HTTP 5xx responses.

### High-Frequency Prediction Bursts
- **Goal:** Validate thread pools, async queues, and model inference backpressure during micro-burst traffic.
- **Setup:** Configure worker concurrency to production levels, pre-warm models, and use a single-symbol payload to concentrate load.
- **Load Pattern:** Fire 20 burst rounds spaced 15 seconds apart, each issuing 500 predictions within 5 seconds.
- **Success Criteria:** p99 latency <300 ms; queue depth drains to baseline (<10 items) within 10 seconds post-burst; zero dropped messages.

### Ingestion Spikes
- **Goal:** Confirm ingestion pipeline can absorb sudden publisher surges while maintaining ordering guarantees and downstream availability.
- **Setup:** Point the service at staging Kafka with throttling disabled; seed 50 k historical items before the test.
- **Load Pattern:** Inject 5-minute spikes at 4× normal publish volume (≈12 k articles/min) interleaved with 5-minute idle windows.
- **Success Criteria:** Publish throughput ≥10 k articles/min sustained during spikes; ingestion lag <45 seconds; retry rate <2%.

### Integration Load Tests
- **Goal:** Exercise end-to-end flows (ingest → cache → prediction → downstream publish) together with dependent services.
- **Setup:** Run AI Model Ops, news service, and downstream strategy consumers in staging with production-like configuration flags.
- **Load Pattern:** Replay the last 24 hours of production traffic traces plus a 2× synthetic overlay for prediction requests.
- **Success Criteria:** Combined system p95 latency <350 ms; cross-service error budget consumption <5%; downstream consumer backlog <100 messages.

## Metrics and Alerting Thresholds
- **Prediction Latency:** Track p50/p95/p99; alert when p95 >200 ms for 5 minutes or p99 >350 ms for 2 minutes.
- **Cache Hit Rate:** Measure per-endpoint; warn below 85%, page at <80% sustained for 10 minutes.
- **Publish Throughput:** Monitor articles/minute processed; page if throughput drops below 6 k/min during spikes or 3 k/min during baseline.
- **Error Rate:** Alert on HTTP 5xx exceeding 1% of requests for 5 minutes; escalate immediately at ≥3%.
- **Queue Depth:** Track ingestion and prediction queues; warn above 500 items, page above 1 k items persisting 3 minutes.

## Running `loadtest_integration.py` with News-Specific Knobs
1. Ensure the staging environment is running with cache TTL, worker counts, and Kafka topics matching the targeted test profile.
2. Export base URLs if non-default:
   ```bash
   export AI_BASE_URL="https://staging.example.com/ai-model-ops"
   export NEWS_BASE_URL="https://staging.example.com/news-service"
   ```
3. Execute the integration load with news-focused parameters:
   ```bash
   poetry run python scripts/debug/loadtest_integration.py \
     --ai-base-url "${AI_BASE_URL:-http://localhost:8000/ai-model-ops}" \
     --news-base-url "${NEWS_BASE_URL:-http://localhost:8102/news-service}" \
     --train-jobs 0 \
     --news-batches 20 \
     --batch-size 50
   ```
   - Set `--train-jobs` to 0 to isolate news prediction throughput.
   - Increase `--news-batches` and `--batch-size` to reflect the desired burst size; start at 20×50 (1 000 predictions) and scale up gradually.
   - Use `PYTHONWARNINGS="ignore"` if running against self-signed TLS endpoints to suppress noisy urllib warnings.
4. Capture stdout summaries for latency stats and correlate with Grafana dashboards (latency, cache hits, publish throughput) while the test runs.

5. After completion, restore default cache TTLs and re-enable any ingestion throttles disabled for the test.
