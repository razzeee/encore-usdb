"""The Encore song-source protocol over newline-delimited JSON-RPC."""

import json
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPException
from time import monotonic
from urllib.error import URLError
from urllib.request import Request


class SourceError(Exception):
    pass


def request(url, data=None):
    return Request(url, data=data, headers={"User-Agent": "Encore-Song-Sources/0.1"})


def copy_stream(source, destination, check_cancelled, report):
    transferred = 0
    last_report = monotonic()
    with destination.open("wb") as target:
        while chunk := source.read(256 * 1024):
            check_cancelled()
            target.write(chunk)
            transferred += len(chunk)
            now = monotonic()
            if now - last_report >= 1:
                report(transferred)
                last_report = now


def serve(source):
    output_lock = threading.Lock()
    requests_lock = threading.Lock()
    active = {}

    def send(**message):
        with output_lock:
            print(
                json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False),
                flush=True,
            )

    def notify(method, params):
        send(method=method, params=params)

    def run(method, request_id, params, cancelled):
        def check_cancelled():
            if cancelled.is_set():
                raise SourceError("Request cancelled.")

        def progress(step, label, overall):
            check_cancelled()
            notify(
                "download/progress",
                {
                    "requestId": request_id,
                    "step": {"id": step, "name": label},
                    "overall": overall,
                },
            )

        try:
            check_cancelled()
            if method == "search":
                result = source.search(params, check_cancelled)
            else:
                result = source.download(params, check_cancelled, progress)
            check_cancelled()
            send(id=request_id, result=result)
        except SourceError as error:
            send(id=request_id, error={"code": -32000, "message": str(error)})
        except (HTTPException, URLError, TimeoutError):
            send(
                id=request_id,
                error={"code": -32000, "message": "Could not reach the song source."},
            )
        except OSError:
            send(
                id=request_id,
                error={
                    "code": -32000,
                    "message": "Could not read or write a song file.",
                },
            )
        except (ValueError, KeyError, TypeError):
            send(
                id=request_id,
                error={
                    "code": -32602,
                    "message": "Invalid request or source response.",
                },
            )
        finally:
            with requests_lock:
                active.pop(request_id, None)

    with ThreadPoolExecutor(max_workers=6) as workers:
        for line in sys.stdin:
            message = json.loads(line)
            method = message.get("method")
            request_id = message.get("id")
            params = message.get("params") or {}
            if method == "$/cancel":
                with requests_lock:
                    if cancelled := active.get(params.get("id")):
                        cancelled.set()
                continue
            if request_id is None:
                continue
            if method in ("search", "download"):
                cancelled = threading.Event()
                with requests_lock:
                    active[request_id] = cancelled
                workers.submit(run, method, request_id, params, cancelled)
            elif method in ("initialize", "options/apply"):
                if method == "initialize" and params.get("api") != 1:
                    send(
                        id=request_id,
                        error={"code": -32602, "message": "Unsupported plugin API."},
                    )
                    continue
                if method == "initialize":
                    source.tools = params.get("tools") or {}
                readiness = source.configure(params.get("options") or {})
                if method == "initialize":
                    send(id=request_id, result={"api": 1, "readiness": readiness})
                else:
                    notify("readiness/changed", readiness)
                    send(id=request_id, result={})
            elif method == "shutdown":
                send(id=request_id, result={})
                break
            else:
                send(
                    id=request_id,
                    error={"code": -32601, "message": "Method not found."},
                )
        with requests_lock:
            for cancelled in active.values():
                cancelled.set()
