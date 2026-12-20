"""Search providers and Mealie API access, all from the Home Assistant server."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Mapping
import ipaddress
import json
import logging
import math
import re
import time
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlsplit

from aiohttp import ClientError, ClientResponse, ClientSession

from .const import (
    CONF_MEALIE_TOKEN,
    CONF_MEALIE_URL,
    CONF_SEARXNG_URL,
    CONF_SOCIAL_URL,
    CONF_YOUTUBE_KEY,
)

_LOGGER = logging.getLogger(__name__)

# Import is allowed only for URLs a search returned; keep enough for several tabs.
_ALLOWED_LIMIT = 200
_WEB_RESULTS = 12
# Seconds Mealie gets to import a URL.
_IMPORT_TIMEOUT = 300
# Bytes read from a result page while looking for its schema.org Recipe.
_PAGE_LIMIT = 2_000_000
_PAGE_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; MealieDiscover; +https://github.com/ivan1mihaylov/Mealie-Discover)",
    "Accept": "text/html,application/xhtml+xml",
    "Accept-Language": "bg,en;q=0.8",
}
_LD_JSON = re.compile(
    r"<script[^>]*type=[\"']application/ld\+json[\"'][^>]*>(.*?)</script>", re.I | re.S
)
_CYRILLIC = re.compile(r"[\u0400-\u04FF]")
_RECIPE_WORD = re.compile(r"рецепт|recipe", re.I)
LANGUAGES = ("all", "bg", "en")
_DURATION = re.compile(r"^P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:[\d.]+S)?)?$", re.I)
# A YouTube search costs 100 of the 10,000 units a key gets a day; the same
# search within this many seconds is answered from memory.
_YOUTUBE_TTL = 3600
_YOUTUBE_CACHED = 50
# How long the list of recipes already in Mealie is trusted.
_KNOWN_TTL = 600
_YOUTUBE_HOSTS = {"youtube.com", "youtu.be", "youtube-nocookie.com"}


def _now() -> float:
    """Seconds on a clock that only goes forward, for what is kept in memory."""
    return time.monotonic()


class DiscoveryError(Exception):
    """A provider or importer returned an actionable failure."""

    def __init__(self, message: str, code: str = "failed") -> None:
        super().__init__(message)
        self.code = code


class RecipeDiscovery:
    """Keep API keys server side and import only a result from a prior search."""

    def __init__(self, session: ClientSession, config: Mapping[str, Any]) -> None:
        self.session = session
        self.config = config
        self.allowed: OrderedDict[str, str] = OrderedDict()
        self._group_slug: str | None = None
        self._youtube_cache: OrderedDict[tuple[str, str], tuple[float, list[dict]]] = OrderedDict()
        # The source address of every recipe in Mealie, as url_key → slug.
        self._known: dict[str, str] | None = None
        self._known_at = 0.0
        self.known_error: str | None = None

    @property
    def providers(self) -> list[str]:
        result = []
        if self.config.get(CONF_SEARXNG_URL):
            result.append("web")
        if self.config.get(CONF_YOUTUBE_KEY):
            result.append("youtube")
        return result

    @property
    def _mealie_url(self) -> str:
        return self.config[CONF_MEALIE_URL]

    @property
    def social(self) -> bool:
        """Whether a Social to Mealie add-on handles videos and social media links."""
        return bool(self.config.get(CONF_SOCIAL_URL))

    @property
    def _mealie_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.config[CONF_MEALIE_TOKEN]}"}

    async def _json(self, url: str, *, params=None, headers=None):
        try:
            async with asyncio.timeout(20):
                async with self.session.get(url, params=params, headers=headers) as response:
                    response.raise_for_status()
                    return await response.json(content_type=None)
        except (TimeoutError, ClientError, ValueError) as exc:
            raise DiscoveryError("Търсенето не успя. Провери настройките, квотата и връзката.") from exc

    async def check_mealie(self) -> None:
        """Verify the URL and token with a cheap authenticated call."""
        try:
            async with asyncio.timeout(15):
                async with self.session.get(
                    f"{self._mealie_url}/api/users/self", headers=self._mealie_headers
                ) as response:
                    if response.status in (401, 403):
                        raise DiscoveryError("Invalid Mealie token", "invalid_auth")
                    response.raise_for_status()
                    user = await response.json()
        except (TimeoutError, ClientError, ValueError) as exc:
            raise DiscoveryError("Mealie is unreachable", "cannot_connect") from exc
        self._group_slug = _group_slug(user)

    async def check_social(self) -> None:
        """Verify the URL serves Social to Mealie."""
        try:
            async with asyncio.timeout(15):
                async with self.session.get(f"{self.config[CONF_SOCIAL_URL]}/manifest.webmanifest") as response:
                    response.raise_for_status()
                    body = await response.json(content_type=None)
        except (TimeoutError, ClientError, ValueError) as exc:
            raise DiscoveryError("Social to Mealie is unreachable", "social_unreachable") from exc
        if not isinstance(body, dict) or "social-to-mealie" not in str(body.get("id", "")).lower():
            raise DiscoveryError("Not a Social to Mealie address", "social_unreachable")

    async def check_searxng(self) -> None:
        """Verify SearXNG answers with its JSON output format enabled."""
        try:
            async with asyncio.timeout(20):
                async with self.session.get(
                    f"{self.config[CONF_SEARXNG_URL]}/search",
                    params={"q": "рецепта", "format": "json"},
                ) as response:
                    if response.status == 403:
                        raise DiscoveryError("SearXNG JSON format is disabled", "searxng_json")
                    response.raise_for_status()
                    body = await response.json(content_type=None)
        except (TimeoutError, ClientError, ValueError) as exc:
            raise DiscoveryError("SearXNG is unreachable", "searxng_unreachable") from exc
        if not isinstance(body, dict) or "results" not in body:
            raise DiscoveryError("SearXNG returned no results list", "searxng_unreachable")

    async def search(self, query: str, provider: str, language: str = "all") -> list[dict]:
        if provider not in self.providers:
            raise DiscoveryError("Този източник не е настроен.")
        query = _recipe_query(query)
        searching = (
            self._youtube_cached(query, language) if provider == "youtube" else self._web(query, language)
        )
        # Mealie's own recipes are read meanwhile, so knowing which results it
        # already has costs no extra wait.
        results, known = await asyncio.gather(searching, self._known_recipes())
        await self._mark_known(results, known)
        # URL is never accepted for import unless it was returned by a provider.
        for item in results:
            self.allowed[item["url"]] = item["provider"]
            self.allowed.move_to_end(item["url"])
        while len(self.allowed) > _ALLOWED_LIMIT:
            self.allowed.popitem(last=False)
        return results

    async def _web(self, query: str, language: str) -> list[dict]:
        url = f"{self.config[CONF_SEARXNG_URL]}/search"
        params = {"q": query, "format": "json"}
        filters = {"categories": "general", "safesearch": 1}
        if language != "all":
            # "all" is left to the instance: some SearXNG setups return nothing for language=all.
            filters["language"] = language
        response = await self._json(url, params={**params, **filters})
        if not response.get("results") and not _unresponsive(response):
            # Some instances or engines return nothing for these filters; retry with the
            # instance's own defaults, as its web page would search.
            response = await self._json(url, params=params)
        items: list[dict] = []
        seen: set[str] = set()
        for row in response.get("results", []):
            url = row.get("url") or ""
            if url in seen or not _public_https(url):
                continue
            seen.add(url)
            image = row.get("img_src") or row.get("thumbnail") or ""
            items.append({
                "title": row.get("title") or "Recipe",
                "url": url,
                "provider": "web",
                "source": urlsplit(url).hostname,
                "description": row.get("content") or "",
                "image": image if _public_https(image) else "",
                "is_recipe": False,
                "rating": None,
                "rating_count": None,
                "total_minutes": None,
            })
            if len(items) >= _WEB_RESULTS:
                break
        if not items and (failed := _unresponsive(response)):
            # SearXNG answers with an empty list when its engines are blocked or rate limited.
            raise DiscoveryError(
                "SearXNG не върна резултати, защото търсачките му не отговориха: "
                f"{failed}. Изчакай малко или включи още търсачки в SearXNG (DuckDuckGo, Brave, Bing)."
            )
        await asyncio.gather(*(self._enrich(item) for item in items))
        for item in items:
            item["score"] = popularity(item)
        # Pages with a schema.org Recipe come first (Mealie can import those), then
        # the most popular; pages without ratings keep the search engine's order.
        items.sort(key=lambda item: (not item["is_recipe"], -(item["score"] or 0)))
        return items

    async def _enrich(self, item: dict) -> None:
        """Read rating and cooking time from the page's schema.org Recipe."""
        try:
            async with asyncio.timeout(10):
                async with self.session.get(item["url"], headers=_PAGE_HEADERS) as response:
                    if response.status != 200 or "html" not in response.content_type:
                        return
                    if not _public_https(str(response.url)):
                        return
                    raw = await response.content.read(_PAGE_LIMIT)
                    charset = response.charset or "utf-8"
        except (TimeoutError, ClientError):
            return
        try:
            html = raw.decode(charset, "replace")
        except LookupError:
            html = raw.decode("utf-8", "replace")
        recipe = _find_recipe(html)
        if recipe is None:
            return
        item["is_recipe"] = True
        rating = recipe.get("aggregateRating")
        if isinstance(rating, list):
            rating = rating[0] if rating else None
        if isinstance(rating, dict):
            value = _number(rating.get("ratingValue"))
            best = _number(rating.get("bestRating")) or 5
            # Ratings are compared on a five-star scale, whatever scale the site uses.
            item["rating"] = round(min(value * 5 / best, 5), 1) if value and best > 1 else None
            item["rating_count"] = _count(rating.get("ratingCount")) or _count(rating.get("reviewCount"))
        total = _minutes(recipe.get("totalTime"))
        if total is None:
            parts = [_minutes(recipe.get(key)) for key in ("prepTime", "cookTime")]
            total = sum(p for p in parts if p) or None
        item["total_minutes"] = total
        if not item["image"]:
            image = _image(recipe.get("image"))
            item["image"] = image if _public_https(image) else ""

    async def _youtube_cached(self, query: str, language: str) -> list[dict]:
        """The same YouTube search within the hour costs no quota."""
        key = (query.casefold().strip(), language)
        now = _now()
        cached = self._youtube_cache.get(key)
        if cached is not None and now - cached[0] < _YOUTUBE_TTL:
            self._youtube_cache.move_to_end(key)
            return [dict(item) for item in cached[1]]
        results = await self._youtube(query, language)
        self._youtube_cache[key] = (now, [dict(item) for item in results])
        self._youtube_cache.move_to_end(key)
        while len(self._youtube_cache) > _YOUTUBE_CACHED:
            self._youtube_cache.popitem(last=False)
        return results

    async def _known_recipes(self) -> dict[str, str]:
        """Where each recipe in Mealie came from, as url_key → slug.

        Read from Mealie's recipe list at most every _KNOWN_TTL seconds. A
        Mealie that cannot be asked leaves the last answer, or none.
        """
        now = _now()
        if self._known is not None and now - self._known_at < _KNOWN_TTL:
            return self._known
        known: dict[str, str] = {}
        page = 1
        try:
            while True:
                body = await self._mealie(
                    "GET", f"/api/recipes?page={page}&perPage=100&orderBy=name&orderDirection=asc", timeout=10
                )
                rows = body.get("items") if isinstance(body, dict) else None
                for row in rows or []:
                    if isinstance(row, dict) and row.get("orgURL") and row.get("slug"):
                        known[url_key(row["orgURL"])] = row["slug"]
                pages = (body.get("total_pages") or body.get("totalPages") or 1) if isinstance(body, dict) else 1
                if page >= pages or not rows:
                    break
                page += 1
        except (TimeoutError, ClientError, ValueError) as exc:
            self.known_error = str(exc) or type(exc).__name__
            _LOGGER.debug("Recipes already in Mealie not read: %s", exc)
            self._known_at = now
            return self._known or {}
        self._known, self._known_at, self.known_error = known, now, None
        return known

    async def _mark_known(self, results: list[dict], known: dict[str, str]) -> None:
        """Say which results are recipes Mealie already has, and where."""
        group = await self._group() if any(url_key(item["url"]) in known for item in results) else None
        for item in results:
            slug = known.get(url_key(item["url"]))
            item["in_mealie"] = self._recipe_link(slug, group) if slug else None

    def _recipe_link(self, slug: str, group: str | None) -> dict[str, str]:
        path = f"/g/{quote(group or 'home', safe='')}/r/{quote(slug, safe='')}"
        return {"url": self._mealie_url + path, "path": path}

    def _remember_import(self, url: str, slug: str) -> None:
        if self._known is not None:
            self._known[url_key(url)] = slug

    async def _youtube(self, query: str, language: str) -> list[dict]:
        key = self.config[CONF_YOUTUBE_KEY]
        params = {
            "part": "snippet",
            "type": "video",
            "order": "viewCount",
            "q": query,
            "maxResults": 20,
            "key": key,
        }
        if language != "all":
            params["relevanceLanguage"] = language
        if language == "bg":
            params["regionCode"] = "BG"
        found = await self._json("https://www.googleapis.com/youtube/v3/search", params=params)
        rows = found.get("items", [])
        ids = [row.get("id", {}).get("videoId") for row in rows]
        ids = [video_id for video_id in ids if video_id]
        if not ids:
            return []
        stats = await self._json(
            "https://www.googleapis.com/youtube/v3/videos",
            params={"part": "statistics,contentDetails", "id": ",".join(ids), "key": key},
        )
        counts = {row["id"]: row.get("statistics", {}) for row in stats.get("items", [])}
        durations = {
            row["id"]: _seconds((row.get("contentDetails") or {}).get("duration"))
            for row in stats.get("items", [])
        }
        result = []
        for row in rows:
            video_id = row.get("id", {}).get("videoId")
            if not video_id:
                continue
            snippet = row.get("snippet", {})
            thumbnails = snippet.get("thumbnails", {})
            result.append({
                "title": snippet.get("title", "Video"),
                "url": f"https://www.youtube.com/watch?v={video_id}",
                "provider": "youtube",
                "source": snippet.get("channelTitle", "YouTube"),
                "description": snippet.get("description", ""),
                "image": (thumbnails.get("medium") or thumbnails.get("default") or {}).get("url", ""),
                "views": _count(counts.get(video_id, {}).get("viewCount")) or 0,
                "likes": _count(counts.get(video_id, {}).get("likeCount")) or 0,
                "duration": durations.get(video_id),
            })
        for item in result:
            item["score"] = popularity(item)
        return sorted(result, key=lambda item: (item["score"] or 0, item["views"]), reverse=True)

    async def import_url(self, url: str) -> dict[str, str]:
        provider = self.allowed.get(url)
        if provider is None:
            raise DiscoveryError("Първо потърси и избери рецепта от резултатите.")
        if provider == "youtube" and self.social:
            result = await self.import_social(url)
            self.allowed.pop(url, None)
            return result
        try:
            # Mealie 3.32 and later can enrich every import with AI, and videos
            # always go through AI, so an import can take minutes.
            async with asyncio.timeout(_IMPORT_TIMEOUT):
                async with self.session.post(
                    f"{self._mealie_url}/api/recipes/create/url",
                    json={"url": url},
                    headers=self._mealie_headers,
                ) as response:
                    if response.status >= 400:
                        raise DiscoveryError(await _import_error(response, provider))
                    slug = await response.json(content_type=None)
        except TimeoutError as exc:
            raise DiscoveryError(
                "Mealie не завърши импорта за 5 минути. Рецептата може все пак да се появи в Mealie; провери там, преди да опиташ отново."
            ) from exc
        except (ClientError, ValueError) as exc:
            raise DiscoveryError("Mealie не отговори. Провери адреса на Mealie и връзката от Home Assistant.") from exc
        if not isinstance(slug, str) or not slug:
            raise DiscoveryError("Mealie не върна адрес на новата рецепта.")
        self.allowed.pop(url, None)
        self._remember_import(url, slug)
        linked, total = await self._link_ingredients(slug)
        path = f"/g/{quote(await self._group(), safe='')}/r/{quote(slug, safe='')}"
        return {"url": self._mealie_url + path, "path": path, "linked": linked, "total": total}

    async def import_social(self, url: str) -> dict[str, Any]:
        """Let the Social to Mealie add-on download, transcribe and import a video or post."""
        if not self.social:
            raise DiscoveryError("Social to Mealie не е настроен.")
        parts = urlsplit(url.strip())
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise DiscoveryError("Въведи пълен линк, например https://www.instagram.com/reel/…")
        try:
            # Download, transcription and the AI step can take a few minutes for long videos.
            async with asyncio.timeout(600):
                async with self.session.post(
                    f"{self.config[CONF_SOCIAL_URL]}/api/get-url",
                    json={"url": url.strip(), "tags": []},
                ) as response:
                    body = await response.json(content_type=None)
        except TimeoutError as exc:
            raise DiscoveryError("Social to Mealie не завърши за 10 минути. Провери лога на добавката.") from exc
        except (ClientError, ValueError) as exc:
            raise DiscoveryError("Social to Mealie не отговори. Провери дали добавката работи и адреса ѝ.") from exc
        created = body.get("createdRecipe") if isinstance(body, dict) else None
        link = created.get("url") if isinstance(created, dict) else None
        if not isinstance(link, str) or "/r/" not in link:
            error = body.get("error") if isinstance(body, dict) else None
            raise DiscoveryError(f"Social to Mealie не успя да създаде рецептата: {error or 'неизвестна грешка'}")
        # Only the slug is taken from the add-on: its URL depends on its own MEALIE_URL
        # setting (a trailing slash gives "//g/..."), so the path is built like other imports.
        slug = unquote(urlsplit(link).path.rstrip("/").rsplit("/", 1)[-1])
        self._remember_import(url.strip(), slug)
        linked, total = await self._link_ingredients(slug)
        path = f"/g/{quote(await self._group(), safe='')}/r/{quote(slug, safe='')}"
        return {"url": self._mealie_url + path, "path": path, "linked": linked, "total": total}

    async def _mealie(self, method: str, path: str, *, json: Any = None, timeout: int = 30) -> Any:
        async with asyncio.timeout(timeout):
            async with self.session.request(
                method, f"{self._mealie_url}{path}", json=json, headers=self._mealie_headers
            ) as response:
                response.raise_for_status()
                return await response.json(content_type=None)

    async def _link_ingredients(self, slug: str) -> tuple[int, int]:
        """Parse the imported text ingredients and link them to existing foods and units.

        Mealie stores URL imports as plain text; its parser matches existing foods
        and units, with AI when OpenAI is configured. Lines whose food is not in
        Mealie stay as text so no duplicate foods are created. Failures keep the
        recipe as imported.
        """
        try:
            recipe = await self._mealie("GET", f"/api/recipes/{quote(slug, safe='')}")
            ingredients = recipe.get("recipeIngredient") or []
            texts = [_ingredient_text(item) for item in ingredients]
            wanted = [text for text in texts if text]
            if not wanted:
                return 0, 0
            parsed = None
            for parser in ("openai", "brute"):
                try:
                    parsed = await self._mealie(
                        "POST", "/api/parser/ingredients",
                        json={"parser": parser, "ingredients": wanted}, timeout=120,
                    )
                except (TimeoutError, ClientError, ValueError):
                    continue
                if isinstance(parsed, list) and len(parsed) == len(wanted):
                    break
                parsed = None
            if parsed is None:
                return 0, len(wanted)
            results = iter(parsed)
            linked = 0
            updated = []
            for item, text in zip(ingredients, texts):
                if not text:
                    updated.append(item)
                    continue
                ingredient = _linked_ingredient(item, text, next(results))
                linked += ingredient is not item
                updated.append(ingredient)
            if linked:
                recipe["recipeIngredient"] = updated
                await self._mealie("PUT", f"/api/recipes/{quote(slug, safe='')}", json=recipe)
            return linked, len(wanted)
        except (TimeoutError, ClientError, ValueError, TypeError, AttributeError):
            _LOGGER.warning("Could not link the ingredients of %s", slug, exc_info=True)
            return 0, 0

    async def _group(self) -> str:
        """Mealie's recipe URLs contain the user's group slug."""
        if self._group_slug is None:
            try:
                user = await self._json(f"{self._mealie_url}/api/users/self", headers=self._mealie_headers)
            except DiscoveryError:
                return "home"
            self._group_slug = _group_slug(user)
        return self._group_slug


async def _import_error(response: ClientResponse, provider: str) -> str:
    if response.status in (401, 403):
        return "Mealie отказа достъп. Провери API токена."
    try:
        body = await response.json(content_type=None)
    except (ClientError, ValueError):
        body = None
    detail = body.get("detail") if isinstance(body, dict) else None
    if isinstance(detail, dict):
        detail = detail.get("message") or detail.get("error")
    elif isinstance(detail, list) and detail and isinstance(detail[0], dict):
        detail = detail[0].get("msg")
    message = "Mealie не успя да импортира рецептата"
    message += f": {detail}" if isinstance(detail, str) and detail else ". Възможно е сайтът да не се поддържа."
    if provider == "youtube":
        message += " За видео е необходим AI импорт (OpenAI) в Mealie."
    return message


def _unresponsive(response: Any) -> str:
    """SearXNG's unresponsive engines as "google (CAPTCHA), bing (timeout)"."""
    engines = response.get("unresponsive_engines") if isinstance(response, dict) else None
    names = []
    for engine in engines or []:
        if isinstance(engine, (list, tuple)) and engine:
            names.append(f"{engine[0]} ({engine[1]})" if len(engine) > 1 and engine[1] else str(engine[0]))
    return ", ".join(names)


def _ingredient_text(item: Any) -> str:
    """The original text of an unparsed ingredient; empty for linked ones and section headers."""
    if not isinstance(item, dict) or (item.get("food") or {}).get("id"):
        return ""
    for key in ("originalText", "note", "display"):
        if isinstance(item.get(key), str) and item[key].strip():
            return item[key].strip()
    return ""


def _linked_ingredient(item: dict, text: str, parsed: Any) -> dict:
    """Use the parser's result only when it found an existing food."""
    ingredient = parsed.get("ingredient") if isinstance(parsed, dict) else None
    food = (ingredient or {}).get("food") or {}
    if not food.get("id"):
        return item
    unit = ingredient.get("unit") or {}
    note = (ingredient.get("note") or "").strip()
    if unit and not unit.get("id"):
        # An unknown unit stays readable in the note instead of creating a new unit.
        note = f"{unit.get('name', '')} {note}".strip()
        unit = None
    return {
        **item,
        "quantity": ingredient.get("quantity") or 0,
        "unit": unit or None,
        "food": food,
        "note": note,
        "display": "",
        "originalText": text,
    }


def url_key(url: str) -> str:
    """The part of an address that says which page it is.

    http or https, "www." or "m.", a trailing slash, tracking parameters and
    the fragment make no difference; a YouTube video is its id, however the
    link is spelled (watch?v=, youtu.be/, shorts/, embed/).
    """
    parts = urlsplit(str(url).strip())
    host = (parts.hostname or "").lower()
    for prefix in ("www.", "m.", "music."):
        if host.startswith(prefix):
            host = host[len(prefix):]
    path = parts.path.rstrip("/")
    if host in _YOUTUBE_HOSTS:
        video = parse_qs(parts.query).get("v", [None])[0]
        if not video and host == "youtu.be":
            video = path.lstrip("/").split("/", 1)[0]
        if not video:
            match = re.match(r"^/(?:shorts|embed|live)/([^/?#]+)", path)
            video = match.group(1) if match else None
        if video:
            return f"youtube:{video}"
    query = "&".join(
        part for part in sorted(parts.query.split("&"))
        if part and not part.lower().startswith(("utm_", "fbclid", "gclid"))
    )
    return f"{host}{path}" + (f"?{query}" if query else "")


def _recipe_query(query: str) -> str:
    """Add "recipe" in the query's alphabet unless the user already wrote it."""
    if _RECIPE_WORD.search(query):
        return query
    return f"{query} {'рецепта' if _CYRILLIC.search(query) else 'recipe'}"


def _group_slug(user: Any) -> str:
    slug = user.get("groupSlug") if isinstance(user, dict) else None
    return slug if isinstance(slug, str) and slug else "home"


def _public_https(url: str) -> bool:
    """Reject non-HTTPS links and links to local or private addresses."""
    parts = urlsplit(url or "")
    host = parts.hostname
    if parts.scheme != "https" or not host or host == "localhost" or host.endswith(".local"):
        return False
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        return True


def _find_recipe(html: str) -> dict | None:
    for block in _LD_JSON.findall(html):
        try:
            data = json.loads(block.strip())
        except ValueError:
            continue
        if recipe := _walk(data):
            return recipe
    return None


def _walk(node: Any) -> dict | None:
    if isinstance(node, list):
        for child in node:
            if recipe := _walk(child):
                return recipe
    elif isinstance(node, dict):
        kind = node.get("@type")
        if "Recipe" in (kind if isinstance(kind, list) else [kind]):
            return node
        for key in ("@graph", "mainEntity"):
            if recipe := _walk(node.get(key)):
                return recipe
    return None


def _number(value: Any) -> float | None:
    try:
        number = float(str(value).replace(",", ".").strip())
    except ValueError:
        return None
    return round(number, 1) if number > 0 else None


def _count(value: Any) -> int | None:
    digits = re.sub(r"\D", "", str(value)) if value is not None else ""
    return int(digits) if digits else None


# Popularity index, 0–100, comparable between videos and recipe pages:
# 70% reach on a log scale (views, or visits estimated from the number of ratings)
# and 30% quality (like rate, or the rating shrunk towards average for few votes).
_FULL_REACH = 10_000_000
_VISITS_PER_RATING = 200
_PRIOR_RATING, _PRIOR_VOTES = 3.5, 10
_GOOD_LIKE_RATE, _PRIOR_VIEWS = 0.04, 500


def popularity(item: dict) -> int | None:
    """None when there is nothing to measure, rather than a made-up number."""
    if item.get("provider") == "youtube":
        views = item.get("views") or 0
        if not views:
            return None
        reach = views
        rate = ((item.get("likes") or 0) + _GOOD_LIKE_RATE / 2 * _PRIOR_VIEWS) / (views + _PRIOR_VIEWS)
        quality = min(rate / _GOOD_LIKE_RATE, 1.0)
    else:
        votes, rating = item.get("rating_count") or 0, item.get("rating")
        if not votes or not rating:
            return None
        reach = votes * _VISITS_PER_RATING
        average = (_PRIOR_RATING * _PRIOR_VOTES + min(rating, 5) * votes) / (_PRIOR_VOTES + votes)
        quality = max(0.0, (average - 1) / 4)
    reach_score = min(math.log10(reach + 1) / math.log10(_FULL_REACH), 1.0)
    return round(100 * (0.7 * reach_score + 0.3 * quality))


def _seconds(value: Any) -> int | None:
    """Length of an ISO 8601 duration such as PT1H2M3S, in seconds."""
    match = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", value or "") if isinstance(value, str) else None
    if not match or not any(match.groups()):
        return None
    days, hours, minutes, seconds = (int(group or 0) for group in match.groups())
    return ((days * 24 + hours) * 60 + minutes) * 60 + seconds or None


def _minutes(value: Any) -> int | None:
    match = _DURATION.match(value.strip()) if isinstance(value, str) else None
    if not match or not any(match.groups()):
        return None
    days, hours, minutes = (int(group or 0) for group in match.groups())
    return days * 1440 + hours * 60 + minutes or None


def _image(value: Any) -> str:
    if isinstance(value, list):
        value = value[0] if value else ""
    if isinstance(value, dict):
        value = value.get("url") or ""
    return value if isinstance(value, str) else ""
