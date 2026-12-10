import httpx


def validate_panel_base_url(value: str) -> str:
    """Validate the stored URL without changing the configured base path."""
    try:
        url = httpx.URL(value)
    except httpx.InvalidURL:
        raise ValueError("Invalid panel base URL") from None
    if url.scheme not in {"http", "https"} or not url.host:
        raise ValueError("A panel base URL must include an HTTP(S) scheme and host")
    if url.port is not None and not 1 <= url.port <= 65535:
        raise ValueError("Invalid panel port")
    if url.userinfo or url.query or url.fragment:
        raise ValueError("A panel base URL must not include credentials, a query, or a fragment")
    return value
