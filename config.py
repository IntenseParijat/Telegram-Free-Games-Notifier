"""User-editable settings for the FreeGameRadar Telegram notifier.

Edit this file to control first-run behaviour, schedule, message footer, and fields.
Keep all credentials in GitHub Actions Secrets, never in this file.
"""

# First run:
# True  = post all currently free listings on the first run.
# False = silently save the current catalogue as the baseline; post future additions only.
SEND_EXISTING_ON_FIRST_RUN = True

# Actual GitHub Actions schedule is configured in .github/workflows/notifier.yml.
# GitHub scheduled workflows use a cron expression; edit that file to change it.
# This value is informational only and is retained for compatibility.
RUN_INTERVAL_HOURS = 6

# Custom Telegram footer. Use "" to hide either line.
TELEGRAM_CHANNEL_TAG = "@IntenseGaming"
TELEGRAM_FOOTER = "Powered By [Intense Network](t.me/IntenseNetwork)"

# Optional direct product monitors. Each entry is rechecked against the live
# store page on every run; a watchlist entry alone never makes a game eligible.
# Add store products here when a store's general discovery feeds are incomplete.
STORE_PRODUCT_WATCHLIST = [
    {
        "store": "epic",
        "url": "https://store.epicgames.com/p/mafia-hotel-eaea4c",
        "platform": "Epic (PC)",
    },
    {
        "store": "stove",
        "url": "https://store.onstove.com/en/games/106141",
        "platform": "STOVE (PC)",
        "original_price": 5600,
        "currency": "KRW",
        "discovery_url": "https://stove.weava.kr/",
    },
    {
        "store": "itch",
        "url": "https://garagemonke.itch.io/rulebound",
    },
    {
        "store": "itch",
        "url": "https://babi-electric.itch.io/ba-bi",
    },
    {
        "store": "itch",
        "url": "https://soyer.itch.io/lonely-in-the-winter",
    },
    {
        "store": "itch",
        "url": "https://keyrif.itch.io/blankrelish2",
        # The official itch.io downloadable-Windows index lists this product,
        # but its data.json endpoint omits native build metadata.
        "native_platforms": ["Windows"],
    },
    {
        "store": "steam",
        "url": "https://store.steampowered.com/app/844890/World_of_Warships_Starter_Pack_Ishizuchi/?cc=us&l=english",
        "platform": "Steam (PC)",
        "package_id": 1919031,
        "expected_title": "World of Warships Starter Pack Ishizuchi",
        "start_date": "2026-12-03T18:00:00Z",
        "end_date": "2026-12-25T18:00:00Z",
        "allow_free_to_keep_dlc": True,
    },
]

# Independent RSS discovery feeds. Every entry still passes full-game,
# original-price, current-expiry and (where supported) official-store checks.
FREE_GAME_RSS_FEEDS = [
    {
        "name": "LootScraper all-platform",
        "url": "https://feed.eikowagenknecht.com/lootscraper.xml",
    },
    {
        "name": "SaveSpawn free-to-keep",
        "url": "https://savespawn.com/free.xml",
    },
]

# Caption fields. Only description, image and platform are rendered.
# The caption always follows: title, description, platform, claim link,
# offer expiry, then footer. Category, discount and price metadata stay hidden.
DISPLAY_FIELDS = {
    "description": True,
    "image": True,
    "platform": True,
    "category": False,
    "discount_percent": False,
    "original_price": False,
    "final_price": False,
    "discount_price": False,
    "currency": False,
    "start_date": False,
    "end_date": False,
    "is_free": False,
    "game_id": False,
    "id": False,
    "created_at": False,
    "updated_at": False,
}
