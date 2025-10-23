"""Lightweight Kalman filter utilities for the trend probability models."""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional, Sequence

from src.ai_model_ops.runtime.event_publisher import StructuredEventPublisher


@dataclass(frozen=True)
class KalmanEstimate:
    """Represents a single estimate produced by the filter."""

    index: int
    value: float


class KalmanFilterEngine:
    """Applies a single-variable Kalman filter and reports progress events."""

    def __init__(
        self,
        *,
        process_variance: float = 1e-3,
        measurement_variance: float = 1e-2,
    ) -> None:
        if process_variance <= 0:
            raise ValueError("process_variance must be positive")
        if measurement_variance <= 0:
            raise ValueError("measurement_variance must be positive")

        self._process_variance = process_variance
        self._measurement_variance = measurement_variance
        self._event_publisher: Optional[StructuredEventPublisher] = None

    @property
    def process_variance(self) -> float:
        return self._process_variance

    @property
    def measurement_variance(self) -> float:
        return self._measurement_variance

    def attach(self, publisher: StructuredEventPublisher) -> None:
        """Attach a structured event publisher for streaming confidence curves."""

        self._event_publisher = publisher

    def run(
        self,
        measurements: Sequence[float],
        *,
        job_id: Optional[str] = None,
        publish_progress: bool = True,
    ) -> Sequence[KalmanEstimate]:
        """Execute the Kalman filter for the provided measurement sequence."""

        if not measurements:
            return tuple()

        estimates: List[KalmanEstimate] = []
        estimate = float(measurements[0])
        error_covariance = 1.0

        for index, measurement in enumerate(measurements):
            # Time update
            error_covariance += self._process_variance

            # Measurement update
            kalman_gain = error_covariance / (error_covariance + self._measurement_variance)
            estimate = estimate + kalman_gain * (float(measurement) - estimate)
            error_covariance = (1 - kalman_gain) * error_covariance

            estimates.append(KalmanEstimate(index=index, value=estimate))

            if publish_progress and self._event_publisher and job_id is not None:
                self._event_publisher.publish_progress(
                    job_id,
                    stage="kalman_filter",
                    status="update",
                    job_type="inference",
                    extra={"index": index, "estimate": estimate},
                )

        return tuple(estimates)
