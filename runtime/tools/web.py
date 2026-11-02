"""Web search and page retrieval."""

import requests
from bs4 import BeautifulSoup
from ddgs import DDGS

from ..executor import Context, tool


@tool
def web_search(ctx: Context, query: str, max_results: int = 5) -> str:
    """Search the web. Returns the title, link and snippet of each result."""
    hits = DDGS(timeout=ctx.timeout_s).text(query, max_results=max_results)
    return "\n\n".join(f"{hit['title']}\n{hit['href']}\n{hit['body']}" for hit in hits)


@tool
def web_fetch(ctx: Context, url: str) -> str:
    """Fetch a web page and return its text."""
    response = requests.get(url, timeout=ctx.timeout_s)
    response.raise_for_status()
    return BeautifulSoup(response.text, "html.parser").get_text(" ", strip=True)
