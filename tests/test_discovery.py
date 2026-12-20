"""Checks which results are already in Mealie, and that YouTube searches are kept.

    python3 tests/test_discovery.py

Runs without Home Assistant or aiohttp: both are stood in for.
"""

from __future__ import annotations

import asyncio
import sys
import types
from pathlib import Path

aiohttp = types.ModuleType("aiohttp")
aiohttp.ClientError = type("ClientError", (Exception,), {})
aiohttp.ClientResponse = object
aiohttp.ClientSession = object
sys.modules["aiohttp"] = aiohttp
for name in ("homeassistant", "homeassistant.core", "homeassistant.config_entries"):
    sys.modules.setdefault(name, types.ModuleType(name))
sys.modules["homeassistant.core"].HomeAssistant = object
sys.modules["homeassistant.config_entries"].ConfigEntry = object

_COMPONENT = Path(__file__).resolve().parent.parent / "custom_components" / "mealie_discover"
_package = types.ModuleType("mealie_discover")
_package.__path__ = [str(_COMPONENT)]
sys.modules["mealie_discover"] = _package

from mealie_discover import discovery  # noqa: E402
from mealie_discover.discovery import RecipeDiscovery, url_key  # noqa: E402

FAILURES: list[str] = []


def check(label: str, actual, expected) -> None:
    if actual == expected:
        print(f"  ok  {label}")
    else:
        print(f"FAIL  {label}\n      expected {expected!r}\n      got      {actual!r}")
        FAILURES.append(label)


CONFIG = {
    "mealie_url": "http://mealie:9000",
    "mealie_token": "secret-token",
    "searxng_url": "http://searxng:8080",
    "youtube_key": "AIza-secret",
}

MEALIE_PAGES = {
    1: {"items": [
        {"slug": "musaka", "orgURL": "https://www.supichka.com/recipe/musaka/?utm_source=x"},
        {"slug": "no-source", "orgURL": None},
    ], "total_pages": 2},
    2: {"items": [{"slug": "banitsa-video", "orgURL": "https://youtu.be/abc123XYZ"}], "total_pages": 2},
}


def make() -> tuple[RecipeDiscovery, dict]:
    d = RecipeDiscovery(None, CONFIG)
    calls = {"mealie": [], "youtube": 0, "down": False}

    async def mealie(method, path, *, json=None, timeout=30):
        calls["mealie"].append(path)
        if calls["down"]:
            raise aiohttp.ClientError("Cannot connect to host mealie:9000")
        page = int(path.split("page=")[1].split("&")[0])
        return MEALIE_PAGES[page]

    async def web(query, language):
        return [
            {"title": "Мусака", "url": "http://supichka.com/recipe/musaka", "provider": "web"},
            {"title": "Баница", "url": "https://example.bg/banitsa", "provider": "web"},
        ]

    async def youtube(query, language):
        calls["youtube"] += 1
        return [
            {"title": "Баница", "url": "https://www.youtube.com/watch?v=abc123XYZ", "provider": "youtube"},
            {"title": "Тиквеник", "url": "https://www.youtube.com/watch?v=zzz", "provider": "youtube"},
        ]

    async def group():
        return "home"

    d._mealie, d._web, d._youtube, d._group = mealie, web, youtube, group
    return d, calls


async def main() -> None:
    # --- which page an address is ---------------------------------------------
    check("scheme, www and a trailing slash make no difference",
          url_key("https://www.supichka.com/recipe/musaka/"), url_key("http://supichka.com/recipe/musaka"))
    check("tracking parameters make no difference",
          url_key("https://a.bg/r?utm_source=fb&id=3"), url_key("https://a.bg/r?id=3"))
    check("other parameters do", url_key("https://a.bg/r?id=3") == url_key("https://a.bg/r?id=4"), False)
    check("a YouTube video is its id, however it is linked", {
        url_key("https://www.youtube.com/watch?v=abc&t=10"), url_key("https://youtu.be/abc"),
        url_key("https://m.youtube.com/shorts/abc"), url_key("https://www.youtube.com/embed/abc"),
    }, {"youtube:abc"})

    # --- results already in Mealie ------------------------------------------
    d, calls = make()
    results = await d.search("мусака", "web")
    marked = {item["title"]: item["in_mealie"] for item in results}
    check("a result Mealie already has is marked, with a link to it",
          marked["Мусака"], {"url": "http://mealie:9000/g/home/r/musaka", "path": "/g/home/r/musaka"})
    check("...one it does not have is not", marked["Баница"], None)
    check("...every page of Mealie's recipes is read", len(calls["mealie"]), 2)
    check("...and it stays importable all the same", "http://supichka.com/recipe/musaka" in d.allowed, True)

    results = await d.search("баница", "youtube")
    check("a video imported before is marked too",
          {item["title"]: bool(item["in_mealie"]) for item in results}, {"Баница": True, "Тиквеник": False})
    check("Mealie's recipes are not read again right away", len(calls["mealie"]), 2)

    d._remember_import("https://example.bg/banitsa", "banitsa")
    results = await d.search("баница", "web")
    check("a recipe imported from here is marked at once",
          {item["title"]: bool(item["in_mealie"]) for item in results}["Баница"], True)

    # --- YouTube searches are kept for an hour ------------------------------
    d, calls = make()
    clock = {"now": 1000.0}
    discovery._now = lambda: clock["now"]
    await d.search("баница", "youtube")
    await d.search("Баница", "youtube")
    check("the same search twice costs one YouTube search", calls["youtube"], 1)
    await d.search("баница", "youtube", "bg")
    check("...another language is another search", calls["youtube"], 2)
    clock["now"] += 3601
    await d.search("баница", "youtube")
    check("...and an hour later it is searched again", calls["youtube"], 3)
    first = await d.search("тиквеник", "youtube")
    first[0]["title"] = "changed"
    again = await d.search("тиквеник", "youtube")
    check("what is kept is a copy, not what the panel was handed", again[0]["title"], "Баница")
    check("results from memory are importable too", "https://www.youtube.com/watch?v=zzz" in d.allowed, True)

    # --- Mealie does not answer ---------------------------------------------
    d, calls = make()
    calls["down"] = True
    results = await d.search("мусака", "web")
    check("with Mealie down the search still works", len(results), 2)
    check("...marking nothing", [item["in_mealie"] for item in results], [None, None])
    check("...and the diagnostics can say why", "Cannot connect" in (d.known_error or ""), True)

    # --- diagnostics ----------------------------------------------------------
    from mealie_discover import diagnostics

    entry = types.SimpleNamespace(data=CONFIG, options={}, runtime_data=d)
    report = await diagnostics.async_get_config_entry_diagnostics(None, entry)
    check("diagnostics name the sources", report["providers"], ["web", "youtube"])
    check("...and give away neither the token nor the YouTube key",
          ("secret-token" in repr(report), "AIza-secret" in repr(report)), (False, False))

    if FAILURES:
        print(f"\n{len(FAILURES)} failed")
        sys.exit(1)
    print("\nall discovery checks passed")


if __name__ == "__main__":
    asyncio.run(main())
