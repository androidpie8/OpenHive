"""Web & browser tools: open URLs, search the web, read page text, clipboard."""

from __future__ import annotations

import urllib.parse
import webbrowser

import pyperclip
import requests
from bs4 import BeautifulSoup

from .registry import Tool, props_schema

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}


def _clean_ddg_url(href: str) -> str:
    if not href:
        return ""
    if href.startswith("//"):
        href = "https:" + href
    if "duckduckgo.com/l/" in href or "uddg=" in href:
        parsed = urllib.parse.urlparse(href)
        qs = urllib.parse.parse_qs(parsed.query)
        if "uddg" in qs and qs["uddg"]:
            return qs["uddg"][0]
    return href


def _ddg_search(query: str, max_results: int) -> list[dict]:
    r = requests.post(
        "https://html.duckduckgo.com/html/",
        data={"q": query},
        headers=HEADERS,
        timeout=15,
    )
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")
    results = []
    for block in soup.select(".result"):
        a = block.select_one(".result__a")
        snip = block.select_one(".result__snippet")
        if not a:
            continue
        title = a.get_text(" ", strip=True)
        url = _clean_ddg_url(a.get("href", ""))
        snippet = snip.get_text(" ", strip=True) if snip else ""
        if title and url:
            results.append({"title": title, "url": url, "snippet": snippet[:240]})
        if len(results) >= max_results:
            break
    return results


def _bing_search(query: str, max_results: int) -> list[dict]:
    r = requests.get(
        "https://www.bing.com/search",
        params={"q": query},
        headers=HEADERS,
        timeout=15,
    )
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")
    results = []
    for li in soup.select("li.b_algo"):
        a = li.select_one("h2 a")
        p = li.select_one(".b_caption p")
        if not a:
            continue
        title = a.get_text(" ", strip=True)
        url = a.get("href", "")
        snippet = p.get_text(" ", strip=True) if p else ""
        if title and url:
            results.append({"title": title, "url": url, "snippet": snippet[:240]})
        if len(results) >= max_results:
            break
    return results


def build_web_tools() -> list[Tool]:
    tools = []

    def open_url(url: str) -> str:
        u = url.strip()
        if not u.startswith(("http://", "https://")):
            u = "https://" + u
        webbrowser.open(u)
        return f"Opened '{u}' in your default browser. Use ocr_screen or click_text to interact with the page visually."

    tools.append(Tool(
        name="open_url",
        description="Open a website URL in the user's default web browser.",
        parameters=props_schema({"url": {"type": "string"}}, ["url"]),
        risk="read", category="web", func=open_url,
    ))

    def web_search(query: str, max_results: int = 5) -> str:
        mr = max(1, min(int(max_results), 12))
        results = []
        errs = []
        try:
            results = _ddg_search(query, mr)
        except Exception as e:
            errs.append(f"DuckDuckGo: {e}")
        if not results:
            try:
                results = _bing_search(query, mr)
            except Exception as e:
                errs.append(f"Bing: {e}")
        if not results:
            return f"Web search returned no results. Errors: {'; '.join(errs) or 'none'}"
        lines = [f"Search results for '{query}':"]
        for i, r in enumerate(results, 1):
            lines.append(f"{i}. {r['title']}\n   URL: {r['url']}\n   {r['snippet']}")
        return "\n".join(lines)

    tools.append(Tool(
        name="web_search",
        description="Search the web for current information and return titles, URLs, and snippets.",
        parameters=props_schema({
            "query": {"type": "string"},
            "max_results": {"type": "integer", "default": 5},
        }, ["query"]),
        risk="read", category="web", func=web_search,
    ))

    def fetch_page(url: str, max_chars: int = 6000) -> str:
        u = url.strip()
        if not u.startswith(("http://", "https://")):
            u = "https://" + u
        mc = max(500, min(int(max_chars), 15000))
        try:
            r = requests.get(u, headers=HEADERS, timeout=18)
            r.raise_for_status()
        except Exception as e:
            return f"Error fetching URL {u}: {e}"
        ctype = r.headers.get("Content-Type", "")
        if "application/json" in ctype:
            text = r.text[:mc]
            return f"JSON from {u}:\n{text}"
        soup = BeautifulSoup(r.text, "html.parser")
        for tag in soup(["script", "style", "noscript", "svg", "iframe", "nav", "footer"]):
            tag.decompose()
        title = soup.title.get_text(" ", strip=True) if soup.title else u
        raw = soup.get_text("\n", strip=True)
        lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
        text = "\n".join(lines)
        if len(text) > mc:
            text = text[:mc] + f"\n...[page truncated at {mc} chars of {len(text)}]..."
        return f"Page title: {title}\nURL: {u}\nContent:\n{text}"

    tools.append(Tool(
        name="fetch_page",
        description="Fetch a web page URL and extract its readable text content (no browser needed).",
        parameters=props_schema({
            "url": {"type": "string"},
            "max_chars": {"type": "integer", "default": 6000},
        }, ["url"]),
        risk="read", category="web", func=fetch_page,
    ))

    def get_clipboard() -> str:
        try:
            txt = pyperclip.paste()
            return f"Clipboard contents ({len(txt)} chars):\n{txt[:4000]}"
        except Exception as e:
            return f"Clipboard read error: {e}"

    tools.append(Tool(
        name="get_clipboard",
        description="Read text currently stored in the Windows clipboard.",
        parameters=props_schema({}),
        risk="read", category="web", func=get_clipboard,
    ))

    def set_clipboard(text: str) -> str:
        try:
            pyperclip.copy(text)
            return f"Copied {len(text)} characters to clipboard."
        except Exception as e:
            return f"Clipboard write error: {e}"

    tools.append(Tool(
        name="set_clipboard",
        description="Copy text to the Windows clipboard (useful with ctrl+v hotkey).",
        parameters=props_schema({"text": {"type": "string"}}, ["text"]),
        risk="write", category="web", func=set_clipboard,
    ))

    return tools
