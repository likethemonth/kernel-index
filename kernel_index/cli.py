from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any, Callable

from .index import build_index, load_app
from .kernel_cli import KernelCli, KernelCliError
from .whatsapp import WhatsAppController, WhatsAppError, history


ROOT = Path(__file__).resolve().parent.parent
DEFAULT_APP_INDEX = ROOT / "apps" / "whatsapp.json"


def _json(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2))


def _controller(args: argparse.Namespace) -> WhatsAppController:
    return WhatsAppController(
        KernelCli(binary=args.kernel_cli),
        load_app(args.app_index),
        allow_focus=args.allow_focus,
    )


def _benchmark_call(call: Callable[[], Any], runs: int) -> dict[str, Any]:
    durations = []
    for _ in range(runs):
        started = time.perf_counter()
        call()
        durations.append(time.perf_counter() - started)
    return {
        "runs": runs,
        "median_seconds": round(statistics.median(durations), 4),
        "min_seconds": round(min(durations), 4),
        "max_seconds": round(max(durations), 4),
    }


def command_build(args: argparse.Namespace) -> None:
    compiled = build_index(args.apps_dir, args.output)
    _json({"output": str(Path(args.output).resolve()), "applications": sorted(compiled["applications"])})


def command_calibrate(args: argparse.Namespace) -> None:
    _json(asdict(_controller(args).calibrate()))


def command_inbox(args: argparse.Namespace) -> None:
    previews = _controller(args).inbox(reset=not args.no_reset)
    if args.unread:
        previews = [preview for preview in previews if preview.unread]
    if args.limit:
        previews = previews[: args.limit]
    _json({"count": len(previews), "chats": [asdict(preview) for preview in previews]})


def command_read(args: argparse.Namespace) -> None:
    _json(_controller(args).read_chat(args.chat, pages=args.pages))


def command_history(args: argparse.Namespace) -> None:
    _json(history(args.wiki_root, args.chat, limit=args.limit))


def command_probe_export(args: argparse.Namespace) -> None:
    _json(_controller(args).probe_export(args.chat, open_prompt=args.open_prompt))


def command_export(args: argparse.Namespace) -> None:
    _json(
        _controller(args).export_chat(
            args.chat,
            args.wiki_root,
            downloads=args.downloads,
            timeout=args.timeout,
            force=args.force,
        )
    )


def command_reply(args: argparse.Namespace) -> None:
    _json(_controller(args).reply(args.chat, args.text, send=args.send))


def command_benchmark(args: argparse.Namespace) -> None:
    controller = _controller(args)
    calibration = controller.calibrate()
    region = controller.index.region("message_body", calibration.origin)
    region_arg = ",".join(str(value) for value in region)
    cli = controller.cli
    results = {
        "elements": _benchmark_call(lambda: cli.json("elements", "--app", controller.index.app_name), args.runs),
        "targeted_ocr": _benchmark_call(lambda: cli.json("read-text", "--region", region_arg), args.runs),
        "fused_targets": _benchmark_call(
            lambda: cli.json("targets", "--app", controller.index.app_name, "--region", region_arg, "--top", 20),
            args.runs,
        ),
    }
    fastest = min(results, key=lambda key: results[key]["median_seconds"])
    _json(
        {
            "window": asdict(calibration),
            "results": results,
            "fastest": fastest,
            "hot_path": "Use AX elements for inbox/header/control and targeted OCR only for message pixels.",
        }
    )


def _add_runtime_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--app-index", default=str(DEFAULT_APP_INDEX), help="Application index JSON")
    parser.add_argument("--kernel-cli", default="kernel-cli", help="kernel-cli binary")
    parser.add_argument(
        "--allow-focus",
        action="store_true",
        help="Allow launching WhatsApp if it is not already running; normal operation never changes focus",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="kernel-index", description="Calibrated Kernel CLI application workflows")
    subparsers = parser.add_subparsers(dest="command", required=True)

    build = subparsers.add_parser("build", help="Compile apps/*.json into one deterministic index")
    build.add_argument("--apps-dir", default=str(ROOT / "apps"))
    build.add_argument("--output", default=str(ROOT / "dist" / "kernel-index.json"))
    build.set_defaults(func=command_build)

    whatsapp = subparsers.add_parser("whatsapp", help="Fast, calibrated WhatsApp Desktop workflows")
    _add_runtime_options(whatsapp)
    whatsapp_commands = whatsapp.add_subparsers(dest="whatsapp_command", required=True)

    calibrate = whatsapp_commands.add_parser("calibrate", help="Move/resize WhatsApp on its indexed display without changing focus")
    calibrate.set_defaults(func=command_calibrate)

    inbox = whatsapp_commands.add_parser("inbox", help="Read visible chat previews through AX; no OCR")
    inbox.add_argument("--unread", action="store_true")
    inbox.add_argument("--limit", type=int, default=0)
    inbox.add_argument("--no-reset", action="store_true")
    inbox.set_defaults(func=command_inbox)

    read = whatsapp_commands.add_parser("read", help="Read one chat with targeted, paginated OCR")
    read.add_argument("--chat", required=True)
    read.add_argument("--pages", type=int, default=1)
    read.set_defaults(func=command_read)

    archive = whatsapp_commands.add_parser("history", help="Read exact messages from an existing verified export")
    archive.add_argument("--chat", required=True)
    archive.add_argument("--wiki-root", default=str(Path.home() / "whatsapp-llm-wiki"))
    archive.add_argument("--limit", type=int, default=50)
    archive.set_defaults(func=command_history)

    probe = whatsapp_commands.add_parser("probe-export", help="Verify the guarded export route without saving a file")
    probe.add_argument("--chat", required=True)
    probe.add_argument("--open-prompt", action="store_true", help="Open then cancel the media prompt; use only on chats known to prompt")
    probe.set_defaults(func=command_probe_export)

    export = whatsapp_commands.add_parser("export", help="Export, validate, hash, and ingest one chat")
    export.add_argument("--chat", required=True)
    export.add_argument("--wiki-root", default=str(Path.home() / "whatsapp-llm-wiki"))
    export.add_argument("--downloads")
    export.add_argument("--timeout", type=float, default=30.0)
    export.add_argument("--force", action="store_true")
    export.set_defaults(func=command_export)

    reply = whatsapp_commands.add_parser("reply", help="Verify a chat and optionally send an exact response")
    reply.add_argument("--chat", required=True)
    reply.add_argument("--text", required=True)
    reply.add_argument("--send", action="store_true", help="Actually send; without this flag the command is a safe dry-run")
    reply.set_defaults(func=command_reply)

    benchmark = whatsapp_commands.add_parser("benchmark", help="Compare AX, targeted OCR, and fused targets on the live window")
    benchmark.add_argument("--runs", type=int, default=3)
    benchmark.set_defaults(func=command_benchmark)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        args.func(args)
    except (KernelCliError, WhatsAppError, FileNotFoundError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
