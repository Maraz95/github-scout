"""Offline tests: no test here touches the network or a real GitHub login."""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from datetime import date
from email.message import Message
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import search_repos as scout  # noqa: E402

NEEDS_TOML = unittest.skipIf(scout.tomllib is None, "tomllib needs Python 3.11+")


def repo(name, **extra):
    return {
        "full_name": f"owner/{name}",
        "name": name,
        "html_url": f"https://github.com/owner/{name}",
        "stargazers_count": 100,
        "pushed_at": "2026-12-01T00:00:00Z",
        "language": "Python",
        **extra,
    }


def http_error(code, **headers):
    message = Message()
    for key, value in headers.items():
        message[key.replace("_", "-")] = value
    return urllib.error.HTTPError("https://api.github.com", code, "", message, None)


class Quiet(unittest.TestCase):
    """Capture stderr so that expected warnings can be checked."""

    def setUp(self):
        self.stderr = io.StringIO()
        redirect = contextlib.redirect_stderr(self.stderr)
        redirect.__enter__()
        self.addCleanup(redirect.__exit__, None, None, None)


class SummaryTests(unittest.TestCase):
    def test_markdown_noise_is_removed(self):
        text = scout.summarize(
            "<!-- hidden -->\n"
            '<h1 align="center">My <b>App</b></h1>\n'
            "[![Build](https://x/b.svg)](https://x/ci) ![logo](a_(1).png)\n"
            "Use **bold** snake_case and [docs](https://d.io/x_(y)).\n"
            "```js\nSECRET_CODE()\n```\n"
            "| a | b |\n|---|---|\n"
            "> Hello &amp; bye\n"
        )
        self.assertEqual(text, "My App Use bold snake_case and docs. Hello & bye")

    def test_unclosed_code_fence_is_removed(self):
        self.assertEqual(scout.summarize("Intro\n```\nCODE"), "Intro")

    def test_restructured_text_directives_are_removed(self):
        text = scout.summarize(
            "Title\n=====\n\n.. image:: https://x/y.png\n   :target: https://z\n\nBody.\n"
        )
        self.assertEqual(text, "Title Body.")

    def test_length_limit(self):
        for text in ("word " * 500, "爬" * 2000):
            self.assertLessEqual(len(scout.summarize(text)), scout.SUMMARY_CHARS)

    def test_falls_back_to_rst_readme(self):
        files = {"README.rst": "An RST readme"}
        with mock.patch.object(scout, "fetch_raw", lambda _, name: files.get(name)):
            self.assertEqual(scout.fetch_readme("owner/a"), "An RST readme")


class DependencyTests(unittest.TestCase):
    def test_requirements(self):
        text = (
            "# comment\n-r base.txt\nFlask==2.0\nuvicorn[standard]>=1\n"
            "git+https://g/x\n./local\nfoo @ https://x\nbar; python_version<'3'\n"
        )
        self.assertEqual(scout.parse_requirements(text), ["Flask", "uvicorn", "foo", "bar"])

    def test_package_json_uses_dev_dependencies_only_as_fallback(self):
        both = '{"dependencies": {"react": "1"}, "devDependencies": {"vite": "1"}}'
        self.assertEqual(scout.parse_package_json(both), ["react"])
        self.assertEqual(scout.parse_package_json('{"devDependencies": {"vite": "1"}}'), ["vite"])

    def test_go_mod_keeps_direct_requirements(self):
        text = (
            "module github.com/me/app\n\ngo 1.24\n\n"
            "require github.com/spf13/cobra v1.8.0\n"
            "require (\n\tgithub.com/gin-gonic/gin v1.10.0\n\tgo.uber.org/zap v1.27.0\n"
            "\tgolang.org/x/sys v0.20.0 // indirect\n)\n"
            "replace (\n\tgithub.com/old/one v1.0.0 => github.com/new/one v1.1.0\n)\n"
        )
        self.assertEqual(
            scout.parse_go_mod(text), ["spf13/cobra", "gin-gonic/gin", "go.uber.org/zap"]
        )

    @NEEDS_TOML
    def test_cargo(self):
        text = (
            '[dependencies]\nclap = "4"\nserde = { version = "1" }\n'
            '[dev-dependencies]\ntempfile = "3"\n[workspace.dependencies]\ntokio = "1"\n'
        )
        self.assertEqual(scout.parse_cargo(text), ["clap", "serde", "tokio"])

    @NEEDS_TOML
    def test_pyproject(self):
        text = (
            '[project]\ndependencies = ["a>=1", "b[x] (>=2)"]\n'
            '[tool.poetry.dependencies]\npython = "^3"\nc = "1"\n'
        )
        self.assertEqual(scout.parse_pyproject(text), ["a", "b", "c"])

    def test_malformed_manifest_is_ignored(self):
        with mock.patch.object(scout, "fetch_raw", return_value="{ not json"):
            self.assertEqual(scout.get_deps("owner/a", "package.json"), [])

    def test_merge_removes_duplicates_and_caps(self):
        self.assertEqual(scout.merge_deps([["PyYAML", "a_b"], ["pyyaml", "A-B"]]), ["PyYAML", "a_b"])
        self.assertEqual(len(scout.merge_deps([map(str, range(50))])), scout.MAX_DEPS)

    def test_language_manifests_are_fetched_only_when_relevant(self):
        self.assertIn("go.mod", scout.manifests_for("Go"))
        self.assertNotIn("go.mod", scout.manifests_for("Python"))
        self.assertNotIn("Cargo.toml", scout.manifests_for(None))
        self.assertIn("package.json", scout.manifests_for("Rust"))


class RankingTests(unittest.TestCase):
    def names(self, items):
        return [item["name"] for item in items]

    def test_unhealthy_repositories_are_dropped(self):
        self.assertFalse(scout.is_healthy(repo("app", archived=True)))
        self.assertFalse(scout.is_healthy(repo("awesome-python")))
        self.assertFalse(scout.is_healthy(repo("Awesome_Python")))
        self.assertFalse(scout.is_healthy(repo("list", topics=["awesome-list"])))
        self.assertTrue(scout.is_healthy(repo("awesome")))
        self.assertTrue(scout.is_healthy(repo("my-awesome-app")))

    def test_repeated_results_rank_first_without_duplicates(self):
        a, b, c = repo("a"), repo("b"), repo("c")
        merged = scout.merge_results([[a, b], [c, b]], "best-match")
        self.assertEqual(self.names(merged), ["b", "a", "c"])

    def test_explicit_sort_applies_across_queries(self):
        low, high = repo("low", stargazers_count=1), repo("high", stargazers_count=9)
        self.assertEqual(self.names(scout.merge_results([[low], [high]], "stars")), ["high", "low"])


class SignInTests(Quiet):
    def test_gh_in_current_directory_is_ignored(self):
        name = "gh.exe" if os.name == "nt" else "gh"
        start = os.getcwd()
        with tempfile.TemporaryDirectory() as planted, tempfile.TemporaryDirectory() as empty:
            fake = Path(planted, name)
            fake.write_text("")
            fake.chmod(0o755)
            os.chdir(planted)
            try:
                for path in (empty, "", ".", os.pathsep.join(["", ".", empty])):
                    with mock.patch.dict(os.environ, {"PATH": path}):
                        self.assertIsNone(scout.find_gh())
                with mock.patch.dict(os.environ, {"PATH": planted}):
                    self.assertEqual(scout.find_gh(), os.path.join(planted, name))
            finally:
                os.chdir(start)

    def test_gh_does_not_receive_github_token(self):
        done = mock.Mock(returncode=0, stdout="stored\n")
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "expired"}), mock.patch.object(
            scout, "find_gh", return_value="gh"
        ), mock.patch.object(scout.subprocess, "run", return_value=done) as run:
            self.assertEqual(list(scout.credentials()), ["expired", "stored", None])
        self.assertNotIn("GITHUB_TOKEN", run.call_args.kwargs["env"])

    def test_rejected_token_falls_through_to_the_next(self):
        def call_api(url, token, body=None):
            if token == "expired":
                raise http_error(401)
            return {"items": [repo("a")]}

        with mock.patch.object(scout, "credentials", return_value=["expired", "good", None]):
            with mock.patch.object(scout, "call_api", call_api):
                token, items = scout.find_candidates(["x"], "best-match", 10)
        self.assertEqual((token, len(items)), ("good", 1))
        self.assertIn("rejected", self.stderr.getvalue())

    def test_anonymous_results_are_capped(self):
        found = {"items": [repo(str(n)) for n in range(15)]}
        with mock.patch.object(scout, "credentials", return_value=[None]):
            with mock.patch.object(scout, "call_api", return_value=found):
                _, items = scout.find_candidates(["x"], "best-match", 10)
        self.assertEqual(len(items), scout.ANON_LIMIT)


class SearchTests(Quiet):
    def test_archived_filter_is_added_once(self):
        with mock.patch.object(scout, "call_api", return_value={"items": []}) as call:
            scout.search("a", "best-match", 10, None)
            scout.search("a archived:true", "stars", 10, None)
        first, second = (c.args[0] for c in call.call_args_list)
        self.assertIn("archived%3Afalse", first)
        self.assertNotIn("archived%3Afalse", second)
        self.assertIn("sort=stars", second)

    def test_one_failed_query_keeps_the_others(self):
        def search(query, *_):
            if query == "bad":
                raise scout.SearchError("nope")
            return [repo("a")]

        with mock.patch.object(scout, "search", search):
            self.assertEqual(len(scout.search_all(["bad", "good"], "best-match", 10, None)), 1)
            with self.assertRaises(scout.SearchError):
                scout.search_all(["bad"], "best-match", 10, None)
        self.assertIn("skipped query 'bad'", self.stderr.getvalue())

    def test_rate_limit_message_names_the_reset_time(self):
        error = http_error(403, X_RateLimit_Remaining="0", X_RateLimit_Reset="1798293755")
        self.assertIn("Try again after", scout.describe_http_error(error))

    def test_token_is_never_sent_with_raw_downloads(self):
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "secret"}):
            with mock.patch.object(scout.urllib.request, "urlopen") as urlopen:
                urlopen.return_value.__enter__.return_value.read.return_value = b"text"
                self.assertEqual(scout.fetch_raw("owner/a", "README.md"), "text")
        self.assertFalse(urlopen.call_args.args[0].has_header("Authorization"))


class CautionTests(unittest.TestCase):
    TODAY = date(2026, 12, 26)

    def cautions(self, owner_created=None, readme="", **extra):
        item = repo("a", forks_count=30, created_at="2020-01-01T00:00:00Z")
        item.update(extra)
        return scout.find_cautions(item, owner_created, readme, self.TODAY)

    def test_ordinary_repository_has_none(self):
        readme = "Install with pip.\nSet password: secret in config.\nDownload the zip file."
        self.assertEqual(self.cautions("2015-01-01", readme), [])

    def test_missing_data_is_not_suspicious(self):
        self.assertEqual(self.cautions(created_at=None, forks_count=None), [])

    def test_new_owner_account(self):
        self.assertEqual(self.cautions("2026-12-16"), ["owner account is only 10 days old"])
        self.assertEqual(self.cautions("2026-09-27"), [])

    def test_star_burst(self):
        new = "2026-12-20T00:00:00Z"
        self.assertEqual(
            self.cautions(created_at=new, stargazers_count=900),
            ["900 stars within 6 days of creation"],
        )
        self.assertEqual(self.cautions(created_at=new, stargazers_count=150), [])

    def test_few_forks(self):
        self.assertEqual(
            self.cautions(stargazers_count=1500, forks_count=1),
            ["unusually few forks: 1 for 1500 stars"],
        )
        # A popular editor extension: low ratio, but plenty of forks.
        self.assertEqual(self.cautions(stargazers_count=14095, forks_count=115), [])
        self.assertEqual(self.cautions(stargazers_count=60, forks_count=0), [])

    def test_archive_password(self):
        for line in ("Download the zip (password: **1234**)", "**Archive password: `x`**"):
            with self.subTest(line=line):
                self.assertEqual(len(self.cautions(readme=line)), 1)
        self.assertEqual(self.cautions(readme="Zip files with or without password"), [])

    def test_antivirus_excuse(self):
        for text in (
            "Turn off antivirus - false positive",
            "It may cause false alarms. It is recommended to turn off the anti-virus software.",
        ):
            with self.subTest(text=text):
                self.assertEqual(len(self.cautions(readme=text)), 1)
        for text in (
            "* **Disable Windows Defender:** removes the antivirus",
            "Do not disable your antivirus. Report any false positive to us.",
        ):
            with self.subTest(text=text):
                self.assertEqual(self.cautions(readme=text), [])


class DetailTests(Quiet):
    def test_dates_are_read_and_gaps_tolerated(self):
        node = {
            "defaultBranchRef": {"target": {"committedDate": "2023-01-03T10:00:00Z"}},
            "latestRelease": None,
            "owner": {"createdAt": "2011-05-01T00:00:00Z"},
        }
        reply = {"data": {"r0": node, "r1": None}, "errors": [{"message": "x"}]}
        with mock.patch.object(scout, "call_api", return_value=reply):
            details = scout.get_details(["owner/a", "owner/b"], "token")
        self.assertEqual(
            details["owner/a"],
            {"last_commit": "2023-01-03", "last_release": None, "owner_created": "2011-05-01"},
        )
        self.assertEqual(set(details["owner/b"].values()), {None})

    def test_failure_and_anonymous_use_leave_dates_empty(self):
        with mock.patch.object(scout, "call_api", side_effect=http_error(502)) as call:
            self.assertEqual(scout.get_details(["owner/a"], None), {})
            call.assert_not_called()
            self.assertEqual(scout.get_details(["owner/a"], "token"), {})


class CommandLineTests(Quiet):
    def run_main(self, *args):
        stdout = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
        stderr = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
        with mock.patch.object(sys, "argv", ["search_repos.py", *args]):
            with mock.patch.object(sys, "stdout", stdout), mock.patch.object(sys, "stderr", stderr):
                code = scout.main()
                stdout.flush()
                stderr.flush()
        return code, stdout.buffer.getvalue().decode(), stderr.buffer.getvalue().decode()

    def test_output_fields_and_encoding(self):
        item = repo("a", description="Müzik  botu 🎵", topics=[str(n) for n in range(20)])
        with mock.patch.object(scout, "find_candidates", return_value=(None, [item])):
            with mock.patch.object(scout, "fetch_raw", return_value=None):
                code, out, _ = self.run_main("x")
        (row,) = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual(row["description"], "Müzik botu 🎵")
        self.assertEqual(row["last_push"], "2026-12-01")
        self.assertIsNone(row["last_commit"])
        self.assertEqual(len(row["topics"]), scout.MAX_TOPICS)
        self.assertEqual(
            list(row),
            "name url cautions description stars language topics last_commit last_release "
            "last_push license deps summary".split(),
        )

    def test_search_failure_exits_with_one_line(self):
        with mock.patch.object(scout, "find_candidates", side_effect=scout.SearchError("boom")):
            self.assertEqual(self.run_main("x"), (1, "", f"error: boom{os.linesep}"))

    def test_invalid_arguments_are_rejected(self):
        for args in (["  "], ["a", "b", "c", "d"], ["a", "--limit", "0"], ["a", "--limit", "31"]):
            with self.subTest(args=args), self.assertRaises(SystemExit):
                self.run_main(*args)


if __name__ == "__main__":
    unittest.main()
