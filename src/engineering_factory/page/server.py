import traceback
from collections.abc import Callable
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from engineering_factory.config import ConfigError, load_config
from engineering_factory.page.view import build_view, render
from engineering_factory.paths import FactoryPaths
from engineering_factory.sources import SourceError, load_sources
from engineering_factory.store import StateError
from engineering_factory.tick import utc_now

LOOPBACK = "127.0.0.1"
PAGE_PATH = "/"
REQUEST_TIMEOUT_SECONDS = 10
HTML = "text/html; charset=utf-8"
PLAIN_TEXT = "text/plain; charset=utf-8"
SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; img-src 'none'; "
        "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


def allowed_hosts(port: int) -> frozenset[str]:
    return frozenset({f"{LOOPBACK}:{port}", f"localhost:{port}"})


def build_page(paths: FactoryPaths, clock: Callable[[], datetime]) -> tuple[HTTPStatus, str]:
    try:
        specs = load_sources()
        cfg = load_config(paths.machine_toml, specs)
        return HTTPStatus.OK, render(build_view(paths, cfg, specs, clock()), None)
    except ConfigError as error:
        return HTTPStatus.INTERNAL_SERVER_ERROR, render(None, f"config error: {error}")
    except SourceError as error:
        return HTTPStatus.INTERNAL_SERVER_ERROR, render(None, f"source error: {error}")
    except StateError as error:
        return HTTPStatus.INTERNAL_SERVER_ERROR, render(None, f"state unreadable: {error}")
    except Exception as error:
        traceback.print_exc()
        return HTTPStatus.INTERNAL_SERVER_ERROR, render(None, f"unexpected error: {type(error).__name__}")


class PageServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, paths: FactoryPaths, port: int, clock: Callable[[], datetime]) -> None:
        super().__init__((LOOPBACK, port), PageHandler)
        self.paths = paths
        self.clock = clock
        self.allowed_hosts = allowed_hosts(self.server_address[1])


class PageHandler(BaseHTTPRequestHandler):
    # The stdlib types `server` as BaseServer; this handler is only ever built by PageServer.
    server: PageServer  # pyright: ignore[reportIncompatibleVariableOverride]
    server_version = "engineering-factory"
    timeout = REQUEST_TIMEOUT_SECONDS

    def version_string(self) -> str:
        return self.server_version

    def end_headers(self) -> None:
        for name, value in SECURITY_HEADERS.items():
            self.send_header(name, value)
        super().end_headers()

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        method_and_target = " ".join(word.partition("?")[0] for word in self.requestline.split()[:2])
        self.log_message("%s %s", method_and_target, code)

    def do_GET(self) -> None:
        if not self.host_is_allowed():
            self.respond(HTTPStatus.MISDIRECTED_REQUEST, "unknown host\n", PLAIN_TEXT)
        elif self.path.partition("?")[0] != PAGE_PATH:
            self.respond(HTTPStatus.NOT_FOUND, "not found\n", PLAIN_TEXT)
        else:
            status, page = build_page(self.server.paths, self.server.clock)
            self.respond(status, page, HTML)

    def refuse_method(self) -> None:
        if not self.host_is_allowed():
            self.respond(HTTPStatus.MISDIRECTED_REQUEST, "unknown host\n", PLAIN_TEXT)
        else:
            self.respond(HTTPStatus.METHOD_NOT_ALLOWED, "only GET is allowed\n", PLAIN_TEXT, {"Allow": "GET"})

    do_HEAD = do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = refuse_method

    def host_is_allowed(self) -> bool:
        hosts = self.headers.get_all("Host", [])
        return len(hosts) == 1 and hosts[0].lower() in self.server.allowed_hosts

    def respond(self, status: HTTPStatus, body: str, content_type: str, extra: dict[str, str] | None = None) -> None:
        payload = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        for name, value in (extra or {}).items():
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)


def make_server(paths: FactoryPaths, port: int, clock: Callable[[], datetime] = utc_now) -> ThreadingHTTPServer:
    return PageServer(paths, port, clock)
