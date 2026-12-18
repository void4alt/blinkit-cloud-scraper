"""Wire Telegram handlers onto the application."""
from __future__ import annotations

from telegram import Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from bot import commands


async def _unknown_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_message:
        await update.effective_message.reply_text("Unknown command. Try /help.")


def register_handlers(app: Application) -> None:
    table = {
        "start": commands.cmd_start,
        "help": commands.cmd_help,
        "admin": commands.cmd_admin,
        "gentoken": commands.cmd_gentoken,
        "tokens": commands.cmd_tokens,
        "redeem": commands.cmd_redeem,
        "addpin": commands.cmd_addpin,
        "removepin": commands.cmd_removepin,
        "delpin": commands.cmd_removepin,
        "deletepin": commands.cmd_removepin,
        "rmpin": commands.cmd_removepin,
        "listpins": commands.cmd_listpins,
        "pins": commands.cmd_listpins,
        "mypins": commands.cmd_listpins,
        "watch": commands.cmd_watch,
        "watchlist": commands.cmd_watchlist,
        "specific": commands.cmd_watch,
        "scan": commands.cmd_scan,
        "search": commands.cmd_search,
        "available": commands.cmd_available,
        "history": commands.cmd_history,
        "platforms": commands.cmd_platforms,
        "settings": commands.cmd_settings,
        "status": commands.cmd_status,
        "stop": commands.cmd_stop,
        "resume": commands.cmd_resume,
        "broadcast": commands.cmd_broadcast,
        "users": commands.cmd_users,
        "revoke": commands.cmd_revoke,
        "stats": commands.cmd_stats,
        "scanall": commands.cmd_scanall,
        "logs": commands.cmd_logs,
        "maintenance": commands.cmd_maintenance,
        "cookies": commands.cmd_cookies,
        "setcookies": commands.cmd_cookies,
    }
    for name, handler in table.items():
        app.add_handler(CommandHandler(name, handler))

    # Handles admin password, token redemptions, and 6-digit PIN messages
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, commands.handle_plain_text)
    )
    app.add_handler(MessageHandler(filters.COMMAND, _unknown_command))
    app.add_handler(CallbackQueryHandler(commands.handle_callback))
    app.add_error_handler(commands.on_error)
