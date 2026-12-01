"""Clients for DeepSeek's standalone web tools."""

import json
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from .billing import WEB_CALL_NANO
from .model import CONNECTION_ERRORS, ModelError


def request(model, name, payload):
    if not getattr(model, "official", False):
        raise ValueError("Search and Fetch require the official DeepSeek endpoint.")
    req = Request(f"https://api.deepseek.com/v1/tools/{name}", json.dumps(payload).encode("utf-8"),
                  headers={"Content-Type": "application/json"})
    try:
        req.add_unredirected_header("Authorization", "Bearer " + model.key())
        with urlopen(req, timeout=60) as response:
            if response.status != 200:
                raise ValueError(f"DeepSeek {name} returned HTTP {response.status}.")
            reply = json.load(response)
    except HTTPError as exc:
        exc.close()
        message = f"DeepSeek {name} returned HTTP {exc.code}."
        if name == "fetch" and exc.code == 404:
            message += " Use a confirmed URL or search for the source title before trying another link."
        raise ValueError(message) from None
    except ModelError as exc:
        raise ValueError(str(exc)) from None
    except CONNECTION_ERRORS:
        raise ValueError(f"DeepSeek {name} did not return a response.") from None
    except ValueError as exc:
        raise ValueError(f"DeepSeek {name} returned an invalid response.") from exc
    if not isinstance(reply, dict):
        raise ValueError(f"DeepSeek {name} returned an invalid response.")
    return reply


def search(model, query, count=5):
    if not isinstance(query, str) or not query.strip() or len(query) > 128:
        raise ValueError("Use a nonempty search query of at most 128 characters.")
    if type(count) is not int or not 1 <= count <= 50:
        raise ValueError("Search count must be between 1 and 50.")
    results = request(model, "search", {"query": query.strip(), "count": count}).get("results")
    if not isinstance(results, list):
        raise ValueError("Search did not return a results array.")
    blocks = ["\n".join(str(hit.get(field, "")) for field in ("title", "url", "summary"))
              for hit in results if isinstance(hit, dict)]
    return "\n\n".join(blocks) or "(no results)", {"search": WEB_CALL_NANO if results else 0}


def fetch(model, url, limit=12_000):
    if not isinstance(url, str) or not url or len(url) > 8192:
        raise ValueError("Provide an HTTP or HTTPS URL of at most 8192 characters.")
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None:
        raise ValueError("Use a public HTTP or HTTPS URL without credentials.")
    if type(limit) is not int or not 1 <= limit <= 32_000:
        raise ValueError("Fetch limit must be between 1 and 32000 characters.")
    page = request(model, "fetch", {"url": url})
    content = page.get("content")
    if not isinstance(content, str):
        raise ValueError("Fetch did not return page content.")
    if not content:
        return "(empty page)", {"fetch": 0}
    rendered = f"{page.get('title', '')}\n{url}\n\n{content[:limit]}"
    if len(content) > limit:
        rendered += f"\n[Showing {limit} of {len(content)} characters.]"
    return rendered, {"fetch": WEB_CALL_NANO}
