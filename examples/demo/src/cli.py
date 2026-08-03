"""clipnest console entry point (fictional demo code)."""

from store import save_snippet, search_snippets


def main(argv):
    if argv and argv[0] == "add":
        return save_snippet(argv[1], argv[2])
    if argv and argv[0] == "find":
        return search_snippets(argv[1])
    return None
