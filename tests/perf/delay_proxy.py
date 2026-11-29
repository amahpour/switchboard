"""A TCP proxy that adds a fixed delay each way, for the loop-stall spike (#1029).

``tc netem`` is the usual tool, but a sandbox without the qdisc can't use it, so this stands in: each chunk
read from one side is written to the other ``rtt_ms / 2`` later, in order. Threads and ``time.sleep``
rather than asyncio, since the event loop's timers round a sub-millisecond wait up to a whole one
(``selectors.EpollSelector``) and a 1 ms round trip would come out as 2. Run as its own process so its
work never shares the broker's GIL:

    python tests/perf/delay_proxy.py --listen 15432 --target 127.0.0.1:5432 --rtt-ms 1
"""

from __future__ import annotations

import argparse
import queue
import socket
import threading
import time


def _pump(src: socket.socket, dst: socket.socket, delay_s: float) -> None:
    q: queue.Queue[tuple[float, bytes]] = queue.Queue()

    def writer() -> None:
        while True:
            due, data = q.get()
            if not data:
                try:
                    dst.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
                return
            wait = due - time.perf_counter()
            if wait > 0:
                time.sleep(wait)
            try:
                dst.sendall(data)
            except OSError:
                return

    threading.Thread(target=writer, daemon=True).start()
    while True:
        try:
            data = src.recv(65536)
        except OSError:
            data = b""
        q.put((time.perf_counter() + delay_s, data))
        if not data:
            return


def serve(listen_port: int, target: tuple[str, int], rtt_ms: float) -> None:
    delay_s = rtt_ms / 2000.0
    server = socket.create_server(("127.0.0.1", listen_port))
    while True:
        client, _ = server.accept()
        upstream = socket.create_connection(target)
        for s in (client, upstream):
            s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        threading.Thread(target=_pump, args=(client, upstream, delay_s), daemon=True).start()
        threading.Thread(target=_pump, args=(upstream, client, delay_s), daemon=True).start()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--listen", type=int, required=True)
    parser.add_argument("--target", required=True, help="host:port")
    parser.add_argument("--rtt-ms", type=float, required=True)
    args = parser.parse_args()
    host, port = args.target.rsplit(":", 1)
    serve(args.listen, (host, int(port)), args.rtt_ms)


if __name__ == "__main__":
    main()
