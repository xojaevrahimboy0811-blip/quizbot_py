"""
Testchi in long-polling mode, for a server that is always on
(for example an Oracle Cloud Always Free VM).

No public HTTPS address is needed: the bot asks Telegram for updates itself.
Run only ONE copy of the bot at a time. While this runs, the Render service
must be suspended, otherwise Render sets the webhook again on every start and
the two fight over the updates.

    python polling.py
"""
import logging

from telegram import Update

import bot


async def _post_init(application):
    # Remove any webhook left over from Render; polling cannot work while one is set.
    await application.bot.delete_webhook(drop_pending_updates=False)
    await bot.app_post_init(application)
    logging.info("Testchi polling rejimida ishga tushdi.")


def main() -> None:
    application = bot.build_telegram_application()
    application.post_init = _post_init
    application.post_shutdown = bot.app_post_shutdown
    bot.TELEGRAM_APP = application
    application.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=False)


if __name__ == "__main__":
    main()
