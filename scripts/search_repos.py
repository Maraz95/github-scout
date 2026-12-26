#!/usr/bin/env python3
"""Search GitHub repositories and print a compact JSON digest.

Standard library only. Each run makes one GitHub search request per query (three
at most) and, when signed in, one GraphQL request for commit, release and
account dates. READMEs and dependency files come from raw.githubusercontent.com.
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
from datetime import date, datetime, timezone

try:
    import tomllib  # Python 3.11+
except ImportError:
    tomllib = None

SEARCH_URL = "https://api.github.com/search/repositories"
GRAPHQL_URL = "https://api.github.com/graphql"
RAW_URL = "https://raw.githubusercontent.com"
USER_AGENT = "github-scout"

MAX_QUERIES = 3
ANON_LIMIT = 5
MAX_LIMIT = 30
POOL_FACTOR = 3  # ask for extra candidates so filtering does not shrink the result
RANK_OFFSET = 10  # how strongly a top rank outweighs appearing in several searches
WORKERS = 12
TIMEOUT = 10
MAX_FILE_BYTES = 512 * 1024
README_SCAN_CHARS = 60_000
SUMMARY_CHARS = 600
MAX_DEPS = 12
MAX_TOPICS = 8

README_NAMES = ("README.md", "README.rst", "readme.md")
NETWORK_ERRORS = (OSError, http.client.HTTPException)  # URLError is an OSError


class SearchError(Exception):
    """A failure worth showing to the user as a single line."""


class TokenRejected(SearchError):
    """GitHub did not accept the token; another sign-in may still work."""


# --- GitHub access ---------------------------------------------------------


def find_gh():
    """Locate the GitHub CLI through PATH only.

    Windows also searches the current directory, where an untrusted project
    could have planted its own gh.exe.
    """
    name = "gh.exe" if os.name == "nt" else "gh"
    for folder in os.environ.get("PATH", "").split(os.pathsep):
        path = os.path.join(folder.strip('"'), name)
        if os.path.isabs(path) and os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def get_gh_token():
    gh = find_gh()
    if not gh:
        return None
    # gh echoes GITHUB_TOKEN back when it is set, which would hide the stored login.
    env = {key: value for key, value in os.environ.items() if key != "GITHUB_TOKEN"}
    try:
        result = subprocess.run(
            [gh, "auth", "token"], capture_output=True, text=True, timeout=TIMEOUT, env=env
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() or None if result.returncode == 0 else None


def credentials():
    """Yield tokens in order of preference, then None for anonymous access."""
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        yield token
    token = get_gh_token()
    if token:
        yield token
    yield None


def call_api(url, token, body=None):
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": USER_AGENT,
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        return json.load(response)


def search(query, sort, per_page, token):
    if not re.search(r"\barchived:", query):
        query += " archived:false"
    params = {"q": query, "per_page": per_page}
    if sort != "best-match":
        params["sort"] = sort
    try:
        return call_api(f"{SEARCH_URL}?{urllib.parse.urlencode(params)}", token)["items"]
    except urllib.error.HTTPError as error:
        if error.code == 401 and token:
            raise TokenRejected(describe_http_error(error)) from None
        raise SearchError(describe_http_error(error)) from None
    except NETWORK_ERRORS as error:
        raise SearchError(f"could not reach GitHub: {error}") from None
    except (ValueError, KeyError, TypeError):
        raise SearchError("GitHub returned an unreadable response") from None


def search_all(queries, sort, per_page, token):
    """Run every query; one failing query does not discard the others."""
    with ThreadPoolExecutor(max_workers=MAX_QUERIES) as pool:
        jobs = [pool.submit(search, query, sort, per_page, token) for query in queries]
    results, errors = [], []
    for query, job in zip(queries, jobs):
        try:
            results.append(job.result())
        except TokenRejected:
            raise
        except SearchError as error:
            errors.append((query, error))
    if not results:
        raise errors[0][1]
    for query, error in errors:
        warn(f"skipped query {query!r}: {error}")
    return results


def find_candidates(queries, sort, limit):
    """Search with the first accepted sign-in; return the token and the best items."""
    for token in credentials():
        if token is None and limit > ANON_LIMIT:
            limit = ANON_LIMIT
            warn(f"no working GitHub token, returning at most {ANON_LIMIT} results")
        try:
            results = search_all(queries, sort, limit * POOL_FACTOR, token)
        except TokenRejected:
            warn("GitHub rejected a token (401), trying the next sign-in")
            continue
        items = merge_results(results, sort)
        return token, [item for item in items if is_healthy(item)][:limit]


def merge_results(results, sort):
    """Merge ranked lists, favouring high ranks and repositories found repeatedly."""
    items, scores = {}, {}
    for ranked in results:
        for rank, item in enumerate(ranked):
            name = item["full_name"]
            items.setdefault(name, item)
            scores[name] = scores.get(name, 0) + 1 / (RANK_OFFSET + rank)
    keys = {
        "stars": lambda item: item["stargazers_count"],
        "updated": lambda item: item.get("pushed_at") or "",
        "best-match": lambda item: scores[item["full_name"]],
    }
    return sorted(items.values(), key=keys[sort], reverse=True)


DETAIL_FIELDS = (
    "defaultBranchRef { target { ... on Commit { committedDate } } } "
    "latestRelease { publishedAt } "
    "owner { ... on User { createdAt } ... on Organization { createdAt } }"
)


def get_details(repos, token):
    """Return {repo: dates} for what the search results do not contain.

    Search results only carry pushed_at, which also moves when a bot pushes to a
    side branch, so it can make an abandoned project look active.
    """
    if not token or not repos:
        return {}
    parts = []
    for index, repo in enumerate(repos):
        owner, name = map(json.dumps, repo.split("/"))
        parts.append(f"r{index}: repository(owner: {owner}, name: {name}) {{ {DETAIL_FIELDS} }}")
    try:
        reply = call_api(GRAPHQL_URL, token, {"query": "{ " + " ".join(parts) + " }"})
    except (*NETWORK_ERRORS, ValueError) as error:
        warn(f"commit and account dates unavailable: {error}")
        return {}
    data = as_dict(as_dict(reply).get("data"))
    details = {}
    for index, repo in enumerate(repos):
        node = as_dict(data.get(f"r{index}"))
        commit = as_dict(as_dict(node.get("defaultBranchRef")).get("target"))
        details[repo] = {
            "last_commit": as_day(commit.get("committedDate")),
            "last_release": as_day(as_dict(node.get("latestRelease")).get("publishedAt")),
            "owner_created": as_day(as_dict(node.get("owner")).get("createdAt")),
        }
    return details


def as_day(timestamp):
    return timestamp[:10] if timestamp else None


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


def fetch_readme(repo):
    for filename in README_NAMES:
        text = fetch_raw(repo, filename)
        if text:
            return text
    return ""


# --- Cautions --------------------------------------------------------------

# Tuned on about 3,600 repositories from varied searches, of which these flag
# roughly 2%. They are reasons to look closer, never proof of malware.
NEW_ACCOUNT_DAYS = 90
BURST_DAYS = 30
BURST_STARS = 200
FEW_FORKS_MIN_STARS = 100
FEW_FORKS_RATIO = 0.01
FEW_FORKS_MAX = 10  # popular editor extensions have low ratios but more forks than this

PASSWORD = re.compile(r"\bpass(?:word)?\b[*_`\s]*(?:[:=]|is\b)[*_`\s]*\S", re.I)
ARCHIVE = re.compile(r"\b(?:archive|zip|rar|7z|unzip|extract)\b", re.I)
ANTIVIRUS_OFF = re.compile(
    r"(?<!not )(?<!n't )(?<!need to )\b(?:disable|turn(?:ing)? off|deactivate|switch off|pause)\s"
    r"[^\n.]{0,40}(?:anti-?virus|defender|real-?time protection|smartscreen)",
    re.I,
)
FALSE_ALARM = re.compile(r"false[ -](?:positive|alarm|detection|flag)", re.I)


def excuses_antivirus(readme):
    """Tell "turn it off, it is a false alarm" from tools that offer it as a feature."""
    return any(
        FALSE_ALARM.search(readme, max(0, match.start() - 200), match.end() + 200)
        for match in ANTIVIRUS_OFF.finditer(readme)
    )


def find_cautions(item, owner_created, readme, today=None):
    today = today or datetime.now(timezone.utc).date()
    stars, forks = item["stargazers_count"], item.get("forks_count")
    account_age = days_since(owner_created, today)
    repo_age = days_since(as_day(item.get("created_at")), today)

    cautions = []
    if account_age is not None and account_age < NEW_ACCOUNT_DAYS:
        cautions.append(f"owner account is only {account_age} days old")
    if repo_age is not None and repo_age < BURST_DAYS and stars >= BURST_STARS:
        cautions.append(f"{stars} stars within {repo_age} days of creation")
    few_forks = forks is not None and forks <= min(stars * FEW_FORKS_RATIO, FEW_FORKS_MAX)
    if few_forks and stars >= FEW_FORKS_MIN_STARS:
        cautions.append(f"unusually few forks: {forks} for {stars} stars")
    if any(PASSWORD.search(line) and ARCHIVE.search(line) for line in readme.splitlines()):
        cautions.append("README gives a password for a downloadable archive")
    if excuses_antivirus(readme):
        cautions.append("README asks to turn off antivirus and calls it a false alarm")
    return cautions


def days_since(day, today):
    return (today - date.fromisoformat(day)).days if day else None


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


def parse_cargo(text):
    if tomllib is None:
        return []
    data = tomllib.loads(text)
    workspace = as_dict(data.get("workspace"))
    return [*as_dict(data.get("dependencies")), *as_dict(workspace.get("dependencies"))]


GO_REQUIREMENT = re.compile(r"\s*(?:require\s+)?([\w-]+\.[\w.-]+/\S+)\s+v\d")


def parse_go_mod(text):
    names = []
    for line in text.splitlines():
        match = GO_REQUIREMENT.match(line)
        if match and "// indirect" not in line and "=>" not in line:
            names.append(re.sub(r"^github\.com/", "", match.group(1)))
    return names


DEPENDENCY_PARSERS = {
    "Cargo.toml": parse_cargo,
    "go.mod": parse_go_mod,
    "package.json": parse_package_json,
    "pyproject.toml": parse_pyproject,
    "requirements.txt": parse_requirements,
}
# Fetched only for repositories in that language, to avoid needless requests.
LANGUAGE_MANIFESTS = {"Cargo.toml": "Rust", "go.mod": "Go"}


def manifests_for(language):
    return [f for f in DEPENDENCY_PARSERS if LANGUAGE_MANIFESTS.get(f, language) == language]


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


def build_digest(items, token):
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        details_job = pool.submit(get_details, [item["full_name"] for item in items], token)
        jobs = [
            (
                item,
                pool.submit(fetch_readme, item["full_name"]),
                [
                    pool.submit(get_deps, item["full_name"], filename)
                    for filename in manifests_for(item.get("language"))
                ],
            )
            for item in items
        ]
        details = details_job.result()
        return [
            describe(
                item,
                details.get(item["full_name"], {}),
                readme.result(),
                merge_deps(job.result() for job in deps),
            )
            for item, readme, deps in jobs
        ]


def describe(item, details, readme, deps):
    return {
        "name": item["full_name"],
        "url": item["html_url"],
        "cautions": find_cautions(item, details.get("owner_created"), readme),
        "description": " ".join((item.get("description") or "").split()),
        "stars": item["stargazers_count"],
        "language": item.get("language"),
        "topics": (item.get("topics") or [])[:MAX_TOPICS],
        "last_commit": details.get("last_commit"),
        "last_release": details.get("last_release"),
        "last_push": as_day(item.get("pushed_at")),
        "license": (item.get("license") or {}).get("spdx_id"),
        "deps": deps,
        "summary": summarize(readme),
    }


def warn(message):
    print(f"warning: {message}", file=sys.stderr)


def parse_args():
    parser = argparse.ArgumentParser(description="Search GitHub and print a JSON digest.")
    parser.add_argument(
        "queries",
        nargs="+",
        metavar="query",
        help=f'1-{MAX_QUERIES} queries, e.g. "discord bot language:python stars:>50"',
    )
    parser.add_argument("--limit", type=int, default=10, help=f"1-{MAX_LIMIT}, default 10")
    parser.add_argument(
        "--sort", choices=("best-match", "stars", "updated"), default="best-match"
    )
    args = parser.parse_args()
    args.queries = list(dict.fromkeys(query.strip() for query in args.queries))
    if "" in args.queries:
        parser.error("query must not be empty")
    if len(args.queries) > MAX_QUERIES:
        parser.error(f"at most {MAX_QUERIES} queries are allowed; quote each one")
    if not 1 <= args.limit <= MAX_LIMIT:
        parser.error(f"--limit must be between 1 and {MAX_LIMIT}")
    return args


def main():
    # Windows consoles default to a legacy code page that cannot print emoji.
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

    args = parse_args()
    try:
        token, items = find_candidates(args.queries, args.sort, args.limit)
    except SearchError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1

    # One repository per line: readable, without spending tokens on indentation.
    rows = [json.dumps(row, ensure_ascii=False) for row in build_digest(items, token)]
    print("[\n" + ",\n".join(rows) + "\n]" if rows else "[]")
    return 0


if __name__ == "__main__":
    sys.exit(main())
