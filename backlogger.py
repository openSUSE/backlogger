#!/usr/bin/env python3
import argparse
import calendar
import hashlib
import json
import os
import re
import sys
from datetime import UTC, datetime, timedelta
from statistics import mean
from urllib.parse import urlsplit

import requests
import yaml
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

data = {}
pass_or_fail_dashboard_icons = {"pass": "&#x1F49A;", "fail": "&#x1F534;"}
reminder_text_common = "This ticket was set to **{priority}** priority but was not updated [within the SLO period]({url})."
reminder_text = "Please consider picking up this ticket or just set the ticket to the next lower priority."
update_slo_text = "The ticket will be set to the next lower priority **{priority}**."
reminder_regex = (
    r"^This ticket was set to .* priority but was not updated.* Please consider"
)

present = datetime.now(UTC).replace(tzinfo=None)
slo_priorities = {
    "Immediate": {
        "period": timedelta(days=1),
        "next_priority": {"id": 6, "name": "Urgent"},
    },
    "Urgent": {
        "period": timedelta(weeks=1),
        "next_priority": {"id": 5, "name": "High"},
    },
    "High": {
        "period": timedelta(days=calendar.monthrange(present.year, present.month)[1]),
        "next_priority": {"id": 4, "name": "Normal"},
    },
    "Normal": {
        "period": timedelta(
            days=sum([calendar.monthrange(present.year, m)[1] for m in range(1, 13)])
        ),
        "next_priority": {"id": 3, "name": "Low"},
    },
}


def initialize_dashboard_markdown_file(data):
    with open("index.md", "w") as md:
        md.write("# Backlog Status\n\n")
        md.write(
            "This is the dashboard for [{}]({}).\n".format(data["team"], data["url"])
        )
        md.write(
            "**Latest Run:** "
            + datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
            + " UTC\n"
        )
        md.write("*(Please refresh to see latest results)*\n\n")
        md.write(
            "Backlog Query | Number of Issues | Limits | Status\n--- | --- | --- | ---\n"
        )


REQUEST_TIMEOUT_SECONDS = 30
HTTP_ATTEMPTS = 7
JSON_HEADERS = {"Content-Type": "application/json"}
CHALLENGE_PATH = "/cdn-cgi/challenge-platform/challenge"
CHALLENGE_MARKER = "proof-of-work"
CHALLENGE_ZEROES = "0000"
_sessions = {}
QUERY_ERRORS = (
    requests.RequestException,
    KeyError,
    TypeError,
    ValueError,
    AttributeError,
)
URL_PATTERN = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://")
REPO_QUALIFIER_PATTERN = re.compile(r"(?:^|\s)[+-]?repo:")
BARE_IS_PATTERN = re.compile(r"(?:^|\s)(?:is:\S+|-is:(?:pr|open)\b)")
PLAIN_LABEL_PATTERN = re.compile(r"[\w./-]+")


def http_session(attempts=HTTP_ATTEMPTS):
    if attempts not in _sessions:
        retries = Retry(
            total=attempts,
            backoff_factor=2,
            status_forcelist=[500, 502, 503, 504],
            allowed_methods=["GET"],
            # 429 is a retry-after status, so only this flag keeps it out of
            # retries; a 5xx response then loses its Retry-After as well.
            respect_retry_after_header=False,
        )
        session = requests.Session()
        for scheme in ("http://", "https://"):
            session.mount(scheme, HTTPAdapter(max_retries=retries))
        _sessions[attempts] = session
    return _sessions[attempts]


def challenge_url(page_url):
    parts = urlsplit(page_url)
    return f"{parts.scheme}://{parts.netloc}{CHALLENGE_PATH}"


def solve_nonce(prefix):
    """Return the first nonce whose sha256 of prefix plus nonce has the zero prefix.

    Example: solve_nonce("testprefix70042") == 1.
    """
    nonce = 0
    while (
        not hashlib.sha256(f"{prefix}{nonce}".encode())
        .hexdigest()
        .startswith(CHALLENGE_ZEROES)
    ):
        nonce += 1
    return nonce


def needs_challenge(response):
    return response.status_code == 403 and CHALLENGE_MARKER in response.text.lower()


def solve_challenge(session, page_url):
    url = challenge_url(page_url)
    challenge_response = session.get(url, timeout=REQUEST_TIMEOUT_SECONDS)
    challenge_response.raise_for_status()
    challenge = challenge_response.json()
    nonce = solve_nonce(challenge["r"])
    response = session.post(
        url,
        data=f"{challenge['r']}-{challenge['s']}-{nonce}",
        headers={"Content-Type": "text/plain"},
        timeout=REQUEST_TIMEOUT_SECONDS,
    )
    response.raise_for_status()


def http_request(method, url, body, headers, attempts=HTTP_ATTEMPTS):
    session = http_session(attempts)
    response = session.request(
        method,
        url,
        data=body,
        headers=headers,
        timeout=REQUEST_TIMEOUT_SECONDS,
    )
    if needs_challenge(response):
        solve_challenge(session, url)
        response = session.request(
            method,
            url,
            data=body,
            headers=headers,
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
    return response


def json_rest(method, url, rest=None):
    text = json.dumps(rest)
    try:
        key = os.environ["REDMINE_API_KEY"]
    except KeyError:
        sys.exit("REDMINE_API_KEY is required to be set")
    headers = {
        "User-Agent": "backlogger ({})".format(data["url"]),
        **JSON_HEADERS,
        "X-Redmine-API-Key": key,
    }
    r = http_request(method, url, body=text, headers=headers)
    r.raise_for_status()
    return r.json() if r.text else None


def reminder_message(conf, priority):
    if "comment" in conf:
        return conf["comment"]
    return " ".join(
        [
            reminder_text_common.format(priority=priority, url=data["url"]),
            reminder_text,
        ]
    )


def issue_reminder(conf, poo, poo_reminder_state):
    if not data["reminder-comment-on-issues"]:
        return True
    try:
        priority = poo["priority"]["name"]
        msg = reminder_message(conf, priority)
        journals = retrieve_journals(poo)
        if journals is None:
            sys.stderr.write(
                "API for {} returned None, skipping reminder\n".format(poo["id"])
            )
        elif reminder_exists(poo, journals, poo_reminder_state):
            print(
                "Skipping reminder for {}: a similar reminder already exists".format(
                    poo["id"]
                )
            )
            if priority == "Low" and poo_reminder_state["has_repeat_reminder"]:
                print(
                    "Skipping priority update for {}, already at lowest".format(
                        poo["id"]
                    )
                )
            else:
                _update_issue_priority(poo["id"], priority, poo_reminder_state, msg)
        else:
            _send_first_reminder(poo["id"], msg)
        return True
    except QUERY_ERRORS as e:
        poo_id = poo.get("id", "?") if isinstance(poo, dict) else "?"
        sys.stderr.write(f"Reminder for {poo_id} failed: {error_detail(e)}\n")
        return not is_transport_error(e)


def _send_first_reminder(poo_id, msg):
    print(f"Writing reminder for {poo_id}")
    url = "{}/{}.json".format(data["web"], poo_id)
    json_rest("PUT", url, {"issue": {"notes": msg}})


def _update_issue_priority(poo_id, priority_current, poo_reminder_state, msg):
    if (
        poo_reminder_state["has_repeat_reminder"]
        and (
            poo_reminder_state["last_reminder"]
            + slo_priorities[priority_current]["period"]
        )
        < present
    ):
        note = (
            "No response to reminder. Reducing priority from {} to next lower {} for {}"
        )
        print(
            note.format(
                priority_current,
                slo_priorities[priority_current]["next_priority"]["name"],
                poo_id,
            )
        )
        url = "{}/{}.json".format(data["web"], poo_id)
        msg = " ".join(
            [
                reminder_text_common.format(priority=priority_current, url=data["url"]),
                update_slo_text.format(
                    priority=slo_priorities[priority_current]["next_priority"]["name"]
                ),
            ]
        )
        json_rest(
            "PUT",
            url,
            {
                "issue": {
                    "priority_id": slo_priorities[priority_current]["next_priority"][
                        "id"
                    ],
                    "notes": msg,
                }
            },
        )


def list_issues(conf, root):
    for poo in root["issues"]:
        poo_reminder_state = {
            "last_reminder": datetime.min.replace(tzinfo=UTC).replace(tzinfo=None),
            "has_repeat_reminder": False,
        }
        if "updated_on" in conf["query"] and not issue_reminder(
            conf, poo, poo_reminder_state
        ):
            break
    return int(root["total_count"])


def retrieve_journals(poo):
    url = "{}/{}.json?include=journals".format(data["web"], poo["id"])
    root = json_rest("GET", url)
    if root is None:
        return None
    if "journals" in root["issue"]:
        return root["issue"]["journals"]
    return None


def reminder_exists(poo, journals, state):
    for journal in journals:
        if journal.get("notes", None) is None or len(journal["notes"]) == 0:
            continue
        if re.search(reminder_regex, journal["notes"]):
            state["last_reminder"] = datetime.fromisoformat(
                journal["created_on"]
            ).replace(tzinfo=None)
            state["has_repeat_reminder"] = True
            return True
    state["has_repeat_reminder"] = False
    return False


def _label_value(name):
    if PLAIN_LABEL_PATTERN.fullmatch(name):
        return name
    return '"' + name.replace('"', '\\"') + '"'


def _label_qualifier(name, negate=False):
    return ("-" if negate else "") + "label:" + _label_value(name)


def _github_filter_qualifiers(filters):
    parts = []
    if filters.get("exclude_drafts"):
        parts.append("-is:draft")
    only = filters.get("only_labels", [])
    if only:
        # GitHub ANDs repeated label: qualifiers; one comma-joined value is OR.
        parts.append("label:" + ",".join(_label_value(name) for name in only))
    parts += [
        _label_qualifier(name, negate=True)
        for name in filters.get("exclude_labels", [])
    ]
    return parts


def make_github_search_url(
    repos, stale_days=0, filters=None, extra_qualifiers="", now=None
):
    from urllib.parse import quote

    query_parts = ["is:pr", "is:open"]
    for repo in repos:
        query_parts.append(f"repo:{repo}")
    if stale_days > 0:
        now = datetime.now(UTC) if now is None else now
        # The count uses whole days, the search compares dates, not instants:
        # include the cutoff day so a PR updated exactly stale_days ago is listed.
        stale_date = (now - timedelta(days=stale_days) + timedelta(days=1)).strftime(
            "%Y-%m-%d"
        )
        query_parts.append(f"updated:<{stale_date}")
    query_parts.extend(_github_filter_qualifiers(filters or {}))
    if extra_qualifiers:
        query_parts.append(extra_qualifiers)
    return (
        "https://github.com/search?q="
        + quote(" ".join(query_parts))
        + "&type=pullrequests"
    )


class RateLimitError(requests.HTTPError):
    """An exhausted GitHub rate limit, whose message is the detail to report."""


def rate_limit_message(response):
    if response.status_code not in (403, 429):
        return None
    headers = response.headers
    retry_after = headers.get("retry-after", "")
    remaining_spent = headers.get("x-ratelimit-remaining") == "0"
    if response.status_code == 403 and not (remaining_spent or retry_after):
        return None
    reset = headers.get("x-ratelimit-reset", "")
    if retry_after.isdigit():
        resets_at = (
            datetime.now(UTC) + timedelta(seconds=int(retry_after))
        ).isoformat()
    elif reset.isdigit():
        resets_at = datetime.fromtimestamp(int(reset), UTC).isoformat()
    else:
        resets_at = "an unknown time"
    return f"GitHub API rate limit exhausted, resets at {resets_at}"


def fetch_github_prs(repos):
    from urllib.parse import quote

    token = os.environ.get("GITHUB_TOKEN")
    headers = {
        "Accept": "application/vnd.github.v3+json",
        "User-Agent": "backlogger",
    }
    if token:
        headers["Authorization"] = f"token {token}"

    q = "is:pr is:open " + " ".join(f"repo:{repo}" for repo in repos)
    all_items = []
    page = 1
    while True:
        url = f"https://api.github.com/search/issues?q={quote(q)}&per_page=100&page={page}"
        r = http_request("GET", url, body=None, headers=headers)
        limit_message = rate_limit_message(r)
        if limit_message:
            raise RateLimitError(limit_message)
        r.raise_for_status()
        res_json = r.json()
        items = res_json.get("items", [])
        all_items.extend(items)
        if len(items) < 100 or len(all_items) >= res_json.get("total_count", 0):
            break
        page += 1
    return all_items


def limits_ok(conf, issue_count):
    if "max" in conf and issue_count > conf["max"]:
        return False
    return not ("min" in conf and issue_count < conf["min"])


def is_transport_error(error):
    return isinstance(
        error,
        (
            requests.ConnectionError,
            requests.Timeout,
            requests.exceptions.RetryError,
        ),
    )


def error_detail(error):
    if isinstance(error, RateLimitError):
        return str(error)
    if isinstance(error, requests.HTTPError) and error.response is not None:
        return f"HTTPError {error.response.status_code}"
    return (
        type(error).__name__
        if isinstance(error, requests.RequestException)
        else str(error)
    )


def record_query_error(title, error):
    detail = error_detail(error)
    sys.stderr.write(f"Error querying backlog {title}: {detail}\n")
    return (False, None, f"\n**Error querying backlog {title}**: {detail}\n", detail)


def _label_names(conf, key):
    names = conf.get(key, [])
    if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
        raise TypeError(f"{conf['title']}: {key} must be a list of label names")
    if not all(name and name == name.strip() for name in names):
        raise ValueError(
            f"{conf['title']}: {key} must be non-empty label names without padding"
        )
    return names


def _github_filters(conf):
    if not isinstance(conf.get("exclude_drafts", False), bool):
        raise TypeError(f"{conf['title']}: exclude_drafts must be true or false")
    only = _label_names(conf, "only_labels")
    exclude = _label_names(conf, "exclude_labels")
    return {
        "exclude_drafts": conf.get("exclude_drafts", False),
        "only_labels": only,
        "exclude_labels": exclude,
        "only_lower": {name.lower() for name in only},
        "exclude_lower": {name.lower() for name in exclude},
    }


def _item_label_names(item):
    return {
        label["name"].lower()
        for label in item.get("labels") or []
        if isinstance(label, dict) and label.get("name")
    }


def _matches_github_filters(item, filters):
    if filters["exclude_drafts"] and item.get("draft"):
        return False
    names = _item_label_names(item)
    if filters["only_lower"] and not names & filters["only_lower"]:
        return False
    return not names & filters["exclude_lower"]


def _validate_github_link(conf, link):
    title = conf["title"]
    if not isinstance(link, dict):
        raise TypeError(f"{title}: links entries must be label and q mappings")
    label, query = link.get("label"), link.get("q")
    if not isinstance(label, str) or not label.strip():
        raise ValueError(f"{title}: links entries need a non-empty label")
    if not isinstance(query, str) or not query.strip():
        raise ValueError(f"{title}: link {label} needs a non-empty q")
    if URL_PATTERN.match(query):
        raise ValueError(f"{title}: link {label} q must be a search query, not a URL")
    if REPO_QUALIFIER_PATTERN.search(query):
        raise ValueError(f"{title}: link {label} q must not contain a repo: qualifier")
    if BARE_IS_PATTERN.search(query):
        raise ValueError(
            f"{title}: link {label} q must not contain is:, -is:pr or -is:open"
        )


def _github_links(conf):
    links = conf.get("links", [])
    if not isinstance(links, list):
        raise TypeError(f"{conf['title']}: links must be a list of label and q")
    for link in links:
        _validate_github_link(conf, link)
    return links


# A github row's filters and links, plus the first validation error: a part
# that fails is None so the row can render the rest, while the error fails the
# query row instead of aborting the whole dashboard run.
def _github_row_config(conf):
    filters = None
    try:
        filters = _github_filters(conf)
        return filters, _github_links(conf), None
    except QUERY_ERRORS as error:
        return filters, None, error


def _github_row_cell(conf, row_config):
    repos, stale_days = conf["repos"], conf.get("stale_days", 0)
    filters, links, _ = row_config
    url = make_github_search_url(repos, stale_days, filters)
    cell = f"[{conf['title']}]({url})"
    for link in links or []:
        link_url = make_github_search_url(
            repos, stale_days, filters, extra_qualifiers=link["q"]
        )
        cell += f" · [{link['label']}]({link_url})"
    return url, cell


def check_github_backlog(conf, row_config=None):
    repos = conf["repos"]
    stale_days = conf.get("stale_days", 0)
    if row_config is None:
        row_config = _github_row_config(conf)
    filters, _, config_error = row_config
    if config_error is not None:
        raise config_error

    items = [
        item
        for item in fetch_github_prs(repos)
        if _matches_github_filters(item, filters)
    ]
    repo_prs = {repo: [] for repo in repos}
    for item in items:
        parts = item["html_url"].split("/")
        if len(parts) >= 5:
            repo_name = f"{parts[3]}/{parts[4]}"
            if repo_name in repo_prs:
                repo_prs[repo_name].append(item)

    stale_prs_count = 0
    stale_by_repo = dict.fromkeys(repos, 0)
    oldest_by_repo = dict.fromkeys(repos)
    now_naive = datetime.now(UTC).replace(tzinfo=None)

    for repo, prs in repo_prs.items():
        for pr in prs:
            updated_at = datetime.fromisoformat(pr["updated_at"]).replace(tzinfo=None)
            created_at = datetime.fromisoformat(pr["created_at"]).replace(tzinfo=None)

            if stale_days > 0:
                if (now_naive - updated_at).days >= stale_days:
                    stale_prs_count += 1
                    stale_by_repo[repo] += 1
            else:
                stale_by_repo[repo] += 1

            if oldest_by_repo[repo] is None or created_at < oldest_by_repo[repo]:
                oldest_by_repo[repo] = created_at

    issue_count = stale_prs_count if stale_days > 0 else len(items)

    good = limits_ok(conf, issue_count)

    def sort_key(repo):
        open_count = len(repo_prs[repo])
        st_count = stale_by_repo[repo]
        if stale_days > 0:
            return (-st_count, -open_count, repo)
        else:
            return (-open_count, repo)

    sorted_repos = sorted(repos, key=sort_key)

    headers = ["Repository", "Open PRs"]
    if stale_days > 0:
        headers.append(f"Stale PRs (>{stale_days}d)")
    headers.append("Oldest PR")

    details_lines = [
        "\n<details>",
        f"<summary><b>Show breakdown for: {conf['title']}</b></summary>",
        "<table><thead><tr>"
        + "".join(f"<th>{h}</th>" for h in headers)
        + "</tr></thead><tbody>",
    ]
    for repo in sorted_repos:
        open_count = len(repo_prs[repo])
        oldest_dt = oldest_by_repo[repo]
        cells = [
            f'<td><a href="https://github.com/{repo}/pulls">{repo}</a></td>',
            f"<td>{open_count}</td>",
        ]
        if stale_days > 0:
            st_count = stale_by_repo[repo]
            cells.append(
                f"<td><strong>{st_count}</strong> 🔴</td>"
                if st_count > 0
                else "<td>0</td>"
            )
        cells.append(
            f"<td>{(now_naive - oldest_dt).days} days ago</td>"
            if oldest_dt
            else "<td>-</td>"
        )
        details_lines.append("<tr>" + "".join(cells) + "</tr>")
    details_lines.append("</tbody></table>")
    details_lines.append("</details>")
    details_md = "\n".join(details_lines)

    return (good, issue_count, details_md, None)


def check_backlog(conf, row_config=None):
    try:
        if conf.get("type") == "github":
            return check_github_backlog(conf, row_config)
        root = json_rest("GET", data["api"] + "?" + conf["query"])
        issue_count = list_issues(conf, root)
        return (limits_ok(conf, issue_count), issue_count, None, None)
    except QUERY_ERRORS as e:
        return record_query_error(conf["title"], e)


def render_table(data):
    all_good = True
    rows = []
    bad_queries = {}
    details_md_blocks = []
    for conf in data["queries"]:
        row_config = _github_row_config(conf) if conf.get("type") == "github" else None
        good, issue_count, details_md, query_error = check_backlog(conf, row_config)
        title = conf["title"]
        if conf.get("type") == "github":
            url, cell = _github_row_cell(conf, row_config)
        else:
            url = data["web"] + "?" + conf["query"]
            cell = "[" + title + "](" + url + ")"
        limits = "<" + str(conf["max"] + 1) if "max" in conf else ""
        if "min" in conf:
            limits += ", >" + str(conf["min"] - 1)
        rows.append(
            [
                cell,
                str(issue_count) if query_error is None else "-",
                limits,
                pass_or_fail_dashboard_icons["pass"]
                if good
                else pass_or_fail_dashboard_icons["fail"],
            ]
        )
        if details_md:
            details_md_blocks.append(details_md)
        if not good:
            all_good = False
            entry = {
                "url": url,
                "issue_count": issue_count,
                "limits": limits,
            }
            if query_error is not None:
                entry["error"] = query_error
            bad_queries[title] = entry
    return (all_good, rows, bad_queries, details_md_blocks)


def remove_project_part_from_url(url):
    return re.sub("projects/.*/", "", url)


def cycle_time(issue, status_ids):
    start = datetime.fromisoformat(issue["created_on"]).replace(tzinfo=None)
    cycle_time = 0
    in_cycle_status = [str(status_ids["In Progress"]), str(status_ids["Feedback"])]
    url = "{}/{}.json?include=journals".format(
        remove_project_part_from_url(data["web"]), issue["id"]
    )
    issue = json_rest("GET", url)["issue"]
    for journal in issue["journals"]:
        for detail in journal["details"]:
            if detail["name"] == "status_id":
                if detail["new_value"] in in_cycle_status:
                    start = datetime.fromisoformat(journal["created_on"]).replace(
                        tzinfo=None
                    )
                elif detail["old_value"] in in_cycle_status:
                    end = datetime.fromisoformat(journal["created_on"]).replace(
                        tzinfo=None
                    )
                    cycle_time += (end - start).total_seconds()
    return cycle_time


def _today_nanoseconds():
    dt = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    epoch = datetime.fromtimestamp(0, UTC)
    return int((dt - epoch).total_seconds() * 1000000000)


def _influxdb_query_lines(data, conf, status_ids):
    root = json_rest("GET", data["api"] + "?" + conf["query"] + "&limit=100")
    list_issues(conf, root)
    output = []
    status_names = []
    result = {}
    for issue in root["issues"]:
        status = issue["status"]["name"]
        if status not in status_names:
            status_names.append(status)
            result[status] = {"leadTime": [], "cycleTime": []}

        start = datetime.fromisoformat(issue["created_on"]).replace(tzinfo=None)
        end = datetime.fromisoformat(issue["updated_on"]).replace(tzinfo=None)
        result[status]["leadTime"].append((end - start).total_seconds())
        if status == "Resolved":
            result[status]["cycleTime"].append(cycle_time(issue, status_ids))
    for status in status_names:
        times = result[status]
        count = len(times["leadTime"])
        if status == "Resolved":
            measure = "leadTime"
            extra = ",leadTime={leadTime},cycleTime={cycleTime},leadTimeSum={leadTimeSum},cycleTimeSum={cycleTimeSum}".format(
                leadTime=escape_telegraf_str(
                    mean(times["leadTime"]) / 3600, "field value"
                ),
                cycleTime=escape_telegraf_str(
                    mean(times["cycleTime"]) / 3600, "field value"
                ),
                leadTimeSum=escape_telegraf_str(
                    sum(times["leadTime"]) / 3600, "field value"
                ),
                cycleTimeSum=escape_telegraf_str(
                    sum(times["cycleTime"]) / 3600, "field value"
                ),
            )
        else:
            measure = "slo"
            extra = ""
        output.append(
            '{measure},team="{team}",status="{status}",title="{title}" count={count}{extra}'.format(
                measure=escape_telegraf_str(measure, "measurement"),
                team=escape_telegraf_str(data["team"], "tag value"),
                status=escape_telegraf_str(status, "tag value"),
                title=escape_telegraf_str(conf["title"], "tag value"),
                count=escape_telegraf_str(count, "field value"),
                extra=extra,
            )
        )
        if status == "Resolved":
            output[-1] += " " + str(_today_nanoseconds())
    return output


def render_influxdb(data):
    output = []
    bad_queries = {}
    try:
        statuses = json_rest(
            "GET",
            remove_project_part_from_url(data["api"]).replace(
                "issues", "issue_statuses"
            ),
        )
        status_ids = {}
        for status in statuses["issue_statuses"]:
            status_ids[status["name"]] = status["id"]
    except QUERY_ERRORS as error:
        _, _, _, detail = record_query_error("Issue statuses", error)
        bad_queries["Issue statuses"] = {"issue_count": None, "error": detail}
        return output, bad_queries

    for conf in data["queries"]:
        if conf.get("type") == "github":
            continue
        try:
            output.extend(_influxdb_query_lines(data, conf, status_ids))
        except QUERY_ERRORS as error:
            _, _, _, detail = record_query_error(conf["title"], error)
            bad_queries[conf["title"]] = {"issue_count": None, "error": detail}
    return output, bad_queries


def escape_telegraf_str(value_to_escape, element):
    # See https://docs.influxdata.com/influxdb/cloud/reference/syntax/line-protocol/#special-characters for escaping rules and where they apply
    escaped_str = str(value_to_escape)
    if element == "field value":
        escaped_str = escaped_str.replace("\\", "\\\\")
        escaped_str = escaped_str.replace('"', '\\"')
        return escaped_str

    escaped_str = escaped_str.replace(",", "\\,")
    escaped_str = escaped_str.replace(" ", "\\ ")
    if element != "measurement":
        escaped_str = escaped_str.replace("=", "\\=")
    return escaped_str


def get_state():
    if os.environ.get("STATE_FOLDER"):
        old_state_file = os.path.join(os.environ["STATE_FOLDER"], "state.json")
        if os.path.exists(old_state_file) and os.path.getsize(old_state_file) > 0:
            try:
                with open(old_state_file, "r", errors="replace") as sj:
                    state = json.load(sj)
            except json.JSONDecodeError as e:
                sys.stderr.write(f"Warning: Failed to decode {old_state_file}: {e}\n")
                return None
            if isinstance(state, dict) and isinstance(state.get("bad_queries"), dict):
                return state
            sys.stderr.write(
                f"Warning: Ignoring {old_state_file} without a bad_queries mapping\n"
            )


def is_query_error(entry):
    return "error" in entry


def has_query_error(bad_queries):
    return any(map(is_query_error, bad_queries.values()))


def announced_breaches(bad_queries):
    return {q: d for q, d in bad_queries.items() if not is_query_error(d)}


def carry_pending_recoveries(state, bad_queries):
    if not state or not has_query_error(bad_queries):
        return bad_queries
    pending = {
        q: d
        for q, d in announced_breaches(state.get("bad_queries", {})).items()
        if q not in bad_queries or is_query_error(bad_queries[q])
    }
    return {**bad_queries, **pending}


def update_state(bad_queries):
    with open("state.json", "w") as sj:
        state = {
            "bad_queries": bad_queries,
            "updated": datetime.now(UTC).isoformat(),
        }
        json.dump(state, sj)


def trigger_webhook(state, bad_queries):
    if not state:
        return
    query_failed = has_query_error(bad_queries)
    old_bad_queries = set(announced_breaches(state.get("bad_queries", {})))
    new_bad_queries = set(announced_breaches(bad_queries))
    fixed_queries = old_bad_queries - new_bad_queries
    broken_queries = new_bad_queries - old_bad_queries
    msg = None
    if broken_queries:
        msg = ":red_circle: Some queries are exceeding limits:"
        for query in sorted(new_bad_queries):
            qd = bad_queries[query]
            msg += f"\n• {query} (Issue count {qd['issue_count']} exceeding limit of [{qd['limits']}])"
    elif fixed_queries and not new_bad_queries and not query_failed:
        msg = ":green_heart: All queries within limits again!"
    if msg and os.environ.get("WEBHOOK_URL"):
        try:
            response = http_request(
                "POST",
                os.environ["WEBHOOK_URL"],
                body=json.dumps({"msg": msg}),
                headers=JSON_HEADERS,
                attempts=2,
            )
            response.raise_for_status()
        except requests.RequestException as e:
            sys.stderr.write(f"Webhook notification failed: {type(e).__name__}\n")


def run_exit_code(all_good, bad_queries, exit_code_requested):
    # A query that could not be fetched renders wrong counts, so that run fails
    # on its own; a limit breach is the signal the dashboard exists to report
    # and therefore only fails when --exit-code is asked for.
    if has_query_error(bad_queries):
        return 4
    if exit_code_requested and not all_good:
        return 3
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("config", default="queries.yaml", nargs="?")
    parser.add_argument(
        "--output", choices=["markdown", "influxdb"], default="markdown"
    )
    parser.add_argument("--reminder-comment-on-issues", action="store_true")
    parser.add_argument("--exit-code", action="store_true")
    switches = parser.parse_args()
    all_good = True
    bad_queries = {}
    try:
        with open(switches.config, "r") as config:
            data = yaml.safe_load(config)
            data["reminder-comment-on-issues"] = switches.reminder_comment_on_issues
            if switches.output == "influxdb":
                lines, bad_queries = render_influxdb(data)
                print("\n".join(line for line in lines))
            else:
                initialize_dashboard_markdown_file(data)
                all_good, rows, bad_queries, details_md_blocks = render_table(data)
                with open("index.md", "a") as md:
                    md.writelines("|".join(row) + "\n" for row in rows)
                    if details_md_blocks:
                        md.write("\n" + "\n".join(details_md_blocks) + "\n")
                state = get_state()
                trigger_webhook(state, bad_queries)
                update_state(carry_pending_recoveries(state, bad_queries))
    except FileNotFoundError:
        sys.exit(f"Configuration file {switches.config} not found")
    sys.exit(run_exit_code(all_good, bad_queries, switches.exit_code))
