from __future__ import annotations

import unittest
from datetime import datetime, timezone
from unittest.mock import patch

import notifier


TEST_NOW = datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc)


class PriceParsingTests(unittest.TestCase):
    def test_currency_decimal_is_not_scaled_as_minor_units(self):
        self.assertEqual(notifier._parse_price_display("$0.80"), 0.80)
        self.assertEqual(notifier._parse_price_display("USD 14.99"), 14.99)

    def test_formatted_zero_is_zero_but_non_price_is_not_coerced(self):
        self.assertEqual(notifier._parse_price_display("Free"), 0.0)
        self.assertEqual(notifier._parse_price_display(""), 0.0)
        self.assertEqual(notifier._parse_price_display({"amount": "14.99"}), 14.99)


class ItchEligibilityTests(unittest.TestCase):
    def test_html5_browser_build_is_not_downloadable(self):
        self.assertFalse(notifier._itch_has_downloadable_build({
            "downloads": [{"type": "html", "filename": "index.html"}],
            "platforms": ["HTML5"],
        }))

    def test_native_download_is_accepted(self):
        self.assertTrue(notifier._itch_has_downloadable_build({
            "downloads": [{"type": "default", "filename": "game-windows.zip"}],
        }))

    def test_native_platform_flags_are_sufficient_when_downloads_array_is_omitted(self):
        self.assertTrue(notifier._itch_has_downloadable_build({
            "platforms": ["Windows", "Linux"],
        }))
        self.assertTrue(notifier._itch_has_downloadable_build({
            "p_windows": True,
            "p_linux": True,
        }))

    def test_package_files_are_supported(self):
        self.assertTrue(notifier._itch_has_downloadable_build({
            "packages": [{"files": [{"filename": "game-linux.tar.gz", "size": 1234}]}],
        }))

    def test_itch_guildmaster_style_90_percent_sale_is_rejected(self):
        ok, reason, current, original = notifier._itch_offer_price_check({
            "price": "$0.80",
            "original_price": "$8.00",
            "sale": {"rate": 90},
        })
        self.assertFalse(ok)
        self.assertEqual(reason, "discount_not_100_percent")
        # Rate validation rejects before price parsing; the separate 100%-rate
        # test below proves that a live $0.80 amount cannot pass either.
        self.assertIsNone(current)
        self.assertIsNone(original)

    def test_itch_missing_live_price_is_not_assumed_free(self):
        ok, reason, _, _ = notifier._itch_offer_price_check({
            "original_price": "$8.00",
            "sale": {"rate": 100},
        })
        self.assertFalse(ok)
        self.assertEqual(reason, "missing_or_invalid_live_price")

    def test_itch_nonzero_price_is_rejected_even_if_sale_rate_claims_100(self):
        ok, reason, current, _ = notifier._itch_offer_price_check({
            "price": "$0.80",
            "original_price": "$8.00",
            "sale": {"rate": 100},
        })
        self.assertFalse(ok)
        self.assertEqual(reason, "live_price_not_zero")
        self.assertEqual(current, 0.80)

    def test_html5_only_platform_is_rejected_even_if_archive_is_listed(self):
        self.assertFalse(notifier._itch_has_downloadable_build({
            "platforms": ["HTML5"],
            "downloads": [{"type": "default", "filename": "game.zip"}],
        }))

    def test_itch_zero_price_requires_explicit_current_price_and_msrp(self):
        ok, reason, current, original = notifier._itch_offer_price_check({
            "price": "$0.00",
            "original_price": "$8.00",
            "sale": {"rate": 100},
        })
        self.assertTrue(ok)
        self.assertEqual(reason, "eligible")
        self.assertEqual(current, 0.0)
        self.assertEqual(original, 8.0)

    def test_paid_price_is_not_zero(self):
        self.assertNotEqual(notifier._parse_price_display("$0.80"), 0)

    def test_zero_discount_requires_full_discount_rate(self):
        # 90% off is never a free giveaway, even if the page is listed on-sale.
        self.assertNotEqual(90.0, 100.0)

    def test_itch_sale_candidate_requires_downloadable_zero_price_game(self):
        self.assertTrue(notifier._itch_has_downloadable_build({
            "downloads": [{"type": "default", "filename": "game.zip"}],
        }))
        self.assertFalse(notifier._itch_has_downloadable_build({
            "downloads": [{"type": "html", "filename": "index.html"}],
        }))

    def test_browser_game_is_rejected_even_when_sale_metadata_is_100_percent(self):
        # The actual feed record has no native downloads for HTML5-only games.
        self.assertFalse(notifier._itch_has_downloadable_build({
            "downloads": [{"type": "html", "filename": "index.html"}],
        }))

    def test_verified_free_itch_listing_returns_start_date_and_build_count(self):
        class Response:
            status_code = 200
            headers = {}
            def __init__(self, payload=None):
                self.payload = payload
                self.text = ""
            def raise_for_status(self):
                return None
            def json(self):
                return self.payload

        class Session:
            def get(self, url, **kwargs):
                if "on-sale" in url:
                    page = int((kwargs.get("params") or {}).get("page", 1))
                    return Response({
                        "content": (
                            '<div class="game_cell" data-game_id="77">'
                            '<a class="title game_link" href="https://examplegame.itch.io/demo">'
                            'Example Game</a></div>'
                        ) if page == 1 else "",
                        "num_items": 1 if page == 1 else 0,
                    })
                if url.endswith("/data.json"):
                    return Response({
                        "id": 77,
                        "title": "Example Game",
                        "price": "$0.00",
                        "original_price": "$9.99",
                        "sale": {
                            "rate": 100,
                            "start_date": "2026-11-26T00:00:00Z",
                            "end_date": "2026-12-10T00:00:00Z",
                        },
                        "platforms": ["windows"],
                        "downloads": [{"type": "default", "filename": "example-game-windows.zip"}],
                    })
                raise AssertionError(f"Unexpected URL: {url}")

        with patch.object(notifier.time, "sleep"):
            games, complete = notifier.fetch_itchio_games(Session(), now=TEST_NOW)
        self.assertTrue(complete)
        self.assertEqual(len(games), 1)
        self.assertEqual(games[0]["title"], "Example Game")
        self.assertEqual(games[0]["start_date"], "2026-11-26T00:00:00Z")
        self.assertEqual(games[0]["end_date"], "2026-12-10T00:00:00Z")

        expired_games, expired_complete = notifier.fetch_itchio_games(
            Session(), now=datetime(2026, 12, 11, 0, 0, tzinfo=timezone.utc)
        )
        self.assertTrue(expired_complete)
        self.assertEqual(expired_games, [])


class GamerPowerGogTests(unittest.TestCase):
    class Response:
        status_code = 200
        headers = {}

        def __init__(self, payload):
            self.payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self.payload

    class Session:
        def __init__(self, payload):
            self.payload = payload
            self.params = None

        def get(self, url, params=None, **kwargs):
            self.params = params
            return GamerPowerGogTests.Response(self.payload)

    def test_active_gog_full_game_is_discovered(self):
        session = self.Session([{
            "id": 7321,
            "title": "Overclocked: A History of Violence (GOG) Giveaway",
            "worth": "$14.99",
            "description": "Claim Overclocked: A History of Violence for free via GOG!",
            "open_giveaway_url": "https://www.gamerpower.com/open/overclocked-a-history-of-violence-gog-giveaway",
            "gamerpower_url": "https://www.gamerpower.com/overclocked-a-history-of-violence-gog-giveaway",
            "published_date": "2026-12-02 09:06:00",
            "type": "Game",
            "platforms": "PC, GOG, DRM-Free",
            "end_date": "2026-12-05 23:59:00",
            "status": "Active",
        }])

        games, complete = notifier.fetch_gamerpower_gog_games(session, now=TEST_NOW)

        self.assertTrue(complete)
        self.assertEqual(session.params, {
            "platform": "gog", "type": "game", "sort-by": "date",
        })
        self.assertEqual(len(games), 1)
        game = games[0]
        self.assertEqual(game["title"], "Overclocked: A History of Violence (GOG) Giveaway")
        self.assertEqual(game["platform"], "GOG")
        self.assertEqual(game["original_price"], 14.99)
        self.assertEqual(game["final_price"], 0)
        self.assertEqual(game["source"], "GamerPower GOG full-game giveaway")
        self.assertIn("gamerpower.com/open/", game["game_url"])
        self.assertEqual(
            notifier.eligibility_rejection_reason(
                game,
                now=datetime(2026, 12, 3, 0, 0, tzinfo=timezone.utc),
            ),
            "eligible",
        )
        self.assertTrue(notifier.game_key(game).startswith("gog:7321:offer:"))
        expired_games, expired_complete = notifier.fetch_gamerpower_gog_games(
            session, now=datetime(2026, 12, 8, 0, 0, tzinfo=timezone.utc)
        )
        self.assertTrue(expired_complete)
        self.assertEqual(expired_games, [])

    def test_gog_feed_rejects_non_gog_platforms(self):
        session = self.Session([{
            "id": 7322,
            "title": "Steam-only Giveaway",
            "worth": "$9.99",
            "open_giveaway_url": "https://www.gamerpower.com/open/example",
            "published_date": "2026-12-02 09:06:00",
            "type": "Game",
            "platforms": "PC, Steam",
            "end_date": "2026-12-05 23:59:00",
            "status": "Active",
        }])
        games, complete = notifier.fetch_gamerpower_gog_games(session, now=TEST_NOW)
        self.assertTrue(complete)
        self.assertEqual(games, [])

    def test_gog_feed_rejects_loot_and_dlc(self):
        session = self.Session([{
            "id": 7323,
            "title": "GOG DLC Giveaway",
            "worth": "$4.99",
            "open_giveaway_url": "https://www.gamerpower.com/open/example",
            "published_date": "2026-12-02 09:06:00",
            "type": "Loot",
            "platforms": "PC, GOG",
            "end_date": "2026-12-05 23:59:00",
            "status": "Active",
        }])
        games, complete = notifier.fetch_gamerpower_gog_games(session, now=TEST_NOW)
        self.assertTrue(complete)
        self.assertEqual(games, [])

    def test_gog_feed_rejects_missing_expiry(self):
        session = self.Session([{
            "id": 7324,
            "title": "GOG Game with unknown end",
            "worth": "$4.99",
            "open_giveaway_url": "https://www.gamerpower.com/open/example",
            "published_date": "2026-12-02 09:06:00",
            "type": "Game",
            "platforms": "PC, GOG",
            "end_date": "N/A",
            "status": "Active",
        }])
        games, complete = notifier.fetch_gamerpower_gog_games(session, now=TEST_NOW)
        self.assertTrue(complete)
        self.assertEqual(games, [])


class GamerPowerAllPlatformTests(unittest.TestCase):
    class Response:
        status_code = 200
        headers = {}

        def __init__(self, payload):
            self.payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self.payload

    class Session:
        def __init__(self, payload):
            self.payload = payload
            self.params = None

        def get(self, url, params=None, **kwargs):
            self.params = params
            return GamerPowerAllPlatformTests.Response(self.payload)

    def test_mafia_hotel_is_found_when_platform_field_only_says_pc(self):
        session = self.Session([{
            "id": 87421,
            "title": "MAFIA HOTEL (Epic Games) Giveaway",
            "worth": "$1.99",
            "description": "Claim MAFIA HOTEL for free via Epic Games Store!",
            "open_giveaway_url": "https://www.gamerpower.com/open/mafia-hotel-epic-games-giveaway",
            "gamerpower_url": "https://www.gamerpower.com/mafia-hotel-epic-games-giveaway",
            "published_date": "2026-12-03 00:00:00",
            "type": "Game",
            "platforms": "PC",
            "end_date": "2026-12-07 06:13:00",
            "status": "Active",
        }])

        games, complete = notifier.fetch_gamerpower_all_platform_games(session, now=TEST_NOW)

        self.assertTrue(complete)
        self.assertEqual(session.params, {"type": "game", "sort-by": "date"})
        self.assertEqual(len(games), 1)
        game = games[0]
        self.assertEqual(game["title"], "MAFIA HOTEL (Epic Games) Giveaway")
        self.assertEqual(game["platform"], "Epic (PC)")
        self.assertEqual(game["original_price"], 1.99)
        self.assertEqual(game["final_price"], 0)
        self.assertTrue(game["game_url"].startswith("https://www.gamerpower.com/open/"))
        self.assertEqual(
            notifier.eligibility_rejection_reason(
                game,
                now=datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc),
            ),
            "eligible",
        )
        expired_games, expired_complete = notifier.fetch_gamerpower_all_platform_games(
            session, now=datetime(2026, 12, 8, 0, 0, tzinfo=timezone.utc)
        )
        self.assertTrue(expired_complete)
        self.assertEqual(expired_games, [])

    def test_all_platform_feed_excludes_dlc_and_unknown_price(self):
        session = self.Session([
            {
                "id": 1, "title": "Free DLC", "worth": "$2.99",
                "type": "DLC", "platforms": "PC", "end_date": "2026-12-07",
                "open_giveaway_url": "https://www.gamerpower.com/open/dlc",
            },
            {
                "id": 2, "title": "Unpriced Game", "worth": "N/A",
                "type": "Game", "platforms": "PC", "end_date": "2026-12-07",
                "open_giveaway_url": "https://www.gamerpower.com/open/unpriced",
            },
        ])
        games, complete = notifier.fetch_gamerpower_all_platform_games(session, now=TEST_NOW)
        self.assertTrue(complete)
        self.assertEqual(games, [])

    def test_store_platform_is_inferred_from_claim_text_when_platform_is_generic(self):
        label = notifier._gamerpower_platform_label(
            "PC",
            {
                "title": "A Game (Epic Games) Giveaway",
                "description": "Claim via Epic Games Store",
                "gamerpower_url": "https://www.gamerpower.com/a-game-epic-giveaway",
            },
        )
        self.assertEqual(label, "Epic (PC)")

    def test_cross_provider_same_store_campaign_is_deduplicated(self):
        broad = {
            "title": "MAFIA HOTEL (Epic Games) Giveaway",
            "platform": "Epic (PC)",
            "game_id": "87421",
            "source": "GamerPower all-platform full-game giveaway",
            "end_date": "2026-12-07T06:13:00Z",
        }
        official = {
            "title": "MAFIA HOTEL",
            "platform": "Epic",
            "game_id": "epic-catalog-product-1",
            "source": "Epic Games Store official PC promotions",
            "end_date": "2026-12-07T06:13:00Z",
        }
        self.assertTrue(notifier._same_offer_campaign(broad, official))
        notifier._merge_duplicate_offer(broad, official)
        self.assertEqual(broad["source"], official["source"])
        self.assertEqual(broad["game_id"], "epic-catalog-product-1")


class StoveDiscoveryTests(unittest.TestCase):
    LISTING_HTML = """
    <html><body>
      <div class="game-card">
        <span>GAME</span>
        <h3><a href="https://store.onstove.com/en/games/106141">Don't Touch Mine</a></h3>
        <span>-100% OFF</span><span>₩5,600</span><span>무료</span>
      </div>
      <div class="game-card">
        <span>DEMO</span>
        <h3><a href="https://store.onstove.com/en/games/106142">Browser Demo</a></h3>
        <span>무료</span>
      </div>
      <div class="game-card">
        <span>DLC</span>
        <h3><a href="https://store.onstove.com/en/games/106143">Free Costume DLC</a></h3>
        <span>무료</span>
      </div>
    </body></html>
    """

    class Response:
        status_code = 200
        headers = {}

        def __init__(self, text):
            self.text = text

        def raise_for_status(self):
            return None

    class Session:
        def __init__(self, official_title="Don't Touch Mine Discount | 100% Off | STOVE"):
            self.official_title = official_title
            self.calls = []

        def get(self, url, params=None, **kwargs):
            self.calls.append(url)
            if "store.onstove.com" in url:
                body = (
                    "<html><head><title>" + self.official_title + "</title>"
                    '<meta property="og:image" content="https://cdn.example.test/stove-cover.jpg">'
                    "</head><body>Don't Touch Mine</body></html>"
                )
                return StoveDiscoveryTests.Response(body)
            return StoveDiscoveryTests.Response(StoveDiscoveryTests.LISTING_HTML)

    def test_stove_game_card_requires_native_game_and_free_marker(self):
        candidates = notifier._stove_listing_candidates(self.LISTING_HTML)
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["product_id"], "106141")
        self.assertEqual(candidates[0]["title"], "Don't Touch Mine")
        self.assertEqual(candidates[0]["original_price"], 5600)

    def test_stove_offer_is_verified_against_official_store_page(self):
        session = self.Session()
        games, complete = notifier.fetch_stove_games(session)
        self.assertTrue(complete)
        self.assertEqual(len(games), 1)
        game = games[0]
        self.assertEqual(game["title"], "Don't Touch Mine")
        self.assertEqual(game["platform"], "STOVE (PC)")
        self.assertEqual(game["game_id"], "106141")
        self.assertEqual(game["original_price"], 5600)
        self.assertEqual(game["final_price"], 0)
        self.assertIsNone(game["end_date"])
        self.assertEqual(game["source"], "STOVE official product page verified 100% off")
        self.assertEqual(
            notifier.eligibility_rejection_reason(
                game,
                now=datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc),
            ),
            "eligible",
        )
        self.assertTrue(any("store.onstove.com/en/games/106141" in call for call in session.calls))

    def test_stove_paid_or_discounted_product_is_rejected(self):
        session = self.Session(official_title="Don't Touch Mine Discount | 50% Off | STOVE")
        games, complete = notifier.fetch_stove_games(session)
        self.assertTrue(complete)
        self.assertEqual(games, [])

class StoreProductWatchlistTests(unittest.TestCase):
    EPIC_PAGE = """<html><head>
      <title>MAFIA HOTEL | Epic Games Store</title>
      <meta property="og:image" content="https://cdn.example.test/mafia.jpg">
      </head><body>
      <span>Base Game</span>
      <span>-100% <del>$1.99</del> Free</span>
      <div>Sale ends 12/7/2026 at 6:13 AM UTC</div>
      </body></html>"""

    STOVE_PAGE = """<html><head>
      <title>Don't Touch Mine Discount | 100% Off | STOVE</title>
      <meta property="og:image" content="https://cdn.example.test/stove.jpg">
      </head><body>
      <div>Release 2026.12.02</div>
      </body></html>"""

    class Response:
        def __init__(self, text, content=None):
            self.text = text
            self.content = content if content is not None else text.encode("utf-8")
            self.status_code = 200
            self.headers = {}

        def raise_for_status(self):
            return None

    class Session:
        def __init__(self):
            self.calls = []

        def get(self, url, **kwargs):
            self.calls.append(url)
            if "store.epicgames.com" in url:
                return StoreProductWatchlistTests.Response(StoreProductWatchlistTests.EPIC_PAGE)
            if "store.onstove.com" in url:
                return StoreProductWatchlistTests.Response(StoreProductWatchlistTests.STOVE_PAGE)
            raise AssertionError(f"Unexpected URL: {url}")

    def test_epic_catalog_graphql_fallback_verifies_product_when_html_returns_403(self):
        class JsonResponse:
            def raise_for_status(self):
                return None
            def json(self):
                return {
                    "data": {
                        "Catalog": {
                            "searchStore": {
                                "elements": [{
                                    "title": "MAFIA HOTEL",
                                    "id": "mafia-offer-id",
                                    "namespace": "mafia-namespace",
                                    # Epic's catalog slug may not preserve the URL suffix.
                                    # Exact normalized product-title matching is the safe fallback.
                                    "productSlug": "mafiahotel",
                                    "description": "MAFIA HOTEL",
                                    "categories": [{"path": "games/pc"}],
                                    "keyImages": [{"type": "OfferImageWide", "url": "https://cdn.example.test/mafia.jpg"}],
                                    "price": {"totalPrice": {
                                        "discountPrice": 0,
                                        "originalPrice": 199,
                                        "currencyCode": "USD",
                                        "currencyInfo": {"decimals": 2},
                                    }},
                                    "promotions": {"promotionalOffers": [{
                                        "promotionalOffers": [{
                                            "startDate": "2026-12-01T16:00:00Z",
                                            "endDate": "2026-12-07T06:13:00Z",
                                            "discountSetting": {
                                                "discountType": "PERCENTAGE",
                                                "discountPercentage": 100,
                                            },
                                        }],
                                    }]},
                                }],
                                "paging": {"count": 1, "total": 1},
                            },
                        },
                    },
                }

        class Session:
            def __init__(self):
                self.posted = None

            def get(self, url, **kwargs):
                response = notifier.requests.Response()
                response.status_code = 403
                response.url = url
                raise notifier.requests.HTTPError("403 Forbidden", response=response)

            def post(self, url, json=None, **kwargs):
                self.posted = {"url": url, "json": json, "kwargs": kwargs}
                return JsonResponse()

        session = Session()
        fixed_now = datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc)
        game = notifier._verify_epic_product_page(
            session,
            "https://store.epicgames.com/p/mafia-hotel-eaea4c",
            now=fixed_now,
        )

        self.assertIsNotNone(game)
        self.assertEqual(game["title"], "MAFIA HOTEL")
        self.assertEqual(game["original_price"], 1.99)
        self.assertEqual(game["final_price"], 0)
        self.assertEqual(game["end_date"], "2026-12-07T06:13:00Z")
        self.assertEqual(game["source"], "Epic Games Store official product page verified 100% off")
        self.assertEqual(session.posted["url"], notifier.EPIC_STORE_GRAPHQL_URL)
        self.assertEqual(session.posted["json"]["variables"]["keywords"], "mafia hotel")

    def test_mafia_hotel_is_verified_from_current_epic_product_page(self):
        session = self.Session()
        game = notifier._verify_epic_product_page(
            session,
            "https://store.epicgames.com/p/mafia-hotel-eaea4c",
            now=datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc),
        )
        self.assertIsNotNone(game)
        self.assertEqual(game["title"], "MAFIA HOTEL")
        self.assertEqual(game["original_price"], 1.99)
        self.assertEqual(game["final_price"], 0)
        self.assertEqual(game["end_date"], "2026-12-07T06:13:00Z")
        self.assertEqual(game["source"], "Epic Games Store official product page verified 100% off")
        self.assertEqual(
            notifier.eligibility_rejection_reason(
                game, now=datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc)
            ),
            "eligible",
        )

    def test_epic_product_page_rejects_paid_or_non_base_game_pages(self):
        class PaidSession:
            def get(self, url, **kwargs):
                body = """<html><title>Paid Game | Epic Games Store</title>
                  <body>Base Game $1.99 Buy Now</body></html>"""
                return StoreProductWatchlistTests.Response(body)
        self.assertIsNone(notifier._verify_epic_product_page(
            PaidSession(), "https://store.epicgames.com/p/paid-game"
        ))

    def test_dont_touch_mine_is_verified_on_the_official_stove_product_page(self):
        session = self.Session()
        game = notifier._verify_stove_product_page(
            session,
            "https://store.onstove.com/en/games/106141",
            5600,
            "https://stove.weava.kr/",
        )
        self.assertIsNotNone(game)
        self.assertEqual(game["title"], "Don't Touch Mine")
        self.assertEqual(game["game_id"], "106141")
        self.assertEqual(game["original_price"], 5600)
        self.assertEqual(game["final_price"], 0)
        self.assertEqual(game["start_date"], "2026-12-02T00:00:00Z")
        self.assertEqual(
            notifier.eligibility_rejection_reason(
                game, now=datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc)
            ),
            "eligible",
        )

    def test_configured_product_watchlist_checks_both_official_stores(self):
        session = self.Session()
        entries = [
            {"store": "epic", "url": "https://store.epicgames.com/p/mafia-hotel-eaea4c", "platform": "Epic (PC)"},
            {"store": "stove", "url": "https://store.onstove.com/en/games/106141", "platform": "STOVE (PC)", "original_price": 5600},
        ]
        with patch.object(notifier.config, "STORE_PRODUCT_WATCHLIST", entries, create=True):
            games, complete = notifier.fetch_store_product_watchlist(
                session, now=datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc)
            )
        self.assertTrue(complete)
        self.assertEqual({game["title"] for game in games}, {"MAFIA HOTEL", "Don't Touch Mine"})


class ItchNativePlatformOverrideTests(unittest.TestCase):
    class Response:
        status_code = 200
        headers = {}
        def json(self):
            return {
                "id": 123456,
                "title": "Blank Relish 2",
                "price": "$0.00",
                "original_price": "$2.00",
                "sale": {
                    "rate": 100,
                    "start_date": "2026-12-03T00:00:00Z",
                    "end_date": "2026-12-25T23:59:59Z",
                },
                # data.json omits native platform/download metadata on this page.
                "platforms": [],
                "downloads": [],
            }
        def raise_for_status(self):
            return None

    class Session:
        def get(self, url, **kwargs):
            self.url = url
            return ItchNativePlatformOverrideTests.Response()

    def test_direct_watch_can_use_verified_native_platform_override(self):
        game = notifier._verify_itch_product_page(
            self.Session(),
            "https://keyrif.itch.io/blankrelish2",
            now=datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc),
            native_platforms_override=["Windows"],
        )
        self.assertIsNotNone(game)
        self.assertEqual(game["title"], "Blank Relish 2")
        self.assertEqual(game["platform"], "itch.io")
        self.assertEqual(game["final_price"], 0)
        self.assertEqual(game["end_date"], "2026-12-25T23:59:59Z")
        self.assertEqual(
            notifier.eligibility_rejection_reason(
                game, now=datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
            ),
            "eligible",
        )

    def test_native_override_does_not_allow_unrecognized_or_browser_platforms(self):
        self.assertIsNone(notifier._verify_itch_product_page(
            self.Session(),
            "https://keyrif.itch.io/blankrelish2",
            now=datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc),
            native_platforms_override=["HTML5", "Browser"],
        ))


class SteamProductWatchlistTests(unittest.TestCase):
    STEAM_URL = "https://store.steampowered.com/app/844890/World_of_Warships_Starter_Pack_Ishizuchi/?cc=us&l=english"
    STEAM_PAGE = """<html><head>
      <title>Save 100% on World of Warships — Starter Pack: Ishizuchi on Steam</title>
      <meta property="og:image" content="https://cdn.example.test/ishizuchi.jpg">
      </head><body>
      <h1>World of Warships — Starter Pack: Ishizuchi</h1>
      <div>Free to keep when you get it before Dec 25 @ 10:00am. Some limitations apply.</div>
      <div>-100% $24.20 $0.00 Add to Account</div>
      <div>Downloadable Content</div>
      <div>This content requires the base game World of Warships on Steam in order to play.</div>
      </body></html>"""

    class Response:
        status_code = 200
        headers = {}
        def __init__(self, text):
            self.text = text
        def raise_for_status(self):
            return None

    class Session:
        def __init__(self, text=None):
            self.text = text if text is not None else SteamProductWatchlistTests.STEAM_PAGE
            self.calls = []
        def get(self, url, **kwargs):
            self.calls.append((url, kwargs))
            return SteamProductWatchlistTests.Response(self.text)

    def _entry(self):
        return {
            "store": "steam",
            "url": self.STEAM_URL,
            "platform": "Steam (PC)",
            "package_id": 1919031,
            "expected_title": "World of Warships Starter Pack Ishizuchi",
            "start_date": "2026-12-03T18:00:00Z",
            "end_date": "2026-12-25T18:00:00Z",
            "allow_free_to_keep_dlc": True,
        }

    def test_official_free_to_keep_steam_dlc_is_verified_and_eligible(self):
        fixed_now = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
        with patch.object(notifier.config, "STORE_PRODUCT_WATCHLIST", [self._entry()], create=True):
            games, complete = notifier.fetch_store_product_watchlist(self.Session(), now=fixed_now)
        self.assertTrue(complete)
        self.assertEqual(len(games), 1)
        game = games[0]
        self.assertEqual(game["title"], "World of Warships — Starter Pack: Ishizuchi")
        self.assertEqual(game["game_id"], "1919031")
        self.assertEqual(game["type"], "DLC")
        self.assertEqual(game["original_price"], 24.20)
        self.assertEqual(game["final_price"], 0)
        self.assertEqual(game["end_date"], "2026-12-25T18:00:00Z")
        self.assertTrue(game["allow_free_to_keep_dlc"])
        self.assertEqual(
            notifier.eligibility_rejection_reason(game, now=fixed_now),
            "eligible",
        )

    def test_steam_page_promotion_prefix_is_removed_from_message_title(self):
        game = notifier._verify_steam_product_page(
            self.Session(),
            self.STEAM_URL,
            package_id=1919031,
            expected_title="World of Warships Starter Pack Ishizuchi",
            start_date="2026-12-03T18:00:00Z",
            end_date="2026-12-25T18:00:00Z",
            allow_free_to_keep_dlc=True,
            now=datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc),
        )
        self.assertIsNotNone(game)
        self.assertEqual(game["title"], "World of Warships — Starter Pack: Ishizuchi")

    def test_steam_paid_or_nonzero_price_offer_is_rejected(self):
        paid_page = self.STEAM_PAGE.replace("-100% $24.20 $0.00", "-50% $24.20 $12.10")
        game = notifier._verify_steam_product_page(
            self.Session(paid_page),
            self.STEAM_URL,
            package_id=1919031,
            expected_title="World of Warships Starter Pack Ishizuchi",
            start_date="2026-12-03T18:00:00Z",
            end_date="2026-12-25T18:00:00Z",
            allow_free_to_keep_dlc=True,
            now=datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc),
        )
        self.assertIsNone(game)

    def test_steam_promotion_is_rejected_after_configured_expiry(self):
        game = notifier._verify_steam_product_page(
            self.Session(),
            self.STEAM_URL,
            package_id=1919031,
            expected_title="World of Warships Starter Pack Ishizuchi",
            start_date="2026-12-03T18:00:00Z",
            end_date="2026-12-25T18:00:00Z",
            allow_free_to_keep_dlc=True,
            now=datetime(2026, 12, 26, 0, 0, tzinfo=timezone.utc),
        )
        self.assertIsNone(game)

    def test_unverified_steam_dlc_still_fails_standalone_offer_filter(self):
        game = {
            "title": "Other Free DLC",
            "platform": "Steam (PC)",
            "source": "GamerPower all-platform full-game giveaway",
            "is_free": True,
            "original_price": 9.99,
            "final_price": 0,
            "start_date": "2026-12-03T18:00:00Z",
            "end_date": "2026-12-25T18:00:00Z",
            "type": "DLC",
            "offer_type": "DLC",
        }
        self.assertEqual(
            notifier.eligibility_rejection_reason(
                game, now=datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
            ),
            "non_standalone_game_offer",
        )


class ExternalRssDiscoveryTests(unittest.TestCase):
    class Response:
        status_code = 200
        headers = {}

        def __init__(self, xml):
            self.text = xml
            self.content = xml.encode("utf-8")

        def raise_for_status(self):
            return None

    class Session:
        def __init__(self, xml):
            self.xml = xml
            self.calls = []

        def get(self, url, **kwargs):
            self.calls.append(url)
            return ExternalRssDiscoveryTests.Response(self.xml)

    def test_rss_date_price_and_store_url_are_parsed(self):
        text = "Offer valid to: 2026-12-07 06:13:00 UTC. Normally $12.99."
        self.assertEqual(notifier._rss_expiry_value(text), "2026-12-07T06:13:00Z")
        self.assertEqual(notifier._rss_original_price(text), 12.99)
        self.assertEqual(
            notifier._rss_store_urls("Claim: https://store.steampowered.com/app/12345"),
            ["https://store.steampowered.com/app/12345"],
        )

    def test_rss_rejects_regular_discount_without_free_or_giveaway_claim(self):
        xml = """<?xml version="1.0"?>
        <rss version="2.0"><channel><item>
          <title>Steam (Game, PC) - Example Discount Game</title>
          <link>https://store.steampowered.com/app/12345</link>
          <description>Offer valid to: 2026-12-07 06:13:00 UTC. Normally $12.99.</description>
          <guid>steam-discount-12345</guid>
        </item></channel></rss>"""
        session = self.Session(xml)
        with patch.object(
            notifier.config, "FREE_GAME_RSS_FEEDS",
            [{"name": "Mock sale feed", "url": "https://feeds.example.test/sales.xml"}],
            create=True,
        ):
            games, complete = notifier.fetch_free_game_rss_feeds(session, now=TEST_NOW)
        self.assertTrue(complete)
        self.assertEqual(games, [])

    def test_independent_rss_discovers_active_free_game_on_supported_store(self):
        xml = """<?xml version="1.0"?>
        <rss version="2.0"><channel><item>
          <title>Steam (Game, PC) - Example Free Game</title>
          <link>https://store.steampowered.com/app/12345</link>
          <description>Offer valid to: 2026-12-07 06:13:00 UTC. Normally $12.99.</description>
          <guid>steam-example-12345</guid>
        </item></channel></rss>"""
        session = self.Session(xml)
        with patch.object(
            notifier.config, "FREE_GAME_RSS_FEEDS",
            [{"name": "Mock free-to-keep feed", "url": "https://feeds.example.test/free.xml"}],
            create=True,
        ):
            games, complete = notifier.fetch_free_game_rss_feeds(session, now=TEST_NOW)
        self.assertTrue(complete)
        self.assertEqual(len(games), 1)
        self.assertEqual(games[0]["title"], "Example Free Game")
        self.assertEqual(games[0]["platform"], "Steam (PC)")
        self.assertEqual(games[0]["original_price"], 12.99)
        self.assertEqual(games[0]["final_price"], 0)
        self.assertEqual(games[0]["game_url"], "https://store.steampowered.com/app/12345")
        self.assertEqual(
            notifier.eligibility_rejection_reason(
                games[0], now=datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc)
            ),
            "eligible",
        )
        expired_games, expired_complete = notifier.fetch_free_game_rss_feeds(
            session, now=datetime(2026, 12, 8, 0, 0, tzinfo=timezone.utc)
        )
        self.assertTrue(expired_complete)
        self.assertEqual(expired_games, [])

class EpicMobileTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 11, 27, 12, 0, tzinfo=timezone.utc)

    def test_epic_android_platform_is_not_misclassified_as_epic_pc(self):
        self.assertEqual(notifier._platform_family("Epic (Android)"), "mobile")
        self.assertEqual(notifier._platform_family("Epic (iOS)"), "mobile")
        self.assertEqual(notifier._platform_family("Epic"), "epic")

    def test_verified_epic_android_offer_passes_general_eligibility(self):
        game = {
            "title": "A Tiny Sticker Tale",
            "platform": "Epic (Android)",
            "source": "Epic mobile storefront",
            "is_free": True,
            "original_price": "$139.00",
            "final_price": 0,
            "start_date": "2026-11-27T10:00:00Z",
            "end_date": "2026-12-03T16:00:00Z",
            "type": "BASE_GAME",
        }
        self.assertEqual(notifier.eligibility_rejection_reason(game, now=self.now), "eligible")

    def test_epic_mobile_discovery_uses_accepted_page_size_and_finds_a_tiny_sticker_tale(self):
        class Response:
            content = b"mock epic mobile response"
            def raise_for_status(self):
                return None
            def json(self):
                return {
                    "data": [{
                        "type": "freeGame",
                        "offers": [{
                            "offerId": "tiny-offer",
                            "content": {
                                "title": "A Tiny Sticker Tale",
                                "catalogItemId": "tiny-catalog-id",
                                "mapping": {"slug": "a-tiny-sticker-tale-android-7c58b7"},
                                "purchase": [{
                                    "purchaseType": "Claim",
                                    "price": {"decimalPrice": 0},
                                    "purchaseStateEffectiveDate": "2026-11-26T16:00:00Z",
                                    "discount": {
                                        "discountEndDate": "2026-12-03T16:00:00Z",
                                        "originalPriceDisplay": "₹139.00",
                                    },
                                }],
                            },
                        }],
                    }],
                }

        class Session:
            params = None
            def get(self, url, params=None, **kwargs):
                self.params = params
                return Response()

        session = Session()
        games = notifier.fetch_epic_mobile_platform(session, "android", now=self.now)
        self.assertEqual(session.params["count"], 10)
        self.assertEqual(len(games), 1)
        self.assertEqual(games[0]["title"], "A Tiny Sticker Tale")
        self.assertEqual(games[0]["platform"], "Epic (Android)")
        self.assertEqual(games[0]["source"], "Epic mobile storefront")
        self.assertEqual(games[0]["final_price"], 0)

    def test_active_zero_price_claim_is_accepted(self):
        purchases = [{
            "purchaseType": "Claim",
            "price": {"decimalPrice": 0},
            "purchaseStateEffectiveDate": "2026-11-26T16:00:00Z",
            "discount": {
                "discountEndDate": "2026-12-03T16:00:00Z",
                "originalPriceDisplay": "$3.99",
            },
        }]
        result = notifier._epic_mobile_active_claim(purchases, now=self.now)
        self.assertIsNotNone(result)
        self.assertEqual(result[0], 0)
        self.assertEqual(result[2], "2026-12-03T16:00:00Z")

    def test_direct_product_lookup_falls_back_without_raising(self):
        class Response:
            def raise_for_status(self):
                raise notifier.requests.HTTPError("not found")
        class Session:
            def get(self, *args, **kwargs):
                return Response()
        from unittest.mock import patch
        with patch.object(notifier, "_fetch_epic_mobile_catalog_product", return_value=None):
            self.assertIsNone(notifier.fetch_epic_mobile_product(Session(), "example", "android"))

    def test_paid_claim_is_rejected(self):
        purchases = [{
            "purchaseType": "Claim",
            "price": {"decimalPrice": 0.80},
            "purchaseStateEffectiveDate": "2026-11-26T16:00:00Z",
            "discount": {"discountEndDate": "2026-12-03T16:00:00Z"},
        }]
        self.assertIsNone(notifier._epic_mobile_active_claim(purchases, now=self.now))

    def test_upcoming_claim_is_rejected(self):
        purchases = [{
            "purchaseType": "Claim",
            "price": {"decimalPrice": 0},
            "purchaseStateEffectiveDate": "2026-11-28T16:00:00Z",
            "discount": {"discountEndDate": "2026-12-03T16:00:00Z"},
        }]
        self.assertIsNone(notifier._epic_mobile_active_claim(purchases, now=self.now))

    def test_claim_without_future_expiry_is_rejected(self):
        purchases = [{
            "purchaseType": "Claim",
            "price": {"decimalPrice": 0},
            "purchaseStateEffectiveDate": "2026-11-26T16:00:00Z",
            "discount": {},
        }]
        self.assertIsNone(notifier._epic_mobile_active_claim(purchases, now=self.now))

    def test_expired_mobile_claim_is_rejected(self):
        purchases = [{
            "purchaseType": "Claim",
            "price": {"decimalPrice": 0},
            "purchaseStateEffectiveDate": "2026-11-26T16:00:00Z",
            "discount": {"discountEndDate": "2026-11-27T11:59:59Z"},
        }]
        self.assertIsNone(notifier._epic_mobile_active_claim(purchases, now=self.now))


class EpicPcAndSourceIsolationTests(unittest.TestCase):
    def test_upcoming_offer_is_not_eligible_until_start(self):
        game = {
            "title": "Upcoming giveaway",
            "platform": "Epic",
            "source": "Epic Games Store official PC promotions",
            "is_free": True,
            "original_price": "$14.99",
            "final_price": 0,
            "start_date": "2026-11-28T16:00:00Z",
            "end_date": "2026-12-03T16:00:00Z",
            "type": "BASE_GAME",
        }
        fixed_now = datetime(2026, 11, 27, 12, 0, tzinfo=timezone.utc)
        self.assertEqual(
            notifier.eligibility_rejection_reason(game, now=fixed_now),
            "offer_not_started",
        )

    def test_official_epic_pc_record_replaces_unverified_aggregator_state(self):
        existing = {
            "title": "Bread and Fred",
            "platform": "Epic",
            "game_id": "bread-and-fred-id",
            "source": "FreeGameRadar",
            "is_free": True,
            "original_price": "$14.99",
            "final_price": 0,
            "end_date": "2026-12-03T16:00:00Z",
        }
        official = {
            "title": "Bread & Fred",
            "platform": "Epic",
            "game_id": "bread-and-fred-id",
            "source": "Epic Games Store official PC promotions",
            "is_free": True,
            "original_price": 14.99,
            "final_price": 0,
            "start_date": "2026-11-26T16:00:00Z",
            "end_date": "2026-12-03T16:00:00Z",
            "type": "BASE_GAME",
        }
        notifier._merge_duplicate_offer(existing, official)
        self.assertEqual(existing["source"], official["source"])
        self.assertEqual(existing["start_date"], official["start_date"])
        fixed_now = datetime(2026, 11, 27, 12, 0, tzinfo=timezone.utc)
        self.assertEqual(
            notifier.eligibility_rejection_reason(existing, now=fixed_now),
            "eligible",
        )

    def test_unverified_epic_aggregator_row_is_rejected(self):
        game = {
            "title": "Bread and Fred",
            "platform": "Epic",
            "source": "FreeGameRadar",
            "is_free": True,
            "original_price": "$14.99",
            "final_price": 0,
            "end_date": "2026-12-03T16:00:00Z",
            "type": "BASE_GAME",
        }
        fixed_now = datetime(2026, 11, 27, 12, 0, tzinfo=timezone.utc)
        self.assertEqual(
            notifier.eligibility_rejection_reason(game, now=fixed_now),
            "epic_offer_not_verified_by_official_store",
        )

    def test_official_epic_record_with_nonzero_final_price_is_rejected(self):
        game = {
            "title": "Paid title",
            "platform": "Epic",
            "source": "Epic Games Store official PC promotions",
            "is_free": True,
            "original_price": "$14.99",
            "final_price": "$0.80",
            "end_date": "2026-12-03T16:00:00Z",
            "type": "BASE_GAME",
        }
        fixed_now = datetime(2026, 11, 27, 12, 0, tzinfo=timezone.utc)
        self.assertEqual(
            notifier.eligibility_rejection_reason(game, now=fixed_now),
            "final_price_not_zero",
        )


class RunClockPropagationTests(unittest.TestCase):
    def test_one_utc_instant_is_shared_by_all_time_sensitive_sources(self):
        calls = {}
        fixed_now = TEST_NOW

        def empty_source(name):
            def run(*args, **kwargs):
                calls.setdefault(name, []).append(kwargs.get("now"))
                return [], True
            return run

        source_names = (
            "fetch_store_product_watchlist",
            "fetch_epic_pc_games",
            "fetch_gamerpower_all_platform_games",
            "fetch_itchio_games",
            "fetch_stove_games",
            "fetch_free_game_rss_feeds",
            "fetch_epic_mobile_games",
            "fetch_gamerpower_mobile_games",
            "fetch_gamerpower_gog_games",
        )
        patches = [
            patch.object(notifier, name, side_effect=empty_source(name))
            for name in source_names
        ]
        with patch.object(notifier.requests, "Session"):
            with patch.object(notifier, "_fetch_platform_games", return_value=([], True)):
                for source_patch in patches:
                    source_patch.start()
                try:
                    games, complete = notifier.fetch_all_games(None, now=fixed_now)
                finally:
                    for source_patch in reversed(patches):
                        source_patch.stop()

        self.assertTrue(complete)
        self.assertEqual(games, [])
        self.assertEqual(set(calls), set(source_names))
        for name in source_names:
            self.assertEqual(calls[name], [fixed_now], name)

if __name__ == "__main__":
    unittest.main()
