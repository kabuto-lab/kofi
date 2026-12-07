"""Chat-compatible provider with bounded cost and sanitized failures."""
import json
import os
import urllib.error
import urllib.request


class ProviderError(Exception):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Provider:
    def __init__(self, url, model, key, *, timeout=65, max_tokens=950, temperature=0.4):
        if not url.startswith("https://"):
            raise ValueError("Model endpoint must use HTTPS")
        self.url, self.model, self.key = url, model, key
        self.timeout, self.max_tokens, self.temperature = timeout, max_tokens, temperature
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
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                result = json.loads(response.read(2_000_000))
            if not isinstance(result, dict):
                raise ValueError("Invalid provider envelope")
            usage = result.get("usage", {})
            if usage is None:
                usage = {}
            if not isinstance(usage, dict):
                raise ValueError("Invalid provider usage")
            self.usage_records.append({"model": result.get("model", self.model),
                "prompt_tokens": usage.get("prompt_tokens"), "completion_tokens": usage.get("completion_tokens"),
                "cost_usd": usage.get("cost")})
            content = result["choices"][0]["message"]["content"]
            if not isinstance(content, str):
                raise ValueError("No response")
            content = content.strip()
            if content.startswith("```"):
                content = content.split("\n", 1)[1].rsplit("```", 1)[0]
            parsed = json.loads(content)
            if not isinstance(parsed, dict) or not isinstance(parsed.get("reply"), str) or not parsed["reply"].strip():
                raise ValueError("Invalid response")
            parsed["reply"].encode("utf-8")
            return parsed
        except (OSError, ValueError, KeyError, TypeError, IndexError):
            raise ProviderError("Model response unavailable") from None
