from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.optimizer_service.routes.tasks import router


class DeleteJobStubService:
    def __init__(self) -> None:
        self.behaviour: dict[str, object] = {}

    async def delete_job(self, job_id: str) -> bool:
        outcome = self.behaviour.get(job_id)
        if isinstance(outcome, Exception):
            raise outcome
        if isinstance(outcome, bool):
            return outcome
        return True


def _create_app(service: DeleteJobStubService) -> TestClient:
    app = FastAPI()
    app.include_router(router)
    app.state.optimizer_service = service
    return TestClient(app)


def test_delete_job_returns_deleted_response() -> None:
    service = DeleteJobStubService()
    client = _create_app(service)

    response = client.delete("/optimizer/tasks/job-1")
    assert response.status_code == 200
    payload = response.json()
    assert payload == {"deleted": True, "status": "deleted"}


def test_delete_job_not_found_returns_404() -> None:
    service = DeleteJobStubService()
    service.behaviour["missing"] = False
    client = _create_app(service)

    response = client.delete("/optimizer/tasks/missing")
    assert response.status_code == 404
    assert response.json()["detail"] == "Optimizer job not found"


def test_delete_job_running_returns_conflict() -> None:
    service = DeleteJobStubService()
    service.behaviour["running"] = ValueError("job running")
    client = _create_app(service)

    response = client.delete("/optimizer/tasks/running")
    assert response.status_code == 409
    assert response.json()["detail"] == "job running"
