# Sisal Tennis Name Scanner

Automated GitHub Actions runner. The workflow schedules one scan every five minutes.

## Required GitHub Actions secrets

Add these in Settings -> Secrets and variables -> Actions -> New repository secret:

- `PULSESCORE_API_KEY`
- `LIVETENNISAPI_KEY`
- `TELEGRAM_BOT_TOKEN`
- `TELEGRAM_CHAT_ID`

Never commit a `.env` file or paste API keys into source code.

## Run manually

Open the Actions tab, select "Sisal Tennis Name Scanner", then choose "Run workflow".

Note: GitHub scheduled workflows can be delayed, especially during high load. This is not a continuously running server and is not guaranteed to start at the exact minute. The SQLite database is restored/saved through Actions cache on a best-effort basis.
