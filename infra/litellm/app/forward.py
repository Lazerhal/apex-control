"""Passes connections on port 11434 to the socket that leads to Ollama (see README.md)."""
import asyncio
import contextlib
import sys


async def copy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    while data := await reader.read(65536):
        writer.write(data)
        await writer.drain()
    if writer.can_write_eof():
        writer.write_eof()


async def serve(host: str, port: int, socket_path: str) -> asyncio.Server:
    async def handle(reader, writer):
        other = None
        try:
            other_reader, other = await asyncio.open_unix_connection(socket_path)
            async with asyncio.TaskGroup() as both:
                both.create_task(copy(reader, other))
                both.create_task(copy(other_reader, writer))
        except (OSError, ExceptionGroup) as e:
            if other is None:
                print(f"Ollama's socket can't be reached: {type(e).__name__}", file=sys.stderr, flush=True)
        finally:
            for end in (writer, other):
                if end:
                    end.close()
                    with contextlib.suppress(OSError):
                        await end.wait_closed()
    return await asyncio.start_server(handle, host, port)


async def main() -> None:
    async with await serve("0.0.0.0", 11434, "/run/ollama/ollama.sock") as server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
