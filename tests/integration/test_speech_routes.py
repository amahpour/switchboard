"""What Talk loads from the broker (DESIGN.md §65, #1259): the worker with the one CSP that may compile
WebAssembly, the engine, and the model the broker downloads. ``httpx.MockTransport`` stands in for
huggingface.co, so nothing leaves the machine."""

from __future__ import annotations

import hashlib
import tarfile
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from conftest import InProcBroker

from switchboard import backup
from switchboard.broker.auth import SPEECH_CSP, app_csp, csp
from switchboard.broker.speech import ENGINE, MODEL, UNREACHABLE, ModelFile, SpeechFiles

BODY = b"the model's bytes" * 100
FILES = {"onnx/tiny.onnx": ModelFile(len(BODY), hashlib.sha256(BODY).hexdigest())}
FILE = f"/speech/{MODEL}/onnx/tiny.onnx"


@pytest.fixture
def asked(broker: InProcBroker) -> Iterator[list[httpx.Request]]:
    """The broker with one small file for a model; the list is what it asked huggingface.co for."""
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=BODY)

    broker.state.speech = SpeechFiles(broker.paths.speech_dir, FILES, httpx.MockTransport(answer))
    yield seen


def test_only_the_workers_response_may_compile_webassembly(broker: InProcBroker, web: httpx.Client) -> None:
    """The maintainer's one exception (#1259) is on the worker's script and nowhere else: the page, the same
    script under /static, talk.js and a miss keep the policy they had. Fails if ``'wasm-unsafe-eval'`` is
    added to the page's policy, or anything besides it to the worker's."""
    worker = web.get("/speech/worker.js")
    assert worker.status_code == 200 and worker.headers["content-type"].startswith("text/javascript")
    assert (
        worker.headers["content-security-policy"]
        == SPEECH_CSP
        == (
            "default-src 'none'; script-src 'self' 'wasm-unsafe-eval'; connect-src 'self'; "
            "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
        )
    )
    assert worker.headers["cache-control"] == "no-cache"
    assert web.get("/").headers["content-security-policy"] == app_csp(broker.state.web_origin)
    assert "wasm" not in app_csp(broker.state.web_origin)
    for path in (
        "/static/speech-worker.js",
        "/static/talk.js",
        "/static/vendor/speech/transformers.min.js",
        f"/speech/{ENGINE}",
        "/speech/worker.js/",
        "/speech/talk.js",
    ):
        assert web.get(path).headers["content-security-policy"] == csp(broker.state.web_origin), path


def test_a_stranger_gets_none_of_it_and_makes_the_broker_fetch_nothing(
    broker: InProcBroker, web: httpx.Client, asked: list[httpx.Request]
) -> None:
    """44 MB for each request is for people who are signed in. Fails if a request without a session is served,
    or starts the download."""
    for path in ("/speech/worker.js", f"/speech/{ENGINE}", FILE):
        assert httpx.get(broker.base + path).status_code == 401, path
    assert asked == [] and not broker.paths.speech_dir.exists()
    assert web.get(FILE).status_code == 200


def test_the_engine_travels_compressed_and_a_browser_may_keep_it(web: httpx.Client) -> None:
    """The file in the package is gzip; the browser gets WebAssembly. Fails if the header is lost, which would
    hand the engine the compressed bytes, or the type is one a browser won't compile."""
    r = web.get(f"/speech/{ENGINE}")
    assert r.status_code == 200 and r.content[:4] == b"\0asm"
    assert r.headers["content-type"] == "application/wasm" and r.headers["content-encoding"] == "gzip"
    assert int(r.headers["content-length"]) < 4_000_000 < 13_000_000 < len(r.content)
    assert r.headers["cache-control"] == "private, max-age=31536000, immutable"
    assert (
        hashlib.sha256(r.content).hexdigest().startswith(ENGINE.removeprefix("engine-").removesuffix(".wasm"))
    )


def test_the_model_is_fetched_once_with_nothing_of_the_persons(
    broker: InProcBroker, web: httpx.Client, asked: list[httpx.Request]
) -> None:
    """The first person's request downloads the file, the next is served from the home, and what goes out
    names no person, room or address of this broker. Fails if a cookie or a header of the request is passed
    on, or every person downloads it again."""
    for _ in range(2):
        r = web.get(FILE)
        assert r.status_code == 200 and r.content == BODY
        assert r.headers["cache-control"] == "private, max-age=31536000, immutable"
        assert r.headers["content-type"] == "application/octet-stream"
    (request,) = asked
    assert request.url.host == "huggingface.co" and request.url.scheme == "https" and not request.url.query
    assert request.method == "GET" and "cookie" not in request.headers and "referer" not in request.headers
    assert str(broker.port) not in str(request.headers) + str(request.url)
    for path in (
        f"/speech/{MODEL}/config.json",
        "/speech/other/onnx/tiny.onnx",
        "/speech/",
        f"/speech/{MODEL}/",
    ):
        assert web.get(path).status_code == 404, path
    assert len(asked) == 1


def test_a_server_with_no_way_out_says_so(broker: InProcBroker, web: httpx.Client) -> None:
    """The page shows this message as it is. Fails if the download's failure is a 500, or a bare code."""

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route")

    broker.state.speech = SpeechFiles(broker.paths.speech_dir, FILES, httpx.MockTransport(refuse))
    r = web.get(FILE)
    assert r.status_code == 503 and r.json() == {"error": "speech_model", "message": UNREACHABLE}


@pytest.mark.sqlite_only("a backup archives SQLite's file (§57); a Postgres store refuses one")
def test_a_backup_leaves_the_model_out(
    broker: InProcBroker, web: httpx.Client, asked: list[httpx.Request], tmp_path: Path
) -> None:
    """It is the same for everyone and comes back by itself, so an archive isn't 44 MB bigger for it (§57).
    Fails if ``speech/`` is archived."""
    assert web.get(FILE).status_code == 200
    archive = backup.create(broker.paths, tmp_path / "home.tar.gz")
    with tarfile.open(archive) as tar:
        names = tar.getnames()
    assert names and not [n for n in names if "speech" in n or "onnx" in n]
