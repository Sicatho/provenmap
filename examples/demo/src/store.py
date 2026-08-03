"""Snippet storage for clipnest (fictional demo code)."""

_SNIPPETS = []


def save_snippet(title, body):
    """Persist a snippet and return its id."""
    snip_id = f"snip-{abs(hash(title)) % 1000}"
    _SNIPPETS.append((snip_id, title, body))
    return snip_id


def search_snippets(query):
    """Rank stored snippets against a query."""
    lowered = query.lower()
    return [s for s in _SNIPPETS if lowered in s[1].lower() or lowered in s[2].lower()]
