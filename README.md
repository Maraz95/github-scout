# github-scout

An agent skill for Claude Code that turns a project idea into a focused GitHub search and compares
the best repositories in a short table.

- **No dependencies.** Python standard library only.
- **Easy on rate limits.** One GitHub API request per search; READMEs and dependency files come
  from `raw.githubusercontent.com`.
- **Easy on context.** Each repository is reduced to a few fields and a 600-character summary.

## Install

```bash
npx skills add Maraz95/github-scout
```

The repository is private, so this needs a GitHub login with access to it.

Then ask Claude something like *"Find me an open-source Discord music bot in Python."*

## Authentication

The first match is used:

1. The `GITHUB_TOKEN` environment variable
2. The GitHub CLI login (`gh auth token`)
3. No token, limited to 5 results

The token is only ever sent to `api.github.com`.

## Use the script directly

```bash
python scripts/search_repos.py "topic:discord-bot language:python stars:>50" --limit 5
```

| Option | Default | Description |
| --- | --- | --- |
| `--limit` | `10` | Number of results, 1-30 |
| `--sort` | `best-match` | `best-match`, `stars` or `updated` |

The output is a JSON array:

```json
[
  {
    "name": "Rapptz/discord.py",
    "url": "https://github.com/Rapptz/discord.py",
    "stars": 16232,
    "last_push": "2026-12-15",
    "license": "MIT",
    "deps": ["aiohttp", "audioop-lts"],
    "summary": "discord.py A modern, easy to use, feature-rich, and async ready API wrapper…"
  }
]
```

Warnings and errors go to stderr. The exit code is `1` if the search fails.

## Limits

- Archived repositories and `awesome-*` lists are always skipped.
- `deps` holds up to 12 names from `package.json`, `pyproject.toml` and `requirements.txt` in the
  repository root. Monorepos and other ecosystems return an empty list.
- Reading `pyproject.toml` needs Python 3.11 or newer; the rest works on 3.8+.

## License

Proprietary. All rights reserved.
