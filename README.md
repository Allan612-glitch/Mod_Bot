# Discord Moderation Bot

A Discord moderation bot built with **discord.py** and **SQLite**. It filters banned words in messages and images, detects spam, alerts moderators to possible raids, and keeps moderation logs.

## Features

- **Banned-word filter:** each server has its own word list. The filter also looks for common workarounds such as leetspeak, lookalike characters, extra punctuation or spacing, and stretched-out letters.
- **Image text scanning:** reads English text in image attachments using local OCR. Images over 10 MiB or 20 million pixels are skipped. For animated or multi-page images, only the first and last frames are scanned.
- **Spam protection (off by default):** detects message floods, repeated messages, mass mentions, and link spam.
- **Raid alerts (off by default):** alerts the server and its owner when 10 or more members join within 30 seconds. No members are punished automatically.
- **Warnings:** spam and banned-word warnings are counted separately for each member in each server.
- **Moderation logs:** infractions are saved locally and can also be posted to a private channel. Saved logs older than 30 days are deleted by a cleanup task that runs at startup and every 24 hours.

Members with the **Moderate Members** permission are exempt from the word and spam filters.

## Warning Levels

| Active warnings in a category | Action |
|---|---|
| 1 | Warning |
| 2 | 1-hour timeout |
| 3 or more | 2-hour timeout |
| 4 or more, with `/banfeature` on | Ban |

The bot also tries to delete the offending message. By default, a category's count resets after 30 days without a new warning in that category. Change this with `/warningexpiry`.

## Requirements

- Python 3.11 or newer (installation and OCR tested with Python 3.14 on Windows)
- A Discord bot token
- The packages in `requirements.txt`
- English Tesseract language data at `tessdata/eng.traineddata`

`tesserocr` includes the Tesseract engine when installed from a prebuilt Windows package. If no prebuilt package is available for your system, you may need Tesseract, Leptonica, and build tools to install it.

## Installation

### 1. Clone the repository

```bash
git clone https://github.com/yourusername/discord-moderation-bot.git
cd discord-moderation-bot
```

### 2. Install the dependencies

Windows (PowerShell):

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

macOS or Linux:

```bash
python3 -m venv .venv
./.venv/bin/python -m pip install -r requirements.txt
```

### 3. Check the OCR language data

Make sure `tessdata/eng.traineddata` exists. If it doesn't, download `eng.traineddata` from [tessdata_fast](https://github.com/tesseract-ocr/tessdata_fast) and put it in the `tessdata` folder. Without it, image scans fail, but the rest of the bot still works.

### 4. Add your bot token

Create a `.env` file in the project folder:

```env
DISCORD_TOKEN=your_bot_token_here
```

Never share or commit this file. It is excluded by `.gitignore`.

### 5. Set up the bot in Discord

In the [Discord Developer Portal](https://discord.com/developers/applications), open your application's **Bot** page and turn on:

- **Server Members Intent**
- **Message Content Intent**

Create an invite link with the `bot` and `applications.commands` scopes and these permissions:

- View Channels
- Send Messages
- Embed Links
- Manage Messages
- Moderate Members
- Ban Members (only needed for `/banfeature`)

After inviting the bot, move its role **above the roles of the members it needs to moderate**.

## Run the Bot

Windows (PowerShell):

```powershell
.\.venv\Scripts\python.exe app.py
```

macOS or Linux:

```bash
./.venv/bin/python app.py
```

The bot syncs its slash commands when it starts.

## Commands

### Everyone

| Command | Description |
|---|---|
| `/about` | Learn about the bot |
| `/commands` | List the bot's commands |
| `/support` | Support the bot's development |

### Moderators

These commands require the **Moderate Members** permission.

| Command | Description |
|---|---|
| `/addword <word>` | Add a banned word |
| `/removeword <word>` | Remove a banned word |
| `/listwords` | Show the server's banned words |
| `/warnings <member>` | Show a member's active warnings |
| `/clearwarnings <member>` | Clear a member's warnings |
| `/logs <member>` | Show a member's 10 most recent infractions |
| `/banfeature` | Turn bans from the fourth warning on or off |
| `/spamprotection` | Turn spam protection on or off |
| `/raidprotection` | Turn raid alerts on or off |
| `/setmodlog [channel]` | Set the moderation-log channel, or leave out the channel to turn it off |
| `/warningexpiry <days>` | Set warning expiry from 0 to 365 days (0 means never) |

### Bot owner

The owner also has these prefix commands: `!announce`, `!supportserver`, `!supportpay`, `!survey`, `!pollannounce`, `!pollresults`, and `!servers`.

**Note:** `!announce`, `!supportserver`, `!supportpay`, `!survey`, and `!pollannounce` are meant for messages to every server the bot is in. Check the message text in `app.py` before using them.

## Data Files

The bot creates any missing database files when it starts.

| File | Contents |
|---|---|
| `guild_settings.db` | Server settings |
| `mod_logs.db` | Infraction logs, including usernames and message text |
| `naughty_words.db` | Each server's banned words |
| `polls.db` | IDs of poll messages |
| `users_warning.db` | Warning counts |

These files may contain private server data, so take care when sharing them.

## Project Structure

```text
.
├── app.py
├── requirements.txt
├── README.md
├── .gitignore
├── .env                    # Create this yourself; do not commit it
├── tessdata/
│   └── eng.traineddata
├── attached_assets/        # Images that app.py does not use
└── *.db                    # Bot data
```

## Known Limitations

- The word filter can match text inside longer words or across spaces. For example, banning `ass` also matches `class`.
- OCR accuracy depends on the image, so some text may be missed or misread.
