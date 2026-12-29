#!/usr/bin/env python3
"""Minimal LAN Port 80 -> localhost:8007 portal bridge for http://swarm.local."""

import asyncio
import os

BIND_IP = os.getenv("SWARM_PORTAL_BIND", "127.0.0.1")
TARGET_PORT = int(os.getenv("SWARM_PORTAL_PORT", "8007"))


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while True:
            data = await reader.read(65536)
            if not data:
                break
            writer.write(data)
            await writer.drain()
    except Exception:
        pass


async def _handle(cr: asyncio.StreamReader, cw: asyncio.StreamWriter) -> None:
    sw = None
    try:
        head = await cr.read(8192)
        if not head:
            return
        head = head.replace(b"GET / HTTP/", b"GET /portal HTTP/", 1).replace(b"HEAD / HTTP/", b"HEAD /portal HTTP/", 1)
        if b"Connection:" not in head and b"\r\n\r\n" in head:
            head = head.replace(b"\r\n\r\n", b"\r\nConnection: close\r\n\r\n", 1)
        sr, sw = await asyncio.open_connection("127.0.0.1", TARGET_PORT)
        sw.write(head)
        await sw.drain()
        t1 = asyncio.create_task(_pipe(cr, sw))
        t2 = asyncio.create_task(_pipe(sr, cw))
        await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
        t1.cancel()
        t2.cancel()
    except Exception:
        pass
    finally:
        cw.close()
        if sw is not None:
            sw.close()


async def main() -> None:
    srv = await asyncio.start_server(_handle, BIND_IP, 80)
    async with srv:
        await srv.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
