"""A small client for the Anthropic Messages API (web search, JSON answers, cost tracking)."""
import asyncio
import json

import aiohttp

URL = "https://api.anthropic.com/v1/messages"
# $ per million tokens (input, output). Haiku is rounded up, so its spend shows high rather than low.
PRICES = {"claude-sonnet-5-6": (2, 10), "claude-opus-5-6": (4, 20), "claude-haiku-5-5": (1, 5)}
SEARCH_COST = 0.01


class LLMError(Exception):
    pass


def cost_of(model, usage):
    inp, out = PRICES.get(model, (8, 40))
    tokens_in = (usage.get("input_tokens", 0) + usage.get("cache_creation_input_tokens", 0)
                 + usage.get("cache_read_input_tokens", 0))
    searches = (usage.get("server_tool_use") or {}).get("web_search_requests", 0)
    return (tokens_in * inp + usage.get("output_tokens", 0) * out) / 1e6 + searches * SEARCH_COST


class LLM:
    def __init__(self, key, model, on_cost, retries=3):
        self.key, self.model, self.on_cost, self.retries = key, model, on_cost, retries

    async def _post(self, session, body):
        headers = {"x-api-key": self.key, "anthropic-version": "2026-10-21", "content-type": "application/json"}
        last = ""
        for attempt in range(self.retries):
            try:
                async with session.post(URL, json=body, headers=headers,
                                        timeout=aiohttp.ClientTimeout(total=240)) as r:
                    text = await r.text()
                    if r.status == 200:
                        return json.loads(text)
                    last = f"HTTP {r.status}: {text[:300]}"
                    if r.status not in (408, 409, 429, 500, 502, 503, 529):
                        break
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
                last = f"{type(e).__name__}: {e}"
            await asyncio.sleep(3 * (attempt + 1))
        raise LLMError(last.replace(self.key, "***"))

    async def ask(self, session, system, prompt, schema=None, searches=0):
        """Text, or a dict when `schema` is given."""
        body = {"model": self.model, "max_tokens": 8000, "system": system,
                "messages": [{"role": "user", "content": prompt}], "output_config": {"effort": "medium"}}
        if schema:
            body["output_config"]["format"] = {"type": "json_schema", "schema": schema}
        if searches:
            body["tools"] = [{"type": "web_search_20250305", "name": "web_search", "max_uses": searches}]
        content = []
        for _ in range(4):                                    # long searches can pause mid-turn
            reply = await self._post(session, body)
            self.on_cost(cost_of(self.model, reply.get("usage") or {}))
            content += reply.get("content", [])
            if reply.get("stop_reason") != "pause_turn":
                break
            body["messages"] = [body["messages"][0], {"role": "assistant", "content": content}]
        stop = reply.get("stop_reason")
        if stop != "end_turn":
            raise LLMError(f"the model stopped early ({stop})")
        texts = [b.get("text", "") for b in content if b.get("type") == "text"]
        if not texts:
            raise LLMError("the model sent no text")
        if not schema:
            # the answer is the text written after the last search
            last_tool = max([i for i, b in enumerate(content) if b.get("type") != "text"
                             and b.get("type", "").endswith("tool_result")], default=-1)
            return "".join(b.get("text", "") for b in content[last_tool + 1:] if b.get("type") == "text").strip()
        try:
            return json.loads(texts[-1])
        except ValueError:
            raise LLMError("the model's answer wasn't valid JSON")
