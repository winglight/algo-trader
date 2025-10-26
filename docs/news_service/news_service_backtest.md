# News Service Backtest Guide

This playbook outlines how to build the news-signal dataset, train the classification model with standard evaluation metrics, organize artifacts in the model registry, and analyse outputs for iterative optimisation in alignment with AI Model Ops practices.

## Dataset Construction Workflow

1. **Source ingestion**
   - Pull raw news items from configured providers (e.g., RSS, web-scraped feeds, internal research notes) through the ingestion microservice.
   - Persist raw payloads in `data/raw/news_service/<YYYY-MM-DD>/` using a time-partitioned layout to simplify reproducibility and lineage.
2. **Labelling**
   - Merge each news record with downstream trading outcomes (price move after N minutes/hours) via the feature store.
   - Label with the target class (`bullish`, `bearish`, `neutral`) based on configurable thresholds.
   - Log labelling stats to `logs/news_service/dataset_labelling.log` to verify class balance and coverage.
3. **Feature engineering**
   - Apply NLP preprocessing (tokenisation, stop-word removal, sentiment scoring, keyword flags).
   - Persist intermediate datasets in `data/processed/news_service/features/<version>/` with a `manifest.json` describing schema, feature provenance, and transformation code commit.
4. **Train/validation/test split**
   - Use stratified splitting to preserve label balance (e.g., 70/15/15).
   - Store split indices in `data/processed/news_service/splits/<version>/splits.parquet` for deterministic reruns.

## Training Loop Metrics

During model training (e.g., fine-tuning a transformer classifier), log the following metrics per epoch and per evaluation step:

| Metric     | Calculation                                                                 | Notes                                             |
|------------|------------------------------------------------------------------------------|---------------------------------------------------|
| Accuracy   | `(TP + TN) / (TP + TN + FP + FN)`                                            | Monitor for overall correctness.                  |
| Precision  | `TP / (TP + FP)`                                                             | Track per-class precision to avoid false signals. |
| Recall     | `TP / (TP + FN)`                                                             | High recall ensures fewer missed opportunities.   |
| F1-score   | `2 * (Precision * Recall) / (Precision + Recall)`                            | Balance precision and recall for alerting logic.  |

Log metrics to both the experiment tracker (e.g., MLflow or Weights & Biases) and `logs/news_service/training_metrics.csv`. Include confusion matrices and per-class breakdowns.

## Registry Artifact Layout

Register each trained model version with the following directory structure under `models/news_service/<model_name>/<version>/`:

```
models/news_service/
└── sentiment_classifier/
    └── 2024_04_15_01/
        ├── model.pt                  # Serialized model weights
        ├── config.yaml               # Hyperparameters, preprocessing settings
        ├── metrics.json              # Final validation metrics (accuracy, precision, recall, F1)
        ├── confusion_matrix.png      # Visual summary for quick audits
        ├── feature_schema.json       # Columns, dtypes, feature importance
        ├── training_manifest.json    # Git SHA, dataset version IDs, environment hashes
        └── evaluation/
            ├── predictions.parquet   # Out-of-sample predictions with probabilities
            └── calibration_report.md # Reliability analysis and threshold guidance
```

Mirror the structure in the central registry (e.g., S3 bucket or artifact store) and tag each version with lifecycle stages (`staging`, `production`, `archived`).

## Analysing Results for Optimisation & AI Model Ops Alignment

1. **Drill into validation metrics**
   - Compare per-class precision/recall to detect imbalances (e.g., bearish signals underperforming) and feed findings into feature engineering backlogs.
   - Review calibration plots to adjust probability thresholds for downstream trading rules.
2. **Temporal performance slicing**
   - Evaluate metrics across market regimes (e.g., high volatility days vs calm periods) using `predictions.parquet` and trading logs.
   - Document insights in `docs/news_service/backtest_reviews/<version>.md` to maintain audit trails.
3. **Model Ops governance checkpoints**
   - Ensure each release includes data lineage, reproducibility artifacts, and validation summaries compliant with AI Model Ops expectations.
   - Run bias and drift analyses; attach reports to `evaluation/` for compliance sign-off.
4. **Feedback loop integration**
   - Convert identified gaps into Jira tickets or backlog items.
   - Schedule periodic stakeholder reviews to align model performance with risk and compliance requirements.

## Automation Tips for Repeated Training Cycles

- **Pipeline orchestration**: Use the existing workflow orchestrator (Airflow/Prefect) to encapsulate ingestion → feature engineering → training → evaluation → registry publish as a single DAG, parameterised by dataset version.
- **Automated validation gates**: Implement CI checks that load the latest `metrics.json` and fail the pipeline when metrics degrade beyond defined thresholds or when data drift scores exceed limits.
- **Template notebooks and dashboards**: Auto-render Jupyter/Quarto notebooks comparing current vs previous runs, and publish dashboards to the monitoring stack.
- **Continuous monitoring hooks**: After deployment, stream live metrics into the observability platform; configure alerts that trigger retraining when drift or performance decay crosses thresholds.
- **Versioned configuration**: Store training configs in Git and enforce change reviews to ensure reproducibility and traceability across cycles.

