import http from "k6/http";
import { check, sleep } from "k6";

export const options = {
  stages: [
    { duration: "15s", target: 20 },
    { duration: "30s", target: 50 },
    { duration: "15s", target: 0 },
  ],
  thresholds: {
    http_req_failed: ["rate<0.01"],
    http_req_duration: ["p(95)<300", "p(99)<600"],
  },
};

const BASE_URL = __ENV.BASE_URL || "http://127.0.0.1:8000";

export function setup() {
  const email = `k6_${Date.now()}@agentforge.dev`;
  const res = http.post(
    `${BASE_URL}/api/v1/auth/register`,
    JSON.stringify({ email, name: "k6 Runner", password: "password123" }),
    { headers: { "Content-Type": "application/json" } }
  );
  const body = res.json();
  const sesRes = http.post(
    `${BASE_URL}/api/v1/workspaces/${body.default_workspace.id}/sessions`,
    JSON.stringify({ title: "k6 Bench Session" }),
    {
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${body.access_token}`,
      },
    }
  );
  return {
    token: body.access_token,
    workspaceId: body.default_workspace.id,
    sessionId: sesRes.json().session.id,
  };
}

export default function (data) {
  const headers = {
    "Content-Type": "application/json",
    Authorization: `Bearer ${data.token}`,
    "Idempotency-Key": `k6-${__VU}-${__ITER}`,
  };
  const runRes = http.post(
    `${BASE_URL}/api/v1/sessions/${data.sessionId}/runs`,
    JSON.stringify({ prompt: "Inspect workspace files", sync: true }),
    { headers }
  );
  check(runRes, {
    "run accepted or rate limited": (r) => r.status === 202 || r.status === 429,
  });
  sleep(0.2);
}
