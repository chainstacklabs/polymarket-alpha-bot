"""
LLM client for the production pipeline (OpenRouter).

One client per (event loop, model): the pipeline runs in a worker thread with
its own event loop while the market poller runs on the server's loop, and an
httpx client must not be used or closed from a loop other than its own.
"""

import asyncio
import os
import weakref

import httpx
from loguru import logger

# =============================================================================
# CONFIGURATION
# =============================================================================

# OpenRouter LLM configuration
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"

# Request settings. Reasoning models validating a 32-pair batch can think for
# minutes, so the default is generous; override with LLM_TIMEOUT_SECONDS.
LLM_TIMEOUT = float(os.getenv("LLM_TIMEOUT_SECONDS", "180"))
LLM_MAX_RETRIES = 3

# Rate limits and gateway errors (OpenRouter / provider overloaded) are worth
# retrying with backoff; other HTTP errors are not.
_RETRY_STATUS = (429, 502, 503, 504)


class LLMAuthError(RuntimeError):
    """OpenRouter rejected the credentials (HTTP 401/403).

    Raised so the pipeline aborts loudly instead of silently producing empty
    results when OPENROUTER_API_KEY is missing, invalid, or out of credit.
    """


class LLMEmptyReply(RuntimeError):
    """The model returned no text, after retries where a retry could help."""


# Empty replies with these finish reasons repeat on retry (same prompt, same
# output budget) and each attempt is billed.
_NO_RETRY_FINISH = ("length", "content_filter")


# =============================================================================
# LLM CLIENT
# =============================================================================


class LLMClient:
    """
    Client for OpenRouter API.

    Used for:
    - Entity normalization
    - Semantic extraction
    - Causal classification
    """

    def __init__(
        self,
        model: str,
        api_key: str | None = None,
        timeout: float = LLM_TIMEOUT,
    ):
        self.api_key = api_key or os.getenv("OPENROUTER_API_KEY")
        if not self.api_key:
            raise ValueError("OPENROUTER_API_KEY not set")

        self.model = model
        self.timeout = timeout
        self.base_url = OPENROUTER_BASE_URL

        self._client: httpx.AsyncClient | None = None

    async def _get_client(self) -> httpx.AsyncClient:
        """Get or create async client."""
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=self.timeout,
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Content-Type": "application/json",
                },
            )
        return self._client

    async def complete(
        self,
        messages: list[dict],
        temperature: float = 0.1,
        max_tokens: int | None = None,
    ) -> str:
        """
        Send a chat completion request.

        Args:
            messages: List of message dicts with 'role' and 'content'
            temperature: Sampling temperature (0.0-1.0)
            max_tokens: Maximum tokens in response

        Returns:
            The assistant's response text
        """
        client = await self._get_client()

        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
        }
        if max_tokens:
            payload["max_tokens"] = max_tokens

        for attempt in range(LLM_MAX_RETRIES):
            try:
                response = await client.post(
                    f"{self.base_url}/chat/completions",
                    json=payload,
                )
                response.raise_for_status()
                data = response.json()
                choice = (data.get("choices") or [{}])[0]
                content = (choice.get("message") or {}).get("content")
                finish = choice.get("finish_reason")
                # A provider error mid-reply ends it with finish_reason
                # "error": the text is a fragment, not an answer.
                if content and content.strip() and finish != "error":
                    return content
                # Some models (reasoning ones in particular) can return no
                # text; OpenRouter can also answer 200 with only an error.
                reason = f"finish_reason={finish}"
                if data.get("error"):
                    reason += f", error: {data['error'].get('message', data['error'])}"
                if finish not in _NO_RETRY_FINISH and attempt < LLM_MAX_RETRIES - 1:
                    logger.warning(
                        f"{self.model} returned no text ({reason}); retrying"
                    )
                    await asyncio.sleep(1)
                    continue
                raise LLMEmptyReply(f"LLM {self.model} returned no text ({reason})")

            except httpx.HTTPStatusError as e:
                status_code = e.response.status_code
                if status_code in _RETRY_STATUS and attempt < LLM_MAX_RETRIES - 1:
                    wait_time = 2 ** (attempt + 1)
                    logger.warning(
                        f"{self.model}: HTTP {status_code}, retrying in {wait_time}s"
                    )
                    await asyncio.sleep(wait_time)
                    continue
                if status_code in (401, 403):
                    # Bad/missing/expired key or no credit — fail fast and loud.
                    # Retrying or swallowing this just yields empty results.
                    raise LLMAuthError(
                        f"OpenRouter rejected the request for model '{self.model}' "
                        f"(HTTP {status_code}). Check that OPENROUTER_API_KEY is set "
                        f"to a valid key with available credit."
                    ) from e
                raise

            except httpx.RequestError:
                if attempt < LLM_MAX_RETRIES - 1:
                    await asyncio.sleep(2 ** (attempt + 1))
                    continue
                raise

        raise RuntimeError(f"Failed after {LLM_MAX_RETRIES} attempts")

    async def complete_batch(
        self,
        prompts: list[list[dict]],
        temperature: float = 0.1,
        max_concurrency: int = 5,
    ) -> list[str]:
        """
        Send multiple completion requests with controlled concurrency.

        Args:
            prompts: List of message lists
            temperature: Sampling temperature
            max_concurrency: Max concurrent requests

        Returns:
            List of response texts
        """
        semaphore = asyncio.Semaphore(max_concurrency)

        async def limited_complete(messages: list[dict]) -> str:
            async with semaphore:
                return await self.complete(messages, temperature)

        tasks = [limited_complete(messages) for messages in prompts]
        return await asyncio.gather(*tasks)

    async def close(self) -> None:
        """Close the HTTP client."""
        if self._client:
            await self._client.aclose()
            self._client = None

    async def __aenter__(self) -> "LLMClient":
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        await self.close()


# Clients per event loop, then per model. Weak keys: a finished loop (e.g. a
# pipeline run's asyncio.run) drops its entry without touching other loops.
_llm_clients: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
# Clients created outside a running loop (sync callers, tests).
_no_loop_clients: dict[str, LLMClient] = {}


def _loop_clients() -> dict[str, LLMClient]:
    """The client table for the running event loop (or the no-loop table)."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return _no_loop_clients
    clients = _llm_clients.get(loop)
    if clients is None:
        clients = {}
        _llm_clients[loop] = clients
    return clients


def get_llm_client(model: str) -> LLMClient:
    """
    Get the LLM client for `model` on the running event loop.

    Args:
        model: Model identifier from OpenRouter (see https://openrouter.ai/models)

    Returns:
        LLMClient instance owned by the current event loop
    """
    clients = _loop_clients()
    if model not in clients:
        clients[model] = LLMClient(model=model)
        logger.debug(f"Created LLM client for model: {model}")
    return clients[model]


async def close_all_llm_clients() -> None:
    """Close the running event loop's LLM clients (other loops keep theirs)."""
    clients = _loop_clients()
    for client in list(clients.values()):
        await client.close()
    clients.clear()


# =============================================================================
# UTILITY FUNCTIONS
# =============================================================================


def clear_model_cache() -> None:
    """Clear cached LLM clients (for testing)."""
    global _llm_clients
    _llm_clients = weakref.WeakKeyDictionary()
    _no_loop_clients.clear()
