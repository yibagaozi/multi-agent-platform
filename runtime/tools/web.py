"""Web search and page retrieval."""

import os
import urllib.request
from urllib.parse import urldefrag, urlsplit

import requests
from bs4 import BeautifulSoup
from ddgs import DDGS
from ddgs.exceptions import DDGSException

from ..executor import Context, tool
from .. import config
from ..web_cache import scene_cache


@tool
def web_search(ctx: Context, query: str, max_results: int = 5) -> str:
    """Search the web with a few keywords on one topic. Leave out numbers you expect to find."""
    if not 1 <= max_results <= 10:
        raise ValueError('max_results must be between 1 and 10')
    key = ('search', ' '.join(query.casefold().split()), max_results)
    return scene_cache(config.SANDBOX_ROOT).get(key, 'search',
            lambda: _search(ctx, query, max_results), ctx.timeout_s)


def _search(ctx, query, max_results):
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
def web_fetch(ctx: Context, url: str, start_char: int = 0) -> str:
    """Fetch source text, reusing cached observations. For long pages continue at the indicated start_char."""
    url = urldefrag(url)[0]
    parsed = urlsplit(url)
    if parsed.scheme not in {'http', 'https'} or not parsed.hostname:
        raise ValueError('Expected an http(s) source URL')
    def load():
        response = requests.get(url, timeout=ctx.timeout_s)
        response.raise_for_status()
        soup = BeautifulSoup(response.text, 'html.parser')
        title = soup.title.get_text(' ', strip=True) if soup.title else ''
        text = soup.get_text(' ', strip=True)
        if any(marker in (title + ' ' + text[:1500]).casefold() for marker in
               ('verify you are human', 'checking your browser', 'just a moment...', 'access denied', 'captcha')):
            raise ConnectionError('Source returned an access challenge; its contents are not verified evidence')
        return f'URL: {url}\nTitle: {title}\n{text}'
    observation = scene_cache(config.SANDBOX_ROOT).get(('fetch', url), parsed.hostname.casefold(), load, ctx.timeout_s)
    status, _, body = observation.partition('\n')
    start = max(0, start_char)
    limit = max(500, config.OUTPUT_LIMIT - 300)
    end = start + limit
    return (status + f'\nURL: {url}; characters {start}-{min(end, len(body))} of {len(body)}\n'
            + body[start:end]
            + (f'\n[Continue with start_char={end}; cached source, no new request while TTL is valid.]' if end < len(body) else ''))
