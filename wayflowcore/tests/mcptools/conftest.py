# Copyright © 2025, 2026 Oracle and/or its affiliates.
#
# This software is under the Apache License 2.0
# (LICENSE-APACHE or http://www.apache.org/licenses/LICENSE-2.0) or Universal Permissive License
# (UPL) 1.0 (LICENSE-UPL or https://oss.oracle.com/licenses/upl), at your option.

import os
import ssl
import subprocess
import sys
import time
from typing import Optional, Tuple

import pytest
from fastmcp.server.auth.providers.jwt import RSAKeyPair

from wayflowcore.mcp._session_persistence import shutdown_mcp_async_runtime

from ..utils import LogTee, _check_server_is_up, _terminate_process_tree, get_available_port

_START_SERVER_FILE_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "start_mcp_server.py"
)

_START_ALT_SERVER_FILE_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "start_mcp_server_alt.py"
)

from .encryption import (
    create_client_key_and_csr,
    create_root_ca,
    create_server_key_and_csr,
    issue_client_cert,
    issue_server_cert,
)
from .start_mcp_server import BASE_SCOPE_NAME, PROTECTED_SCOPE_NAME


@pytest.fixture(scope="session")
def root_auth_rsakey_pair():
    return RSAKeyPair.generate()


@pytest.fixture(scope="session")
def root_auth_public_key(root_auth_rsakey_pair: RSAKeyPair):
    return root_auth_rsakey_pair.public_key


@pytest.fixture(scope="session")
def base_bearer_auth_token(root_auth_rsakey_pair: RSAKeyPair):
    return root_auth_rsakey_pair.create_token(
        subject="test-user",
        issuer="https://test.example.com",
        audience="https://api.example.com",
        scopes=[BASE_SCOPE_NAME],
    )


@pytest.fixture(scope="session")
def protected_access_bearer_auth_token(root_auth_rsakey_pair: RSAKeyPair):
    return root_auth_rsakey_pair.create_token(
        subject="test-user-protected",
        issuer="https://test.example.com",
        audience="https://api.example.com",
        scopes=[BASE_SCOPE_NAME, PROTECTED_SCOPE_NAME],
    )


@pytest.fixture(scope="session")
def invalid_bearer_token():
    return RSAKeyPair.generate().create_token(
        subject="test-user-protected",
        issuer="https://test.example.com",
        audience="https://api.example.com",
        scopes=[BASE_SCOPE_NAME, PROTECTED_SCOPE_NAME],  # should not work
    )


@pytest.fixture(scope="session")
def bearer_token_with_insufficient_scopes(root_auth_rsakey_pair: RSAKeyPair):
    return root_auth_rsakey_pair.create_token(
        subject="test-user-protected",
        issuer="https://test.example.com",
        audience="https://api.example.com",
        scopes=[],
    )


@pytest.fixture(scope="session")
def expired_bearer_token(root_auth_rsakey_pair: RSAKeyPair):
    return root_auth_rsakey_pair.create_token(
        subject="test-user-protected",
        issuer="https://test.example.com",
        audience="https://api.example.com",
        expires_in_seconds=0,
        scopes=[BASE_SCOPE_NAME, PROTECTED_SCOPE_NAME],  # should not work
    )


@pytest.fixture(scope="session")
def root_ca(session_tmp_path):
    return create_root_ca(common_name="TestRootCA", days=3650, tmpdir=session_tmp_path)


@pytest.fixture(scope="session")
def ca_key(root_ca):
    return root_ca[0]


@pytest.fixture(scope="session")
def ca_cert(root_ca):
    return root_ca[1]


@pytest.fixture(scope="session")
def ca_cert_path(root_ca) -> str:
    return root_ca[2]


@pytest.fixture(scope="session")
def server_key_and_csr(session_tmp_path):
    return create_server_key_and_csr(cn="localhost", tmpdir=session_tmp_path)


@pytest.fixture(scope="session")
def server_key_path(server_key_and_csr):
    return server_key_and_csr[2]


@pytest.fixture(scope="session")
def server_csr(server_key_and_csr):
    return server_key_and_csr[1]


@pytest.fixture(scope="session")
def server_cert_path(ca_key, ca_cert, server_csr, session_tmp_path) -> str:
    return issue_server_cert(ca_key, ca_cert, server_csr, days=365, tmpdir=session_tmp_path)[1]


@pytest.fixture(scope="session")
def client_key_and_csr(session_tmp_path):
    return create_client_key_and_csr(cn="mtls-client", tmpdir=session_tmp_path)


@pytest.fixture(scope="session")
def client_key_path(client_key_and_csr):
    return client_key_and_csr[2]


@pytest.fixture(scope="session")
def client_csr(client_key_and_csr):
    return client_key_and_csr[1]


@pytest.fixture(scope="session")
def client_cert_path(ca_key, ca_cert, client_csr, session_tmp_path) -> str:
    return issue_client_cert(ca_key, ca_cert, client_csr, days=365, tmpdir=session_tmp_path)[1]


def _start_mcp_server(
    host: str,
    port: int,
    mode: str,
    start_server_file_path: str = _START_SERVER_FILE_PATH,
    server_key_path: Optional[str] = None,
    server_cert_path: Optional[str] = None,
    ca_cert_path: Optional[str] = None,
    ssl_cert_reqs: int = 0,  # ssl.CERT_NONE
    root_auth_public_key: str = "",
    auth_type: Optional[str] = None,
    oauth_callback_port: Optional[str] = None,
    client_key_path: Optional[str] = None,
    client_cert_path: Optional[str] = None,
    ready_timeout_s: float = 10.0,
    extra_args: tuple[str, ...] = (),
) -> Tuple[subprocess.Popen, str, LogTee]:
    process_args = [
        sys.executable,
        "-u",  # unbuffered output
        start_server_file_path,
        "--host",
        host,
        "--port",
        str(port),
        "--mode",
        mode,
        "--ssl_cert_reqs",
        str(ssl_cert_reqs),
    ]

    # The primary test server supports `--server_id`. The alt server does not.
    if os.path.basename(start_server_file_path) == os.path.basename(_START_SERVER_FILE_PATH):
        process_args.extend(["--server_id", str(port)])
    if server_key_path and server_cert_path and ca_cert_path:  # using https
        process_args.extend(
            [
                "--ssl_keyfile",
                server_key_path,
                "--ssl_certfile",
                server_cert_path,
                "--ssl_ca_certs",
                ca_cert_path,
            ]
        )
        url = f"https://{host}:{port}"
    else:
        url = f"http://{host}:{port}"

    if root_auth_public_key:
        process_args.extend(
            [
                "--auth_public_key",
                root_auth_public_key,
            ]
        )
    if auth_type:
        process_args.extend(
            [
                "--auth_type",
                auth_type,
            ]
        )
    if oauth_callback_port:
        process_args.extend(
            [
                "--oauth_callback_port",
                str(oauth_callback_port),
            ]
        )

    process_args.extend(extra_args)

    env = os.environ.copy()
    env.setdefault("PYTHONUNBUFFERED", "1")

    # Start process with pipes and its own process group so we can kill children
    process = subprocess.Popen(
        process_args,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,  # line-buffered
        env=env,
        start_new_session=True,
    )

    # Tee logs to CI and keep a ring buffer
    if process.stdout is None:
        raise RuntimeError("Failed to capture server stdout")
    tee = LogTee(process.stdout, prefix="[uvicorn] ")
    tee.start()

    try:
        # Poll for readiness or early exit
        start = time.time()
        while time.time() - start < ready_timeout_s:
            rc = process.poll()
            if rc is not None:
                raise RuntimeError(f"Uvicorn exited early with code {rc}.\nLogs:\n{tee.dump()}")

            if _check_server_is_up(
                url, client_key_path, client_cert_path, ca_cert_path, timeout_s=0.5
            ):
                print("Server is up.", flush=True)
                return process, url, tee
            time.sleep(0.2)

        # Timed out
        raise RuntimeError(
            f"Uvicorn server did not start in time ({ready_timeout_s}s).\nLogs so far:\n{tee.dump()}"
        )

    except Exception as e:
        _terminate_process_tree(process, timeout=5.0)
        raise e


def register_mcp_server_fixture(
    name: str,
    url_suffix: str,
    start_kwargs: dict,
    deps: tuple[str, ...] = (),
    host: str = "localhost",
    port: Optional[int] = None,
    start_server_file_path: str = _START_SERVER_FILE_PATH,
):
    def _fixture(request):
        resolved = {name: request.getfixturevalue(name) for name in deps}

        kwargs = {
            **start_kwargs,
            **resolved,
            "host": host,
            "port": port or get_available_port(request.getfixturevalue("session_tmp_path")),
        }

        process, url, tee = _start_mcp_server(
            **kwargs,
            start_server_file_path=start_server_file_path,
        )
        try:
            yield f"{url}/{url_suffix.strip('/')}"
        finally:
            shutdown_mcp_async_runtime()
            # ^ The MCP sessions are closed before the servers are
            # stopped to avoid sse_reader issues (solves the error:
            # `peer closed connection without sending complete message body
            # (incomplete chunked read)`)
            _terminate_process_tree(process, timeout=5.0)
            tee.stop()  # this needs to be stopped after the
            # MCP server so that the stdout is closed.

    return pytest.fixture(scope="session", name=name)(_fixture)


_MCP_SERVER_FIXTURE_DEPS = (
    "server_key_path",
    "server_cert_path",
    "ca_cert_path",
    "client_key_path",
    "client_cert_path",
    "root_auth_public_key",
)


@pytest.fixture(scope="session")
def oauth_callback_port(session_tmp_path):
    return get_available_port(session_tmp_path)


sse_mcp_server_http = register_mcp_server_fixture(
    name="sse_mcp_server_http",
    url_suffix="sse",
    start_kwargs=dict(mode="sse", ssl_cert_reqs=0),
    deps=(),
)

streamablehttp_mcp_server_http = register_mcp_server_fixture(
    name="streamablehttp_mcp_server_http",
    url_suffix="mcp",
    start_kwargs=dict(mode="streamable-http", ssl_cert_reqs=int(ssl.CERT_NONE)),
    deps=(),
)

sse_mcp_server_https = register_mcp_server_fixture(
    name="sse_mcp_server_https",
    url_suffix="sse",
    start_kwargs=dict(mode="sse", ssl_cert_reqs=int(ssl.CERT_NONE)),
    deps=_MCP_SERVER_FIXTURE_DEPS,
)

streamablehttp_mcp_server_https = register_mcp_server_fixture(
    name="streamablehttp_mcp_server_https",
    url_suffix="mcp",
    start_kwargs=dict(mode="streamable-http", ssl_cert_reqs=int(ssl.CERT_NONE)),
    deps=_MCP_SERVER_FIXTURE_DEPS,
)

sse_mcp_server_mtls = register_mcp_server_fixture(
    name="sse_mcp_server_mtls",
    url_suffix="sse",
    start_kwargs=dict(mode="sse", ssl_cert_reqs=int(ssl.CERT_REQUIRED)),
    deps=_MCP_SERVER_FIXTURE_DEPS,
)

sse_mcp_server_mtls_bearer_auth = register_mcp_server_fixture(
    name="sse_mcp_server_mtls_bearer_auth",
    url_suffix="sse",
    start_kwargs=dict(
        mode="sse",
        ssl_cert_reqs=int(ssl.CERT_REQUIRED),
        auth_type="jwt",
    ),
    deps=_MCP_SERVER_FIXTURE_DEPS,
)


sse_mcp_server_mtls_oauth = register_mcp_server_fixture(
    name="sse_mcp_server_mtls_oauth",
    url_suffix="sse",
    start_kwargs=dict(
        mode="sse",
        ssl_cert_reqs=int(ssl.CERT_REQUIRED),
        auth_type="oauth",
    ),
    deps=(*_MCP_SERVER_FIXTURE_DEPS, "oauth_callback_port"),
)


sse_mcp_server_oauth = register_mcp_server_fixture(
    name="sse_mcp_server_oauth",
    url_suffix="sse",
    start_kwargs=dict(
        mode="sse",
        ssl_cert_reqs=int(ssl.CERT_NONE),
        auth_type="oauth",
    ),
    deps=("oauth_callback_port",),
)

streamablehttp_mcp_server_oauth = register_mcp_server_fixture(
    name="streamablehttp_mcp_server_oauth",
    url_suffix="mcp",
    start_kwargs=dict(mode="streamable-http", ssl_cert_reqs=int(ssl.CERT_NONE), auth_type="oauth"),
    deps=("oauth_callback_port",),
)


streamablehttp_mcp_server_mtls = register_mcp_server_fixture(
    name="streamablehttp_mcp_server_mtls",
    url_suffix="mcp",
    start_kwargs=dict(mode="streamable-http", ssl_cert_reqs=int(ssl.CERT_REQUIRED)),
    deps=_MCP_SERVER_FIXTURE_DEPS,
)


alt_sse_mcp_server_http = register_mcp_server_fixture(
    name="alt_sse_mcp_server_http",
    url_suffix="sse",
    start_kwargs=dict(mode="sse", ssl_cert_reqs=0),
    deps=(),
    start_server_file_path=_START_ALT_SERVER_FILE_PATH,
)
