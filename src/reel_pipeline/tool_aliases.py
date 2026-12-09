"""Canonical identities for ambiguous tools in the installed stack.

Keep this deliberately small: these are identity hints, not evidence that a
repository exists or supports a reel's claims. Research must still fetch it.
"""

KNOWN_TOOLS = {
    "hermes": "https://github.com/NousResearch/hermes-agent",
    "hermes agent": "https://github.com/NousResearch/hermes-agent",
    "crawl4ai": "https://github.com/unclecode/crawl4ai",
    "khoj": "https://github.com/khoj-ai/khoj",
    "mem0": "https://github.com/mem0ai/mem0",
    "ollama": "https://github.com/ollama/ollama",
    "playwright": "https://github.com/microsoft/playwright",
    "playwright mcp": "https://github.com/microsoft/playwright-mcp",
    "playwright-mcp": "https://github.com/microsoft/playwright-mcp",
    "searxng": "https://github.com/searxng/searxng",
    "yt-dlp": "https://github.com/yt-dlp/yt-dlp",
}


def known_tool_url(name: str) -> str | None:
    return KNOWN_TOOLS.get(" ".join(name.casefold().split()))


def context7_matches_tool(name: str, library_id: str) -> bool:
    """Known repos require both owner and project, rather than a name collision."""
    url = known_tool_url(name)
    if url is None:
        return True
    repo = url.removeprefix("https://github.com/").casefold().split("/")
    parts = library_id.strip("/").casefold().split("/")
    return parts[:2] == repo
