import os
import asyncio
import logging
import math
import time
from datetime import datetime, timezone

import aiohttp
from aiohttp import web

from security_test import check_security, security_summary
from lp_test import check_lp_status, lp_status_text
from sell_route_test import check_sell_route, sell_route_text
from tracker.integration import deliver_pending_notifications, drain_tracking_tasks, resume_pending_tracking, schedule_tracking
from tracker.database import TrackerDatabase
from tracker.market_monitor import market_cap_monitor


# ============================================================
# CONFIGURATION
# ============================================================

TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]

MIN_MC = float(os.getenv("MIN_MC", "25000"))
MAX_MC = float(os.getenv("MAX_MC", "500000"))
MIN_LIQ = float(os.getenv("MIN_LIQUIDITY", "10000"))
MIN_VOL = float(os.getenv("MIN_VOLUME", "5000"))
MIN_VOL_5M = float(os.getenv("MIN_VOL_5M", "3000"))
MIN_SCORE = int(os.getenv("MIN_SCORE", "80"))

MIN_BUY_PRESSURE = float(
    os.getenv("MIN_BUY_PRESSURE", "60")
)

MIN_MOMENTUM = float(
    os.getenv("MIN_MOMENTUM", "10")
)

POLL_SECONDS = max(
    30,
    int(os.getenv("POLL_SECONDS", "120"))
)

# getUpdates permits only one active long-polling consumer per bot token.
# Keep /start and /help enabled for the public bot presentation. The scanner GitHub Actions workflow is manual-only to avoid a second production poller.
ENABLE_TELEGRAM_COMMAND_POLLING = (
    os.getenv("ENABLE_TELEGRAM_COMMAND_POLLING", "true").strip().lower()
    in {"1", "true", "yes", "on"}
)

BASE = "https://api.dexscreener.com"
HEAD = {}

# DexScreener token endpoint supports batches of up to 30 addresses.
BATCH_SIZE = 30

# Keep candidates for up to 30 minutes after their last appearance
# in the latest token-profile feed.
CANDIDATE_TTL_SECONDS = 30 * 60

# Bound memory usage.
MAX_CANDIDATES = 500

# In-memory candidate tracking.
# address -> last time seen in the profile feed
candidates = {}

# Tokens for which a Telegram alert was successfully sent.
alerted = set()

# Round-robin cursor for processing tracked candidates.
candidate_cursor = 0


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)


# ============================================================
# HEALTH SERVER
# ============================================================

async def health(request):
    return web.Response(
        text="FOMO 10X Scanner is running",
        status=200,
    )


async def start_health_server():
    port = int(os.getenv("PORT", "3000"))

    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/health", health)

    runner = web.AppRunner(app)
    await runner.setup()

    site = web.TCPSite(
        runner,
        "0.0.0.0",
        port,
    )

    await site.start()

    logging.info(
        "Health server listening on port %s",
        port,
    )

    return runner


# ============================================================
# HTTP HELPERS
# ============================================================

async def get(session, path, params=None):
    """Fetch DexScreener data, respecting short rate-limit retry windows."""
    for attempt in range(3):
        async with session.get(
            BASE + path,
            headers=HEAD,
            params=params,
            timeout=20,
        ) as response:
            if response.status == 429:
                body = (await response.text())[:500]
                if attempt == 2:
                    raise RuntimeError(f"DexScreener HTTP 429 after retries: {body}")
                retry_after = response.headers.get("Retry-After", "")
                try:
                    delay = max(1.0, min(30.0, float(retry_after)))
                except (TypeError, ValueError):
                    delay = 5.0 * (attempt + 1)
                logging.warning(
                    "DexScreener rate limited %s; retrying in %.1fs (attempt %s/3)",
                    path, delay, attempt + 1,
                )
                await asyncio.sleep(delay)
                continue

            if response.status >= 400:
                body = (await response.text())[:500]
                raise RuntimeError(f"DexScreener HTTP {response.status}: {body}")

            try:
                return await response.json()
            except (aiohttp.ContentTypeError, ValueError) as exc:
                body = (await response.text())[:500]
                raise RuntimeError(
                    f"DexScreener returned invalid JSON for {path}: {body}"
                ) from exc

    raise RuntimeError(f"DexScreener request failed after retries: {path}")


async def send_telegram_message(session, chat_id, message):
    """Send a Telegram message to the supplied chat."""
    url = (
        "https://api.telegram.org/"
        f"bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    )

    async with session.post(
        url,
        json={
            "chat_id": chat_id,
            "text": message,
            "disable_web_page_preview": False,
        },
        timeout=20,
    ) as response:

        result = await response.json()

        if response.status >= 400 or not result.get("ok"):
            raise RuntimeError(
                f"Telegram sendMessage failed ({response.status}): {result}"
            )


async def tg(session, message):
    # Preserve the existing scanner-alert destination.
    await send_telegram_message(session, TELEGRAM_CHAT_ID, message)


async def register_telegram_commands(session):
    """Publish supported commands in Telegram's default and private-chat menus."""
    url = (
        "https://api.telegram.org/"
        f"bot{TELEGRAM_BOT_TOKEN}/setMyCommands"
    )
    commands = [
        {"command": "start", "description": "Open FOMO 10X Scanner"},
        {"command": "help", "description": "View scanner guide and commands"},
        {"command": "tracker", "description": "View current test progress"},
        {"command": "tracker_full", "description": "View detailed tracker status"},
    ]

    # Set the default command list first, then explicitly set private chats.
    # Menu registration is presentation-only and must never interrupt scanning.
    for payload in (
        {"commands": commands},
        {
            "commands": commands,
            "scope": {"type": "all_private_chats"},
        },
    ):
        try:
            async with session.post(
                url,
                json=payload,
                timeout=20,
            ) as response:
                result = await response.json()
                if response.status >= 400 or not result.get("ok"):
                    raise RuntimeError(
                        f"Telegram setMyCommands failed ({response.status}): {result}"
                    )
                logging.info(
                    "Telegram command menu registered successfully for scope %s",
                    payload.get("scope", {"type": "default"}),
                )
        except Exception:
            logging.exception("Could not register Telegram command menu for scope %s", payload.get("scope", {"type": "default"}))


def telegram_command_response(text):
    """Return a reply for supported bot commands, otherwise None."""
    if not text:
        return None

    command = text.strip().split(maxsplit=1)[0].lower()
    command = command.split("@", 1)[0]

    if command == "/start":
        return (
            "🚀 Welcome to FOMO 10X Scanner!\n\n"
            "FOMO 10X is an automated Solana memecoin scanning and research platform.\n\n"
            "It monitors market cap, liquidity, trading volume, buying pressure, momentum and token security to identify potential opportunities.\n\n"
            "Features include:\n"
            "📡 Automated token scanning and watch alerts.\n"
            "📊 Performance tracking through our 100-token testing cohorts.\n"
            "🧠 Narrative and attention research to help evaluate emerging tokens.\n"
            "🔐 Token security, liquidity-pool and sell-route checks.\n\n"
            "Use /help to explore the platform.\n\n"
            "FOMO 10X — Scan. Track. Research."
        )

    if command in {"/tracker", "/tracker_full"}:
        try:
            database = TrackerDatabase(timeout_seconds=2.0)
            test_number = database.current_test_number()
            count = database.count()
            remaining = max(0, 100 - count)
            return (
                f"📊 FOMO 10X TRACKER STATUS\\n\\n"
                f"Active test: Test {test_number}\\n"
                f"Progress: {count}/100 qualified tokens\\n"
                f"Remaining: {remaining}\\n"
                f"Status: {'COMPLETE — awaiting report/export' if count >= 100 else 'COLLECTING'}\\n\\n"
                "Previous completed test history is preserved. This command is read-only."
            )
        except Exception:
            logging.exception("Could not read tracker status for Telegram command")
            return "⚠️ Tracker status is temporarily unavailable. The scanner is continuing to run."

    if command == "/help":
        return (
            "🚀 FOMO 10X Scanner — Help\\n\\n"
            "FOMO 10X is an automated Solana memecoin scanning and research platform.\\n\\n"
            "CORE FEATURES\\n\\n"
            "1. 📡 AUTOMATED SCANNER\\n"
            "Automatically monitors Solana tokens and sends filtered alerts containing:\\n"
            "• Market cap\\n"
            "• Liquidity\\n"
            "• 24-hour trading volume\\n"
            "• Buying pressure\\n"
            "• 5-minute momentum\\n"
            "• Scanner score\\n\\n"
            "2. 📊 PERFORMANCE TRACKER\\n"
            "Records qualified tokens in 100-token testing cohorts and monitors their market-cap performance over time.\\n\\n"
            "3. 🧠 NARRATIVE & ATTENTION RESEARCH\\n"
            "Designed to evaluate token narratives, emerging trends and market attention as an additional research layer.\\n\\n"
            "4. 🔐 TOKEN SECURITY\\n"
            "Checks token authorities, liquidity-pool status and sell-route availability.\\n\\n"
            "COMMANDS\\n"
            "/start — Welcome message\\n"
            "/help — Platform guide\\n"
            "/tracker — Current test progress\\n"
            "/tracker_full — Detailed tracker status\\n\\n"
            "Scanner alerts and tracking operate automatically. No manual buy or sell commands are available.\\n\\n"
            "FOMO 10X — Scan. Track. Research."
        )

    return None


async def telegram_command_listener(session):
    """Poll Telegram updates and answer /start and /help commands."""
    updates_url = (
        "https://api.telegram.org/"
        f"bot{TELEGRAM_BOT_TOKEN}/getUpdates"
    )
    offset = None

    while True:
        try:
            params = {"timeout": 25}
            if offset is not None:
                params["offset"] = offset

            async with session.get(
                updates_url,
                params=params,
                timeout=aiohttp.ClientTimeout(total=35),
            ) as response:
                payload = await response.json()

                if response.status >= 400 or not payload.get("ok"):
                    # A configured webhook prevents getUpdates polling.
                    # Do not silently delete or replace an existing webhook.
                    logging.error(
                        "Telegram command polling failed (%s): %s",
                        response.status,
                        payload,
                    )
                    await asyncio.sleep(5)
                    continue

            for update in payload.get("result", []):
                message = update.get("message") or update.get("edited_message")

                if message:
                    chat = message.get("chat") or {}
                    chat_id = chat.get("id")
                    reply = telegram_command_response(message.get("text", ""))

                    if chat_id is not None and reply:
                        await send_telegram_message(session, chat_id, reply)
                        logging.info(
                            "Answered Telegram command in chat %s",
                            chat_id,
                        )

                # Advance only after handling this update so a failed reply
                # can be retried instead of silently skipped.
                offset = max(offset or 0, int(update["update_id"]) + 1)

        except asyncio.CancelledError:
            raise
        except Exception:
            logging.exception(
                "Telegram command listener failed; retrying shortly"
            )
            await asyncio.sleep(5)


# ============================================================
# FORMATTING
# ============================================================

def money(value):
    value = float(value or 0)

    if value >= 1_000_000:
        return f"${value / 1e6:.2f}M"

    if value >= 1_000:
        return f"${value / 1e3:.1f}K"

    return f"${value:.0f}"


def token_age(pair):
    created = pair.get("pairCreatedAt")

    if not created:
        return "unknown"

    try:
        created_seconds = float(created) / 1000

        age_minutes = max(
            0,
            (
                datetime.now(timezone.utc).timestamp()
                - created_seconds
            ) / 60,
        )

        return f"{age_minutes:.0f} min"

    except (TypeError, ValueError, OverflowError):
        return "unknown"


# ============================================================
# MARKET SCORING
# ============================================================

def score(pair):
    mc = float(
        pair.get("marketCap")
        or pair.get("fdv")
        or 0
    )

    liquidity_data = pair.get("liquidity") or {}

    liq = float(
        liquidity_data.get("usd") or 0
    )

    volume_data = pair.get("volume") or {}

    vol = float(
        volume_data.get("h24") or 0
    )

    total_score = 0
    reasons = []

    if MIN_MC <= mc <= MAX_MC:
        total_score += 25
        reasons.append("target MC")

    if liq >= MIN_LIQ:
        total_score += 25
        reasons.append("liquidity")

    if vol >= MIN_VOL:
        total_score += 25
        reasons.append("volume")

    txns = pair.get("txns") or {}
    h24 = txns.get("h24") or {}

    buys = int(h24.get("buys") or 0)
    sells = int(h24.get("sells") or 0)

    if buys >= 20:
        total_score += 10
        reasons.append("active trading")

    if buys > sells:
        total_score += 5
        reasons.append("buy pressure")

    return total_score, mc, liq, vol, reasons


def get_momentum_and_buy_pressure(pair):
    price_change = pair.get("priceChange") or {}
    momentum = price_change.get("m5")

    txns = pair.get("txns") or {}
    transactions = txns.get("m5") or {}

    buys = int(transactions.get("buys") or 0)
    sells = int(transactions.get("sells") or 0)

    total_transactions = buys + sells

    if momentum is None:
        return None, None

    if total_transactions <= 0:
        return float(momentum), None

    buy_pressure = (
        buys / total_transactions
    ) * 100

    return float(momentum), buy_pressure


# ============================================================
# ALERT MESSAGE
# ============================================================

def alert(
    pair,
    total_score,
    mc,
    liq,
    vol,
    reasons,
    momentum,
    buy_pressure,
):
    token = pair.get("baseToken") or {}

    address = token.get("address") or ""
    name = token.get("name") or "Unknown"
    symbol = token.get("symbol") or "?"

    dex_url = pair.get(
        "url",
        f"https://dexscreener.com/solana/{address}",
    )

    return (
        "🚨 FOMO 10X WATCH ALERT\n\n"
        f"🪙 {name} (${symbol})\n"
        "⛓️ Solana\n"
        f"⏱️ Pair age: {token_age(pair)}\n"
        f"💰 MC: {money(mc)}\n"
        f"💧 Liquidity: {money(liq)}\n"
        f"📊 24h Volume: {money(vol)}\n"
        f"🟢 Buy Pressure: {buy_pressure:.1f}%\n"
        f"📈 5m Momentum: {momentum:+.2f}%\n"
        f"⭐ Score: {total_score}/100\n"
        f"📌 Signals: {', '.join(reasons)}\n\n"
        f"CA: {address}\n"
        f"🔗 {dex_url}"
    )


# ============================================================
# CANDIDATE TRACKING
# ============================================================

def update_candidates(profiles):
    """
    Remember newly discovered Solana tokens and refresh the
    last-seen time of tokens that appear in the profile feed.
    """

    now = time.time()

    for token in profiles:

        if token.get("chainId") != "solana":
            continue

        address = token.get("tokenAddress")

        if not address:
            continue

        if address in alerted:
            continue

        candidates[address] = now

    # Remove candidates that have not appeared recently.
    expired = [
        address
        for address, last_seen in candidates.items()
        if now - last_seen > CANDIDATE_TTL_SECONDS
    ]

    for address in expired:
        candidates.pop(address, None)

    # Keep memory bounded if the profile feed is unusually busy.
    if len(candidates) > MAX_CANDIDATES:

        oldest_first = sorted(
            candidates.items(),
            key=lambda item: item[1],
        )

        excess = len(candidates) - MAX_CANDIDATES

        for address, _ in oldest_first[:excess]:
            candidates.pop(address, None)

    logging.info(
        "Scanner discovery queue (in-memory only): %s candidates; %s already alerted",
        len(candidates),
        len(alerted),
    )


def next_candidate_batch():
    """
    Select a rotating batch so candidates outside the first
    30 are not permanently starved by newer candidates.
    """

    global candidate_cursor

    addresses = list(candidates.keys())

    if not addresses:
        return []

    count = len(addresses)

    start = candidate_cursor % count

    batch = [
        addresses[(start + offset) % count]
        for offset in range(min(BATCH_SIZE, count))
    ]

    candidate_cursor = (
        start + len(batch)
    ) % count

    return batch


# ============================================================
# PAIR SELECTION
# ============================================================

def best_solana_pairs(pairs):
    """
    Select the most liquid Solana pair returned for each token.
    """

    if not isinstance(pairs, list):
        logging.warning(
            "Unexpected token pair response"
        )
        return {}

    def pair_liquidity(pair):
        data = pair.get("liquidity") or {}
        if not isinstance(data, dict):
            return 0.0
        try:
            value = float(data.get("usd") or 0)
        except (TypeError, ValueError, OverflowError):
            return 0.0
        return value if math.isfinite(value) and value >= 0 else 0.0

    best_pairs = {}

    for pair in pairs:

        # DexScreener payloads should contain pair objects, but malformed
        # entries must not abort the entire scanner batch.
        if not isinstance(pair, dict) or pair.get("chainId") != "solana":
            continue

        token = pair.get("baseToken") or {}
        if not isinstance(token, dict):
            continue
        address = token.get("address")

        if not address:
            continue

        liquidity = pair_liquidity(pair)
        current = best_pairs.get(address)

        if current is None or liquidity > pair_liquidity(current):
            best_pairs[address] = pair

    return best_pairs


# ============================================================
# TOKEN EVALUATION
# ============================================================

async def evaluate_pair(session, pair):
    """
    Evaluate the latest available pair data.

    Return True only after the Telegram alert is sent
    successfully. Rejected tokens remain eligible for rechecks.
    """

    token = pair.get("baseToken") or {}
    address = token.get("address")

    if not address:
        return False

    if address in alerted:
        return False

    total_score, mc, liq, vol, reasons = score(pair)

    # Stage 1: market-cap, liquidity, volume and score.
    if not (MIN_MC <= mc <= MAX_MC):
        return False

    if liq < MIN_LIQ:
        return False

    if vol < MIN_VOL:
        return False

    if total_score < MIN_SCORE:
        return False

    # Stage 2: five-minute volume.
    volume_data = pair.get("volume") or {}
    vol_5m = float(volume_data.get("m5") or 0)

    if vol_5m < MIN_VOL_5M:
        logging.info(
            "REJECT %s: 5m volume $%.0f < $%.0f",
            token.get("symbol"),
            vol_5m,
            MIN_VOL_5M,
        )
        return False

    # Stage 3: momentum and buy pressure.
    momentum, buy_pressure = (
        get_momentum_and_buy_pressure(pair)
    )

    if momentum is None:
        logging.info(
            "REJECT %s: no m5 momentum data",
            token.get("symbol"),
        )
        return False

    if buy_pressure is None:
        logging.info(
            "REJECT %s: no m5 transaction data",
            token.get("symbol"),
        )
        return False

    if momentum < MIN_MOMENTUM:
        logging.info(
            "REJECT %s: momentum %.2f%% < %.2f%%",
            token.get("symbol"),
            momentum,
            MIN_MOMENTUM,
        )
        return False

    if buy_pressure < MIN_BUY_PRESSURE:
        logging.info(
            "REJECT %s: buy pressure %.1f%% < %.1f%%",
            token.get("symbol"),
            buy_pressure,
            MIN_BUY_PRESSURE,
        )
        return False

    # Stage 4: security, LP and sell-route checks.
    # Exceptions are handled by the scan loop; the candidate
    # stays eligible for another evaluation.
    security = await check_security(
        session,
        address,
    )

    lp_status = await check_lp_status(
        session,
        address,
    )

    sell_status = await check_sell_route(
        session,
        address,
    )

    # Scanner alerts depend only on the established market, momentum,
    # security, LP and sell-route checks above. Public narrative/social
    # evidence is NOT a delivery gate: Reddit coverage is sparse for Solana
    # meme coins and must never suppress an otherwise-qualified alert.
    qualified_token = {
        "address": address,
        "name": token.get("name", ""),
        "symbol": token.get("symbol", ""),
        "market_cap": pair.get("marketCap"),
    }

    message = (
        alert(
            pair,
            total_score,
            mc,
            liq,
            vol,
            reasons,
            momentum,
            buy_pressure,
        )
        + "\n\n🛡️ SECURITY\n"
        + security_summary(security)
        + "\n\n"
        + lp_status_text(lp_status)
        + "\n\n"
        + sell_route_text(sell_status)
    )

    # The durable journal prevents duplicate alerts, but it is optional to
    # scanner delivery: a tracker-disk failure must never stop a valid alert.
    journal_db = None
    try:
        journal_db = TrackerDatabase(timeout_seconds=0.5)
        journal_status = journal_db.prepare_alert(qualified_token)
        if journal_status == "sent":
            logging.info("SKIP %s: already present in sent-alert journal", address)
            alerted.add(address)
            candidates.pop(address, None)
            return False
    except Exception:
        journal_db = None
        logging.exception(
            "Alert journal unavailable for %s; continuing with scanner Telegram delivery",
            address,
        )

    try:
        await tg(session, message)
    except Exception as exc:
        if journal_db is not None:
            try:
                journal_db.finish_alert(address, sent=False, error=str(exc))
            except Exception:
                logging.exception("Could not mark failed alert journal entry for %s", address)
        raise
    if journal_db is not None:
        try:
            journal_db.finish_alert(address, sent=True)
        except Exception:
            # Telegram has already confirmed delivery. Keep the scanner's in-memory
            # dedupe state and report the journal write failure for operator review.
            logging.exception("Telegram sent but alert journal finalization failed for %s", address)

    # Telegram has succeeded: commit scanner-side alert bookkeeping first.
    # Tracker scheduling is optional and must never cause a duplicate scanner alert.
    alerted.add(address)
    candidates.pop(address, None)

    # The scanner may use FDV as a fallback for its existing alert filter.
    # The tracker must receive reported marketCap only, never FDV mislabeled as MC.
    try:
        tracker_token = {**qualified_token, "market_cap": pair.get("marketCap")}
        schedule_tracking(tracker_token)
    except Exception:
        logging.exception(
            "Tracker scheduling failed for %s; scanner alert remains recorded",
            address,
        )

    logging.info(
        "ALERT %s %s score=%s "
        "BUY_PRESSURE=%.1f%% "
        "MOMENTUM=%+.2f%% "
        "LP=%s SELL=%s",
        token.get("symbol"),
        address,
        total_score,
        buy_pressure,
        momentum,
        lp_status,
        sell_status,
    )

    return True


# ============================================================
# MAIN SCAN
# ============================================================

async def scan(session):
    profiles = await get(
        session,
        "/token-profiles/latest/v1",
    )

    if not isinstance(profiles, list):
        logging.warning(
            "Unexpected token profile response"
        )
        return

    update_candidates(profiles)

    batch = next_candidate_batch()

    if not batch:
        logging.info(
            "No Solana candidates to evaluate"
        )
        return

    # Process the selected batch. If the API request fails,
    # candidates remain stored for a later scan.
    address_list = ",".join(batch)

    pairs = await get(
        session,
        f"/tokens/v1/solana/{address_list}",
    )

    best_pairs = best_solana_pairs(pairs)

    # Evaluate only addresses in this batch.
    for address in batch:

        pair = best_pairs.get(address)

        if pair is None:
            continue

        try:
            await evaluate_pair(
                session,
                pair,
            )

        except Exception:
            logging.exception(
                "Evaluation failed for token %s; "
                "it will remain eligible for rechecking",
                address,
            )


# ============================================================
# APPLICATION LOOP
# ============================================================

async def main():
    timeout = aiohttp.ClientTimeout(total=30)

    async with aiohttp.ClientSession(
        timeout=timeout,
    ) as session:
        try:
            await tg(session, "🟢 FOMO 10X Scanner is online.\n\nSolana market scanning is active. Qualified alerts are sent automatically after the configured market, momentum and security checks. Narrative and attention are not alert gates.")
            logging.info("Telegram startup status message delivered successfully")
        except Exception:
            logging.exception("Telegram startup status message failed; scanner will continue")

        # Keep Telegram's slash-command menu in sync with the supported handlers.
        await register_telegram_commands(session)

        command_listener_task = None
        if ENABLE_TELEGRAM_COMMAND_POLLING:
            command_listener_task = asyncio.create_task(
                telegram_command_listener(session),
                name="fomo-telegram-command-listener",
            )
            logging.warning(
                "Telegram /start and /help polling is enabled; "
                "ensure no other process uses getUpdates for this bot token"
            )
        else:
            logging.info(
                "Telegram command polling disabled; outbound scanner alerts remain enabled"
            )

        try:
            while True:
                try:
                    await scan(session)
                except Exception:
                    logging.exception(
                        "Scan failed; will retry next cycle"
                    )

                await asyncio.sleep(POLL_SECONDS)
        finally:
            if command_listener_task is not None:
                command_listener_task.cancel()
                try:
                    await command_listener_task
                except asyncio.CancelledError:
                    pass


async def run():
    runner = await start_health_server()
    command_listener_task = None
    try:
        # Apply the explicitly requested one-time Test 5 reset before old
        # milestone notifications or queued tracker work are resumed.
        resume_pending_tracking()

        # Retry durable milestone notifications left pending by a previous
        # shutdown or Telegram outage. Delivery failure must not stop scanning.
        try:
            await deliver_pending_notifications()
        except Exception:
            logging.exception("Could not drain pending tracker notifications at startup")

        try:
            tracker_interval = int(os.getenv("TRACKER_MC_POLL_SECONDS", "300"))
        except (TypeError, ValueError):
            logging.warning("Invalid TRACKER_MC_POLL_SECONDS; using 300 seconds")
            tracker_interval = 300

        tracker_task = asyncio.create_task(
            market_cap_monitor(interval_seconds=max(60, tracker_interval)),
            name="fomo-tracker-market-cap-monitor",
        )

        try:
            await main()
        finally:
            tracker_task.cancel()
            try:
                await tracker_task
            except asyncio.CancelledError:
                pass
            await drain_tracking_tasks(timeout_seconds=20)
    finally:
        await runner.cleanup()

if __name__ == "__main__":
    asyncio.run(run())
