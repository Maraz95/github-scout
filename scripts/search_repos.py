#!/usr/bin/env python3
"""Search GitHub repositories and print a compact JSON digest.

Standard library only. Each run makes exactly one GitHub REST API request;
READMEs and dependency files come from raw.githubusercontent.com.
"""

import argparse
import html
import http.client
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

try:
    import tomllib  # Python 3.11+
except ImportError:
    tomllib = None

API_URL = "https://api.github.com/search/repositories"
RAW_URL = "https://raw.githubusercontent.com"
USER_AGENT = "github-scout"

ANON_LIMIT = 5
MAX_LIMIT = 30
POOL_FACTOR = 3  # ask for extra candidates so filtering does not shrink the result
WORKERS = 12
TIMEOUT = 10
MAX_FILE_BYTES = 512 * 1024
README_SCAN_CHARS = 60_000
SUMMARY_CHARS = 600
MIN_SUMMARY_CHARS = 40
MAX_DEPS = 12

README_NAMES = ("README.md", "README.rst", "readme.md")
NETWORK_ERRORS = (OSError, http.client.HTTPException)  # URLError is an OSError


class SearchError(Exception):
    """A failure worth showing to the user as a single line."""


# --- GitHub access ---------------------------------------------------------


def get_token():
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        return token
    try:
        result = subprocess.run(
            ["gh", "auth", "token"], capture_output=True, text=True, timeout=TIMEOUT
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() or None if result.returncode == 0 else None


def search(query, sort, per_page, token):
    if not re.search(r"\barchived:", query):
        query += " archived:false"
    params = {"q": query, "per_page": per_page}
    if sort != "best-match":
        params["sort"] = sort

    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": USER_AGENT,
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    request = urllib.request.Request(
        f"{API_URL}?{urllib.parse.urlencode(params)}", headers=headers
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            return json.load(response).get("items", [])
    except urllib.error.HTTPError as error:
        raise SearchError(describe_http_error(error)) from None
    except NETWORK_ERRORS as error:
        raise SearchError(f"could not reach GitHub: {error}") from None
    except ValueError:
        raise SearchError("GitHub returned an unreadable response") from None


def describe_http_error(error):
    if error.code == 401:
        return "GitHub rejected the token (401). Check GITHUB_TOKEN or run: gh auth login"
    if error.code in (403, 429):
        reset = error.headers.get("X-RateLimit-Reset", "")
        if error.headers.get("X-RateLimit-Remaining") == "0" and reset.isdigit():
            when = time.strftime("%H:%M:%S", time.localtime(int(reset)))
            return f"GitHub rate limit reached. Try again after {when}"
        return f"GitHub refused the request ({error.code}). Wait a minute and try again"
    if error.code == 422:
        return "GitHub could not understand the query (422). Check the qualifiers"
    return f"GitHub returned HTTP {error.code}"


def fetch_raw(repo, filename):
    """Return the file's text, or None if it is missing or unavailable.

    No token is sent here: it belongs to api.github.com only.
    """
    url = f"{RAW_URL}/{urllib.parse.quote(repo)}/HEAD/{filename}"
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            return decode(response.read(MAX_FILE_BYTES))
    except urllib.error.HTTPError as error:
        if error.code != 404:
            warn(f"{repo}/{filename}: HTTP {error.code}")
    except NETWORK_ERRORS as error:
        warn(f"{repo}/{filename}: {error}")
    return None


def decode(data):
    # PowerShell's "pip freeze > requirements.txt" produces UTF-16.
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", errors="replace")
    return data.decode("utf-8-sig", errors="replace")


# --- Filtering -------------------------------------------------------------


def is_healthy(item):
    """Reject archived repositories and link-only "awesome" lists."""
    if item.get("archived") or item["name"].lower().startswith(("awesome-", "awesome_")):
        return False
    return not {"awesome", "awesome-list"} & set(item.get("topics") or [])


# --- README summary --------------------------------------------------------

_PARENS = r"\([^()]*(?:\([^()]*\)[^()]*)*\)"

# Order matters: code goes first, images before links, links before HTML tags.
CLEANUP_STEPS = [
    (re.compile(p, flags), replacement)
    for p, flags, replacement in [
        # Fenced code; an unclosed fence runs to the end of the text.
        (r"^[ \t>]*(`{3,}|~{3,}).*?(?:^[ \t>]*\1[`~]*[ \t]*$|\Z)", re.M | re.S, " "),
        (r"<!--.*?(?:-->|\Z)", re.S, " "),
        (r"<(pre|script|style|svg)\b.*?</\1\s*>", re.S | re.I, " "),
        # reStructuredText directives with their indented body, and heading rules.
        (r"^\.\. .*(?:\n(?:[ \t]+.*|[ \t]*(?=\n[ \t]+\S)))*", re.M, " "),
        (r"^[ \t]*([=\-~^\"*#+_])\1{2,}[ \t]*$", re.M, " "),
        (r"`([^`<]+?)\s*<[^>`]+>`__?", 0, r"\1"),
        # Images and badges, then links (keeping their text).
        (r"!\[[^\]]*\]\s*(?:" + _PARENS + r"|\[[^\]]*\])", 0, " "),
        (r"^[ \t]*\[[^\]]+\]:[ \t]*\S.*$", re.M, " "),
        (r"\[([^\[\]]*)\](?:" + _PARENS + r"|\[[^\]]*\])", 0, r"\1"),
        # HTML tags, autolinks and bare URLs.
        (r"</?[a-zA-Z][^>]*>", 0, " "),
        (r"https?://\S+", 0, " "),
        # Table rows, GitHub alert markers, then line-leading Markdown syntax.
        (r"^[ \t]*\|.*$", re.M, " "),
        (r"\[!(?:NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]", re.I, " "),
        (r"^[ \t]*(?:>[ \t]*)*(?:#{1,6}[ \t]+|[-*+][ \t]+)?", re.M, ""),
        (r"\*\*|__|`+|(?<!\w)[*_](?=\w)|(?<=\w)[*_](?!\w)", 0, ""),
    ]
]


def summarize(readme):
    text = readme[:README_SCAN_CHARS].replace("\r\n", "\n")
    for pattern, replacement in CLEANUP_STEPS:
        text = pattern.sub(replacement, text)
    return truncate(" ".join(html.unescape(text).split()))


def truncate(text):
    if len(text) <= SUMMARY_CHARS:
        return text
    cut = text[: SUMMARY_CHARS - 1]
    # Prefer a word boundary, unless the text has none nearby (e.g. Chinese).
    space = cut.rfind(" ")
    if space > SUMMARY_CHARS * 0.8:
        cut = cut[:space]
    return cut.rstrip() + "…"


def get_summary(repo, description):
    for filename in README_NAMES:
        text = fetch_raw(repo, filename)
        if text:
            summary = summarize(text)
            if len(summary) >= MIN_SUMMARY_CHARS:
                return summary
            break
    return truncate(" ".join((description or "").split()))


# --- Dependencies ----------------------------------------------------------

REQUIREMENT_NAME = re.compile(r"\s*([A-Za-z0-9][\w.-]*)(?=\s*(?:$|[\[(<>=!~;@#,]))")


def requirement_names(lines):
    matches = (REQUIREMENT_NAME.match(line) for line in lines if isinstance(line, str))
    return [match.group(1) for match in matches if match]


def as_dict(value):
    return value if isinstance(value, dict) else {}


def parse_package_json(text):
    data = as_dict(json.loads(text))
    # Many front-end and game projects list everything under devDependencies.
    return list(as_dict(data.get("dependencies")) or as_dict(data.get("devDependencies")))


def parse_pyproject(text):
    if tomllib is None:
        return []
    data = tomllib.loads(text)
    declared = as_dict(data.get("project")).get("dependencies")
    names = requirement_names(declared if isinstance(declared, list) else [])
    poetry = as_dict(as_dict(data.get("tool")).get("poetry"))
    names += [n for n in as_dict(poetry.get("dependencies")) if n.lower() != "python"]
    return names


def parse_requirements(text):
    return requirement_names(text.splitlines())


DEPENDENCY_PARSERS = {
    "package.json": parse_package_json,
    "pyproject.toml": parse_pyproject,
    "requirements.txt": parse_requirements,
}


def get_deps(repo, filename):
    text = fetch_raw(repo, filename)
    if not text:
        return []
    try:
        return DEPENDENCY_PARSERS[filename](text)
    except (ValueError, RecursionError):  # malformed JSON or TOML
        return []


def merge_deps(groups):
    unique = {}
    for name in (name for group in groups for name in group):
        unique.setdefault(re.sub(r"[-_.]+", "-", name.lower()), name)
    return list(unique.values())[:MAX_DEPS]


# --- Output ----------------------------------------------------------------


def build_digest(items):
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        jobs = [
            (
                item,
                pool.submit(get_summary, item["full_name"], item.get("description")),
                [pool.submit(get_deps, item["full_name"], f) for f in DEPENDENCY_PARSERS],
            )
            for item in items
        ]
        return [
            {
                "name": item["full_name"],
                "url": item["html_url"],
                "stars": item["stargazers_count"],
                "last_push": (item.get("pushed_at") or "")[:10],
                "license": (item.get("license") or {}).get("spdx_id"),
                "deps": merge_deps(job.result() for job in deps),
                "summary": summary.result(),
            }
            for item, summary, deps in jobs
        ]


def warn(message):
    print(f"warning: {message}", file=sys.stderr)


def parse_args():
    parser = argparse.ArgumentParser(description="Search GitHub and print a JSON digest.")
    parser.add_argument("query", help='e.g. "topic:discord-bot language:python stars:>50"')
    parser.add_argument("--limit", type=int, default=10, help=f"1-{MAX_LIMIT}, default 10")
    parser.add_argument(
        "--sort", choices=("best-match", "stars", "updated"), default="best-match"
    )
    args = parser.parse_args()
    args.query = args.query.strip()
    if not args.query:
        parser.error("query must not be empty")
    if not 1 <= args.limit <= MAX_LIMIT:
        parser.error(f"--limit must be between 1 and {MAX_LIMIT}")
    return args


def main():
    # Windows consoles default to a legacy code page that cannot print emoji.
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

    args = parse_args()
    token = get_token()
    limit = args.limit
    if not token and limit > ANON_LIMIT:
        limit = ANON_LIMIT
        warn(f"no GitHub token found, returning at most {ANON_LIMIT} results")

    try:
        items = search(args.query, args.sort, limit * POOL_FACTOR, token)
    except SearchError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1

    digest = build_digest([item for item in items if is_healthy(item)][:limit])
    print(json.dumps(digest, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
