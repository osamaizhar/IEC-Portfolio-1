"""Small load test (Bonus G): many users uploading and asking at once.

What it does:
    Each simulated user signs up, uploads one small Markdown file (unique per user, so
    no 409s), then asks questions in a loop, mostly through the JSON route and sometimes
    through the streaming route. Locust reports requests per second, failures and
    latency percentiles per route.

Run (API running locally, real services configured; this costs a little on Cohere/Groq):
    locust -f backend/tests/load/locustfile.py --host http://127.0.0.1:8000 \
        --users 10 --spawn-rate 2 --run-time 2m --headless

What to expect: no 5xx errors. 429s appear when one machine sends more than the per-IP
limits in config.py (RATE_LIMIT_*), because every simulated user shares your IP; that
is the rate limiter working, not a failure of the service.
"""

from __future__ import annotations

import random
import uuid

from locust import HttpUser, between, task

API = "/api/v1"
QUESTIONS = [
    "How many days of sick leave do employees get?",
    "Does unused sick leave carry over?",
    "How long is the probation period?",
    "What is the parental leave policy?",  # not in the document: a refusal
]


class RagUser(HttpUser):
    """One person using the service: sign up, upload, then keep asking."""

    wait_time = between(1, 3)  # seconds of "reading" between questions

    def on_start(self) -> None:
        email = f"load-{uuid.uuid4().hex[:12]}@example.com"
        response = self.client.post(
            f"{API}/auth/signup", json={"email": email, "password": "load-test-password"}
        )
        response.raise_for_status()
        self.client.headers["Authorization"] = f"Bearer {response.json()['access_token']}"
        document = (
            f"# Leave policy {uuid.uuid4()}\n\nEmployees receive ten days of paid sick leave "
            "per year after a six-month probation. Unused sick leave does not carry over.\n"
        )
        self.client.post(
            f"{API}/documents",
            files={"file": ("policy.md", document.encode(), "text/markdown")},
            name=f"{API}/documents [upload]",
        )

    @task(4)
    def ask(self) -> None:
        self.client.post(f"{API}/ask", json={"question": random.choice(QUESTIONS)})

    @task(1)
    def ask_stream(self) -> None:
        # Reads the whole event stream; Locust times the full answer.
        self.client.post(f"{API}/ask/stream", json={"question": random.choice(QUESTIONS)})

    @task(1)
    def list_documents(self) -> None:
        self.client.get(f"{API}/documents")
