"""Web search and page retrieval."""

import os
import urllib.request

import requests
from bs4 import BeautifulSoup
from ddgs import DDGS
from ddgs.exceptions import DDGSException

from ..executor import Context, tool


@tool
def web_search(ctx: Context, query: str, max_results: int = 5) -> str:
    """Search the web with a few keywords on one topic. Leave out numbers you expect to find."""
    # ddgs ignores the system proxy that requests follows, so pass it on explicitly.
    proxy = os.environ.get("DDGS_PROXY") or urllib.request.getproxies().get("https")
    try:
        hits = DDGS(proxy=proxy, timeout=ctx.timeout_s).text(query, max_results=max_results)
    except DDGSException as exc:
        # Every engine answered but found nothing. That is a result, not a network failure.
        if str(exc) == "No results found.":
            return "No results. Try fewer or more general words."
        raise
    return "\n\n".join(f"{hit['title']}\n{hit['href']}\n{hit['body']}" for hit in hits)


@tool
def web_fetch(ctx: Context, url: str) -> str:
    """Fetch a web page and return its text."""
    response = requests.get(url, timeout=ctx.timeout_s)
    response.raise_for_status()
    return BeautifulSoup(response.text, "html.parser").get_text(" ", strip=True)
