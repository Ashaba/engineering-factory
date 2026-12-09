import errno
import http.client
import socket
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from email.message import Message
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from engineering_factory import cli
from engineering_factory.page import server as page_server
from engineering_factory.page.server import allowed_hosts, make_server
from engineering_factory.paths import FactoryPaths

NOW = datetime(2026, 12, 8, 21, 4, tzinfo=UTC)
MACHINE_TOML = """\
persona_path = "{persona}"
time_zone = "America/Chicago"
working_window = {{ days = "mon-fri", start = "06:30", end = "18:00" }}
monthly_usd = 300
sources = {{}}

[page]
port = {port}
"""


@dataclass(frozen=True)
class Reply:
    status: int
    headers: Message
    body: str


@dataclass(frozen=True)
class Running:
    server: ThreadingHTTPServer
    paths: FactoryPaths

    @property
    def port(self) -> int:
        return self.server.server_address[1]


def request(
    running: Running, method: str, path: str, hosts: tuple[str, ...] | None = None, *, default_host: bool = True
) -> Reply:
    sent_hosts = hosts if hosts is not None else ((f"127.0.0.1:{running.port}",) if default_host else ())
    connection = http.client.HTTPConnection("127.0.0.1", running.port, timeout=10)
    try:
        connection.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        for host in sent_hosts:
            connection.putheader("Host", host)
        connection.putheader("Content-Length", "0")
        connection.endheaders()
        response = connection.getresponse()
        return Reply(response.status, response.headers, response.read().decode())
    finally:
        connection.close()


def get(running: Running, path: str, host: str | None = None) -> Reply:
    return request(running, "GET", path, None if host is None else (host,))


def raw_exchange(running: Running, payload: bytes) -> bytes:
    with socket.create_connection(("127.0.0.1", running.port), timeout=10) as connection:
        connection.sendall(payload)
        chunks: list[bytes] = []
        while chunk := connection.recv(4096):
            chunks.append(chunk)
    return b"".join(chunks)


def status_and_headers(raw: bytes) -> tuple[int, dict[str, str]]:
    head, _, _ = raw.partition(b"\r\n\r\n")
    status_line, *header_lines = head.decode().split("\r\n")
    headers = dict(line.split(": ", 1) for line in header_lines)
    return int(status_line.split()[1]), headers


def write_machine(paths: FactoryPaths, tmp_path: Path, port: int = 8765) -> None:
    persona = tmp_path / "persona-root"
    (persona / "persona").mkdir(parents=True, exist_ok=True)
    (persona / "persona" / "beliefs.md").write_text("beliefs")
    (persona / "persona" / "voice.md").write_text("voice")
    paths.machine_toml.write_text(MACHINE_TOML.format(persona=persona, port=port))


@pytest.fixture
def server(tmp_path: Path) -> Iterator[Running]:
    paths = FactoryPaths(tmp_path / "factory")
    paths.ensure()
    write_machine(paths, tmp_path)
    httpd = make_server(paths, 0, lambda: NOW)
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield Running(httpd, paths)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join()


def test_allowed_hosts_name_the_port() -> None:
    assert allowed_hosts(8765) == {"127.0.0.1:8765", "localhost:8765"}


def test_get_root_ok(server: Running) -> None:
    reply = get(server, "/")
    assert reply.status == 200
    assert "Status" in reply.body
    assert 'class="error"' not in reply.body
    assert reply.headers["Content-Type"] == "text/html; charset=utf-8"


def test_query_string_is_ignored(server: Running) -> None:
    assert get(server, "/?x=1").status == 200


def test_localhost_host_ok(server: Running) -> None:
    assert get(server, "/", host=f"localhost:{server.port}").status == 200


def test_host_is_compared_in_lowercase(server: Running) -> None:
    assert get(server, "/", host=f"LocalHost:{server.port}").status == 200


def test_foreign_host_refused(server: Running) -> None:
    reply = get(server, "/", host="evil.example.com")
    assert reply.status == 421
    assert reply.headers["Content-Type"] == "text/plain; charset=utf-8"


def test_host_with_another_port_refused(server: Running) -> None:
    assert get(server, "/", host=f"127.0.0.1:{server.port + 1}").status == 421


def test_host_without_port_refused(server: Running) -> None:
    assert get(server, "/", host="localhost").status == 421


def test_missing_host_refused(server: Running) -> None:
    assert request(server, "GET", "/", default_host=False).status == 421


def test_more_than_one_host_refused(server: Running) -> None:
    both = (f"127.0.0.1:{server.port}", f"localhost:{server.port}")
    assert request(server, "GET", "/", both).status == 421


def test_foreign_host_refused_for_every_path_and_method(server: Running) -> None:
    assert request(server, "POST", "/", ("evil.example.com",)).status == 421
    assert get(server, "/other", host="evil.example.com").status == 421


def test_other_path_404(server: Running) -> None:
    reply = get(server, "/other")
    assert reply.status == 404
    assert reply.headers["Content-Type"] == "text/plain; charset=utf-8"


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"])
def test_other_methods_405(server: Running, method: str) -> None:
    reply = request(server, method, "/")
    assert reply.status == 405
    assert reply.headers["Allow"] == "GET"


@pytest.mark.parametrize(
    ("method", "path", "hosts"),
    [
        ("GET", "/", None),
        ("GET", "/other", None),
        ("POST", "/", None),
        ("GET", "/", ("evil.example.com",)),
    ],
)
def test_security_headers_on_every_response(
    server: Running, method: str, path: str, hosts: tuple[str, ...] | None
) -> None:
    headers = request(server, method, path, hosts).headers
    assert headers["Cache-Control"] == "no-store"
    assert headers["Content-Security-Policy"] == (
        "default-src 'none'; style-src 'unsafe-inline'; img-src 'none'; "
        "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    )
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers["Referrer-Policy"] == "no-referrer"
    assert not any(key.lower().startswith("access-control") for key in headers)


def assert_security_headers(headers: dict[str, str]) -> None:
    assert headers["Cache-Control"] == "no-store"
    assert "default-src 'none'" in headers["Content-Security-Policy"]
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers["Referrer-Policy"] == "no-referrer"


def test_malformed_request_line_gets_400_with_the_security_headers(
    server: Running, capsys: pytest.CaptureFixture[str]
) -> None:
    status, headers = status_and_headers(raw_exchange(server, b"GET /a b HTTP/1.1\r\n\r\n"))
    assert status == 400
    assert_security_headers(headers)
    assert "Traceback" not in capsys.readouterr().err


def test_over_long_request_line_gets_414_with_the_security_headers(
    server: Running, capsys: pytest.CaptureFixture[str]
) -> None:
    status, headers = status_and_headers(raw_exchange(server, b"GET /" + b"a" * 70_000 + b" HTTP/1.1\r\n\r\n"))
    assert status == 414
    assert_security_headers(headers)
    assert "Traceback" not in capsys.readouterr().err


def test_unknown_verb_gets_501_with_the_security_headers(server: Running) -> None:
    reply = request(server, "BREW", "/")
    assert reply.status == 501
    assert_security_headers(dict(reply.headers))


def test_security_headers_on_500(server: Running) -> None:
    server.paths.ledger_file.write_text("{ not json")
    reply = get(server, "/")
    assert reply.status == 500
    assert reply.headers["Cache-Control"] == "no-store"
    assert "default-src 'none'" in reply.headers["Content-Security-Policy"]


def test_server_header_hides_the_python_version(server: Running) -> None:
    assert get(server, "/").headers["Server"] == "engineering-factory"


def test_corrupt_ledger_500_not_empty_list(server: Running) -> None:
    server.paths.ledger_file.write_text("{ not json")
    reply = get(server, "/")
    assert reply.status == 500
    assert "state unreadable" in reply.body
    assert "Under a day" not in reply.body


def test_state_is_read_on_every_request(server: Running) -> None:
    assert get(server, "/").status == 200
    server.paths.ledger_file.write_text("{ not json")
    assert get(server, "/").status == 500
    server.paths.ledger_file.unlink()
    assert get(server, "/").status == 200


def test_config_error_500(server: Running) -> None:
    server.paths.machine_toml.write_text("not = [valid")
    reply = get(server, "/")
    assert reply.status == 500
    assert "config error" in reply.body
    assert "machine.toml" in reply.body


def test_source_error_500(server: Running, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken() -> None:
        raise page_server.SourceError("sources/github: bad pack")

    monkeypatch.setattr(page_server, "load_sources", broken)
    reply = get(server, "/")
    assert reply.status == 500
    assert "source error: sources/github: bad pack" in reply.body


def test_unexpected_error_500_names_only_the_type_and_logs_the_traceback(
    server: Running, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def broken(*_args: object) -> None:
        raise ZeroDivisionError("secret detail")

    monkeypatch.setattr(page_server, "build_view", broken)
    reply = get(server, "/")
    assert reply.status == 500
    assert "unexpected error: ZeroDivisionError" in reply.body
    assert "secret detail" not in reply.body
    assert "Traceback" in capsys.readouterr().err


def test_request_log_is_one_line_without_the_query(server: Running, capsys: pytest.CaptureFixture[str]) -> None:
    get(server, "/?token=abc")
    lines = [line for line in capsys.readouterr().err.splitlines() if "GET" in line]
    assert len(lines) == 1
    assert "GET / 200" in lines[0]
    assert "token" not in lines[0]


def test_binds_loopback_only(server: Running) -> None:
    assert server.server.server_address[0] == "127.0.0.1"


def test_serves_from_daemon_threads(server: Running) -> None:
    assert server.server.daemon_threads is True


def cli_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, port: int) -> FactoryPaths:
    paths = FactoryPaths(tmp_path / "factory")
    paths.ensure()
    write_machine(paths, tmp_path, port)
    monkeypatch.setenv("ENGINEERING_FACTORY_HOME", str(paths.home))
    return paths


def test_cli_serve_config_error_exits_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("ENGINEERING_FACTORY_HOME", str(tmp_path / "factory"))
    assert cli.main(["serve"]) == 1
    assert "machine.toml" in capsys.readouterr().err


def test_cli_serve_port_in_use_exits_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        port = taken.getsockname()[1]
        cli_home(tmp_path, monkeypatch, port)
        assert cli.main(["serve"]) == 1
    assert f"port {port} is in use" in capsys.readouterr().err


def test_cli_serve_other_socket_errors_are_not_hidden(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cli_home(tmp_path, monkeypatch, 8765)

    def refuse(_paths: FactoryPaths, _port: int) -> ThreadingHTTPServer:
        raise PermissionError(errno.EACCES, "denied")

    monkeypatch.setattr(cli, "make_server", refuse)
    with pytest.raises(PermissionError):
        cli.main(["serve"])


def test_cli_serve_ctrl_c_closes_the_server_and_exits_0(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = cli_home(tmp_path, monkeypatch, 8765)
    httpd = make_server(paths, 0)

    def interrupted(poll_interval: float = 0.5) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "make_server", lambda _paths, _port: httpd)
    monkeypatch.setattr(httpd, "serve_forever", interrupted)
    assert cli.main(["serve"]) == 0
    assert httpd.socket.fileno() == -1


def test_cli_serve_uses_the_configured_port(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = cli_home(tmp_path, monkeypatch, 8765)
    ports: list[int] = []

    def record(_paths: FactoryPaths, port: int) -> ThreadingHTTPServer:
        ports.append(port)
        httpd = make_server(paths, 0)
        monkeypatch.setattr(httpd, "serve_forever", lambda poll_interval=0.5: None)
        return httpd

    monkeypatch.setattr(cli, "make_server", record)
    assert cli.main(["serve"]) == 0
    assert ports == [8765]
