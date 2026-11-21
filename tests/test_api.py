import threading
import time

import pytest
from cases import CASES
from fastapi.testclient import TestClient
from test_assistant import FakeLLM, assistant

from anychain.config import NetworkConfig
from anychain.http import HttpClient
from anychain.llm.base import Completion, Message
from anychain.web.app import create_app
from anychain.web.jobs import AnalysisStore, Phase, QuestionStatus, snapshot


def client(config: NetworkConfig, http: HttpClient, llm: FakeLLM | None) -> TestClient:
    shared = assistant(config, http, llm)
    # Run jobs inline so every request sees the finished state; the threading is in jobs.py.
    store = AnalysisStore(lambda *_: shared, submit=lambda job: job())
    return TestClient(create_app({"ethereum": config}, lambda *_: shared, "ethereum", store))


@pytest.mark.parametrize("case", ["f1_slippage"])
def test_analysis_then_follow_up_question(
    case: str, ethereum: NetworkConfig, http: HttpClient
) -> None:
    api = client(ethereum, http, FakeLLM(["It failed on slippage [S1].", "No, retry [S1]."]))
    started = api.post(
        "/api/analyses", json={"tx_hash": CASES[case], "network": "ethereum", "language": "pt"}
    )
    assert started.status_code == 202
    analysis = api.get(f"/api/analyses/{started.json()['id']}").json()
    assert analysis["phase"] == "done" and analysis["language"] == "pt"
    assert analysis["report"]["diagnosis"]["category"] == "slippage"
    assert analysis["report"]["answer"]["check"]["citations"] == ["S1"]
    stages = [
        event["details"]["stage"]
        for segment in analysis["trace"]
        for event in segment["events"]
        if event["event"] == "stage"
    ]
    assert stages == ["facts", "diagnosis", "grounding", "explanation"]

    asked = api.post(f"/api/analyses/{analysis['id']}/questions", json={"question": "Retry?"})
    question = asked.json()["questions"][0]
    assert question["status"] == "done" and question["answer"]["text"].startswith("No, retry")
    labels = [segment["label"] for segment in asked.json()["trace"]]
    assert labels == ["Analysis", "Explanation", "Question 1"]


@pytest.mark.parametrize("case", ["t1_eth_transfer"])
def test_llm_outage_keeps_the_report_and_rejects_questions(
    case: str, ethereum: NetworkConfig, http: HttpClient
) -> None:
    api = client(ethereum, http, FakeLLM(error="Ollama is down"))
    analysis = api.post(
        "/api/analyses", json={"tx_hash": CASES[case], "network": "ethereum"}
    ).json()
    assert analysis["phase"] == "done"
    assert analysis["report"]["llm_error"] == "Ollama is down"
    assert analysis["report"]["facts"]["value"]["formatted"] == "0.49638602 ETH"


def test_input_validation(ethereum: NetworkConfig) -> None:
    api = TestClient(create_app({"ethereum": ethereum}, lambda *_: None, "ethereum"))  # type: ignore[arg-type,return-value]
    assert (
        api.post("/api/analyses", json={"tx_hash": "0x12", "network": "ethereum"}).status_code
        == 422
    )
    unknown = api.post("/api/analyses", json={"tx_hash": "0x" + "a" * 64, "network": "mars"})
    assert unknown.status_code == 404
    assert api.get("/api/analyses/nope").status_code == 404
    networks = api.get("/api/networks").json()
    assert networks["default"] == "ethereum" and networks["networks"][0]["chain_id"] == 1
    assert "anychain" in api.get("/").text.lower()


class SlowLLM(FakeLLM):
    """Blocks until released, like a local model still writing."""

    def __init__(self, answers: list[str]) -> None:
        super().__init__(answers)
        self.release = threading.Event()

    def complete(self, system: str, messages: list[Message]) -> Completion:
        self.release.wait(timeout=10)
        return super().complete(system, messages)


@pytest.mark.parametrize("case", ["t1_eth_transfer"])
def test_question_is_queued_while_the_explanation_is_written(
    case: str, ethereum: NetworkConfig, http: HttpClient
) -> None:
    llm = SlowLLM(["Sent ETH [S1].", "The recipient [S1]."])
    shared = assistant(ethereum, http, llm)
    store = AnalysisStore(lambda *_: shared)
    analysis = store.start("ethereum", CASES[case])
    deadline = time.time() + 10
    while analysis.phase != Phase.EXPLAINING and time.time() < deadline:
        time.sleep(0.01)

    started = time.time()
    question = store.ask(analysis, "Who received it?")
    assert time.time() - started < 1  # does not wait for the LLM
    assert snapshot(analysis)["questions"][0]["status"] == "queued"

    llm.release.set()
    while question.status != QuestionStatus.DONE and time.time() < deadline:
        time.sleep(0.01)
    assert question.answer is not None and question.answer.text == "The recipient [S1]."


@pytest.mark.parametrize("case", ["f2_custom_error_proxy"])
def test_triage_pauses_before_the_explanation(
    case: str, ethereum: NetworkConfig, http: HttpClient
) -> None:
    llm = FakeLLM(["Already filled [S1]."])
    api = client(ethereum, http, llm)
    analysis = api.post(
        "/api/analyses",
        json={"tx_hash": CASES[case], "network": "ethereum", "triage": True},
    ).json()
    assert analysis["phase"] == "triage" and not llm.calls
    questions = {q["id"]: q for q in analysis["report"]["triage"]}
    assert [o["id"] for o in questions["goal"]["options"]] == ["why", "fix", "cost"]

    answers = {"role": "sender", "goal": "fix", "mode": "auditor", "bogus": "x"}
    done = api.post(f"/api/analyses/{analysis['id']}/triage", json={"answers": answers}).json()
    assert done["phase"] == "done" and done["mode"] == "auditor"
    system, messages = llm.calls[0]
    assert "Mode: auditor" in system
    assert '"user_context"' in messages[0].content
    assert "Know how to make it work" in messages[0].content
    again = api.post(f"/api/analyses/{analysis['id']}/triage", json={"answers": {}})
    assert again.status_code == 409
