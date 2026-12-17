# core/services/bot/buttons.py
"""Colored inline / reply buttons (Telegram Bot API 9.4 `style`).

Color rules, so the meaning stays the same across the whole bot:
- PRIMARY (blue): the one main next step of a message. Never more than one.
- SUCCESS (green): turns something on (play, activate, verify).
- DANGER (red): removes or disconnects something.
- No color: everything else, including buttons repeated under every song.

Labels must make sense without color: older Telegram apps don't show it.
"""

from telegram import InlineKeyboardButton, KeyboardButton

PRIMARY = "primary"
SUCCESS = "success"
DANGER = "danger"


def _style_kwargs(style):
    # Sent through api_kwargs because python-telegram-bot < 22.7 has no `style` argument
    return {"style": style} if style else None


def button(text, style=None, **action):
    """Inline button; `action` is url=, callback_data=, web_app=, ..."""
    return InlineKeyboardButton(text, **action, api_kwargs=_style_kwargs(style))


def menu_button(text, style=None):
    """Button of the bottom menu (reply keyboard)."""
    return KeyboardButton(text, api_kwargs=_style_kwargs(style))
