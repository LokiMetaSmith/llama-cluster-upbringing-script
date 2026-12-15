#!/bin/bash
set -e
export PATH="/opt/pipecat_venv/bin:$PATH"
export PLAYWRIGHT_BROWSERS_PATH=/opt/pw-browsers

CHROME_BIN=$(find /opt/pw-browsers -name chrome -type f -perm /111 2>/dev/null | head -n 1)
if [ -z "$CHROME_BIN" ]; then
    CHROME_BIN=$(find /opt/pw-browsers -name "chrome-headless-shell" -type f -perm /111 2>/dev/null | head -n 1)
fi

PYTHON_BIN="/opt/pipecat_venv/bin/python"
if [ ! -x "$PYTHON_BIN" ]; then
    PYTHON_BIN=$(command -v python3 || command -v python || true)
fi

if [ -z "$PYTHON_BIN" ]; then
    echo "Starting Chromium directly on port 9222 ($CHROME_BIN)..."
    exec "$CHROME_BIN" \
        --headless \
        --no-sandbox \
        --disable-gpu \
        --disable-dev-shm-usage \
        --remote-debugging-port=9222 \
        --remote-debugging-address=0.0.0.0 \
        --user-data-dir=/tmp/chromium-profile \
        "about:blank"
fi

echo "Found Chrome binary at: $CHROME_BIN"
echo "Starting Chromium on 127.0.0.1:9223 and proxying 0.0.0.0:9222 -> 127.0.0.1:9223..."

"$CHROME_BIN" \
    --headless \
    --no-sandbox \
    --disable-gpu \
    --disable-dev-shm-usage \
    --remote-debugging-port=9223 \
    --remote-debugging-address=127.0.0.1 \
    --user-data-dir=/tmp/chromium-profile \
    "about:blank" &
CHROME_PID=$!
trap 'kill "$CHROME_PID" 2>/dev/null || true' EXIT INT TERM

exec "$PYTHON_BIN" -u - "$CHROME_PID" <<'PYEOF'
import asyncio
import os
import sys

chrome_pid = int(sys.argv[1])

async def pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while True:
            chunk = await reader.read(65536)
            if not chunk:
                break
            writer.write(chunk)
            await writer.drain()
    except Exception:
        pass
    finally:
        try:
            writer.close()
        except Exception:
            pass

async def handle(client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter) -> None:
    try:
        up_reader, up_writer = await asyncio.open_connection("127.0.0.1", 9223)
    except Exception:
        client_writer.close()
        return
    await asyncio.gather(
        pipe(client_reader, up_writer),
        pipe(up_reader, client_writer),
        return_exceptions=True,
    )

async def watch_chrome(server: asyncio.AbstractServer) -> None:
    while True:
        await asyncio.sleep(2)
        try:
            pid, _ = os.waitpid(chrome_pid, os.WNOHANG)
            if pid != 0:
                server.close()
                raise SystemExit(1)
        except ChildProcessError:
            server.close()
            raise SystemExit(1)

async def main() -> None:
    server = await asyncio.start_server(handle, "0.0.0.0", 9222, reuse_address=True)
    asyncio.create_task(watch_chrome(server))
    async with server:
        await server.serve_forever()

asyncio.run(main())
PYEOF
