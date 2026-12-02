# Copyright © 2025, 2026 Oracle and/or its affiliates.
#
# This software is under the Apache License 2.0
# (LICENSE-APACHE or http://www.apache.org/licenses/LICENSE-2.0) or Universal Permissive License
# (UPL) 1.0 (LICENSE-UPL or https://oss.oracle.com/licenses/upl), at your option.
#
# MIT License

# Copyright (c) 2024 Anthropic, PBC

# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:

# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.

# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.
#
import logging
import ssl
from typing import Optional
from urllib.parse import parse_qs, parse_qsl, urlparse

import anyio
import httpx2
from mcp.client.auth import (
    AuthorizationCodeResult,
    OAuthClientProvider,
    OAuthFlowError,
    TokenStorage,
)
from mcp.client.auth.utils import issuers_match
from mcp.shared.auth import OAuthClientInformationFull, OAuthClientMetadata, OAuthToken

from wayflowcore.auth.auth import AuthChallengeRequest, AuthChallengeResult, OAuthConfig
from wayflowcore.mcp._session_persistence import AsyncRuntime, MemoryStreamTypeT

logger = logging.getLogger(__name__)


class OAuthCancelledStatus:
    """Marker used when an OAuth flow is cancelled."""


class OAuthCancelledError(OAuthFlowError):
    """Raised when OAuth flow is cancelled."""


class InMemoryTokenStorage(TokenStorage):
    def __init__(self, server_url: str) -> None:
        self._server_url = server_url
        self._storage_oauth_token: dict[str, OAuthToken] = {}
        self._storage_client_info: dict[str, OAuthClientInformationFull] = {}

    def _get_token_cache_key(self) -> str:
        return f"{self._server_url}/tokens"

    def _get_client_info_cache_key(self) -> str:
        return f"{self._server_url}/client_info"

    async def get_tokens(self) -> OAuthToken | None:
        return self._storage_oauth_token.get(self._get_token_cache_key())

    async def set_tokens(self, tokens: OAuthToken) -> None:
        self._storage_oauth_token[self._get_token_cache_key()] = tokens

    async def get_client_info(self) -> OAuthClientInformationFull | None:
        return self._storage_client_info.get(self._get_client_info_cache_key())

    async def set_client_info(self, client_info: OAuthClientInformationFull) -> None:
        self._storage_client_info[self._get_client_info_cache_key()] = client_info


HANDLER_NOT_INIT_MSG = "OAuth flow handler not bound to portal or event not initialized."


class OAuthFlowHandler(OAuthClientProvider):
    """Handles OAuth flow for to enable connection to MCP servers protected by OAuth."""

    def __init__(
        self,
        mcp_url: str,
        oauth_config: "OAuthConfig",
    ) -> None:
        # MCP runtime state
        self._send_chan = None
        self.challenge_sent = False
        self._portal: Optional[AsyncRuntime] = None
        self.callbackresult_submitted_event: Optional[anyio.Event] = None
        self.oauth_flow_completed_event: Optional[anyio.Event] = None
        self.callback_timeout_seconds = oauth_config.callback_timeout_seconds
        self._callback_result: AuthChallengeResult | OAuthCancelledStatus | None = None
        self._transport_id: str | None = None
        self._conversation_id: str | None = None

        # Normalize server base URL
        parsed_url = urlparse(mcp_url)
        server_base_url = f"{parsed_url.scheme}://{parsed_url.netloc}"
        token_storage = InMemoryTokenStorage(server_url=server_base_url)

        # Validate required config
        if not oauth_config.redirect_uri:
            raise ValueError("OAuthConfig.redirect_uri is required for MCP OAuth flows.")

        # Build scopes string for MCP client's OAuthClientMetadata
        scopes_str: str = ""
        if isinstance(oauth_config.scopes, list):
            scopes_str = " ".join(oauth_config.scopes)
        elif oauth_config.scopes is not None:
            scopes_str = str(oauth_config.scopes)

        # Build minimal OAuth client metadata
        client_metadata = OAuthClientMetadata(
            client_name="WayFlow MCP Client",
            redirect_uris=[oauth_config.redirect_uri],
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
            scope=scopes_str or None,
            token_endpoint_auth_method=oauth_config.client.token_endpoint_auth_method,
        )

        # Optional URL-based client id (CIMD)
        client_metadata_url: Optional[str] = None
        if oauth_config.client.type == "client_id_metadata_document":
            client_metadata_url = oauth_config.client.client_id_metadata_url
            if not client_metadata_url:
                raise ValueError(
                    "OAuthClientConfig.type='client_id_metadata_document' requires client_id_metadata_url."
                )

        # Optional seed client_info for pre-registered clients
        client_info: Optional[OAuthClientInformationFull] = None
        if oauth_config.client.type == "pre_registered":
            if not oauth_config.client.client_id:
                raise ValueError("OAuthClientConfig.type='pre_registered' requires client_id.")

            client_info = OAuthClientInformationFull(
                redirect_uris=client_metadata.redirect_uris,
                token_endpoint_auth_method=oauth_config.client.token_endpoint_auth_method,
                grant_types=client_metadata.grant_types,
                response_types=client_metadata.response_types,
                scope=client_metadata.scope,
                client_name=client_metadata.client_name,
                # Client identity
                client_id=oauth_config.client.client_id,
                client_secret=oauth_config.client.client_secret,
            )

        super().__init__(
            server_url=mcp_url,
            client_metadata=client_metadata,
            storage=token_storage,
            redirect_handler=self.redirect_handler,
            callback_handler=self.callback_handler,
            client_metadata_url=client_metadata_url,
        )

        self.context.client_info = client_info
        self._configured_issuer = oauth_config.issuer
        self.context.auth_server_url = self._configured_issuer
        self._initialized = True

    def _select_authorization_server(self, advertised: list[str]) -> str:
        if self._configured_issuer is None:
            return super()._select_authorization_server(advertised)
        for issuer in advertised:
            if issuers_match(issuer, self._configured_issuer):
                return issuer
        raise OAuthFlowError("The MCP server did not advertise the configured OAuth issuer.")

    @property
    def portal(self) -> AsyncRuntime:
        if self._portal is None:
            raise ValueError(HANDLER_NOT_INIT_MSG)
        return self._portal

    def bind_runtime(
        self,
        portal: AsyncRuntime,
        memory_stream: MemoryStreamTypeT,
        transport_id: str,
        conversation_id: str,
    ) -> None:
        """This method is called by the MCP Runtime when creating a new long-lived MCP client session."""
        send_chan, _ = memory_stream
        self._send_chan = send_chan
        self._portal = portal
        self._transport_id = transport_id
        self._conversation_id = conversation_id

        async def _create_event() -> None:
            self.callbackresult_submitted_event = anyio.Event()
            self.oauth_flow_completed_event = anyio.Event()

        # the events need to be created in the same thread
        # -> we instantiate through the portal
        self.portal.call(_create_event)

    def _cancel_oauth_flow(self) -> None:
        self._callback_result = OAuthCancelledStatus()

        async def _set() -> None:
            """Indicates to the callback_handler that the auth flow should be
            continued. The `OAuthCancelledStatus` will indicate that cancellation
            is required."""
            if self.callbackresult_submitted_event is None:
                raise RuntimeError(HANDLER_NOT_INIT_MSG)
            self.callbackresult_submitted_event.set()

        self.portal.call(_set)
        logger.debug(
            "Submitted Empty OAuth callback results for transport id '%s', conversation id '%s'",
            self._transport_id,
            self._conversation_id,
        )

    def _submit_oauth_callbackresult(
        self,
        result: AuthChallengeResult,
        oauth_completion_timeout: float,
    ) -> None:
        self._callback_result = result

        async def _set() -> None:
            """Indicates to the callback_handler that the auth challenge
            has been submitted and that the OAuth flow can be continued."""
            if self.callbackresult_submitted_event is None:
                raise RuntimeError(HANDLER_NOT_INIT_MSG)
            self.callbackresult_submitted_event.set()

        self.portal.call(_set)
        logger.debug(
            "Submitted OAuth callback results for transport id '%s', conversation id '%s'",
            self._transport_id,
            self._conversation_id,
        )

        async def _wait_for_oauth_completion() -> None:
            flow_completed = anyio.Event()

            async def _wait() -> None:
                if self.oauth_flow_completed_event is None:
                    raise RuntimeError(HANDLER_NOT_INIT_MSG)
                await self.oauth_flow_completed_event.wait()
                flow_completed.set()

            async with anyio.create_task_group() as tg:
                tg.start_soon(_wait)
                try:
                    with anyio.fail_after(oauth_completion_timeout):
                        await flow_completed.wait()
                        return
                except TimeoutError as e:
                    raise TimeoutError(
                        f"OAuth flow did not complete after {oauth_completion_timeout} seconds"
                    ) from e
                finally:
                    await anyio.sleep(0.1)
                    tg.cancel_scope.cancel()

            raise RuntimeError("OAuth flow could not be completed")

        self.portal.call(_wait_for_oauth_completion)
        logger.debug(
            "Completed OAuth flow for transport id '%s', conversation id '%s'",
            self._transport_id,
            self._conversation_id,
        )

    async def redirect_handler(self, authorization_url: str) -> None:
        if self._send_chan is None:
            raise ValueError(HANDLER_NOT_INIT_MSG)
        auth_challenge = AuthChallengeRequest(
            resource_uri=self.context.server_url,
            issuer=[self.context.auth_server_url],
            authorization_url=authorization_url,
            _conversation_id=self._conversation_id,
        )
        self.challenge_sent = True
        await self._send_chan.send(auth_challenge)

    async def callback_handler(self) -> AuthorizationCodeResult:
        logger.debug(
            "Calling OAuth callback handler for transport id '%s', conversation id '%s'",
            self._transport_id,
            self._conversation_id,
        )

        result = AuthChallengeResult()
        result_ready = anyio.Event()

        async def callback_runner() -> None:
            if self.callbackresult_submitted_event is None:
                raise RuntimeError("Result event not initialized")

            await self.callbackresult_submitted_event.wait()

            if self._callback_result is None:
                raise ValueError("None callback response")
            elif isinstance(self._callback_result, OAuthCancelledStatus):
                raise OAuthCancelledError()

            cb_res = self._callback_result
            result.code = cb_res.code
            result.state = cb_res.state
            result.error = cb_res.error
            result.iss = cb_res.iss
            result_ready.set()

        async with anyio.create_task_group() as tg:
            tg.start_soon(callback_runner)
            try:
                with anyio.fail_after(self.callback_timeout_seconds):
                    await result_ready.wait()
                    if result.error:
                        raise result.error
                    if not result.code:
                        raise OAuthFlowError("No authorization code received.")
                    return AuthorizationCodeResult(
                        code=result.code, state=result.state, iss=result.iss
                    )
            except TimeoutError as e:
                raise TimeoutError(
                    f"OAuth callback timed out after {self.callback_timeout_seconds} seconds"
                ) from e
            finally:
                await anyio.sleep(0.1)
                tg.cancel_scope.cancel()

        raise RuntimeError("OAuth callback handler could not be completed")

    async def _handle_token_response(self, response: httpx2.Response) -> None:
        # Some OAuth servers return form-encoded token exchanges.
        if response.status_code in (200, 201):
            body = await response.aread()
            if not body.lstrip().startswith(b"{"):
                fields = dict(
                    parse_qsl(body.decode("utf-8", errors="replace"), keep_blank_values=True)
                )
                if "access_token" in fields:
                    response = httpx2.Response(response.status_code, json=fields)
        await super()._handle_token_response(response)

    def signal_completion(self) -> None:
        if self.oauth_flow_completed_event is None:
            raise RuntimeError(HANDLER_NOT_INIT_MSG)
        self.oauth_flow_completed_event.set()


def headless_auth_flow_handler(
    authorization_url: str, verify: ssl.SSLContext | bool = True
) -> tuple[str, str | None]:
    """Helper function to get the auth code and state from an authorization url,
    for auth flows compatible with headless completion (for prototyping only)."""
    with httpx2.Client(verify=verify) as client:
        response = client.get(authorization_url, follow_redirects=False)

    if response.status_code == 302:
        redirect_url = response.headers["location"]
        parsed = urlparse(redirect_url)
        query_params = parse_qs(parsed.query)

        if "error" in query_params:
            error = query_params["error"][0]
            error_desc = query_params.get("error_description", ["Unknown error"])[0]
            raise RuntimeError(f"OAuth authorization failed: {error} - {error_desc}")

        auth_code = query_params["code"][0]
        state = query_params.get("state", [None])[0]
        return auth_code, state
    else:
        raise RuntimeError(f"Authorization failed: {response.status_code}")
