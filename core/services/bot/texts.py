# core/services/bot/texts.py
"""User-facing guidance texts (Persian / English) and the shared "no Hub" prompt."""

from urllib.parse import urlparse

from telegram import InlineKeyboardMarkup

from core.config import Config
from .buttons import button, PRIMARY

DEFAULT_SITE = "https://lyraz.ir"


def get_lang(user):
    """'fa' when the user's Telegram app is in Persian, otherwise 'en'."""
    code = (getattr(user, "language_code", None) or "").lower()
    return "fa" if code.split("-")[0] == "fa" else "en"


def site_url():
    """Public site URL. Telegram rejects localhost buttons, so dev falls back to the live site."""
    base = (Config.BASE_URL or "").rstrip("/")
    host = urlparse(base).hostname
    if not host or host in ("localhost", "127.0.0.1", "0.0.0.0"):
        return DEFAULT_SITE
    return base


TEXTS = {
    "no_hub": {
        "fa": (
            "📺 <b>هنوز پخش‌کننده‌ای وصل نکردی</b>\n\n"
            "با Hub، آهنگ‌هایی که اینجا می‌فرستی روی تلویزیون یا کامپیوترت پخش می‌شن و گوشیت می‌شه کنترل.\n\n"
            "<b>۱.</b> روی تلویزیون یا کامپیوتر <b>{site}</b> رو باز کن\n"
            "<b>۲.</b> کد QR رو با گوشیت اسکن کن\n"
            "<b>۳.</b> توی صفحه‌ای که باز می‌شه، تلگرام رو انتخاب کن و Start رو بزن\n\n"
            "📱 با همین گوشی گوش می‌دی؟ دکمه‌ی زیر رو بزن و بعد <b>Connect via Telegram</b> رو انتخاب کن.\n\n"
            "🎵 فقط آهنگ می‌خوای؟ Hub لازم نیست؛ اسم یا لینکش رو بفرست."
        ),
        "en": (
            "📺 <b>You haven't connected a player yet</b>\n\n"
            "With a Hub, the songs you send here play on your TV or computer, and your phone becomes the remote.\n\n"
            "<b>1.</b> Open <b>{site}</b> on your TV or computer\n"
            "<b>2.</b> Scan the QR code with your phone\n"
            "<b>3.</b> On the page that opens, choose Telegram and tap Start\n\n"
            "📱 Listening on this phone? Tap the button below, then <b>Connect via Telegram</b>.\n\n"
            "🎵 Just want a song? You don't need a Hub. Send its name or link."
        ),
    },
    "hub_not_selected": {
        "fa": (
            "📺 <b>الان به هیچ Hubی وصل نیستی</b>\n\n"
            "Hubهای قبلیت سر جاشونن. از دکمه‌ی زیر یکی رو انتخاب کن و <b>Activate</b> رو بزن."
        ),
        "en": (
            "📺 <b>You're not connected to a Hub right now</b>\n\n"
            "Your Hubs are still there. Tap below, pick one and press <b>Activate</b>."
        ),
    },
    "btn_site": {"fa": "🌐 باز کردن {site}", "en": "🌐 Open {site}"},
    "btn_search": {"fa": "🔍 جستجوی آهنگ", "en": "🔍 Search for a song"},
    "btn_my_hubs": {"fa": "📺 My Hubs", "en": "📺 My Hubs"},
    "clear_confirm": {
        "fa": (
            "🗑 <b>صف پاک بشه؟</b>\n\n"
            "همه‌ی آهنگ‌های صف <b>{name}</b> و لیست پخش‌شده‌ها حذف می‌شن و برنمی‌گردن."
        ),
        "en": (
            "🗑 <b>Clear the queue?</b>\n\n"
            "Every song in the <b>{name}</b> queue, including recently played, will be removed. This can't be undone."
        ),
    },
    "btn_clear_yes": {"fa": "🗑 آره، صف رو پاک کن", "en": "🗑 Yes, clear the queue"},
    "btn_clear_no": {"fa": "↩️ نه، بمونه", "en": "↩️ No, keep it"},
    "guide": {
        "fa": (
            "📖 <b>راهنمای لایراز</b>\n\n"
            "🎵 <b>گرفتن آهنگ</b>\n"
            "اسم آهنگ یا لینک اسپاتیفای، یوتیوب یا ساندکلاد رو همین‌جا بفرست. چیز دیگه‌ای لازم نیست.\n\n"
            "📺 <b>پخش روی تلویزیون یا کامپیوتر</b>\n"
            "<b>۱.</b> روی اون دستگاه <b>{site}</b> رو باز کن\n"
            "<b>۲.</b> کد QR رو با گوشیت اسکن کن\n"
            "<b>۳.</b> تلگرام رو انتخاب کن و Start رو بزن\n"
            "از اون به بعد هر آهنگی بفرستی همون‌جا پخش می‌شه. به این پخش‌کننده می‌گیم Hub.\n\n"
            "📱 <b>پخش روی همین گوشی</b>\n"
            "سایت رو باز کن و <b>Connect via Telegram</b> رو بزن. اسکن لازم نیست.\n\n"
            "🎛 <b>بعد از وصل شدن</b>\n"
            "• <b>Remote Control</b>: صدا، پخش و توقف\n"
            "• <b>Queue</b>: آهنگ‌های بعدی\n"
            "• <b>My Hubs</b>: عوض کردن یا تغییر اسم Hub"
        ),
        "en": (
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
            "• <b>My Hubs</b>: switch or rename a Hub"
        ),
    },
    "search_help": {
        "fa": "🔎 اسم آهنگ یا خواننده رو همین‌جا بنویس و بفرست.\n\nیا دکمه‌ی زیر رو بزن تا موقع تایپ نتیجه‌ها رو ببینی.",
        "en": "🔎 Just type a song or artist name here and send it.\n\nOr tap below to see results as you type.",
    },
    "send_link": {
        "fa": "🔗 لینک <b>اسپاتیفای</b>، <b>یوتیوب</b> یا <b>ساندکلاد</b> رو بفرست. لینک پلی‌لیست هم می‌شه.",
        "en": "🔗 Send a <b>Spotify</b>, <b>YouTube</b> or <b>SoundCloud</b> link. Playlists work too.",
    },
    "searching": {"fa": "🔎 دنبال <b>{query}</b> می‌گردم...", "en": "🔎 Searching for <b>{query}</b>..."},
    "search_empty": {
        "fa": "😕 چیزی پیدا نشد. اسم خواننده رو هم کنار اسم آهنگ بنویس، یا لینکش رو بفرست.",
        "en": "😕 Nothing found. Try adding the artist's name, or send a link instead.",
    },
    "search_error": {
        "fa": "⚠️ جستجو انجام نشد. چند لحظه دیگه دوباره امتحان کن، یا لینک آهنگ رو بفرست.",
        "en": "⚠️ The search didn't work. Try again in a moment, or send a link to the song.",
    },
    "search_results": {
        "fa": "🎶 نتیجه‌های <b>{query}</b>\n{first} تا {last} از {total}\n\n",
        "en": "🎶 Results for <b>{query}</b>\n{first}-{last} of {total}\n\n",
    },
    "pick_hub": {
        "fa": "یکی رو انتخاب کن تا روی Hubت پخش بشه:",
        "en": "Pick a song to play it on your Hub:",
    },
    "pick_file": {
        "fa": "یکی رو انتخاب کن تا برات بفرستم:",
        "en": "Pick a song and I'll send it to you:",
    },
    "left_hub": {
        "fa": (
            "🚪 <b>از {name} جدا شدی</b>\n\n"
            "آهنگ‌هایی که از این به بعد بفرستی فقط همین‌جا برات میان.\n"
            "برای وصل شدن دوباره، <b>My Hubs</b> رو بزن یا کد QR رو اسکن کن."
        ),
        "en": (
            "🚪 <b>You left {name}</b>\n\n"
            "Songs you send from now on will only arrive here in the chat.\n"
            "To reconnect, tap <b>My Hubs</b> or scan a QR code."
        ),
    },
    "bad_hub_link": {
        "fa": "⚠️ این لینک Hub دیگه کار نمی‌کنه.\n\n<b>{site}</b> رو باز یا رفرش کن و کد QR جدید رو اسکن کن.",
        "en": "⚠️ This Hub link no longer works.\n\nOpen or refresh <b>{site}</b> and scan the new QR code.",
    },
    "track_saved": {
        "fa": (
            "✅ <b>آهنگ ذخیره شد</b>\n\n"
            "می‌خوای روی تلویزیون یا کامپیوتر پخش بشه؟ اونجا <b>{site}</b> رو باز کن، "
            "کد QR رو اسکن کن و بعد آهنگ رو دوباره بفرست."
        ),
        "en": (
            "✅ <b>Track saved</b>\n\n"
            "Want it on your TV or computer? Open <b>{site}</b> there, scan the QR code, then send the song again."
        ),
    },
}


def t(user, key, **values):
    """Text for `key` in the user's language. HTML-escape user-supplied values before passing them."""
    site = site_url()
    return TEXTS[key][get_lang(user)].format(site=urlparse(site).netloc, **values)


def site_button(user, style=None):
    return button(t(user, "btn_site"), style, url=site_url())


def search_button(user, style=None):
    return button(t(user, "btn_search"), style, switch_inline_query_current_chat="")


def my_hubs_button(user, style=None):
    return button(t(user, "btn_my_hubs"), style, callback_data="open_my_hubs")


def no_hub_prompt(user, owns_hubs=False):
    """(text, keyboard) for anyone who opens a Hub feature without an active Hub."""
    if owns_hubs:
        return t(user, "hub_not_selected"), InlineKeyboardMarkup([[my_hubs_button(user, PRIMARY)], [search_button(user)]])
    return t(user, "no_hub"), InlineKeyboardMarkup([[site_button(user, PRIMARY)], [search_button(user)]])
