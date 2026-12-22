"""Chat-compatible provider with bounded cost and sanitized failures."""
import json
import os
import re
import time
import urllib.error
import urllib.request


class ProviderError(Exception):
    def __init__(self, message, *, kind='unavailable'):
        super().__init__(message)
        self.kind = kind


SHORT_LABEL = 'Ответ'

# what OpenRouter says about the call itself; ids and numbers only, never content.
_CALL_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9 ._:/()-]{0,79}')
_DETAILS = (('cached_tokens', 'prompt_tokens_details'), ('cache_write_tokens', 'prompt_tokens_details'),
            ('reasoning_tokens', 'completion_tokens_details'))


def call_facts(result, usage):
    """provider, id, cached/cache_write/reasoning tokens; a field the answer does not have is absent."""
    facts = {}
    for key in ('provider', 'id'):
        value = result.get(key)
        if isinstance(value, str) and _CALL_ID.fullmatch(value):
            facts[key] = value
    for key, group in _DETAILS:
        details = usage.get(group)
        value = details.get(key) if isinstance(details, dict) else None
        if type(value) is int and value >= 0:
            facts[key] = value
    return facts


def read_body(response, deadline=None):
    """The whole body. With a deadline (repair) slow chunks cannot outlive it: the
    socket timeout alone bounds only one read, not the answer."""
    if deadline is None:
        return response.read(2_000_000)
    body = b''
    while len(body) < 2_000_000:
        if time.monotonic() >= deadline:
            raise TimeoutError('Model response deadline')
        chunk = response.read1(65536)
        if not chunk:
            break
        body += chunk
    return body


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Provider:
    def __init__(self, url, model, key, *, timeout=65, max_tokens=950, temperature=0.4):
        if not url.startswith("https://"):
            raise ValueError("Model endpoint must use HTTPS")
        self.url, self.model, self.key = url, model, key
        self.timeout, self.max_tokens, self.temperature = timeout, max_tokens, temperature
        self.deadline_s = None  # total seconds for one answer; set only for the repair call
        self.usage_records = []
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())

    @classmethod
    def from_env(cls):
        values = [os.getenv(k, "").strip() for k in ("KOFE_LLM_URL", "KOFE_LLM_MODEL", "KOFE_LLM_API_KEY")]
        if not any(values):
            return None
        if not all(values):
            raise ValueError("Incomplete KOFE model configuration")
        return cls(*values)

    def complete(self, messages):
        payload = {"model": self.model, "messages": messages, "max_tokens": self.max_tokens,
                   "temperature": self.temperature, "response_format": {"type": "json_object"}}
        if "openrouter.ai" in self.url:
            payload["provider"] = {"max_price": {"prompt": 10, "completion": 30}}
            if 'nemotron' in self.model:
                payload['reasoning'] = {'effort': 'none'}
        request = urllib.request.Request(self.url, data=json.dumps(payload).encode(),
            headers={"Authorization": "Bearer " + self.key, "Content-Type": "application/json"})
        limit = self.deadline_s
        deadline = time.monotonic() + limit if limit else None
        try:
            with self.opener.open(request, timeout=min(self.timeout, limit) if limit else self.timeout) as response:
                result = json.loads(read_body(response, deadline))
            if not isinstance(result, dict):
                raise ValueError("Invalid provider envelope")
            usage = result.get("usage", {})
            if usage is None:
                usage = {}
            if not isinstance(usage, dict):
                raise ValueError("Invalid provider usage")
            self.usage_records.append({"model": result.get("model", self.model),
                "prompt_tokens": usage.get("prompt_tokens"), "completion_tokens": usage.get("completion_tokens"),
                "cost_usd": usage.get("cost"), **call_facts(result, usage)})
            content = result["choices"][0]["message"]["content"]
            if not isinstance(content, str):
                raise ValueError("No response")
            content = content.strip()
            if content.startswith("```"):
                content = content.split("\n", 1)[1].rsplit("```", 1)[0]
            parsed = json.loads(content)
            if isinstance(parsed, dict) and 'reply' not in parsed and isinstance(parsed.get('customer_reply'), str):
                # short form: no service label; the text for the guest is the answer. The label is code-owned
                # and neutral, so nothing can leak through it.
                parsed['reply'] = SHORT_LABEL
            if not isinstance(parsed, dict) or not isinstance(parsed.get("reply"), str) or not parsed["reply"].strip():
                raise ValueError("Invalid response")
            parsed["reply"].encode("utf-8")
            return parsed
        except json.JSONDecodeError:
            raise ProviderError("Model response unavailable", kind='invalid_json') from None
        except (OSError, ValueError, KeyError, TypeError, IndexError):
            raise ProviderError("Model response unavailable") from None
