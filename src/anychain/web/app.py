"""Local HTTP API and the single-page UI.

POST /api/analyses                    start an analysis of a transaction hash on a network
GET  /api/analyses/{id}               current state: phase, report, answers, trace
POST /api/analyses/{id}/questions     ask a follow-up question about the same transaction
POST /api/analyses/{id}/triage        answer the triage questions (or skip them) to continue
GET  /api/networks                    networks available in the config directory
"""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, StringConstraints

from anychain.assistant import Assistant
from anychain.config import ConfigError, NetworkConfig, load_network_config
from anychain.context import ChainContext
from anychain.llm.base import LLMClient
from anychain.llm.factory import llm_from_env
from anychain.web.jobs import AnalysisStore, snapshot

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"
TX_HASH_PATTERN = r"^\s*0x[0-9a-fA-F]{64}\s*$"
# Language codes the page offers -> the language name given to the LLM.
LANGUAGES = {"en": "English", "pt": "Brazilian Portuguese"}


class AnalysisRequest(BaseModel):
    tx_hash: Annotated[str, StringConstraints(pattern=TX_HASH_PATTERN)]
    network: str
    language: Literal["en", "pt"] = "en"
    mode: Literal["support", "developer", "auditor"] = "support"
    # Pause after the facts and ask the triage questions before the LLM concludes.
    triage: bool = False


class TriageAnswers(BaseModel):
    answers: dict[str, str] = Field(default_factory=dict)


class QuestionRequest(BaseModel):
    question: Annotated[str, Field(min_length=1, max_length=2000)]


def discover_networks(config_dir: Path) -> dict[str, NetworkConfig]:
    """Every valid ``*.yaml`` in the config directory, keyed by file stem."""
    networks = {}
    for path in sorted(config_dir.glob("*.yaml")):
        try:
            networks[path.stem] = load_network_config(path)
        except ConfigError as exc:
            log.warning("skipping network config: %s", exc, extra={"event": "config_error"})
    return networks


class AssistantPool:
    """One chain context per network and one assistant per (network, language), built on
    first use and shared by every analysis."""

    def __init__(self, networks: dict[str, NetworkConfig], llm: LLMClient | None):
        self.networks = networks
        self.llm = llm
        self._contexts: dict[str, ChainContext] = {}
        self._assistants: dict[tuple[str, str], Assistant] = {}
        self._lock = threading.Lock()

    def __call__(self, network: str, language: str) -> Assistant:
        with self._lock:
            if network not in self._contexts:
                self._contexts[network] = ChainContext.build(self.networks[network])
            key = (network, language)
            if key not in self._assistants:
                name = LANGUAGES.get(language, "English")
                self._assistants[key] = Assistant(self._contexts[network], self.llm, name)
            return self._assistants[key]


def create_app(
    networks: dict[str, NetworkConfig],
    assistant_for: Callable[[str, str], Assistant],
    default_network: str | None = None,
    store: AnalysisStore | None = None,
    llm_label: dict[str, str] | None = None,
) -> FastAPI:
    app = FastAPI(title="AnyChain", docs_url="/api/docs", openapi_url="/api/openapi.json")
    analyses = store or AnalysisStore(assistant_for)

    @app.get("/api/networks")
    def list_networks() -> dict[str, Any]:
        return {
            "default": default_network
            if default_network in networks
            else next(iter(networks), None),
            "llm": llm_label,
            "networks": [
                {
                    "id": key,
                    "name": config.name,
                    "chain_id": config.chain_id,
                    "explorer": config.explorer.base,
                }
                for key, config in networks.items()
            ],
        }

    @app.post("/api/analyses", status_code=202)
    def start_analysis(request: AnalysisRequest) -> dict[str, Any]:
        if request.network not in networks:
            raise HTTPException(404, f"unknown network {request.network!r}")
        analysis = analyses.start(
            request.network,
            request.tx_hash.strip(),
            request.language,
            request.mode,
            request.triage,
        )
        return snapshot(analysis)

    @app.get("/api/analyses/{analysis_id}")
    def get_analysis(analysis_id: str) -> dict[str, Any]:
        analysis = analyses.get(analysis_id)
        if analysis is None:
            raise HTTPException(404, "analysis not found")
        return snapshot(analysis)

    @app.post("/api/analyses/{analysis_id}/triage", status_code=202)
    def triage(analysis_id: str, request: TriageAnswers) -> dict[str, Any]:
        analysis = analyses.get(analysis_id)
        if analysis is None:
            raise HTTPException(404, "analysis not found")
        try:
            analyses.answer_triage(analysis, request.answers)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return snapshot(analysis)

    @app.post("/api/analyses/{analysis_id}/questions", status_code=202)
    def ask(analysis_id: str, request: QuestionRequest) -> dict[str, Any]:
        analysis = analyses.get(analysis_id)
        if analysis is None:
            raise HTTPException(404, "analysis not found")
        if analysis.error is not None:
            raise HTTPException(409, "this analysis failed; start a new one")
        analyses.ask(analysis, request.question.strip())
        return snapshot(analysis)

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    return app


def app_from_env() -> FastAPI:
    """The app as configured by the environment (.env): config dir, default network, LLM."""
    config_dir = Path(os.environ.get("ANYCHAIN_CONFIG_DIR", "config"))
    networks = discover_networks(config_dir)
    if not networks:
        raise ConfigError(f"no valid network config in {config_dir}")
    llm: LLMClient | None
    try:
        llm = llm_from_env()
    except ConfigError as exc:
        log.warning("LLM disabled: %s", exc, extra={"event": "llm_error"})
        llm = None
    default = Path(os.environ.get("ANYCHAIN_NETWORK", "config/ethereum.yaml")).stem
    pool = AssistantPool(networks, llm)
    label = {"provider": llm.provider, "model": llm.model} if llm else None
    return create_app(networks, pool, default_network=default, llm_label=label)
