"""
Entry point alias `bot.py` for Bothost.ru and standard Telegram bot hosting panels.
Includes automatic dependency self-bootstrap if the host container skips `pip install -r requirements.txt`.
"""

from main import main

if __name__ == "__main__":
    main()
