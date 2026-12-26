# github-scout

An agent skill for Claude Code that turns a project idea into a few focused GitHub searches and
compares the best repositories in a short table.

- **Fast.** A search takes a few seconds.
- **Honest about activity.** Shows when the code last changed, not when a bot last pushed.
- **Careful.** Points out warning signs such as brand-new accounts or star counts without forks.
- **No dependencies.** Python standard library only.
- **Easy on context.** Each repository is reduced to a few fields and a 600-character summary.

## Example

> **You:** Find me an open-source Discord music bot in Python.

| Repo | Stars | Last update | License | Key dependencies | Why it helps |
| --- | --- | --- | --- | --- | --- |
| [Vocard](https://github.com/ChocoMeow/Vocard) | 618 | 2026-05-09 | MIT | discord.py, motor | Ready-made music bot with YouTube, Spotify and SoundCloud support |
| [Red-DiscordBot](https://github.com/Cog-Creators/Red-DiscordBot) | 5,794 | 2026-12-21 | GPL-3.0 | Python | Modular, self-hosted bot with music and moderation |
| [dismusic](https://github.com/shahriyardx/dismusic) | 62 | 2026-12-14 | MIT | discord.py, aiohttp | Adds music slash commands to a bot you already have |
| [Wavelink](https://github.com/PythonistaGuild/Wavelink) | 408 | 2026-04-23 | MIT | discord.py, aiohttp | Lavalink library for building your own player |
| [MusicBot](https://github.com/Just-Some-Bots/MusicBot) | 3,282 | 2024-11-25 (over a year ago) | MIT | discord.py, yt-dlp | The original Discord music bot, useful as a reference |

Data from December 2026.

## Install

```bash
npx skills add Maraz95/github-scout
```

You need Python 3.8 or newer. Version 3.11 or newer also reads `pyproject.toml` and `Cargo.toml`.

## Authentication

The first sign-in that GitHub accepts is used:

1. The `GITHUB_TOKEN` environment variable
2. The GitHub CLI login (`gh auth token`)
3. No token: at most 5 results, without commit, release and account dates

The token is only ever sent to `api.github.com`.

## Use the script directly

Pass up to three queries. Results are merged and duplicates removed.

```bash
python scripts/search_repos.py "discord bot language:python stars:>50" "topic:discord-bot language:python" --limit 5
```

| Option | Default | Description |
| --- | --- | --- |
| `--limit` | `10` | Number of results, 1-30 |
| `--sort` | `best-match` | `best-match`, `stars` or `updated` |

The output is a JSON array with one repository per line, shown here spread out:

```json
[
  {
    "name": "shahriyardx/dismusic",
    "url": "https://github.com/shahriyardx/dismusic",
    "cautions": [],
    "description": "Music cog for discord bots. Supports YouTube, YoutubeMusic, SoundCloud and Spotify.",
    "stars": 62,
    "language": "Python",
    "topics": ["discord", "discord-music-bot", "lavalink", "wavelink"],
    "last_commit": "2026-12-14",
    "last_release": "2026-12-03",
    "last_push": "2026-12-14",
    "license": "MIT",
    "deps": ["aiohttp", "discord.py"],
    "summary": "dismusic adds server-only music slash commands to a discord.py bot…"
  }
]
```

Warnings and errors go to stderr. The exit code is `1` if the search fails.

## Cautions

Fake repositories can buy stars and automate commits, so `cautions` lists signs worth a closer look:

- The owner account is less than 90 days old (needs a sign-in)
- 200 or more stars within 30 days of creation
- 100 or more stars but almost no forks
- The README gives a password for a downloadable archive
- The README asks to turn off antivirus and calls the detection a false alarm

About 2% of the 3,600 repositories used for tuning had at least one. **This is not a malware scan.**
Honest new projects can be flagged, and a careful attacker can avoid every sign. The README checks
understand English only. Review the code before you run it.

## Limits

- Each run makes up to three GitHub search requests, plus one for dates when signed in. READMEs and
  dependency files come from `raw.githubusercontent.com`.
- Archived repositories and `awesome-*` lists are always skipped.
- `deps` holds up to 12 names from `package.json`, `pyproject.toml`, `requirements.txt`,
  `Cargo.toml` and `go.mod` in the repository root. Monorepos and other ecosystems return an empty
  list.

## Development

The tests run offline and need nothing installed:

```bash
python -m unittest discover -s tests
```

## License

[MIT](LICENSE)
