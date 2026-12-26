"""Loopback-only TLS termination for the restored Git transport test."""

import asyncio
import ssl
import subprocess
import sys


async def relay(reader, writer):
    while chunk := await reader.read(65536):
        writer.write(chunk)
        await writer.drain()


async def proxy(client, client_writer):
    server, server_writer = await asyncio.open_connection("127.0.0.1", int(sys.argv[1]))
    tasks = [
        asyncio.create_task(relay(client, server_writer)),
        asyncio.create_task(relay(server, client_writer)),
    ]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        client_writer.close()
        server_writer.close()


async def main():
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
            "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1,DNS:rehearsal.example.invalid",
            "-keyout", "key.pem", "-out", "cert.pem",
        ],
        check=True,
        stderr=subprocess.DEVNULL,
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain("cert.pem", "key.pem")
    async with await asyncio.start_server(proxy, "127.0.0.1", 0, ssl=context) as server:
        print(server.sockets[0].getsockname()[1], flush=True)
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
