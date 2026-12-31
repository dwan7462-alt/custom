# SMS Telegram Bot — Render deployment

## Files
- `main.py`: Telegram SMS bot
- `requirements.txt`: Python dependencies
- `render.yaml`: Render Background Worker Blueprint
- `.env.example`: environment variable template

## Deploy to Render
1. Extract this ZIP and push the files to a GitHub repository.
2. In Render, choose **New +** -> **Blueprint** and connect that repository.
3. Render reads `render.yaml` and creates a Background Worker.
4. Set `BOT_TOKEN`, `SMS_USER`, `SMS_PASS`, and `ALLOWED_IDS` in the service Environment settings.
5. Deploy and check the worker logs.

## Important
- This is a polling worker. Do not run another copy of the same bot token at the same time (for example, on your PC and Render simultaneously).
- The Blueprint requests a 1 GB persistent disk mounted at `/var/data`. Persistent disks require a paid Render service/plan; check current Render pricing and availability before deploying.
- Never commit real bot tokens or SMS gateway passwords to GitHub.
- Rotate any credentials previously pasted into chats or source files.
- HTTP success means the gateway accepted the request; it does not prove the recipient received the SMS. Check the gateway's delivery report.
- The SMS request JSON follows the format in the supplied bot code. Confirm it against your SMS gateway account/API documentation.
- `ALLOWED_IDS` should contain your Telegram numeric user ID. Leaving it blank allows any Telegram user to access the bot.
