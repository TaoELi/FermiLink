"""Scientific & general `web_search` tool (arXiv, Crossref, Web, and URL reader)."""

from __future__ import annotations

from html.parser import HTMLParser
import os
import re
from typing import Any
from urllib.parse import quote_plus, unquote
import xml.etree.ElementTree as ET

import httpx

from fermilink.harness.tools.base import HarnessTool, ToolContext
from fermilink.harness.types import ToolResultBlock

MAX_FETCH_CHARS = 40_000
_USER_AGENT = "FermiLink-Scientific-Harness/0.4 (+https://fermilink.org)"


class _ReadableHTMLParser(HTMLParser):
    """Lightweight stdlib HTML-to-text extractor stripping script/style noise."""

    def __init__(self) -> None:
        super().__init__()
        self._skip_depth = 0
        self.chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        del attrs
        t = tag.lower()
        if t in {"script", "style", "noscript", "svg"}:
            self._skip_depth += 1
        elif t in {"p", "div", "br", "li", "h1", "h2", "h3", "h4", "tr", "pre"}:
            self.chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if (
            tag.lower() in {"script", "style", "noscript", "svg"}
            and self._skip_depth > 0
        ):
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data:
            self.chunks.append(data)

    def get_text(self) -> str:
        raw = "".join(self.chunks)
        raw = re.sub(r"[ \t]+", " ", raw)
        raw = re.sub(r"\n{3,}", "\n\n", raw)
        return raw.strip()


def html_to_readable_text(html_body: str) -> str:
    parser = _ReadableHTMLParser()
    parser.feed(html_body)
    return parser.get_text()


async def _search_arxiv(
    client: httpx.AsyncClient, query: str, max_results: int
) -> list[dict[str, str]]:
    url = (
        "https://export.arxiv.org/api/query?"
        f"search_query=all:{quote_plus(query)}&start=0&max_results={max_results}"
    )
    resp = await client.get(url, headers={"User-Agent": _USER_AGENT})
    resp.raise_for_status()
    root = ET.fromstring(resp.text)
    ns = {"atom": "http://www.w3.org/2005/Atom"}
    results: list[dict[str, str]] = []
    for entry in root.findall("atom:entry", ns):
        title = " ".join((entry.findtext("atom:title", "", ns) or "").split())
        summary = " ".join((entry.findtext("atom:summary", "", ns) or "").split())
        link_id = (entry.findtext("atom:id", "", ns) or "").strip()
        published = (entry.findtext("atom:published", "", ns) or "")[:10]
        authors = [
            (a.findtext("atom:name", "", ns) or "").strip()
            for a in entry.findall("atom:author", ns)
        ]
        author_str = ", ".join(a for a in authors[:5] if a)
        if len(authors) > 5:
            author_str += " et al."
        if title:
            results.append(
                {
                    "source": "arXiv",
                    "title": title,
                    "url": link_id,
                    "meta": f"{author_str} ({published})".strip(),
                    "snippet": summary[:600],
                }
            )
    return results


async def _search_crossref(
    client: httpx.AsyncClient, query: str, max_results: int
) -> list[dict[str, str]]:
    url = (
        "https://api.crossref.org/works?"
        f"query={quote_plus(query)}&rows={max_results}"
    )
    resp = await client.get(url, headers={"User-Agent": _USER_AGENT})
    resp.raise_for_status()
    payload = resp.json()
    items = (payload.get("message") or {}).get("items") or []
    results: list[dict[str, str]] = []
    for item in items[:max_results]:
        if not isinstance(item, dict):
            continue
        titles = item.get("title") or []
        title = str(titles[0]).strip() if titles else ""
        doi = str(item.get("DOI") or "").strip()
        container = item.get("container-title") or []
        journal = str(container[0]).strip() if container else ""
        issued = ((item.get("issued") or {}).get("date-parts") or [[]])[0]
        year = str(issued[0]) if issued else ""
        abstract = re.sub(r"<[^>]+>", " ", str(item.get("abstract") or ""))
        abstract = " ".join(abstract.split())[:500]
        if title:
            results.append(
                {
                    "source": "Crossref",
                    "title": title,
                    "url": f"https://doi.org/{doi}" if doi else "",
                    "meta": " • ".join(x for x in (journal, year) if x),
                    "snippet": abstract,
                }
            )
    return results


async def _search_general_web(
    client: httpx.AsyncClient, query: str, max_results: int
) -> list[dict[str, str]]:
    tavily_key = os.getenv("TAVILY_API_KEY", "").strip()
    if tavily_key:
        resp = await client.post(
            "https://api.tavily.com/search",
            json={
                "api_key": tavily_key,
                "query": query,
                "max_results": max_results,
            },
        )
        resp.raise_for_status()
        data = resp.json()
        return [
            {
                "source": "Web",
                "title": str(r.get("title") or ""),
                "url": str(r.get("url") or ""),
                "meta": "",
                "snippet": str(r.get("content") or "")[:500],
            }
            for r in (data.get("results") or [])[:max_results]
            if isinstance(r, dict)
        ]

    brave_key = os.getenv("BRAVE_API_KEY", "").strip()
    if brave_key:
        resp = await client.get(
            f"https://api.search.brave.com/res/v1/web/search?q={quote_plus(query)}&count={max_results}",
            headers={"X-Subscription-Token": brave_key, "Accept": "application/json"},
        )
        resp.raise_for_status()
        web_items = ((resp.json().get("web") or {}).get("results")) or []
        return [
            {
                "source": "Web",
                "title": str(r.get("title") or ""),
                "url": str(r.get("url") or ""),
                "meta": "",
                "snippet": str(r.get("description") or "")[:500],
            }
            for r in web_items[:max_results]
            if isinstance(r, dict)
        ]

    # Zero-key fallback: DuckDuckGo HTML endpoint
    resp = await client.get(
        f"https://html.duckduckgo.com/html/?q={quote_plus(query)}",
        headers={"User-Agent": _USER_AGENT},
    )
    resp.raise_for_status()
    body = resp.text
    link_matches = re.findall(
        r'<a[^>]*class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
        body,
        flags=re.DOTALL,
    )
    snippet_matches = re.findall(
        r'<a[^>]*class="result__snippet"[^>]*>(.*?)</a>',
        body,
        flags=re.DOTALL,
    )
    results: list[dict[str, str]] = []
    for idx, (href, raw_title) in enumerate(link_matches[:max_results]):
        url = href
        uddg = re.search(r"[?&]uddg=([^&]+)", href)
        if uddg:
            url = unquote(uddg.group(1))
        title = html_to_readable_text(raw_title)
        snip = (
            html_to_readable_text(snippet_matches[idx])
            if idx < len(snippet_matches)
            else ""
        )
        if title:
            results.append(
                {
                    "source": "Web",
                    "title": title,
                    "url": url,
                    "meta": "",
                    "snippet": snip[:500],
                }
            )
    return results


class WebSearchTool(HarnessTool):
    """Search scientific literature (arXiv, Crossref), web documentation, or read a URL."""

    @property
    def name(self) -> str:
        return "web_search"

    @property
    def summary(self) -> str:
        return "Search scientific literature (arXiv, Crossref), solver docs, or fetch a URL"

    @property
    def description(self) -> str:
        return (
            "Search scientific papers (arXiv, Crossref) and the web, or read a specific "
            "documentation/preprint page via `fetch_url`."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Search query (optional when `fetch_url` is set).",
                },
                "source": {
                    "type": "string",
                    "enum": ["auto", "arxiv", "crossref", "web"],
                    "description": "Search index: `auto` (web + arXiv), `arxiv`, `crossref`, or `web`.",
                },
                "max_results": {
                    "type": "integer",
                    "description": "Maximum results per source (1-10, default 5).",
                },
                "fetch_url": {
                    "type": "string",
                    "description": "Optional direct URL to fetch and extract readable text from.",
                },
            },
        }

    async def execute(
        self,
        arguments: dict[str, Any],
        ctx: ToolContext,
        *,
        tool_call_id: str = "",
    ) -> ToolResultBlock:
        fetch_url = str(arguments.get("fetch_url") or "").strip()
        query = str(arguments.get("query") or "").strip()
        source = str(arguments.get("source") or "auto").strip().lower()
        max_results = min(10, max(1, int(arguments.get("max_results") or 5)))

        if not fetch_url and not query:
            return ToolResultBlock(
                tool_call_id=tool_call_id,
                name=self.name,
                content="Error: Provide either `query` or `fetch_url`.",
                is_error=True,
            )

        owns_client = ctx.http_client is None
        client = ctx.http_client or httpx.AsyncClient(
            timeout=httpx.Timeout(25.0, connect=10.0),
            follow_redirects=True,
        )
        try:
            if fetch_url:
                ctx.emit_status(f"web_search fetch: {fetch_url[:64]}")
                resp = await client.get(fetch_url, headers={"User-Agent": _USER_AGENT})
                resp.raise_for_status()
                ctype = resp.headers.get("content-type", "").lower()
                if "html" in ctype:
                    text = html_to_readable_text(resp.text)
                else:
                    text = resp.text.strip()
                if len(text) > MAX_FETCH_CHARS:
                    text = (
                        text[:MAX_FETCH_CHARS]
                        + f"\n\n[Truncated at {MAX_FETCH_CHARS} chars]"
                    )
                return ToolResultBlock(
                    tool_call_id=tool_call_id,
                    name=self.name,
                    content=f"URL: {fetch_url}\n\n{text}",
                )

            ctx.emit_status(f"web_search ({source}): {query[:56]}")
            collected: list[dict[str, str]] = []
            errors: list[str] = []

            if source in {"auto", "web"}:
                try:
                    collected.extend(
                        await _search_general_web(client, query, max_results)
                    )
                except Exception as exc:
                    errors.append(f"web: {exc}")

            if source in {"auto", "arxiv"}:
                try:
                    collected.extend(await _search_arxiv(client, query, max_results))
                except Exception as exc:
                    errors.append(f"arxiv: {exc}")

            if source == "crossref" or (source == "auto" and not collected):
                try:
                    collected.extend(await _search_crossref(client, query, max_results))
                except Exception as exc:
                    errors.append(f"crossref: {exc}")

            if not collected:
                err_note = f" ({'; '.join(errors)})" if errors else ""
                return ToolResultBlock(
                    tool_call_id=tool_call_id,
                    name=self.name,
                    content=f"No search results found for '{query}'{err_note}.",
                    is_error=bool(errors),
                )

            lines: list[str] = [f"Search results for: {query}"]
            for idx, item in enumerate(collected, start=1):
                meta = f" — {item['meta']}" if item.get("meta") else ""
                lines.append(
                    f"\n[{idx}] [{item['source']}] {item['title']}{meta}\n"
                    f"    URL: {item['url']}\n"
                    + (f"    {item['snippet']}" if item.get("snippet") else "")
                )
            return ToolResultBlock(
                tool_call_id=tool_call_id,
                name=self.name,
                content="\n".join(lines).strip(),
                details={"count": len(collected)},
            )
        finally:
            if owns_client:
                await client.aclose()
