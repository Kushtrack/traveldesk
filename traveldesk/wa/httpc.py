"""One shared HTTP client for the whole process (keep-alive, one TLS setup). A kept-alive connection the far side
already closed fails the next request before any answer; a read is asked once more on a fresh connection, a write
never is (it may have arrived)."""
import httpx

_client: httpx.AsyncClient | None = None


class _RetryStale(httpx.AsyncHTTPTransport):
    async def handle_async_request(self, request):
        try:
            return await super().handle_async_request(request)
        except (httpx.ReadError, httpx.RemoteProtocolError):
            if request.method not in ("GET", "HEAD", "OPTIONS"):
                raise
            return await super().handle_async_request(request)


def aclient() -> httpx.AsyncClient:
    global _client
    if _client is None or _client.is_closed:
        _client = httpx.AsyncClient(
            timeout=httpx.Timeout(15.0, connect=10.0),
            transport=_RetryStale(limits=httpx.Limits(max_connections=30, max_keepalive_connections=30, keepalive_expiry=20.0)),
        )
    return _client
