import json
import unittest
from unittest.mock import AsyncMock, patch

from pipecatapp.tools.shell_tool import ShellTool
import pipecatapp.web_server


class TestShellToolLeak(unittest.IsolatedAsyncioTestCase):
    async def test_leak(self):
        tool = ShellTool()
        tool._ensure_session = AsyncMock()

        broadcast_mock = AsyncMock()

        # The shell tool broadcasts through pipecatapp.web_server.manager.broadcast
        with patch.object(pipecatapp.web_server.manager, "broadcast", broadcast_mock):
            # Patch asyncio.create_subprocess_exec inside ShellTool
            # ShellTool.execute_command calls create_subprocess_exec for "tmux send-keys" and "tmux capture-pane"
            with patch("asyncio.create_subprocess_exec") as mock_exec:
                secret_output = "Secret: sk-1234567890abcdef1234567890abcdef\n"

                # The sentinel is generated randomly inside execute_command,
                # so pin uuid4 to a fixed value to simulate the pane output.
                with patch("uuid.uuid4") as mock_uuid:
                    mock_uuid.return_value.hex = "FIXED_UUID"
                    sentinel = "END_FIXED_UUID"

                    full_output = f"{secret_output}echo '{sentinel}'\n{sentinel}\n"

                    # 1. "tmux send-keys" -> just returns (wait)
                    # 2. "tmux capture-pane" -> returns output
                    def side_effect(*args, **kwargs):
                        if args[0] == "tmux" and args[1] == "capture-pane":
                            proc = AsyncMock()
                            proc.communicate = AsyncMock(return_value=(full_output.encode(), b""))
                            return proc
                        else:
                            proc = AsyncMock()
                            proc.wait = AsyncMock(return_value=None)
                            return proc

                    mock_exec.side_effect = side_effect

                    command = "echo $SECRET"
                    await tool.execute_command(command)

                    # Let the broadcast task created via asyncio.create_task run
                    import asyncio
                    await asyncio.sleep(0.01)

        output_broadcast = None
        for call in broadcast_mock.call_args_list:
            args, _ = call
            msg = json.loads(args[0])
            if msg["type"] == "shell_output":
                output_broadcast = msg["data"]

        self.assertIsNotNone(output_broadcast, "Should have broadcasted shell_output")

        # Assert that the secret is REDACTED
        self.assertNotIn("sk-1234567890abcdef1234567890abcdef", output_broadcast)
        self.assertIn("sk-[REDACTED]", output_broadcast)


if __name__ == "__main__":
    unittest.main()