# core/services/bot/keyboards.py

from telegram import InlineKeyboardMarkup, ReplyKeyboardMarkup, WebAppInfo
from core.config import Config
from .buttons import button, menu_button, PRIMARY, SUCCESS, DANGER
from .texts import t

def get_main_menu_keyboard():
    """
    Bottom Navigation Menu (Reply Keyboard).
    resize_keyboard=True ensures optimal button sizing.
    is_persistent=False allows users to minimize/collapse the keyboard and exit via Back button.
    """
    keyboard = [
        [menu_button("🔍 Search Music", PRIMARY), menu_button("📥 Download Link")],
        [menu_button("🎛 Remote Control"), menu_button("📋 Queue")],
        [menu_button("📺 My Hubs"), menu_button("📖 Setup Guide")],
        [menu_button("🎁 Invite Friends")]
    ]
    return ReplyKeyboardMarkup(
        keyboard,
        resize_keyboard=True,
        is_persistent=False
    )

def get_onboarding_keyboard(session_token=None, is_admin=True):
    """
    Main keyboard for /start message and fallback responses.
    Adapts structurally based on whether a Live Hub is currently linked AND user's role.
    """
    buttons = []
    base_url = Config.BASE_URL.rstrip('/') if Config.BASE_URL else "http://localhost:5000"
    
    if not session_token:
        # Scenario 1: Not Connected — first action is search/download, not Hub marketing
        buttons.append([
            button("🔍 Search", PRIMARY, switch_inline_query_current_chat="")
        ])
        buttons.append([
            button("🌐 Web Player", url=base_url)
        ])
    else:
        # Scenario 2: Connected -> Provide links based on Admin/Guest role
        buttons.append([
            button("🔍 Search", PRIMARY, switch_inline_query_current_chat=""),
        ])
        
        live_url = f"{base_url}/live/{session_token}"
        remote_url = f"{base_url}/remote/{session_token}"
        
        if is_admin:
            # Smart rendering for Remote Control based on HTTPS protocol requirement for WebApps
            if remote_url.startswith('https'):
                buttons.append([
                    button("🎛 Remote Control", web_app=WebAppInfo(url=remote_url)),
                    button("🎧 Live Player", url=live_url)
                ])
            else:
                buttons.append([
                    button("🎛 Remote Control", url=remote_url),
                    button("🎧 Live Player", url=live_url)
                ])
                
            buttons.append([
                button("⚙️ Settings", callback_data=f"manage_{session_token}")
            ])
        else:
            # Guest Scenario: Only allowed to view the player, not control it remotely
            buttons.append([
                button("🎧 Open Live Player", url=live_url)
            ])
        
    return InlineKeyboardMarkup(buttons)

def get_smart_buttons(token, is_current, is_admin=True):
    """
    Device Management Buttons (Used in device listing command).
    🔥 V4.2 Security: Exposes Management UI ONLY to actual Hub Owners.
    """
    base_url = Config.BASE_URL.rstrip('/') if Config.BASE_URL else "http://localhost:5000"
    remote_url = f"{base_url}/remote/{token}"
    live_url = f"{base_url}/live/{token}"
    
    buttons = []

    if not is_current:
        # The only thing to do with an inactive Hub is switch to it
        label = "🎯 Activate" if is_admin else "🎯 Switch to this Hub"
        buttons.append([button(label, SUCCESS, callback_data=f"select_{token}")])

    if is_admin:
        # Remote Access (Producer) - Admins Only
        remote_args = {"web_app": WebAppInfo(url=remote_url)} if remote_url.startswith('https') else {"url": remote_url}
        buttons.append([button("🎛 Open Remote UI", PRIMARY if is_current else None, **remote_args)])
        buttons.append([button("🔗 Open / Share Live Player", url=live_url)])
    else:
        buttons.append([button("🔗 Open / Share Live Player", PRIMARY if is_current else None, url=live_url)])

    status_row = []
    if is_current:
        status_row.append(button("✅ Active Hub" if is_admin else "✅ Active Hub (Guest)", callback_data="noop"))
    if is_admin:
        status_row.append(button("✏️ Rename", callback_data=f"rename_{token}"))
    if status_row:
        buttons.append(status_row)

    # Leaving sits alone at the bottom, away from the everyday buttons
    if is_current:
        buttons.append([button("🚪 Leave Hub", DANGER, callback_data=f"leave_{token}")])

    return InlineKeyboardMarkup(buttons)

def get_search_buttons():
    """
    Shown after a download/interaction to prompt further seamless searches.
    """
    return InlineKeyboardMarkup([[
        button("🔎 Search Another Song", switch_inline_query_current_chat="")
    ]])

def get_queue_keyboard(token, is_admin=True, total_items=0, has_active=True, is_playing=True):
    """
    Interactive inline buttons for queue management directly within Telegram.
    Top to bottom: playback / search, opening the player, then the red buttons on their own row.
    """
    buttons = []
    refresh_btn = button("🔄 Refresh", callback_data=f"q_refresh_{token}")
    controls_playback = has_active and is_admin

    if controls_playback:
        if is_playing:
            toggle_btn = button("⏸ Pause", callback_data=f"q_toggle_{token}")
        else:
            toggle_btn = button("▶️ Play", SUCCESS, callback_data=f"q_toggle_{token}")
        buttons.append([toggle_btn, button("⏭ Skip", callback_data=f"q_skip_{token}"), refresh_btn])
    else:
        # Guests, or an empty / finished queue: adding a song is the next step
        buttons.append([button("🔍 Search Music", PRIMARY, switch_inline_query_current_chat=""), refresh_btn])

    base_url = Config.BASE_URL.rstrip('/') if hasattr(Config, 'BASE_URL') and Config.BASE_URL else "https://lyraz.ir"
    is_https = base_url.startswith('https://')
    # Telegram rejects localhost links, so local dev simply has no player button
    is_public = is_https or (base_url.startswith('http://') and not any(h in base_url for h in ['localhost', '127.0.0.1']))
    if is_public and is_admin:
        remote_url = f"{base_url}/remote/{token}"
        remote_args = {"web_app": WebAppInfo(url=remote_url)} if is_https else {"url": remote_url}
        buttons.append([button("🎛 Open Full Remote", PRIMARY if controls_playback else None, **remote_args)])
    elif is_public:
        buttons.append([button("🎧 Open Live Player", url=f"{base_url}/live/{token}")])

    danger_row = []
    if is_admin and (has_active or total_items > 0):
        clear_label = "🗑 Clear Queue" if has_active else "🗑 Clear History"
        danger_row.append(button(clear_label, DANGER, callback_data=f"q_clear_{token}"))
    danger_row.append(button("🚪 Leave Hub", DANGER, callback_data=f"leave_{token}"))
    buttons.append(danger_row)

    return InlineKeyboardMarkup(buttons)

def get_clear_confirm_keyboard(user, token):
    """Clearing can't be undone, so it takes a second tap. "No" just re-renders the queue."""
    return InlineKeyboardMarkup([
        [button(t(user, "btn_clear_no"), callback_data=f"q_refresh_{token}")],
        [button(t(user, "btn_clear_yes"), DANGER, callback_data=f"q_clearyes_{token}")]
    ])

def build_search_keyboard(results, query, user, has_hub, page=0, page_size=4):
    """
    Paginated search results keyboard with Next/Previous navigation and status indicators.
    """
    import html
    import re
    total_results = len(results)
    total_pages = max(1, (total_results + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))

    start_idx = page * page_size
    end_idx = min(start_idx + page_size, total_results)
    page_items = results[start_idx:end_idx]

    buttons = []
    for i, song in enumerate(page_items, start=start_idx + 1):
        vid = song.get('videoId')
        s_title = song.get('title', 'Unknown Track')[:28]
        raw_artist = song.get('artists', [{'name': 'Unknown'}])[0]['name'] if song.get('artists') else "Unknown"
        s_artist = re.sub(r'\s*-\s*Topic$', '', raw_artist, flags=re.IGNORECASE).strip() or "Unknown"
        s_artist = s_artist[:18]

        btn_text = f"📥 {i}. {s_title} — {s_artist}"
        buttons.append([button(btn_text, callback_data=f"dl_{vid}")])

    nav_row = []
    if page > 0:
        nav_row.append(button("⬅️ Prev", callback_data=f"sp_{page - 1}"))
    nav_row.append(button(f"📄 {page + 1} / {total_pages}", callback_data="noop"))
    if page < total_pages - 1:
        nav_row.append(button("Next ➡️", callback_data=f"sp_{page + 1}"))

    buttons.append(nav_row)
    buttons.append([button("❌ Cancel", callback_data="cancel_search")])

    msg_text = t(
        user, "search_results",
        query=html.escape(query), first=start_idx + 1, last=end_idx, total=total_results
    ) + t(user, "pick_hub" if has_hub else "pick_file")
    return msg_text, InlineKeyboardMarkup(buttons)
