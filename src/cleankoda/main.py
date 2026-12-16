"""CLI entrypoint supporting TUI, Headless, Remote Client (--remote), and Control Plane (--serve)."""

import argparse
import asyncio
import os
from pathlib import Path
import sys

import uvicorn

from cleankoda.agent import Agent
from cleankoda.commands import CommandContext, registry
from cleankoda.config import config
from cleankoda.control_plane import (
    RemoteControlPlaneClient,
    SessionContext,
)
from cleankoda.control_plane.api import create_control_plane_app
from cleankoda.prompts import SYSTEM_PROMPT
from cleankoda.shared.events import AgentEventType
from cleankoda.state import SessionState, get_session_state
from cleankoda.tools import Bash, Glob, ListDir, ReadFile, WriteFile
from cleankoda.tui import run_tui


def set_workspace(workspace: Path) -> None:
    if workspace != config.workspace:
        config.workspace = workspace
        config.save()


def headless_status_callback(state: SessionState) -> None:
    status = state.get_combined_status()
    if status:
        print(f"▶ {status}", file=sys.stderr)


async def _run_headless_agent(
    agent: Agent,
    prompt_text: str,
) -> int:
    if agent.sandbox:
        await agent.sandbox.start_async()
    agent.memory.add_user(prompt_text)
    get_session_state().subscribe(headless_status_callback)
    try:
        async for chunk in agent.run():
            print(chunk, end="", flush=True)
        print()
        return 0
    except Exception as exc:
        print(f"Error running agent: {exc}", file=sys.stderr)
        return 1


def run_headless(
    agent: Agent,
    prompt_text: str,
) -> int:
    """Execute the prompt in headless mode without TUI."""
    try:
        if prompt_text.startswith("/"):
            ctx = CommandContext(memory=agent.memory, agent=agent)

            async def _run_slash():
                if agent.sandbox:
                    await agent.sandbox.start_async()
                return await registry.dispatch_async(prompt_text, ctx)

            result = asyncio.run(_run_slash())
            if result.output:
                print(result.output)
            return 0

        return asyncio.run(_run_headless_agent(agent, prompt_text))
    finally:
        if agent.sandbox:
            agent.sandbox.stop()


def run_server(host: str = "127.0.0.1", port: int = 8000) -> None:
    """Start the FastAPI Control Plane Gateway for remote task execution."""
    app = create_control_plane_app()
    uvicorn.run(app, host=host, port=port)


async def _run_remote_async(base_url: str, prompt_text: str) -> int:
    api_token = os.getenv("CLEANKODA_API_TOKEN")
    client = RemoteControlPlaneClient(base_url=base_url, api_token=api_token)
    try:
        submitted = await client.submit_task(prompt=prompt_text)
        task_id = str(submitted["task_id"])
        print(f"▶ Submitted remote task {task_id}", file=sys.stderr)

        async for event in client.stream_task_events(task_id=task_id):
            if event.event_type == AgentEventType.AGENT_THOUGHT:
                print(str(event.data.get("delta", "")), end="", flush=True)
            elif event.event_type == AgentEventType.TOOL_CALL_STARTED:
                print(f"\n⚙ {event.data.get('display', '')}", file=sys.stderr)
            elif event.event_type == AgentEventType.POLICY_DENIED:
                print(f"\n✖ Policy DENY: {event.data.get('reason', '')}", file=sys.stderr)
            elif event.event_type == AgentEventType.ARTIFACT_HARVESTED:
                print(
                    f"\n✓ Harvested artifacts: {event.data.get('files_count', 0)} file(s)",
                    file=sys.stderr,
                )
            elif event.event_type == AgentEventType.TASK_FAILED:
                print(f"\nError: {event.data.get('error', 'Task failed')}", file=sys.stderr)
                return 1
        print()
        return 0
    except Exception as exc:
        print(f"Error communicating with remote Control Plane ({base_url}): {exc}", file=sys.stderr)
        return 1


def run_remote(base_url: str, prompt_text: str) -> int:
    """Submit a prompt to a remote Control Plane Gateway and stream SSE output."""
    return asyncio.run(_run_remote_async(base_url, prompt_text))


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="cleankoda CLI")
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--tui", action="store_true", help="Force TUI mode")
    mode_group.add_argument("--headless", action="store_true", help="Force headless mode")
    mode_group.add_argument(
        "--serve",
        action="store_true",
        help="Start the Control Plane HTTP + Resumable SSE Gateway",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Host interface for --serve")
    parser.add_argument("--port", type=int, default=8000, help="Port for --serve")
    parser.add_argument(
        "--remote",
        help="Connect to a remote Control Plane Gateway URL (e.g., http://localhost:8000)",
    )
    parser.add_argument("prompt_pos", nargs="*", help="Optional prompt (headless or remote mode)")
    parser.add_argument("-p", "--prompt", help="Prompt for headless or remote mode")
    parser.add_argument("-ws", "--workspace", type=Path, help="Set workspace directory")

    args = parser.parse_args(argv)

    if args.serve:
        run_server(host=args.host, port=args.port)
        return

    prompt_parts = args.prompt_pos if args.prompt_pos else []
    pos_prompt = " ".join(prompt_parts).strip() if prompt_parts else None
    prompt = args.prompt or pos_prompt

    piped_input = None
    if not sys.stdin.isatty():
        try:
            piped_input = sys.stdin.read().strip()
        except OSError as err:
            print(f"Warning: Could not read standard input: {err}", file=sys.stderr)

    if prompt and piped_input:
        final_prompt = f"{prompt}\n\n{piped_input}"
    else:
        final_prompt = prompt or piped_input

    if args.remote:
        if not final_prompt:
            print("Error: Remote mode requires a prompt argument or piped standard input.", file=sys.stderr)
            sys.exit(1)
        code = run_remote(args.remote, final_prompt)
        if code != 0:
            sys.exit(code)
        return

    if args.workspace:
        ws_path = args.workspace.expanduser().resolve()
        if not ws_path.exists():
            print(f"Error: Workspace directory '{args.workspace}' does not exist.", file=sys.stderr)
            sys.exit(1)
        set_workspace(ws_path)
    else:
        set_workspace(Path.cwd())

    session_ctx = SessionContext.create(
        workspace=config.workspace,
        app_config=config,
        session_state=get_session_state(),
        system_prompt=SYSTEM_PROMPT,
    )

    sandbox = session_ctx.sandbox
    memory = session_ctx.memory

    agent = Agent(
        memory=memory,
        tools=[
            Glob(sandbox=sandbox),
            ReadFile(sandbox=sandbox),
            WriteFile(sandbox=sandbox),
            Bash(sandbox=sandbox),
            ListDir(sandbox=sandbox),
        ],
        sandbox=sandbox,
        session_state=session_ctx.session_state,
        app_config=session_ctx.app_config,
    )

    if args.headless or final_prompt is not None:
        if not final_prompt:
            print("Error: Headless mode requires a prompt argument or piped standard input.", file=sys.stderr)
            sys.exit(1)
        code = run_headless(agent, final_prompt)
        if isinstance(code, int) and code != 0:
            sys.exit(code)
    else:
        run_tui(agent)


if __name__ == "__main__":
    main()
