"""Command-line entry point.

anychain explain <tx-hash> [--network config/x.yaml] [--mode support|developer|auditor]
                 [--triage] [--question "..."] [--no-llm]
anychain chat <tx-hash>       # interactive follow-up questions about one transaction
anychain serve [--port 8000]  # local API and web page
"""

from __future__ import annotations

import argparse
import os
import sys

from dotenv import load_dotenv

from anychain.assistant import Answer, Assistant, Conversation, Report
from anychain.config import ConfigError, load_network_config
from anychain.context import ChainContext
from anychain.errors import AnychainError
from anychain.llm.base import LLMClient, LLMError
from anychain.llm.factory import llm_from_env
from anychain.observability import setup_logging
from anychain.render import (
    render_diagnosis,
    render_facts,
    render_gas,
    render_grounding,
    render_related,
)
from anychain.triage import DEFAULT_MODE, MODES, TriageQuestion

DEFAULT_NETWORK = "config/ethereum.yaml"


def main(argv: list[str] | None = None) -> int:
    load_dotenv()
    args = _parser().parse_args(argv)
    setup_logging(verbose=args.verbose)
    if args.command == "serve":
        return _serve(args.host, args.port)
    try:
        conversation = _analyze(args)
    except (ConfigError, AnychainError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    report = conversation.report
    if args.json:
        print(report.model_dump_json(indent=2))
        return 0
    print(_render_report(report, show_facts=args.facts or report.answer is None))
    if args.trace:
        print(_render_trace(report))
    if args.command == "chat":
        _chat_loop(conversation)
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="anychain", description="Explain EVM transactions.")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (
        ("explain", "explain one transaction"),
        ("chat", "explain a transaction, then answer follow-up questions"),
    ):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("tx_hash")
        command.add_argument(
            "--network",
            default=os.environ.get("ANYCHAIN_NETWORK", DEFAULT_NETWORK),
            help="network config file (default: $ANYCHAIN_NETWORK or %(default)s)",
        )
        command.add_argument("--question", help="ask something specific instead of a summary")
        command.add_argument("--language", default=os.environ.get("ANYCHAIN_LANGUAGE", "English"))
        command.add_argument(
            "--mode",
            choices=MODES,
            default=DEFAULT_MODE,
            help="audience of the explanation (default: %(default)s)",
        )
        command.add_argument(
            "--triage", action="store_true", help="answer a few questions before the explanation"
        )
        command.add_argument("--no-llm", action="store_true", help="deterministic report only")
        command.add_argument(
            "--replay",
            metavar="DIR",
            help="offline: answer explorer/RPC requests from recorded cassettes in DIR "
            "(e.g. tests/cassettes) instead of the network",
        )
        command.add_argument("--facts", action="store_true", help="also print the raw facts")
        command.add_argument("--trace", action="store_true", help="print every step taken")
        command.add_argument("--json", action="store_true", help="print the full report as JSON")
        command.add_argument("-v", "--verbose", action="store_true", help="log to stderr")
    serve = commands.add_parser("serve", help="run the local API and web page")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    serve.add_argument("-v", "--verbose", action="store_true", help="log to stderr")
    return parser


def _serve(host: str, port: int) -> int:
    import uvicorn

    from anychain.web.app import app_from_env

    try:
        app = app_from_env()
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"AnyChain running at http://{host}:{port}")
    uvicorn.run(app, host=host, port=port, log_level="warning")
    return 0


def _analyze(args: argparse.Namespace) -> Conversation:
    if args.replay:
        os.environ["ANYCHAIN_REPLAY"] = args.replay
    config = load_network_config(args.network)
    llm: LLMClient | None = None if args.no_llm else llm_from_env()
    assistant = Assistant(ChainContext.build(config), llm, language=args.language)
    triage = _ask_triage if args.triage else None
    return assistant.analyze(args.tx_hash, args.question, args.mode, triage)


def _ask_triage(questions: list[TriageQuestion]) -> dict[str, str]:
    """Ask the triage questions on the terminal; an empty answer skips a question."""
    answers = {}
    print("A few questions before the explanation (Enter to skip):", file=sys.stderr)
    for question in questions:
        print(f"\n{question.question}", file=sys.stderr)
        for number, option in enumerate(question.options, start=1):
            print(f"  {number}. {option.label}", file=sys.stderr)
        try:
            choice = input("> ").strip()
        except EOFError:
            break
        if choice.isdigit() and 1 <= int(choice) <= len(question.options):
            answers[question.id] = question.options[int(choice) - 1].id
    return answers


def _render_report(report: Report, show_facts: bool) -> str:
    parts = []
    if show_facts:
        parts.append(render_facts(report.facts))
        if report.diagnosis:
            parts.append(render_diagnosis(report.diagnosis))
        extras = (
            render_grounding(report.grounding),
            render_related(report.facts),
            render_gas(report.gas_notes),
        )
        parts.extend(text for text in extras if text)
    if report.answer:
        if not show_facts:
            parts.append(_facts_line(report))
        parts.append(_render_answer(report.answer, report))
    if report.llm_error:
        parts.append(f"[AI explanation unavailable] {report.llm_error}")
    return "\n\n".join(parts)


def _facts_line(report: Report) -> str:
    """The critical fields straight from the facts, above the model's prose."""
    facts = report.facts
    fields = [f"Status: {facts.status.upper()}", f"Value: {facts.value.formatted}"]
    if facts.fee:
        fields.append(f"Fee: {facts.fee.formatted}" + (" (partial)" if facts.fee_partial else ""))
    if report.diagnosis:
        fields.append(
            f"Diagnosis: {report.diagnosis.category.value} ({report.diagnosis.confidence.value})"
        )
    return "Facts (from the explorer and the RPC node, not the model): " + " | ".join(fields)


def _render_answer(answer: Answer, report: Report) -> str:
    cited = [source for source in report.sources if source.id in answer.check.citations]
    lines = [answer.text, "", "Sources:"]
    lines += [f"  [{source.id}] {source.title}: {source.url}" for source in cited or report.sources]
    for warning in answer.check.warnings:
        lines.append(f"  ! {warning}")
    for sentence in answer.check.uncited_sentences:
        lines.append(f"  ~ no source: {sentence}")
    lines.append(
        f"({answer.provider}/{answer.model}, {answer.input_tokens or '?'} in / "
        f"{answer.output_tokens or '?'} out tokens, {answer.duration_ms or 0:.0f} ms)"
    )
    return "\n".join(lines)


def _render_trace(report: Report) -> str:
    lines = [f"\nTrace ({len(report.trace)} steps, {report.duration_ms:.0f} ms total):"]
    for event in report.trace:
        details = event.details
        status = details.get("status") or details.get("error") or ""
        took = f"{details['duration_ms']:.0f} ms" if "duration_ms" in details else ""
        lines.append(
            f"  +{event.at_ms:>7.0f} ms  {event.event:<15} {status!s:<5} {took:>8}  "
            f"{details.get('url') or event.message}"
        )
    return "\n".join(lines)


def _chat_loop(conversation: Conversation) -> None:
    if conversation.assistant.llm is None:
        return
    print("\nAsk follow-up questions (empty line to quit).")
    while True:
        try:
            question = input("> ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if not question:
            break
        try:
            answer = conversation.ask(question)
        except LLMError as exc:
            print(f"error: {exc}")
            continue
        print(_render_answer(answer, conversation.report) + "\n")


if __name__ == "__main__":
    sys.exit(main())
