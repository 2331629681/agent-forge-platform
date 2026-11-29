"""Locust concurrent user benchmark for AgentForge Platform."""

from __future__ import annotations

import uuid
from locust import HttpUser, between, task


class AgentForgeUser(HttpUser):
    wait_time = between(0.2, 0.8)

    def on_start(self) -> None:
        email = f"locust_{uuid.uuid4().hex[:8]}@agentforge.dev"
        resp = self.client.post(
            "/api/v1/auth/register",
            json={"email": email, "name": "LocustUser", "password": "password123"},
        )
        data = resp.json()
        self.headers = {"Authorization": f"Bearer {data['access_token']}"}
        self.ws_id = data["default_workspace"]["id"]
        ses = self.client.post(
            f"/api/v1/workspaces/{self.ws_id}/sessions",
            json={"title": "Locust Session"},
            headers=self.headers,
        ).json()["session"]
        self.session_id = ses["id"]

    @task(3)
    def submit_read_only_run(self) -> None:
        self.client.post(
            f"/api/v1/sessions/{self.session_id}/runs",
            json={"prompt": "Inspect files in workspace", "sync": True},
            headers={**self.headers, "Idempotency-Key": f"loc-{uuid.uuid4().hex[:10]}"},
        )

    @task(1)
    def fetch_cost_analytics(self) -> None:
        self.client.get(
            f"/api/v1/workspaces/{self.ws_id}/analytics/cost",
            headers=self.headers,
        )
