import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, quote, urlparse

import pytest
import requests

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import backlogger
import entrypoint

DEFAULT_WEBHOOK_URL = "https://example.com/hook"
FIXED_NOW = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)


def make_backlog_data(queries):
    return {
        "api": "https://example.com/issues.json",
        "web": "https://example.com/issues",
        "team": "Awesome Team",
        "queries": queries,
    }


class TestOutput(unittest.TestCase):
    @pytest.fixture(autouse=True)
    def capsys(self, capsys):
        self.capsys = capsys

    def setUp(self):
        data = make_backlog_data(
            [{"title": "Workable Backlog", "query": "query_id=123"}]
        )
        patcher = patch.object(backlogger, "data", data)
        patcher.start()
        self.addCleanup(patcher.stop)

    @patch.object(backlogger, "_today_nanoseconds", return_value=23)
    @patch("backlogger.json_rest")
    def test_influxdb(self, mock_json_rest, mock_today):
        mock_json_rest.side_effect = [
            {
                "issue_statuses": [
                    {"name": "In Progress", "id": 2},
                    {"name": "Feedback", "id": 4},
                ]
            },
            {
                "issues": [
                    {
                        "id": 1,
                        "status": {"name": "In Progress"},
                        "created_on": "2022-12-12T07:51:24Z",
                        "updated_on": "2022-12-19T12:34:52Z",
                    },
                    {
                        "id": 2,
                        "status": {"name": "In Progress"},
                        "created_on": "2022-12-06T21:32:03Z",
                        "updated_on": "2022-12-09T13:19:29Z",
                    },
                    {
                        "id": 3,
                        "status": {"name": "Feedback"},
                        "created_on": "2022-12-06T00:00:00Z",
                        "updated_on": "2022-12-14T00:00:00Z",
                    },
                    {
                        "id": 4,
                        "status": {"name": "Resolved"},
                        "created_on": "2022-12-06T13:57:05Z",
                        "updated_on": "2022-12-22T13:12:22Z",
                    },
                    {
                        "id": 5,
                        "status": {"name": "Resolved"},
                        "created_on": "2022-12-08T10:00:00Z",
                        "updated_on": "2022-12-15T10:00:00Z",
                    },
                ],
                "total_count": 5,
            },
            {
                "issue": {
                    "journals": [
                        {
                            "details": [{"name": "status_id", "new_value": "2"}],
                            "created_on": "2022-12-10T13:57:05Z",
                        },
                        {
                            "details": [
                                {
                                    "name": "status_id",
                                    "old_value": "2",
                                    "new_value": "3",
                                }
                            ],
                            "created_on": "2022-12-12T13:57:05Z",
                        },
                    ]
                }
            },
            {
                "issue": {
                    "journals": [
                        {
                            "details": [{"name": "status_id", "new_value": "2"}],
                            "created_on": "2022-12-10T10:00:00Z",
                        },
                        {
                            "details": [
                                {
                                    "name": "status_id",
                                    "old_value": "2",
                                    "new_value": "3",
                                }
                            ],
                            "created_on": "2022-12-12T10:00:00Z",
                        },
                    ]
                }
            },
        ]
        lines, bad_queries = backlogger.render_influxdb(backlogger.data)
        self.assertEqual(
            lines,
            [
                'slo,team="Awesome\\ Team",status="In\\ Progress",title="Workable\\ Backlog" count=2',
                'slo,team="Awesome\\ Team",status="Feedback",title="Workable\\ Backlog" count=1',
                'leadTime,team="Awesome\\ Team",status="Resolved",title="Workable\\ Backlog" count=2,leadTime=275.6273611111111,cycleTime=48.0,leadTimeSum=551.2547222222222,cycleTimeSum=96.0 23',
            ],
        )
        self.assertEqual(bad_queries, {})

    def test_markdown(self):
        scenarios = [
            {
                "desc": "no limits always pass",
                "count": 2,
                "limit": "",
                "data": {},
                "icon": "&#x1F49A;",
            },
            {
                "desc": "count above max fails",
                "count": 2,
                "limit": "<2",
                "data": {"max": 1},
                "icon": "&#x1F534;",
            },
            {
                "desc": "count equal to max passes",
                "count": 1,
                "limit": "<2",
                "data": {"max": 1},
                "icon": "&#x1F49A;",
            },
            {
                "desc": "count equal to min passes",
                "count": 1,
                "limit": "<5, >0",
                "data": {"min": 1, "max": 4},
                "icon": "&#x1F49A;",
            },
            {
                "desc": "count below min fails",
                "count": 0,
                "limit": "<5, >0",
                "data": {"min": 1, "max": 4},
                "icon": "&#x1F534;",
            },
            {
                "desc": "min-only query below min fails",
                "count": 0,
                "limit": ", >0",
                "data": {"min": 1},
                "icon": "&#x1F534;",
            },
            {
                "desc": "count below min 3 fails",
                "count": 2,
                "limit": "<5, >2",
                "data": {"min": 3, "max": 4},
                "icon": "&#x1F534;",
            },
        ]
        for scenario in scenarios:
            with self.subTest(scenario["desc"]):
                query = {"title": "Workable Backlog", "query": "query_id=123"}
                query.update(scenario["data"])
                test_data = make_backlog_data([query])
                with (
                    patch.object(backlogger, "data", test_data),
                    patch(
                        "backlogger.json_rest",
                        return_value={"issues": [], "total_count": scenario["count"]},
                    ),
                ):
                    self.assertEqual(
                        backlogger.render_table(backlogger.data)[1],
                        [
                            [
                                "[Workable Backlog](https://example.com/issues?query_id=123)",
                                str(scenario["count"]),
                                scenario["limit"],
                                scenario["icon"],
                            ],
                        ],
                    )

    @patch("backlogger.fetch_github_prs")
    def test_github_backlog(self, mock_fetch):
        now = datetime.now(UTC).replace(tzinfo=None)
        stale_date = (now - timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
        fresh_date = (now - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")

        mock_fetch.return_value = [
            {
                "html_url": "https://github.com/os-autoinst/openQA/pull/1",
                "updated_at": stale_date,
                "created_at": stale_date,
            },
            {
                "html_url": "https://github.com/os-autoinst/openQA/pull/2",
                "updated_at": fresh_date,
                "created_at": fresh_date,
            },
            {
                "html_url": "https://github.com/os-autoinst/os-autoinst/pull/3",
                "updated_at": stale_date,
                "created_at": stale_date,
            },
        ]

        conf = {
            "title": "Stale PRs",
            "type": "github",
            "repos": ["os-autoinst/openQA", "os-autoinst/os-autoinst"],
            "stale_days": 7,
            "max": 1,
        }

        good, issue_count, details_md, _ = backlogger.check_github_backlog(conf)
        self.assertFalse(good)
        self.assertEqual(issue_count, 2)
        self.assertIn("Show breakdown for: Stale PRs", details_md)
        self.assertIn("os-autoinst/openQA", details_md)
        self.assertIn("os-autoinst/os-autoinst", details_md)
        self.assertIn("10 days ago", details_md)
        self.assertIn("<strong>1</strong> 🔴", details_md)
        self.assertIn("<table>", details_md)
        self.assertIn("<td>", details_md)
        self.assertNotIn("| --- |", details_md)

    def _stale_prs_conf(self, **kwargs):
        conf = {
            "title": "Stale PRs",
            "type": "github",
            "repos": ["os-autoinst/openQA"],
            "stale_days": 7,
            "max": 1,
        }
        conf.update(kwargs)
        return conf

    @patch("backlogger.http_request")
    def test_github_rate_limit_is_reported(self, mock_http_request):
        reset = 1763827200
        reset_at = datetime.fromtimestamp(reset, UTC).isoformat()
        cases = [
            {
                "desc": "a 403 with nothing remaining reports the reset",
                "status": 403,
                "headers": {
                    "x-ratelimit-remaining": "0",
                    "x-ratelimit-reset": str(reset),
                },
                "resets_at": reset_at,
            },
            {
                "desc": "a 429 reports the reset without a remaining count",
                "status": 429,
                "headers": {"x-ratelimit-reset": str(reset)},
                "resets_at": reset_at,
            },
            {
                "desc": "a 403 that spent its quota and sends a retry-after",
                "status": 403,
                "headers": {
                    "x-ratelimit-remaining": "0",
                    "x-ratelimit-reset": str(reset),
                    "retry-after": "60",
                },
                "retry_after": 60,
            },
            {
                "desc": "a 429 without any header is reported as unknown",
                "status": 429,
                "headers": {},
                "resets_at": "an unknown time",
            },
            {
                "desc": "a 403 secondary limit reports its retry-after",
                "status": 403,
                "headers": {"x-ratelimit-remaining": "17", "retry-after": "60"},
                "retry_after": 60,
            },
            {
                "desc": "a retry-after wins over a primary reset",
                "status": 429,
                "headers": {
                    "x-ratelimit-reset": str(reset),
                    "retry-after": "60",
                },
                "retry_after": 60,
            },
            {
                "desc": "a reset that is not a timestamp is reported as unknown",
                "status": 403,
                "headers": {
                    "x-ratelimit-remaining": "0",
                    "x-ratelimit-reset": "soon",
                },
                "resets_at": "an unknown time",
            },
        ]
        for case in cases:
            with self.subTest(case["desc"]):
                mock_http_request.return_value = MagicMock(
                    status_code=case["status"], headers=case["headers"]
                )
                before = datetime.now(UTC)
                good, issue_count, details_md, query_error = backlogger.check_backlog(
                    self._stale_prs_conf()
                )
                _, err = self.capsys.readouterr()
                self.assertFalse(good)
                self.assertIsNone(issue_count)
                if "retry_after" in case:
                    resets_at = datetime.fromisoformat(query_error.rsplit(" ", 1)[-1])
                    self.assertGreaterEqual(
                        resets_at, before + timedelta(seconds=case["retry_after"] - 5)
                    )
                    self.assertLessEqual(
                        resets_at,
                        datetime.now(UTC) + timedelta(seconds=case["retry_after"]),
                    )
                    expected = (
                        "GitHub API rate limit exhausted, resets at "
                        f"{resets_at.isoformat()}"
                    )
                else:
                    expected = (
                        "GitHub API rate limit exhausted, resets at "
                        f"{case['resets_at']}"
                    )
                self.assertEqual(err, f"Error querying backlog Stale PRs: {expected}\n")
                self.assertIn(
                    f"**Error querying backlog Stale PRs**: {expected}", details_md
                )
                self.assertEqual(query_error, expected)

    @patch("backlogger.http_request")
    def test_github_forbidden_with_quota_left_is_not_a_rate_limit(
        self, mock_http_request
    ):
        response = MagicMock(status_code=403, headers={"x-ratelimit-remaining": "17"})
        response.raise_for_status.side_effect = requests.HTTPError(
            "403 Client Error: for url: https://api.github.com/search/issues",
            response=response,
        )
        mock_http_request.return_value = response
        good, _, _, query_error = backlogger.check_backlog(self._stale_prs_conf())
        _, err = self.capsys.readouterr()
        self.assertFalse(good)
        self.assertEqual(err, "Error querying backlog Stale PRs: HTTPError 403\n")
        self.assertEqual(query_error, "HTTPError 403")

    @patch("backlogger.http_request")
    def test_github_fetch_succeeds_when_rate_limit_is_spent(self, mock_http_request):
        response = mock_http_request.return_value
        response.status_code = 200
        response.headers = {"x-ratelimit-remaining": "0"}
        response.json.return_value = {"items": [{"html_url": "u"}], "total_count": 1}
        self.assertEqual(
            backlogger.fetch_github_prs(["os-autoinst/openQA"]), [{"html_url": "u"}]
        )

    @staticmethod
    def _github_items(specs):
        now = datetime.now(UTC).replace(tzinfo=None)
        items = []
        for index, spec in enumerate(specs, start=1):
            stamp = (now - timedelta(days=spec.get("age", 10))).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
            item = {
                "html_url": f"https://github.com/os-autoinst/openQA/pull/{index}",
                "updated_at": stamp,
                "created_at": stamp,
                "labels": [{"name": name} for name in spec.get("labels", [])],
            }
            if "draft" in spec:
                item["draft"] = spec["draft"]
            items.append(item)
        return items

    @staticmethod
    def _search_query(url):
        return parse_qs(urlparse(url).query)["q"][0]

    @staticmethod
    def _expected_url(qualifiers):
        return "https://github.com/search?q=" + quote(qualifiers) + "&type=pullrequests"

    @staticmethod
    def _stale_date(days):
        cutoff = datetime.now(UTC) - timedelta(days=days) + timedelta(days=1)
        return cutoff.strftime("%Y-%m-%d")

    def _github_url(self, conf, now=None):
        filters = backlogger._github_filters(conf)
        return backlogger.make_github_search_url(
            conf["repos"], conf.get("stale_days", 0), filters, now=now
        )

    @patch("backlogger.fetch_github_prs")
    def test_github_fetch_failure_is_reported(self, mock_fetch):
        mock_fetch.side_effect = requests.ConnectionError("github timeout")
        conf = self._stale_prs_conf()
        good, issue_count, details_md, query_error = backlogger.check_backlog(conf)
        _, err = self.capsys.readouterr()
        self.assertEqual(err, "Error querying backlog Stale PRs: ConnectionError\n")
        self.assertFalse(good)
        self.assertIsNone(issue_count)
        self.assertIn("Error querying backlog Stale PRs", details_md)
        self.assertEqual(query_error, "ConnectionError")

    @patch("backlogger.fetch_github_prs")
    def test_github_row_parse_failure_is_reported(self, mock_fetch):
        cases = [
            {
                "desc": "missing html_url is reported",
                "item": {"updated_at": "2026-01-01T00:00:00Z"},
                "expected_key": "'html_url'",
            },
            {
                "desc": "missing updated_at is reported",
                "item": {
                    "html_url": "https://github.com/os-autoinst/openQA/pull/1",
                    "created_at": "2025-01-01T00:00:00Z",
                },
                "expected_key": "'updated_at'",
            },
            {
                "desc": "null html_url is reported",
                "item": {"html_url": None, "updated_at": "2026-01-01T00:00:00Z"},
                "expected_key": "'NoneType' object has no attribute 'split'",
            },
        ]
        conf = self._stale_prs_conf()
        for case in cases:
            with self.subTest(case["desc"]):
                mock_fetch.return_value = [case["item"]]
                good, issue_count, details_md, query_error = backlogger.check_backlog(
                    conf
                )
                _, err = self.capsys.readouterr()
                self.assertEqual(
                    err, f"Error querying backlog Stale PRs: {case['expected_key']}\n"
                )
                self.assertFalse(good)
                self.assertIsNone(issue_count)
                self.assertIn("Error querying backlog Stale PRs", details_md)
                self.assertEqual(query_error, case["expected_key"])

    @patch("backlogger.fetch_github_prs")
    def test_github_render_table(self, mock_fetch):
        now = datetime.now(UTC).replace(tzinfo=None)
        stale_date = (now - timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
        mock_fetch.return_value = [
            {
                "html_url": "https://github.com/os-autoinst/openQA/pull/1",
                "updated_at": stale_date,
                "created_at": stale_date,
            }
        ]

        data = make_backlog_data([self._stale_prs_conf(max=0)])
        all_good, rows, _, details_md_blocks = backlogger.render_table(data)

        self.assertFalse(all_good)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][1], "1")
        self.assertEqual(rows[0][3], "&#x1F534;")
        self.assertEqual(len(details_md_blocks), 1)
        self.assertIn("Show breakdown for: Stale PRs", details_md_blocks[0])

    def _github_search_q(self, *args, **kwargs):
        url = backlogger.make_github_search_url(*args, **kwargs)
        return parse_qs(urlparse(url).query)["q"][0]

    def test_github_search_url_targets_search_pullrequests(self):
        repos = ["os-autoinst/openQA", "os-autoinst/os-autoinst"]
        parsed = urlparse(backlogger.make_github_search_url(repos))
        self.assertEqual(parsed.scheme, "https")
        self.assertEqual(parsed.netloc, "github.com")
        self.assertEqual(parsed.path, "/search")
        self.assertIn("type=pullrequests", parsed.query)
        q = parse_qs(parsed.query)["q"][0]
        self.assertTrue(q.startswith("is:pr is:open "))
        for repo in repos:
            self.assertEqual(q.split().count(f"repo:{repo}"), 1)

    def test_github_search_url_stale_boundary_includes_cutoff_day(self):
        now = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)
        repos = ["os-autoinst/openQA"]
        self.assertIn("updated:<2026-12-06", self._github_search_q(repos, 7, now=now))
        self.assertIn(
            "updated:<2026-12-07",
            self._github_search_q(repos, 7, now=now + timedelta(days=1)),
        )
        self.assertNotIn("updated:", self._github_search_q(repos))

    @patch("backlogger.fetch_github_prs")
    def test_github_exclude_drafts_drops_drafts(self, mock_fetch):
        mock_fetch.return_value = self._github_items(
            [{"draft": True}, {"draft": False}, {}]
        )
        conf = self._stale_prs_conf(max=5, exclude_drafts=True)
        _, issue_count, details_md, query_error = backlogger.check_github_backlog(conf)
        self.assertIsNone(query_error)
        self.assertEqual(issue_count, 2)
        self.assertIn("<strong>2</strong> 🔴", details_md)
        self.assertIn("<td>2</td>", details_md)

    @patch("backlogger.fetch_github_prs")
    def test_github_exclude_drafts_counts_open_prs_without_stale_days(self, mock_fetch):
        mock_fetch.return_value = self._github_items(
            [{"draft": True}, {"draft": False}, {}]
        )
        conf = self._stale_prs_conf(max=5, stale_days=0, exclude_drafts=True)
        _, issue_count, details_md, _ = backlogger.check_github_backlog(conf)
        self.assertEqual(issue_count, 2)
        self.assertIn("<td>2</td>", details_md)

    def test_github_exclude_drafts_url_qualifier(self):
        url = self._github_url(self._stale_prs_conf(exclude_drafts=True), now=FIXED_NOW)
        self.assertEqual(
            url,
            self._expected_url(
                "is:pr is:open repo:os-autoinst/openQA updated:<2026-12-06 -is:draft"
            ),
        )

    @patch("backlogger.fetch_github_prs")
    def test_github_only_labels_keeps_any_listed_label(self, mock_fetch):
        mock_fetch.return_value = self._github_items(
            [
                {"labels": ["waiting-on-author"]},
                {"labels": ["not-ready"]},
                {"labels": []},
                {"labels": ["help wanted", "not-ready"]},
            ]
        )
        conf = self._stale_prs_conf(
            max=5, only_labels=["waiting-on-author", "not-ready"]
        )
        _, issue_count, details_md, query_error = backlogger.check_github_backlog(conf)
        self.assertIsNone(query_error)
        self.assertEqual(issue_count, 3)
        self.assertIn("<strong>3</strong> 🔴", details_md)

    def test_github_only_labels_url_uses_one_or_qualifier(self):
        conf = self._stale_prs_conf(
            only_labels=["waiting-on-author", "acceptance-tests-needed"]
        )
        filters = backlogger._github_filters(conf)
        url = backlogger.make_github_search_url(
            conf["repos"], 7, filters, now=FIXED_NOW
        )
        self.assertEqual(
            url,
            self._expected_url(
                "is:pr is:open repo:os-autoinst/openQA "
                "updated:<2026-12-06 "
                "label:waiting-on-author,acceptance-tests-needed"
            ),
        )
        labels = self._search_query(url).split("label:", 1)[1]
        self.assertEqual(set(labels.split(",")), filters["only_lower"])

    @patch("backlogger.fetch_github_prs")
    def test_github_exclude_labels_drops_labelled_items(self, mock_fetch):
        mock_fetch.return_value = self._github_items(
            [{"labels": ["not-ready"]}, {"labels": ["help wanted"]}, {"labels": []}]
        )
        conf = self._stale_prs_conf(max=5, exclude_labels=["not-ready"])
        _, issue_count, details_md, query_error = backlogger.check_github_backlog(conf)
        self.assertIsNone(query_error)
        self.assertEqual(issue_count, 2)
        self.assertIn("<strong>2</strong> 🔴", details_md)

    def test_github_exclude_labels_url_qualifier(self):
        url = self._github_url(
            self._stale_prs_conf(exclude_labels=["not-ready", "help wanted"]),
            now=FIXED_NOW,
        )
        self.assertEqual(
            url,
            self._expected_url(
                "is:pr is:open repo:os-autoinst/openQA "
                'updated:<2026-12-06 -label:not-ready -label:"help wanted"'
            ),
        )

    @patch("backlogger.fetch_github_prs")
    def test_github_label_filters_match_case_insensitively(self, mock_fetch):
        mock_fetch.return_value = self._github_items(
            [
                {"labels": ["Waiting-On-Author"]},
                {"labels": ["NOT-READY"]},
                {"labels": ["help wanted"]},
            ]
        )
        conf = self._stale_prs_conf(
            max=5,
            only_labels=["waiting-on-author"],
            exclude_labels=["Help Wanted"],
        )
        _, issue_count, _, query_error = backlogger.check_github_backlog(conf)
        self.assertIsNone(query_error)
        self.assertEqual(issue_count, 1)

    def test_github_label_with_quote_is_escaped_in_url(self):
        url = self._github_url(
            self._stale_prs_conf(only_labels=['do not "merge"']), now=FIXED_NOW
        )
        self.assertEqual(
            url,
            self._expected_url(
                "is:pr is:open repo:os-autoinst/openQA "
                'updated:<2026-12-06 label:"do not \\"merge\\""'
            ),
        )

    def test_github_label_with_comma_stays_one_value(self):
        url = self._github_url(
            self._stale_prs_conf(only_labels=["a,b", "c"]), now=FIXED_NOW
        )
        self.assertEqual(
            url,
            self._expected_url(
                "is:pr is:open repo:os-autoinst/openQA "
                'updated:<2026-12-06 label:"a,b",c'
            ),
        )

    @patch("backlogger.fetch_github_prs")
    def test_github_row_renders_drill_down_links(self, mock_fetch):
        mock_fetch.return_value = self._github_items([{"draft": False}])
        conf = self._stale_prs_conf(
            max=0,
            exclude_drafts=True,
            exclude_labels=["not-ready"],
            links=[
                {"label": "mine", "q": "author:@me"},
                {
                    "label": "not reviewed by me",
                    "q": "-author:@me -is:draft -reviewed-by:@me -review:approved",
                },
            ],
        )
        _, rows, _, _ = backlogger.render_table(make_backlog_data([conf]))
        row_qualifiers = (
            "is:pr is:open repo:os-autoinst/openQA "
            f"updated:<{self._stale_date(7)} -is:draft -label:not-ready"
        )
        row_url = self._expected_url(row_qualifiers)
        mine_url = self._expected_url(row_qualifiers + " author:@me")
        review_url = self._expected_url(
            row_qualifiers + " -author:@me -is:draft -reviewed-by:@me -review:approved"
        )
        self.assertEqual(
            rows[0][0],
            f"[Stale PRs]({row_url}) · [mine]({mine_url})"
            f" · [not reviewed by me]({review_url})",
        )

    @patch("backlogger.fetch_github_prs")
    def test_github_row_without_links_is_unchanged(self, mock_fetch):
        mock_fetch.return_value = []
        conf = self._stale_prs_conf()
        _, rows, _, _ = backlogger.render_table(make_backlog_data([conf]))
        url = self._expected_url(
            f"is:pr is:open repo:os-autoinst/openQA updated:<{self._stale_date(7)}"
        )
        self.assertEqual(rows[0][0], f"[Stale PRs]({url})")

    @patch("backlogger.fetch_github_prs")
    def test_github_link_validation_rejects_broken_links(self, mock_fetch):
        mock_fetch.return_value = []
        is_scope = "must not contain is:, -is:pr or -is:open"
        cases = [
            ("empty label", {"label": " ", "q": "author:@me"}, "non-empty label"),
            ("empty q", {"label": "mine", "q": ""}, "needs a non-empty q"),
            (
                "repo qualifier",
                {"label": "mine", "q": "repo:os-autoinst/openQA"},
                "must not contain a repo: qualifier",
            ),
            (
                "negated repo qualifier",
                {"label": "mine", "q": "-repo:os-autoinst/openQA"},
                "must not contain a repo: qualifier",
            ),
            ("bare is qualifier", {"label": "mine", "q": "is:merged"}, is_scope),
            ("negated is:pr", {"label": "mine", "q": "-is:pr"}, is_scope),
            ("negated is:open", {"label": "mine", "q": "-is:open"}, is_scope),
            (
                "url as q",
                {"label": "mine", "q": "https://github.com/pulls"},
                "must be a search query, not a URL",
            ),
            ("not a mapping", "author:@me", "label and q mappings"),
        ]
        plain_url = self._expected_url(
            f"is:pr is:open repo:os-autoinst/openQA updated:<{self._stale_date(7)}"
        )
        for desc, link, expected in cases:
            with self.subTest(desc):
                conf = self._stale_prs_conf(max=0, links=[link])
                _, rows, _, _ = backlogger.render_table(make_backlog_data([conf]))
                _, err = self.capsys.readouterr()
                self.assertIn(expected, err)
                self.assertEqual(rows[0][0], f"[Stale PRs]({plain_url})")
                self.assertEqual(rows[0][1], "-")

    @patch("backlogger.fetch_github_prs")
    def test_github_broken_link_keeps_filtered_row_url(self, mock_fetch):
        mock_fetch.return_value = []
        conf = self._stale_prs_conf(
            max=0, exclude_drafts=True, links=[{"label": "mine", "q": "is:merged"}]
        )
        _, rows, _, _ = backlogger.render_table(make_backlog_data([conf]))
        url = self._expected_url(
            "is:pr is:open repo:os-autoinst/openQA "
            f"updated:<{self._stale_date(7)} -is:draft"
        )
        self.assertEqual(rows[0][0], f"[Stale PRs]({url})")
        self.assertEqual(rows[0][1], "-")

    @patch("backlogger.fetch_github_prs")
    def test_github_link_may_negate_draft(self, mock_fetch):
        mock_fetch.return_value = []
        conf = self._stale_prs_conf(
            max=0, links=[{"label": "mine", "q": "-is:draft author:@me"}]
        )
        _, rows, _, _ = backlogger.render_table(make_backlog_data([conf]))
        _, err = self.capsys.readouterr()
        self.assertEqual(err, "")
        self.assertIn(" · [mine](", rows[0][0])

    @patch("backlogger.fetch_github_prs")
    def test_github_filter_validation_rejects_broken_filters(self, mock_fetch):
        mock_fetch.return_value = []
        padded = "must be non-empty label names without padding"
        cases = [
            (
                "labels as string",
                {"only_labels": "not-ready"},
                "must be a list of label names",
            ),
            ("empty label name", {"exclude_labels": [""]}, padded),
            ("padded label name", {"only_labels": ["not-ready "]}, padded),
            (
                "non-boolean exclude_drafts",
                {"exclude_drafts": "yes"},
                "exclude_drafts must be true or false",
            ),
        ]
        plain_url = self._expected_url(
            f"is:pr is:open repo:os-autoinst/openQA updated:<{self._stale_date(7)}"
        )
        for desc, kwargs, expected in cases:
            with self.subTest(desc):
                conf = self._stale_prs_conf(max=0, **kwargs)
                _, rows, _, _ = backlogger.render_table(make_backlog_data([conf]))
                _, err = self.capsys.readouterr()
                self.assertIn(expected, err)
                self.assertEqual(rows[0][0], f"[Stale PRs]({plain_url})")
                self.assertEqual(rows[0][1], "-")
                self.assertEqual(rows[0][3], "&#x1F534;")

    @unittest.skipUnless(
        shutil.which("gs") and shutil.which("magick"),
        "Ghostscript and ImageMagick are required",
    )
    def test_render_preview(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            html_path = os.path.join(tmpdir, "index.html")
            png_path = os.path.join(tmpdir, "preview.png")
            with open(html_path, "w") as f:
                f.write("<html><body><h1>Backlog Status</h1></body></html>")
            entrypoint.render_preview(html_path, png_path)
            width, height = (
                int(v)
                for v in subprocess.check_output(
                    ["magick", "identify", "-format", "%wx%h", png_path]
                )
                .decode()
                .split("x")
            )
            self.assertGreater(width, 100)
            self.assertGreater(height, 20)
            self.assertLess(width, 595)
            self.assertLess(height, 842)

    def _broken_queries(self):
        return {
            "Workable Backlog": {
                "url": "https://example.com/issues?query_id=123",
                "issue_count": 2,
                "limits": "<1",
            }
        }

    def _errored_broken(self):
        return {
            "Workable Backlog": {
                **self._broken_queries()["Workable Backlog"],
                "error": "redmine timeout",
            }
        }

    def _failing_query(self):
        return {
            "url": "https://example.com/issues?query_id=2",
            "issue_count": None,
            "limits": "<1",
            "error": "redmine timeout",
        }

    def test_webhook_message(self):
        broken = self._broken_queries()
        cases = [
            {
                "desc": "broken query posts red circle summary",
                "state": {"bad_queries": {}},
                "bad_queries": broken,
                "webhook_url": DEFAULT_WEBHOOK_URL,
                "msg": ":red_circle: Some queries are exceeding limits:\n• Workable Backlog (Issue count 2 exceeding limit of [<1])",
            },
            {
                "desc": "two broken queries post sorted lines with json content type",
                "state": {"bad_queries": {}},
                "bad_queries": {
                    "Zeta Query": {
                        "url": "https://example.com/issues?query_id=2",
                        "issue_count": 3,
                        "limits": "<2",
                    },
                    "Alpha Query": {
                        "url": "https://example.com/issues?query_id=1",
                        "issue_count": 2,
                        "limits": "<1",
                    },
                },
                "webhook_url": DEFAULT_WEBHOOK_URL,
                "msg": ":red_circle: Some queries are exceeding limits:\n• Alpha Query (Issue count 2 exceeding limit of [<1])\n• Zeta Query (Issue count 3 exceeding limit of [<2])",
            },
            {
                "desc": "fixed query posts green heart summary",
                "state": {"bad_queries": broken},
                "bad_queries": {},
                "webhook_url": DEFAULT_WEBHOOK_URL,
                "msg": ":green_heart: All queries within limits again!",
            },
            {
                "desc": "missing webhook URL posts nothing",
                "state": {"bad_queries": {}},
                "bad_queries": broken,
                "webhook_url": None,
                "msg": None,
            },
            {
                "desc": "healthy breach alongside a query failure posts the breach alert",
                "state": {"bad_queries": {}},
                "bad_queries": {
                    **broken,
                    "Failing Query": self._failing_query(),
                },
                "webhook_url": DEFAULT_WEBHOOK_URL,
                "msg": ":red_circle: Some queries are exceeding limits:\n• Workable Backlog (Issue count 2 exceeding limit of [<1])",
            },
            {
                "desc": "state without bad_queries alerts the first breach",
                "state": {"updated": "2026-01-01T00:00:00+00:00"},
                "bad_queries": broken,
                "webhook_url": DEFAULT_WEBHOOK_URL,
                "msg": ":red_circle: Some queries are exceeding limits:\n• Workable Backlog (Issue count 2 exceeding limit of [<1])",
            },
            {
                "desc": "recovery during another query's error is not announced",
                "state": {"bad_queries": broken},
                "bad_queries": {"Failing Query": self._failing_query()},
                "webhook_url": DEFAULT_WEBHOOK_URL,
                "msg": None,
            },
            {
                "desc": "healthy run after a query error posts no recovery message",
                "state": {"bad_queries": self._errored_broken()},
                "bad_queries": {},
                "webhook_url": DEFAULT_WEBHOOK_URL,
                "msg": None,
            },
            {
                "desc": "breach re-occurring after a query error is announced",
                "state": {"bad_queries": self._errored_broken()},
                "bad_queries": broken,
                "webhook_url": DEFAULT_WEBHOOK_URL,
                "msg": ":red_circle: Some queries are exceeding limits:\n• Workable Backlog (Issue count 2 exceeding limit of [<1])",
            },
        ]
        for case in cases:
            with self.subTest(case["desc"]):
                env = (
                    {}
                    if case["webhook_url"] is None
                    else {"WEBHOOK_URL": case["webhook_url"]}
                )
                mock_http_request = MagicMock()
                with (
                    patch.dict(os.environ, env, clear=True),
                    patch("backlogger.http_request", mock_http_request),
                ):
                    backlogger.trigger_webhook(case["state"], case["bad_queries"])
                if case["msg"] is None:
                    mock_http_request.assert_not_called()
                else:
                    self.assertEqual(mock_http_request.call_args.args[0], "POST")
                    self.assertEqual(
                        mock_http_request.call_args.args[1], case["webhook_url"]
                    )
                    self.assertEqual(
                        json.loads(mock_http_request.call_args.kwargs["body"]),
                        {"msg": case["msg"]},
                    )
                    self.assertEqual(
                        mock_http_request.call_args.kwargs["headers"],
                        backlogger.JSON_HEADERS,
                    )

    @patch("backlogger.http_request")
    def test_webhook_without_state_posts_nothing(self, mock_http_request):
        with patch.dict(os.environ, {"WEBHOOK_URL": DEFAULT_WEBHOOK_URL}, clear=True):
            backlogger.trigger_webhook(None, self._broken_queries())
        mock_http_request.assert_not_called()

    @patch("backlogger.http_request")
    def test_webhook_connection_failure_is_logged_without_raising(
        self, mock_http_request
    ):
        mock_http_request.side_effect = requests.ConnectionError("webhook unreachable")
        with patch.dict(os.environ, {"WEBHOOK_URL": DEFAULT_WEBHOOK_URL}):
            backlogger.trigger_webhook({"bad_queries": {}}, self._broken_queries())
        _, err = self.capsys.readouterr()
        self.assertEqual(err, "Webhook notification failed: ConnectionError\n")

    @patch("backlogger.http_request")
    def test_webhook_non_2xx_response_is_logged_without_raising(
        self, mock_http_request
    ):
        response = MagicMock()
        response.raise_for_status.side_effect = requests.HTTPError("400 Client Error")
        mock_http_request.return_value = response
        with patch.dict(os.environ, {"WEBHOOK_URL": DEFAULT_WEBHOOK_URL}):
            backlogger.trigger_webhook({"bad_queries": {}}, self._broken_queries())
        _, err = self.capsys.readouterr()
        self.assertEqual(err, "Webhook notification failed: HTTPError\n")
        mock_http_request.return_value.raise_for_status.assert_called_once()

    @patch("backlogger.http_request")
    def test_webhook_failure_does_not_leak_url_token_to_stderr(self, mock_http_request):
        secret_token = "SECRET_TOKEN_XYZ_123"
        webhook_url = f"https://mattermost.example.com/hooks/{secret_token}"
        mock_http_request.side_effect = requests.ConnectionError(
            f"HTTPSConnectionPool(host='mattermost.example.com', port=443): Max retries exceeded with url: /hooks/{secret_token}"
        )
        with patch.dict(os.environ, {"WEBHOOK_URL": webhook_url}):
            backlogger.trigger_webhook({"bad_queries": {}}, self._broken_queries())
        _, err = self.capsys.readouterr()
        self.assertEqual(err, "Webhook notification failed: ConnectionError\n")
        self.assertNotIn(secret_token, err)

    def test_missing_api_key_exits(self):
        conf = {"title": "Workable Backlog", "query": "query_id=123"}
        with (
            patch.dict(os.environ, {}, clear=True),
            self.assertRaises(SystemExit),
        ):
            backlogger.check_backlog(conf)

    def test_check_backlog_failures_are_reported(self):
        conf = {"title": "Workable Backlog", "query": "query_id=123", "max": 1}
        cases = [
            {
                "desc": "request timeout is reported as query failure",
                "side_effect": requests.ReadTimeout(
                    "https://redmine.example/issues.json?query_id=123"
                ),
                "return_value": None,
                "expected": "ReadTimeout",
            },
            {
                "desc": "http error reports status code without url",
                "side_effect": requests.HTTPError(
                    "503 Server Error: for url: https://redmine.example/issues.json",
                    response=MagicMock(status_code=503),
                ),
                "return_value": None,
                "expected": "HTTPError 503",
            },
            {
                "desc": "response without issues key is reported",
                "side_effect": None,
                "return_value": {},
                "expected": "'issues'",
            },
            {
                "desc": "response without total_count is reported",
                "side_effect": None,
                "return_value": {"issues": []},
                "expected": "'total_count'",
            },
            {
                "desc": "non-numeric total_count is reported",
                "side_effect": None,
                "return_value": {"issues": [], "total_count": "abc"},
                "expected": "invalid literal for int()",
            },
            {
                "desc": "missing total_count value is reported",
                "side_effect": None,
                "return_value": {"issues": [], "total_count": None},
                "expected": "int() argument",
            },
        ]
        for case in cases:
            with self.subTest(case["desc"]):
                mock_json_rest = MagicMock(
                    side_effect=case["side_effect"],
                    return_value=case["return_value"],
                )
                with patch("backlogger.json_rest", mock_json_rest):
                    result = backlogger.check_backlog(conf)
                    good, issue_count, details_md, query_error = result
                _, err = self.capsys.readouterr()
                self.assertIn(
                    f"Error querying backlog Workable Backlog: {case['expected']}", err
                )
                self.assertTrue(err.endswith("\n"))
                self.assertNotIn("https://", err)
                self.assertFalse(good)
                self.assertIsNone(issue_count)
                self.assertIn("Error querying backlog Workable Backlog", details_md)
                self.assertIn(case["expected"], query_error)

    @patch("backlogger.http_request")
    @patch("backlogger.json_rest")
    def test_query_failure_keeps_rows_state_and_excludes_error_from_alert(
        self, mock_json_rest, mock_http_request
    ):
        mock_json_rest.side_effect = [
            requests.ReadTimeout("redmine timeout"),
            {"issues": [], "total_count": 1},
        ]
        data = make_backlog_data(
            [
                {"title": "Failing Query", "query": "query_id=1", "max": 1},
                {"title": "Workable Backlog", "query": "query_id=123", "max": 0},
            ]
        )
        orig_cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as tmpdir:
            os.chdir(tmpdir)
            try:
                all_good, rows, bad_queries, blocks = backlogger.render_table(data)
                backlogger.update_state(bad_queries)
                with open("state.json") as sj:
                    state = json.load(sj)
                with patch.dict(os.environ, {"WEBHOOK_URL": DEFAULT_WEBHOOK_URL}):
                    backlogger.trigger_webhook({"bad_queries": {}}, bad_queries)
            finally:
                os.chdir(orig_cwd)
        self.assertFalse(all_good)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0][1], "-")
        self.assertEqual(rows[0][3], "&#x1F534;")
        self.assertEqual(rows[1][1], "1")
        self.assertEqual(rows[1][3], "&#x1F534;")
        self.assertEqual(len(blocks), 1)
        self.assertEqual(list(bad_queries), ["Failing Query", "Workable Backlog"])
        self.assertIsNone(bad_queries["Failing Query"]["issue_count"])
        self.assertEqual(bad_queries["Failing Query"]["error"], "ReadTimeout")
        self.assertNotIn("error", bad_queries["Workable Backlog"])
        self.assertEqual(state["bad_queries"], bad_queries)
        msg = json.loads(mock_http_request.call_args.kwargs["body"])["msg"]
        self.assertIn("Workable Backlog", msg)
        self.assertNotIn("Failing Query", msg)

    @patch("backlogger.json_rest")
    def test_influxdb_query_error_is_recorded_and_other_queries_continue(
        self, mock_json_rest
    ):
        test_data = make_backlog_data(
            [
                {"title": "Failing Query", "query": "query_id=1"},
                {"title": "Working Query", "query": "query_id=2"},
                {"title": "GitHub PRs", "type": "github", "repos": []},
            ]
        )
        mock_json_rest.side_effect = [
            {"issue_statuses": []},
            requests.HTTPError("403", response=MagicMock(status_code=403)),
            {
                "issues": [
                    {
                        "id": 1,
                        "status": {"name": "Feedback"},
                        "created_on": "2022-12-06T00:00:00Z",
                        "updated_on": "2022-12-14T00:00:00Z",
                    },
                ],
                "total_count": 1,
            },
        ]
        lines, bad_queries = backlogger.render_influxdb(test_data)
        _, err = self.capsys.readouterr()
        self.assertEqual(
            lines,
            [
                'slo,team="Awesome\\ Team",status="Feedback",title="Working\\ Query" count=1',
            ],
        )
        self.assertEqual(
            bad_queries,
            {
                "Failing Query": {
                    "issue_count": None,
                    "error": "HTTPError 403",
                }
            },
        )
        self.assertEqual(err, "Error querying backlog Failing Query: HTTPError 403\n")

    @patch("backlogger.json_rest")
    def test_influxdb_statuses_error_is_recorded(self, mock_json_rest):
        mock_json_rest.side_effect = requests.HTTPError(
            "403", response=MagicMock(status_code=403)
        )
        lines, bad_queries = backlogger.render_influxdb(backlogger.data)
        _, err = self.capsys.readouterr()
        self.assertEqual(lines, [])
        self.assertEqual(
            bad_queries,
            {"Issue statuses": {"issue_count": None, "error": "HTTPError 403"}},
        )
        self.assertEqual(err, "Error querying backlog Issue statuses: HTTPError 403\n")

    def test_query_error_exits_4_without_exit_code_flag(self):
        bad_queries = {"Backlog": {"issue_count": None, "error": "HTTPError 403"}}
        for requested in (False, True):
            with self.subTest(exit_code_requested=requested):
                self.assertEqual(
                    backlogger.run_exit_code(False, bad_queries, requested), 4
                )

    def test_limit_breach_exits_3_only_with_exit_code_flag(self):
        bad_queries = {"Backlog": {"issue_count": 5, "limits": "<1"}}
        self.assertEqual(backlogger.run_exit_code(False, bad_queries, False), 0)
        self.assertEqual(backlogger.run_exit_code(False, bad_queries, True), 3)

    def test_all_queries_within_limits_exit_0(self):
        self.assertEqual(backlogger.run_exit_code(True, {}, False), 0)
        self.assertEqual(backlogger.run_exit_code(True, {}, True), 0)

    def test_query_error_fails_the_script_but_keeps_the_dashboard(self):
        class Forbidden(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_error(403)

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Forbidden)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_port}"
        cases = [
            {
                "desc": "markdown renders the error row and exits 4",
                "args": [],
                "title": "Combined Backlog",
                "index": "|-|<101|",
            },
            {
                "desc": "influxdb records the error and exits 4 without a traceback",
                "args": ["--output=influxdb"],
                "title": "Issue statuses",
                "index": None,
            },
        ]
        for case in cases:
            with (
                self.subTest(case["desc"]),
                tempfile.TemporaryDirectory() as tmpdir,
            ):
                config = os.path.join(tmpdir, "queries.yaml")
                with open(config, "w") as f:
                    f.write(
                        f"api: {base}/issues.json\n"
                        f"web: {base}/issues\n"
                        "team: QE Tools\n"
                        f"url: {base}\n"
                        "queries:\n"
                        "  - title: Combined Backlog\n"
                        "    query: query_id=230\n"
                        "    max: 100\n"
                    )
                res = subprocess.run(
                    [
                        sys.executable,
                        os.path.join(os.path.dirname(__file__), "..", "backlogger.py"),
                        config,
                        *case["args"],
                    ],
                    cwd=tmpdir,
                    capture_output=True,
                    text=True,
                    check=False,
                    env={
                        "PATH": os.environ.get("PATH", ""),
                        "REDMINE_API_KEY": "secret",
                    },
                )
                self.assertEqual(res.returncode, 4)
                self.assertIn(
                    f"Error querying backlog {case['title']}: HTTPError 403",
                    res.stderr,
                )
                self.assertNotIn("Traceback", res.stderr)
                if case["index"]:
                    with open(os.path.join(tmpdir, "index.md")) as f:
                        self.assertIn(case["index"], f.read())

    def test_carry_pending_recoveries_preserves_unannounced_fixed_queries(self):
        state = {
            "bad_queries": {"Workable Backlog": {"issue_count": 2, "limits": "<1"}}
        }
        bad_queries = {
            "Failing Query": {
                "error": "ReadTimeout",
                "issue_count": None,
                "limits": "<1",
            }
        }
        carried = backlogger.carry_pending_recoveries(state, bad_queries)
        self.assertIn("Workable Backlog", carried)
        self.assertIn("Failing Query", carried)

        next_state = {"bad_queries": carried}
        clean_bad_queries = {}
        with patch.dict(os.environ, {"WEBHOOK_URL": DEFAULT_WEBHOOK_URL}):
            mock_http_request = MagicMock()
            with patch("backlogger.http_request", mock_http_request):
                backlogger.trigger_webhook(next_state, clean_bad_queries)
        msg = json.loads(mock_http_request.call_args.kwargs["body"])["msg"]
        self.assertEqual(msg, ":green_heart: All queries within limits again!")

    def test_carry_pending_recoveries_passes_through_clean_runs(self):
        state = {
            "bad_queries": {"Workable Backlog": {"issue_count": 2, "limits": "<1"}}
        }
        self.assertEqual(backlogger.carry_pending_recoveries(state, {}), {})
        current = {"Workable Backlog": {"issue_count": 3, "limits": "<1"}}
        self.assertEqual(backlogger.carry_pending_recoveries(state, current), current)

    def test_carry_pending_recoveries_keeps_announced_breach_across_query_error(self):
        announced = {"Workable Backlog": {"issue_count": 2, "limits": "<1"}}
        error_run = backlogger.carry_pending_recoveries(
            {"bad_queries": announced},
            {
                "Workable Backlog": {
                    "error": "ReadTimeout",
                    "issue_count": None,
                    "limits": "<1",
                }
            },
        )
        self.assertEqual(error_run, announced)
        with patch.dict(os.environ, {"WEBHOOK_URL": DEFAULT_WEBHOOK_URL}):
            mock_http_request = MagicMock()
            with patch("backlogger.http_request", mock_http_request):
                backlogger.trigger_webhook({"bad_queries": error_run}, {})
        msg = json.loads(mock_http_request.call_args.kwargs["body"])["msg"]
        self.assertEqual(msg, ":green_heart: All queries within limits again!")

    @patch("backlogger.requests.Session")
    def test_http_request_passes_timeout(self, mock_session):
        session = mock_session.return_value
        with patch.object(backlogger, "_sessions", {}):
            backlogger.http_request(
                "GET", "https://example.com/issues.json", body=None, headers={}
            )
        self.assertEqual(
            session.request.call_args.kwargs["timeout"],
            backlogger.REQUEST_TIMEOUT_SECONDS,
        )

    @patch("backlogger.requests.Session")
    def test_http_request_reuses_one_session(self, mock_session):
        with patch.object(backlogger, "_sessions", {}):
            backlogger.http_request(
                "GET", "https://example.com/one", body=None, headers={}
            )
            backlogger.http_request(
                "GET", "https://example.com/two", body=None, headers={}
            )
            backlogger.http_request(
                "POST", "https://example.com/hook", body="{}", headers={}, attempts=2
            )
        self.assertEqual(mock_session.call_count, 2)
        self.assertEqual(
            [
                mount.args[1].max_retries.total
                for mount in mock_session.return_value.mount.call_args_list[::2]
            ],
            [backlogger.HTTP_ATTEMPTS, 2],
        )

    @patch("backlogger.requests.Session")
    def test_http_request_retries_status_errors_only_for_get(self, mock_session):
        session = mock_session.return_value
        with patch.object(backlogger, "_sessions", {}):
            backlogger.http_request(
                "PUT", "https://example.com/issues/1.json", body="{}", headers={}
            )
        mounted = session.mount.call_args_list
        self.assertEqual([c.args[0] for c in mounted], ["http://", "https://"])
        for c in mounted:
            retries = c.args[1].max_retries
            self.assertFalse(retries.is_retry("PUT", 503))
            self.assertTrue(retries.is_retry("GET", 503))
            self.assertFalse(retries.is_retry("GET", 429))
            self.assertFalse(retries.is_retry("GET", 429, has_retry_after=True))

    def test_solve_nonce_matches_challenge_difficulty(self):
        self.assertEqual(backlogger.solve_nonce("testprefix70042"), 1)

    @patch("backlogger.requests.Session")
    def test_http_request_solves_proof_of_work_challenge(self, mock_session):
        session = mock_session.return_value
        challenge_page = MagicMock(status_code=403, text="<html>proof-of-work</html>")
        solved_page = MagicMock(status_code=200, text="{}")
        session.request.side_effect = [challenge_page, solved_page]
        session.get.return_value.json.return_value = {
            "r": "testprefix70042",
            "s": "salt",
        }
        headers = {"X-Redmine-API-Key": "secret"}
        with patch.object(backlogger, "_sessions", {}):
            response = backlogger.http_request(
                "GET",
                "https://progress.opensuse.org/issues.json",
                body=None,
                headers=headers,
            )
        self.assertIs(response, solved_page)
        challenge_url = (
            "https://progress.opensuse.org/cdn-cgi/challenge-platform/challenge"
        )
        session.get.assert_called_once_with(
            challenge_url, timeout=backlogger.REQUEST_TIMEOUT_SECONDS
        )
        session.get.return_value.raise_for_status.assert_called_once()
        session.post.assert_called_once_with(
            challenge_url,
            data="testprefix70042-salt-1",
            headers={"Content-Type": "text/plain"},
            timeout=backlogger.REQUEST_TIMEOUT_SECONDS,
        )
        session.post.return_value.raise_for_status.assert_called_once()
        self.assertEqual(session.request.call_count, 2)
        first, second = session.request.call_args_list
        self.assertEqual(first, second)
        self.assertEqual(
            first.args, ("GET", "https://progress.opensuse.org/issues.json")
        )
        self.assertEqual(first.kwargs["headers"], headers)

    @patch("backlogger.requests.Session")
    def test_http_request_ignores_proof_of_work_outside_challenge(self, mock_session):
        cases = [
            {
                "desc": "a 200 JSON body mentioning proof-of-work",
                "status": 200,
                "text": '{"description": "proof-of-work"}',
            },
            {
                "desc": "a 403 rejection without the challenge marker",
                "status": 403,
                "text": "Forbidden",
            },
        ]
        for case in cases:
            with self.subTest(case["desc"]):
                session = mock_session.return_value
                session.reset_mock()
                page = MagicMock(status_code=case["status"], text=case["text"])
                session.request.return_value = page
                with patch.object(backlogger, "_sessions", {}):
                    response = backlogger.http_request(
                        "GET",
                        "https://example.com/issues.json",
                        body=None,
                        headers={},
                    )
                self.assertIs(response, page)
                session.get.assert_not_called()
                self.assertEqual(session.request.call_count, 1)

    def test_check_render(self):
        leaked = (
            "<details>\n<summary>x</summary>\n\n"
            "| Repository | Open PRs |\n| --- | --- |\n| a | 1 |\n\n</details>"
        )
        self.assertTrue(entrypoint.check_render(leaked))
        clean = (
            "<details>\n<summary>x</summary>\n"
            "<table><tr><td>Repository</td></tr></table>\n</details>"
        )
        self.assertEqual(entrypoint.check_render(clean), [])

    @patch("entrypoint.run_command")
    @patch("entrypoint.shutil.copy")
    def test_entrypoint_resolves_script_path(self, mock_copy, mock_run):
        mock_run.return_value = MagicMock(returncode=0)
        with tempfile.TemporaryDirectory() as tmpdir:
            orig_cwd = os.getcwd()
            os.chdir(tmpdir)
            try:
                with patch.dict(
                    os.environ,
                    {"INPUT_CONFIG": "custom.yaml", "INPUT_ARGS": "--exit-code"},
                ):
                    with self.assertRaises(SystemExit) as cm:
                        entrypoint.main()
                    self.assertEqual(cm.exception.code, 0)
                backlogger_cmd = mock_run.call_args_list[1][0][0]
                self.assertEqual(backlogger_cmd[0], "python3")
                self.assertTrue(os.path.isabs(backlogger_cmd[1]))
                self.assertTrue(backlogger_cmd[1].endswith("backlogger.py"))
                self.assertEqual(backlogger_cmd[2:], ["custom.yaml", "--exit-code"])
            finally:
                os.chdir(orig_cwd)

    def test_run_command_list_args(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            out_file = os.path.join(tmpdir, "out.txt")
            with open(out_file, "w") as f:
                res = entrypoint.run_command(
                    [
                        "python3",
                        "-c",
                        "import sys; print(sys.argv[1])",
                        "$NOT_EXPANDED; echo leak",
                    ],
                    stdout=f,
                )
            self.assertEqual(res.returncode, 0)
            with open(out_file) as f:
                content = f.read().strip()
            self.assertEqual(content, "$NOT_EXPANDED; echo leak")

    def test_render_preview_cleans_up_on_error(self):
        created_dirs = []
        orig_tempdir = tempfile.TemporaryDirectory

        def tracking_tempdir(*args, **kwargs):
            td = orig_tempdir(*args, **kwargs)
            created_dirs.append(td.name)
            return td

        with (
            patch("tempfile.TemporaryDirectory", side_effect=tracking_tempdir),
            patch("entrypoint.run_command", side_effect=RuntimeError("render failed")),
            self.assertRaises(RuntimeError),
        ):
            entrypoint.render_preview("index.html", "preview.png")

        self.assertEqual(len(created_dirs), 1)
        self.assertFalse(os.path.exists(created_dirs[0]))

    @patch("entrypoint.run_command")
    @patch("entrypoint.shutil.copy")
    def test_main_tolerates_non_utf8_state_file(self, mock_copy, mock_run):
        mock_run.return_value = MagicMock(returncode=0)
        with tempfile.TemporaryDirectory() as tmpdir:
            orig_cwd = os.getcwd()
            os.chdir(tmpdir)
            try:
                with open("state.json", "wb") as f:
                    f.write(b"\xff\xfe{}")
                with self.assertRaises(SystemExit) as cm:
                    entrypoint.main()
                self.assertEqual(cm.exception.code, 0)
                with open(os.path.join("gh-pages", "index.html")) as f:
                    self.assertIn("#55cc33", f.read())
            finally:
                os.chdir(orig_cwd)

    def test_get_state(self):
        cases = [
            {
                "desc": "returns None when STATE_FOLDER is not set",
                "folder": False,
                "content": None,
                "expected": None,
                "stderr": None,
            },
            {
                "desc": "returns None when state file does not exist",
                "folder": True,
                "content": None,
                "expected": None,
                "stderr": None,
            },
            {
                "desc": "returns None when state file is empty",
                "folder": True,
                "content": "",
                "expected": None,
                "stderr": None,
            },
            {
                "desc": "returns decoded dict when state file contains valid JSON",
                "folder": True,
                "content": '{"bad_queries": {"q1": {}}}',
                "expected": {"bad_queries": {"q1": {}}},
                "stderr": None,
            },
            {
                "desc": "warns to stderr and returns None when state file contains malformed JSON",
                "folder": True,
                "content": "{invalid_json",
                "expected": None,
                "stderr": "Warning: Failed to decode",
            },
            {
                "desc": "warns to stderr and returns None when state file holds a JSON list",
                "folder": True,
                "content": "[1]",
                "expected": None,
                "stderr": "Warning: Ignoring",
            },
            {
                "desc": "warns to stderr and returns None when state lacks bad_queries",
                "folder": True,
                "content": '{"updated": "2026-01-01T00:00:00+00:00"}',
                "expected": None,
                "stderr": "Warning: Ignoring",
            },
            {
                "desc": "warns to stderr and returns None when state file is not UTF-8",
                "folder": True,
                "content": b"\xff\xfe{}",
                "expected": None,
                "stderr": "Warning: Failed to decode",
            },
            {
                "desc": "warns to stderr and returns None when bad_queries is a list",
                "folder": True,
                "content": '{"bad_queries": []}',
                "expected": None,
                "stderr": "Warning: Ignoring",
            },
            {
                "desc": "warns to stderr and returns None when bad_queries is null",
                "folder": True,
                "content": '{"bad_queries": null}',
                "expected": None,
                "stderr": "Warning: Ignoring",
            },
            {
                "desc": "warns to stderr and returns None when bad_queries is a string",
                "folder": True,
                "content": '{"bad_queries": "q1"}',
                "expected": None,
                "stderr": "Warning: Ignoring",
            },
        ]
        for case in cases:
            with (
                self.subTest(case["desc"]),
                tempfile.TemporaryDirectory() as tmpdir,
                patch.dict(os.environ),
                patch("sys.stderr") as mock_stderr,
            ):
                if case["folder"]:
                    os.environ["STATE_FOLDER"] = tmpdir
                    if case["content"] is not None:
                        mode = "wb" if isinstance(case["content"], bytes) else "w"
                        with open(os.path.join(tmpdir, "state.json"), mode) as f:
                            f.write(case["content"])
                else:
                    os.environ.pop("STATE_FOLDER", None)
                result = backlogger.get_state()
                self.assertEqual(result, case["expected"])
                if case["stderr"]:
                    stderr_output = "".join(
                        call.args[0] for call in mock_stderr.write.call_args_list
                    )
                    self.assertIn(case["stderr"], stderr_output)
                    self.assertIn("state.json", stderr_output)
                else:
                    mock_stderr.write.assert_not_called()
