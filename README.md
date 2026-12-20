# Mealie Discover

Find recipes from the Home Assistant sidebar and import a selected URL into Mealie. This is a HACS custom integration; it does not modify Mealie's UI or database.

## The parts

Each part is installed separately; **Needs** says what it cannot work without. Mealie is the recipe manager, not one of these parts.

| | What it is | Needs |
| --- | --- | --- |
| **[HomeBasket](https://github.com/ivan1mihaylov/HomeBasket)** | Scanning, and the products it learns: names, barcodes, pictures, everything the databases know. | Nothing else. Puts scans on a HomeBasket Lists list when that is installed, otherwise on a to-do list. |
| **[HomeBasket Card](https://github.com/ivan1mihaylov/HomeBasket-Card)** | Scanning with a phone, for when there is no scanner on a shelf — and the place to look after the products themselves. | **HomeBasket** (required). |
| **[HomeBasket Lists](https://github.com/ivan1mihaylov/HomeBasket-Lists)** | Shopping lists and tasks, using what HomeBasket knows. | Nothing else. HomeBasket is optional: with it, items get products and pictures, and a list can scan. |
| **Mealie Discover** | This: finds recipes on the web and adds them to Mealie. | **Mealie** (required), and at least one of SearXNG, a YouTube key or Social to Mealie. |
| **[Mealie Planner](https://github.com/ivan1mihaylov/Mealie-Planner)** | Plans the week in Mealie from your rules and the Lidl, Kaufland and Billa offers, and lists the week's products by shop. | **Mealie** (required). HomeBasket Lists is optional, for putting the products on a list; AI is optional. |

## What it shows

- **Recipe websites:** results from your [SearXNG](https://docs.searxng.org/) instance. Home Assistant opens each result and reads its schema.org `Recipe` data, so the rating, number of ratings and cooking time are shown when the site publishes them. Pages with a recipe come first, most rated on top; pages without one are marked because Mealie will likely fail to import them. Search position is **not** a view count.
- **YouTube:** videos sorted by actual YouTube view counts, with likes when available. Video import may require Mealie's AI import feature and is not guaranteed to work with every video.
- **Add to Mealie:** sends the selected URL to Mealie's `POST /api/recipes/create/url` API. The source must be supported by Mealie's scraper; Mealie's error message is shown when it is not. After the import, the ingredients are run through Mealie's ingredient parser (AI when OpenAI is configured in Mealie, otherwise the built-in parser) and linked to your existing foods and units; lines whose food is not in Mealie stay as text.
- **Already in Mealie:** a result whose address is already the source of a recipe in Mealie gets an **В Mealie** badge, and its button opens that recipe instead of importing it a second time. Addresses are compared without `https://`, `www.`, tracking parameters such as `utm_…` or `fbclid`, and a trailing slash; for YouTube, by video. The list of Mealie's recipes is read during a search and kept for 10 minutes, and a recipe you just added is marked at once.

Search is on demand. API keys and the Mealie token stay in Home Assistant's config entry and are not sent to the browser.

## Popularity index

Results carry a 🔥 popularity index from 0 to 100 that is comparable between videos and recipe pages, and they are sorted by it. Tap the badge to see what it is based on.

- **Reach, 70%:** YouTube views, or for recipe pages the number of ratings × 200 as an estimate of visits. It is on a log scale that reaches 100 at 10 million: about 43 for 1,000 and 71 for 100,000.
- **Quality, 30%:** for videos the like rate, where 4% counts as excellent; for recipe pages the average rating, pulled towards 3.5★ when there are few votes, so 5★ from 3 people does not beat 4.8★ from 1,200. Ratings on other scales are converted to five stars.
- Results without views or ratings get no index rather than a made-up one and keep the search engine's order.

## Install from the Marketplace

Since Home Assistant 2026.11, HACS is part of Home Assistant as the **Marketplace**. Home Assistant 2026.12.2 or later is recommended: earlier versions use a JSON library with critical security flaws.

1. Settings → **Marketplace** → add `https://github.com/ivan1mihaylov/Mealie-Discover` as a custom repository of type **Integration**. Custom repositories need the Marketplace connected to GitHub. With HACS on an older Home Assistant: HACS → three-dot menu → **Custom repositories**, the same URL, **Integration**.
2. Install Mealie Discover, then restart Home Assistant.
3. Settings → Devices & services → Add integration → **Mealie Discover**.
4. Supply the Mealie URL and a Mealie API token, plus at least one search provider below. Home Assistant checks the connection before saving.

   On Home Assistant OS, running SearXNG and Mealie add-ons are detected and their URLs are filled in for you; check them and add the token.
5. Open **Mealie Discover** from the Home Assistant sidebar.

To change the URLs, token or keys later: Settings → Devices & services → Mealie Discover → three-dot menu → **Reconfigure**.

### Mealie connection

Create a long-lived API token in your Mealie user profile. Enter a URL reachable **from Home Assistant Core**, for example `http://<mealie-host>:9000`. If Mealie is a Home Assistant app/add-on, use its internal address and port if it exposes one; its sidebar ingress URL may not be suitable for direct API access. If Mealie runs as a Home Assistant add-on with a sidebar panel, “Open recipe” shows the new recipe inside Home Assistant through the add-on's ingress, with a button to open the Mealie panel. On Home Assistant 2026.12 and later this works for everyone who may open the Mealie panel; on older versions only for administrators. Otherwise the link opens the configured URL in a browser tab, so use a URL your browser can reach. Avoid putting the token in the URL.

Mealie 3.33 or later is recommended for its security fixes. Mealie gets up to 5 minutes for an import: videos go through AI, and Mealie 3.32 and later can enrich every import with AI.

### Recipe websites (optional)

Run a [SearXNG](https://docs.searxng.org/) instance reachable from Home Assistant (for example the SearXNG Docker image or a Home Assistant app/add-on) and enter its URL, for example `http://<searxng-host>:8080`. SearXNG disables JSON output by default; enable it in `settings.yml`:

```yaml
search:
  formats:
    - html
    - json
```

Search in any language. The panel has a language filter (all languages, Bulgarian or English, remembered per browser), and the integration adds “рецепта” or “recipe” to the query depending on its alphabet, unless you already wrote it. Public SearXNG instances usually block JSON requests, so use your own.

### Social to Mealie (optional)

With the [Social to Mealie](https://github.com/alexbelgium/hassio-addons/tree/master/social_to_mealie) add-on, videos are imported by downloading them, transcribing the audio and building the recipe with AI, which works much better than Mealie's own import for videos. Enter the add-on's URL, for example `http://<home-assistant-ip>:3000`; on Home Assistant OS it is detected and filled in when the add-on is running. When it is set:

- **Add to Mealie** on YouTube results goes through the add-on.
- A **Линк** (link) option appears next to Sites and YouTube. Selecting it turns the search bar into a field for Instagram, TikTok, Facebook, YouTube and other links the add-on supports, with an Import button.

Imports through the add-on take a minute or two and use your OpenAI account.

### YouTube (optional)

Enable YouTube Data API v3 in Google Cloud and enter an API key. YouTube search consumes API quota. The integration uses `search.list` and `videos.list` to retrieve the actual view counts. The same YouTube search within an hour is answered from memory and costs no quota; the last 50 searches are kept, until Home Assistant restarts.

## Releases

`manifest.json` carries the version. Update it, then run **Actions → Release** with the matching version. The workflow creates a `vX.Y.Z` GitHub Release for the Marketplace (HACS). **Validate** runs HACS, hassfest, Python syntax and JavaScript syntax checks and the tests on pushes and pull requests.

## Development

The tests need only Python 3.14; Home Assistant and aiohttp are replaced by small stand-ins:

```bash
for test in tests/test_*.py; do python3 "$test" || exit 1; done
```

`tests/test_discovery.py` covers how addresses are compared, the **В Mealie** marker, the YouTube memory and the diagnostics.

**Settings → Devices & services → Mealie Discover → ⋮ → Download diagnostics** gives a file to attach to an issue: which sources are set up, how many Mealie recipes have a source address, how many YouTube searches are remembered and the last error reading Mealie's recipes. The Mealie token and the YouTube key are left out.

## Limitations

- There is no universal view count for recipe websites. Ratings are only shown when the site publishes schema.org Recipe data.
- Some websites block Mealie scraping; an import error leaves the source untouched.
- Since Mealie 3.26, Mealie imports only from addresses on the public internet. A recipe site on your own network has to be allowed in Mealie's `HTTP_ALLOW_LIST` setting (host names or CIDRs).
- No search provider credentials are bundled with this repository. YouTube search uses 100 units of the default 10,000 daily API quota per search; repeating a search within an hour uses none.
- Tested structurally; live search/import requires the user's API keys and Mealie instance.

## License

MIT. See [LICENSE](LICENSE).
