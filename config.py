"""
Configuration for the Myntra price monitor.
Fill in your own values below, then run: python price_monitor.py
"""

# --------------------------------------------------------------------------
# URLs to monitor
# --------------------------------------------------------------------------
# By default, URLs are read from links.txt (one Myntra URL per line, in the
# same folder as price_monitor.py). Lines starting with # are treated as
# comments and ignored. links.txt is re-read on every monitoring cycle, so
# you can add/remove URLs while the script is running without restarting it.
#
# This URLS list below is now unused by default — it's only a fallback if
# you'd rather hardcode URLs here instead of using links.txt. To use it,
# run the script with explicit CLI args instead, e.g.:
#   python price_monitor.py "https://www.myntra.com/men-tshirts?f=Brand:Nike"
URLS = [
    # "https://www.myntra.com/men-tshirts?f=Brand:Nike",
]

# --------------------------------------------------------------------------
# Monitoring schedule
# --------------------------------------------------------------------------
CHECK_INTERVAL_HOURS = 6   # how often to re-check prices, in hours

# --------------------------------------------------------------------------
# Output files
# --------------------------------------------------------------------------
CSV_OUTPUT_PATH = "myntra_results.csv"
PRICE_HISTORY_PATH = "price_history.json"

# --------------------------------------------------------------------------
# Telegram alerts
# Get these from @BotFather (token) and @userinfobot or api.telegram.org
# getUpdates (chat_id) per Telegram's own docs.
# --------------------------------------------------------------------------
TELEGRAM_ENABLED = True
TELEGRAM_BOT_TOKEN = "8823671490:AAGHlBJ4e77NEVuQSpVlucI24QxUMQw1Wf0"
TELEGRAM_CHAT_ID = "5871058233"

# --------------------------------------------------------------------------
# WhatsApp alerts via Twilio
# Sign up at twilio.com, enable the WhatsApp sandbox (or a verified sender),
# and get these three values from your Twilio console.
# --------------------------------------------------------------------------
WHATSAPP_ENABLED = True
TWILIO_ACCOUNT_SID = "PASTE_YOUR_TWILIO_ACCOUNT_SID_HERE"
TWILIO_AUTH_TOKEN = "PASTE_YOUR_TWILIO_AUTH_TOKEN_HERE"
TWILIO_WHATSAPP_FROM = "whatsapp:+14155238886"   # Twilio sandbox number, default
TWILIO_WHATSAPP_TO = "whatsapp:+91XXXXXXXXXX"     # YOUR phone number, with country code
