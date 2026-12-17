# core/services/bot/texts.py
"""User-facing texts (English, HTML) and the buttons shared between handlers."""

import html
from urllib.parse import urlparse

from telegram import InlineKeyboardMarkup

from core.config import Config
from .buttons import button, PRIMARY

DEFAULT_SITE = "https://lyraz.ir"


def site_url():
    """Public site URL. Telegram rejects localhost buttons, so dev falls back to the live site."""
    base = (Config.BASE_URL or "").rstrip("/")
    host = urlparse(base).hostname
    if not host or host in ("localhost", "127.0.0.1", "0.0.0.0"):
        return DEFAULT_SITE
    return base


TEXTS = {
    # --- Start & help ---
    "welcome": (
        "👋 Hi <b>{name}</b>!\n\n"
        "Send me a song name, or a <b>Spotify</b>, <b>YouTube</b> or <b>SoundCloud</b> link, and I'll send you the song."
    ),
    "welcome_hub": (
        "🟢 Connected to <b>{hub}</b>\n\n"
        "Send a song name or link and it plays there."
    ),
    "welcome_invited": (
        "👋 Hi <b>{name}</b>! <b>{inviter}</b> invited you, so you get <b>5 extra downloads</b> a day.\n\n"
        "Send me a song name, or a <b>Spotify</b>, <b>YouTube</b> or <b>SoundCloud</b> link, and I'll send you the song."
    ),
    "menu": "👇 Here's the menu. You can also just send a song name or link.",
    "menu_hidden": "Menu hidden. Send /menu to bring it back.",
    "guide": (
        "📖 <b>How Lyraz works</b>\n\n"
        "🎵 <b>Get a song</b>\n"
        "Send a song name, or a Spotify, YouTube or SoundCloud link. That's all you need.\n\n"
        "📺 <b>Play on a TV or computer</b>\n"
        "<b>1.</b> Open <b>{site}</b> on that device\n"
        "<b>2.</b> Scan the QR code with your phone\n"
        "<b>3.</b> Choose Telegram and tap Start\n"
        "From then on, songs you send play there. We call that player a Hub.\n\n"
        "📱 <b>Play on this phone</b>\n"
        "Open the site and tap <b>Connect via Telegram</b>. No scanning needed.\n\n"
        "🎛 <b>Once connected</b>\n"
        "• <b>Remote Control</b>: volume, play and pause\n"
        "• <b>Queue</b>: what's up next\n"
        "• <b>My Hubs</b>: switch, rename or remove a Hub"
    ),

    # --- Hubs ---
    "no_hub": (
        "📺 <b>You haven't connected a player yet</b>\n\n"
        "With a Hub, the songs you send here play on your TV or computer, and your phone becomes the remote.\n\n"
        "<b>1.</b> Open <b>{site}</b> on your TV or computer\n"
        "<b>2.</b> Scan the QR code with your phone\n"
        "<b>3.</b> On the page that opens, choose Telegram and tap Start\n\n"
        "📱 Listening on this phone? Tap the button below, then <b>Connect via Telegram</b>.\n\n"
        "🎵 Just want a song? You don't need a Hub. Send its name or link."
    ),
    "hub_not_selected": (
        "📺 <b>You're not connected to a Hub right now</b>\n\n"
        "Your Hubs are still there. Tap below and pick one."
    ),
    "hub_connected": (
        "🎉 <b>Connected to {hub}</b>\n\n"
        "Send a song name or link and it plays there.\n"
        "Use the menu below for the remote and the queue."
    ),
    "hub_connected_unnamed": "\n\n✏️ Give it a name in <b>My Hubs</b> so it's easy to find later.",
    "hub_connected_guest": "\n\n👤 You're a guest: you can add songs, and the owner controls playback.",
    "hub_list": "📺 <b>Your Hubs</b>\n\n{status}\nTap a Hub to open it or change it.",
    "hub_list_active": "Songs you send play on <b>{hub}</b>.",
    "hub_list_inactive": "No Hub is active. Songs you send only arrive here in the chat.",
    "hub_card_active": "📺 <b>{hub}</b>\n\n✅ Active: songs you send play here.",
    "hub_card_inactive": "📺 <b>{hub}</b>\n\nNot active. Tap <b>Activate</b> to play your songs here.",
    "hub_card_guest": "\n👤 You're a guest. The owner controls playback.",
    "hub_card_last_used": "\n🕐 Last connected: {date}",
    "hub_gone": "⚠️ This Hub no longer exists. Open <b>My Hubs</b> and pick another one.",
    "hub_remove_confirm": (
        "🗑 <b>Remove {hub}?</b>\n\n"
        "It disappears from your list. Next time that player opens, it will show a QR code to connect again."
    ),
    "left_hub": (
        "🚪 <b>You left {name}</b>\n\n"
        "Songs you send from now on will only arrive here in the chat.\n"
        "To reconnect, tap <b>My Hubs</b> or scan a QR code."
    ),
    "bad_hub_link": "⚠️ This Hub link no longer works.\n\nOpen or refresh <b>{site}</b> and scan the new QR code.",
    "rename_prompt": "✏️ Send a new name for <b>{hub}</b>, like <i>Living room</i>.",
    "rename_too_long": "That name is too long. Send one with up to {limit} characters.",
    "renamed": "✅ Renamed to <b>{hub}</b>",
    "remote": "🎛 Control the volume, playback and queue of <b>{hub}</b> from your phone.",

    # --- Queue ---
    "clear_confirm": (
        "🗑 <b>Clear the queue?</b>\n\n"
        "Every song in the <b>{name}</b> queue, including recently played, will be removed. This can't be undone."
    ),

    # --- Search & links ---
    "search_help": "🔎 Type a song or artist name here and send it.\n\nOr tap below to see results as you type.",
    "send_link": "🔗 Send a <b>Spotify</b>, <b>YouTube</b> or <b>SoundCloud</b> link. Playlists work too.",
    "searching": "🔎 Searching for <b>{query}</b>...",
    "search_empty": "😕 Nothing found. Try adding the artist's name, or send a link instead.",
    "search_error": "⚠️ The search didn't work. Try again in a moment, or send a link to the song.",
    "search_results": "🎶 Results for <b>{query}</b>\n{first}-{last} of {total}\n\n",
    "pick_hub": "Pick a song to play it on your Hub:",
    "pick_file": "Pick a song and I'll send it to you:",

    # --- Getting songs ---
    "opening_link": "🔎 Opening the link...",
    "opening_playlist": "🔎 Opening the playlist...",
    "getting_song": "⏳ Getting the song...",
    "getting": "⏳ Getting <b>{title}</b>...",
    "getting_playlist": "📥 <b>{name}</b>\n{count} songs. I'll send each one as soon as it's ready.",
    "part_of_playlist": "💡 This song is part of a playlist. Want the rest too?",
    "link_failed": "😕 I couldn't open that link. Check that it's correct and public, then send it again.",
    "playlist_empty": "😕 There are no playable songs in that playlist.",
    "song_not_found": "😕 I couldn't find this song. Try sending a YouTube link to it.",
    "song_failed": "😕 I couldn't get this song. Try again in a minute, or send another link to it.",
    "track_saved": (
        "✅ <b>Song saved</b>\n\n"
        "Want it on your TV or computer? Open <b>{site}</b> there, scan the QR code, then send the song again."
    ),

    # --- Limits & invites ---
    "quota": (
        "🎧 <b>You've used today's downloads</b> ({count}/{limit})\n\n"
        "Join our channel to keep going now, or come back after midnight."
    ),
    "quota_verified": "🎉 <b>Thanks for joining!</b>\n\nYou can keep downloading. Send a song name or link.",
    "friend_joined": (
        "🎉 <b>{name}</b> joined with your link!\n\n"
        "You get <b>25 more downloads</b> a day.\n"
        "Friends invited: <b>{count} / 3</b>"
    ),
    "friend_joined_pro": "\n\n👑 <b>You're PRO now:</b> unlimited downloads, for good.",
    "invite": (
        "🎁 <b>Invite friends, get more music</b>\n\n"
        "• Each friend who joins: <b>25 more downloads</b> a day\n"
        "• 3 friends: <b>PRO</b>, with unlimited downloads for good\n\n"
        "Friends invited: <b>{count} / 3</b>\n"
        "Your plan: <b>{plan}</b>\n\n"
        "Your link (tap to copy):\n<code>{link}</code>"
    ),
}


def t(key, **values):
    """Text for `key`. HTML-escape user-supplied values before passing them."""
    return TEXTS[key].format(site=urlparse(site_url()).netloc, **values)


def hub_name(session, token):
    """Display name of a Hub (not HTML-escaped)"""
    return (session['device_name'] if session else None) or f"Hub-{token[:4]}"


def hub_html(session, token):
    return html.escape(hub_name(session, token))


def site_button(style=None):
    return button(f"🌐 Open {urlparse(site_url()).netloc}", style, url=site_url())


def search_button(style=None):
    return button("🔍 Search for a song", style, switch_inline_query_current_chat="")


def my_hubs_button(style=None):
    return button("📺 My Hubs", style, callback_data="open_my_hubs")


def no_hub_prompt(owns_hubs=False):
    """(text, keyboard) for anyone who opens a Hub feature without an active Hub."""
    if owns_hubs:
        return t("hub_not_selected"), InlineKeyboardMarkup([[my_hubs_button(PRIMARY)], [search_button()]])
    return t("no_hub"), InlineKeyboardMarkup([[site_button(PRIMARY)], [search_button()]])
