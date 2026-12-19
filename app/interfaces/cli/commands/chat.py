from __future__ import annotations

import asyncio
import sys
from contextlib import contextmanager
from typing import Any, Iterator

from app.interfaces.cli.cli_chat_adapter import CliChatAdapter
from app.interfaces.cli.render import make_console, render_markdown, render_status
from app.interfaces.cli.repl import ReplRunner
from app.interfaces.cli.streaming import consume_stream


@contextmanager
def _services_scope() -> Iterator[Any]:
    """Hold application services for one CLI chat command.

    Production path: the shared application_runtime context manager
    (configure observability once, shutdown exactly once, including the
    exception path). Tests replace this scope with a fake that yields
    prebuilt services.
    """
    # Call-time import so a patched app.main.application_runtime is honored.
    from app.main import application_runtime

    with application_runtime() as services:
        yield services


def run(args) -> int:
    if args.conversation_id and args.session_source and args.conversation_id != args.session_source:
        render_status("--conversation-id and --session-source conflict", "error", make_console())
        return 2
    conversation_id = args.conversation_id or args.session_source or "local"

    with _services_scope() as services:
        console = make_console()
        client = CliChatAdapter(services.gateway_service)

        if args.message:
            return asyncio.run(_with_capture(
                services, _send_once(client, args.message, conversation_id, args.no_stream, console),
            ))

        if not sys.stdin.isatty():
            data = sys.stdin.read()
            if not data.strip():
                render_status("no message provided on stdin", "error", console)
                return 2
            return asyncio.run(_with_capture(
                services, _send_once(client, data.strip(), conversation_id, args.no_stream, console),
            ))

        return asyncio.run(_with_capture(services, _run_repl(client, console, conversation_id)))


async def _with_capture(services, conversation):
    from app.main import evaluation_capture_runtime

    async with evaluation_capture_runtime(services):
        return await conversation


async def _send_once(client: CliChatAdapter, text: str, conversation_id: str, no_stream: bool, console: Any) -> int:
    if no_stream:
        resp = await client.send(text, conversation_id)
        for msg in resp.messages:
            render_markdown(msg.content, console)
        return 0
    stream = client.send_stream(text, conversation_id)
    return await consume_stream(stream, console)


async def _run_repl(client: CliChatAdapter, console: Any, conversation_id: str) -> int:
    runner = ReplRunner(client, console, conversation_id=conversation_id, is_tty=sys.stdout.isatty())
    return await runner.run()
