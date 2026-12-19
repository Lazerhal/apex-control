"""Passes connections from this PC on to Hermes. A container that has a port on this PC can also reach
the internet; this one can, so that Hermes itself can't."""
import asyncio


async def pump(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
        writer.write_eof()
    except OSError:
        writer.close()


async def visit(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        hermes_reader, hermes_writer = await asyncio.open_connection("hermes", 8642)
    except OSError:
        writer.close()
        return
    try:
        await asyncio.gather(pump(reader, hermes_writer), pump(hermes_reader, writer))
    finally:
        hermes_writer.close()
        writer.close()


async def main() -> None:
    async with await asyncio.start_server(visit, "0.0.0.0", 8642) as server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
