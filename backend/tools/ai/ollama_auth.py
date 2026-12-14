"""Auth headers for Ollama-protocol endpoints.

Shared by the runtime chat builder (``tools.aiServiceTools``), the embeddings
builder (``tools.embeddingTools``) and the model listing adapter
(``tools.ai.provider_model_clients``) so the three paths cannot drift apart.
"""

from __future__ import annotations

import base64
from urllib.parse import urlparse

from core.export_constants import PLACEHOLDER_API_KEY
from utils.secret_utils import is_masked_key


def _usable_api_key(api_key: str | None) -> str | None:
    """Return the key to send, or ``None`` when it does not hold a real secret.

    Empty and whitespace-only values, the import placeholder and masked
    values mean "no key": sending them would either make httpx reject the
    header (``Bearer ``) or hand the server a bogus token.
    """
    key = (api_key or "").strip()
    if not key or key == PLACEHOLDER_API_KEY or is_masked_key(key):
        return None
    return key


def build_ollama_auth_headers(api_key: str | None, endpoint: str | None) -> dict[str, str]:
    """Build auth headers for an Ollama-protocol endpoint.

    Self-hosted Ollama instances are commonly placed behind a reverse
    proxy. Two authentication patterns are supported:

    * ``Authorization: Bearer <api_key>`` when a real API key is provided.
    * ``Authorization: Basic <base64(user:pass)>`` when the endpoint URL
      embeds basic-auth credentials. Basic auth takes precedence.

    Returns an empty dict for servers without auth.
    """
    headers: dict[str, str] = {}
    key = _usable_api_key(api_key)
    if key:
        headers["Authorization"] = f"Bearer {key}"
    if endpoint:
        parsed = urlparse(endpoint)
        if parsed.username and parsed.password:
            credentials = f"{parsed.username}:{parsed.password}"
            encoded = base64.b64encode(credentials.encode()).decode()
            headers["Authorization"] = f"Basic {encoded}"
    return headers
