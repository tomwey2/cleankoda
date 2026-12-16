"""End-to-end tests verifying all agent tools cross the policy-gated RPC boundary."""

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from cleankoda.agent import Agent
from cleankoda.commands import CommandContext, registry
from cleankoda.memory import Memory
from cleankoda.sandbox import Sandbox
from cleankoda.shared import AuditDecision, IsolationLevel
from cleankoda.tools import Bash, Glob, ListDir, ReadFile, WriteFile


def test_all_five_tools_execute_over_rpc_boundary_and_audit(tmp_path: Path) -> None:
    sandbox = Sandbox(workspace=tmp_path, default_image_id="host")
    writer = WriteFile(sandbox=sandbox)
    reader = ReadFile(sandbox=sandbox)
    lister = ListDir(sandbox=sandbox)
    globber = Glob(sandbox=sandbox)
    bash = Bash(sandbox=sandbox)

    async def _run() -> None:
        write_out = await writer.execute(path="src/app.py", content="x = 42\n")
        assert "Successfully wrote" in write_out

        read_out = await reader.execute(path="src/app.py")
        assert read_out == "x = 42\n"

        list_out = await lister.execute(path=".")
        assert "[DIR] src" in list_out

        glob_out = await globber.execute(pattern="**/*.py")
        assert "src/app.py" in glob_out

        bash_raw = await bash.execute(command="echo rpc-ok")
        bash_data = json.loads(bash_raw)
        assert bash_data["success"] is True
        assert bash_data["output"] == "rpc-ok"

        summary = sandbox.audit_log.summary()
        assert summary["allow"] == 5
        assert summary["deny"] == 0

    asyncio.run(_run())


def test_policy_denies_before_reaching_sandbox_driver(tmp_path: Path) -> None:
    mock_driver = MagicMock()
    mock_driver.isolation_level = IsolationLevel.HARDENED_DOCKER
    mock_driver.provision = AsyncMock()
    mock_driver.execute_rpc = AsyncMock()

    sandbox = Sandbox(workspace=tmp_path, default_image_id="host", driver=mock_driver)
    reader = ReadFile(sandbox=sandbox)
    writer = WriteFile(sandbox=sandbox)
    bash = Bash(sandbox=sandbox)

    async def _run() -> None:
        env_err = await reader.execute(path=".env")
        assert "Error:" in env_err
        assert "forbidden" in env_err.lower()

        traversal_err = await writer.execute(path="../../escape.txt", content="bad")
        assert "Error:" in traversal_err

        bash_res = json.loads(await bash.execute(command="cat /etc/passwd"))
        assert bash_res["success"] is False
        assert bash_res["exit_code"] == 126

        # Driver must NEVER be provisioned or invoked when PolicyEngine denies!
        mock_driver.provision.assert_not_awaited()
        mock_driver.execute_rpc.assert_not_awaited()

        entries = sandbox.audit_log.list_entries()
        assert len(entries) == 3
        assert all(entry.decision == AuditDecision.DENY for entry in entries)

    asyncio.run(_run())


def test_audit_and_sandbox_inspect_commands(tmp_path: Path) -> None:
    sandbox = Sandbox(workspace=tmp_path, default_image_id="host")
    agent = Agent(
        memory=Memory(system_prompt="Test"),
        tools=[ReadFile(sandbox=sandbox), WriteFile(sandbox=sandbox)],
        sandbox=sandbox,
    )
    ctx = CommandContext(memory=agent.memory, agent=agent)

    async def _run() -> None:
        inspect_res = await registry.dispatch_async("/sandbox inspect", ctx)
        assert inspect_res.output is not None
        assert "Sandbox Isolation Inspection" in inspect_res.output
        assert "process_dev_only" in inspect_res.output
        assert "Leaked Secrets  : none (0)" in inspect_res.output

        # Trigger one DENY as well
        await ReadFile(sandbox=sandbox).execute(path=".env")

        audit_res = await registry.dispatch_async("/audit 10", ctx)
        assert audit_res.output is not None
        assert "Control Plane RPC Audit Log" in audit_res.output
        assert "ALLOW" in audit_res.output
        assert "DENY" in audit_res.output
        assert "sys.inspect" in audit_res.output
        assert "fs.read" in audit_res.output

    asyncio.run(_run())
