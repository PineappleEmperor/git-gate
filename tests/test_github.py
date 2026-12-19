import http.client
import io
import json
import urllib.error
import urllib.request

import pytest

from conftest import URL, FakeDownloads, FakeOpener, FakeResponse
from git_gate import Refused
from git_gate.github import (
    MAX_LOG,
    Answer,
    FromGitHub,
    GitHub,
    GitHubError,
    NoAnswer,
    RateLimited,
    Redirected,
    _SameHostRedirects,
)


def make(replies=None):
    gh = GitHub("tok")
    gh._opener = FakeOpener(replies)
    return gh


RULES = ("GET", "repos/me/app/rules/branches/main")


@pytest.mark.parametrize(
    "message",
    [
        "Upgrade to GitHub Pro or make this repository public to enable this feature.",
        "Upgrade to GitHub Pro to enable this feature.",
        "Make this repository public to enable it.",
    ],
)
def test_rules_plan_limit_403_means_no_rules(message):
    gh = make({RULES: (403, message, {})})
    assert gh.rule_types("me/app", "main") == set()


@pytest.mark.parametrize(
    ("message", "headers"),
    [
        ("API rate limit exceeded for user.", {"x-ratelimit-remaining": "0"}),
        ("Resource protected by organization SAML enforcement.", {"x-github-sso": "required; url=x"}),
        ("Resource not accessible by personal access token", {}),
    ],
)
def test_rules_other_403_refuses(message, headers):
    gh = make({RULES: (403, message, headers)})
    with pytest.raises(Refused, match="403"):
        gh.rule_types("me/app", "main")


def test_rules_403_without_a_readable_body_refuses():
    gh = make({RULES: 403})
    with pytest.raises(Refused, match="403"):
        gh.rule_types("me/app", "main")


MERGE = ("PUT", "repos/me/app/pulls/7/merge-async")
UUID = "0a1b2c3d-0000-4000-8000-123456789abc"
REQUEST = ("GET", f"repos/me/app/pulls/7/merge-async/{UUID}")


def failed(status: int, body: object, headers: dict | None = None) -> urllib.error.HTTPError:
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    return urllib.error.HTTPError("u", status, "status", headers or {}, io.BytesIO(data))


def merge(gh) -> Answer:
    return gh.merge_async("me/app", 7, "a" * 40, "feat: x", "why")


def test_the_merge_request_is_a_squash_that_bypasses_nothing():
    gh = make({MERGE: FakeResponse(b'{"status": "pending"}', status=202)})
    assert merge(gh) == Answer(202, {"status": "pending"}, False, "")
    body = {
        "sha": "a" * 40, "merge_method": "squash", "commit_title": "feat: x", "commit_message": "why",
        "merge_action": "default", "bypass_rules": False,
    }  # fmt: skip
    assert gh._opener.calls == [(*MERGE, body)]
    assert gh._opener.headers[0]["x-github-api-version"] == "2026-03-10"
    gh.comment("me/app", 7, "hi")
    assert gh._opener.headers[1]["x-github-api-version"] == "2022-11-28"


def test_a_merge_requests_state_is_read_by_its_id():
    gh = make({REQUEST: {"status": "merged", "details": {"sha": "b" * 40}}})
    answer = gh.merge_request("me/app", 7, UUID)
    assert (answer.status, answer.data["details"]["sha"]) == (200, "b" * 40)
    assert gh._opener.headers[0]["x-github-api-version"] == "2026-03-10"


@pytest.mark.parametrize("uuid", ["", "..", "a/b", "a?b", "a" * 65, "x\n", None, 7])
def test_an_id_that_is_no_id_is_never_put_in_a_url(uuid):
    gh = make()
    with pytest.raises(Refused, match="merge request id"):
        gh.merge_request("me/app", 7, uuid)
    assert gh._opener.calls == []


@pytest.mark.parametrize(
    ("status", "headers", "message", "limited"),
    [
        (400, {}, "Pull Request is closed", False),
        (409, {}, "already enqueued", False),
        (403, {}, "Resource not accessible", False),
        (403, {"x-ratelimit-remaining": "0"}, "no", True),
        (429, {}, "slow down", True),
        (502, {}, "Bad gateway", False),
    ],
)
def test_an_error_is_an_answer_with_its_body(status, headers, message, limited):
    body = {"message": message, "details": {"uuid": UUID}}
    assert merge(make({MERGE: failed(status, body, headers)})) == Answer(status, body, limited, message)


def test_what_github_said_is_cleaned():
    answer = merge(make({MERGE: failed(422, {"message": "bad\x1b[31m tok", "errors": [{"message": "worse"}]})}))
    assert "\x1b" not in answer.said and "tok" not in answer.said.replace("[token]", "")
    assert "worse" in answer.said


@pytest.mark.parametrize(
    "reply",
    [
        urllib.error.URLError("refused"),
        TimeoutError("timed out"),
        http.client.RemoteDisconnected("gone"),
        http.client.IncompleteRead(b""),
        ConnectionResetError("reset"),
        Redirected("elsewhere", "https://x"),
        b"<html>",
        b"\xff",
        b"[]",
        failed(502, b"<html>"),
    ],
)
def test_no_readable_answer_is_its_own_refusal(reply):
    """The request may have arrived, so the caller must not take this for a no."""
    with pytest.raises(NoAnswer):
        merge(make({MERGE: reply}))


@pytest.mark.parametrize(
    ("repo", "private"),
    [
        ({"private": True, "visibility": "private"}, True),
        ({"private": False, "visibility": "public"}, False),
        ({"private": True, "visibility": "internal"}, False),
        ({"private": True}, False),
        ({"visibility": "private"}, False),
        ({"private": "true", "visibility": "private"}, False),
    ],
)
def test_only_a_clear_yes_is_private(repo, private):
    assert make({("GET", "repos/me/app"): repo}).is_private("me/app") is private


def test_rules_404_means_no_rules():
    gh = make({("GET", "repos/me/app/rules/branches/main"): 404})
    assert gh.rule_types("me/app", "main") == set()


def test_other_errors_still_refuse():
    gh = make({("GET", "repos/me/app/rules/branches/main"): 500})
    with pytest.raises(Refused, match="500"):
        gh.rule_types("me/app", "main")


def test_missing_branch_is_none():
    gh = make({("GET", "repos/me/app/branches/gone"): 404})
    assert gh.branch("me/app", "gone") is None


def test_json_body_and_headers_are_sent():
    gh = make()
    gh.comment("me/app", 7, "hi")
    assert gh._opener.calls == [("POST", "repos/me/app/issues/7/comments", {"body": "hi"})]


CASES = [
    (lambda g: g.comment("me/app", 7, "hi"), [("POST", "repos/me/app/issues/7/comments", {"body": "hi"})]),
    (
        lambda g: g.edit("me/app", 7, pull=True, base="dev"),
        [("PATCH", "repos/me/app/pulls/7", {"base": "dev"})],
    ),
    (
        lambda g: g.edit("me/app", 7, pull=False, state="closed"),
        [("PATCH", "repos/me/app/issues/7", {"state": "closed"})],
    ),
    (
        lambda g: g.edit("me/app", 7, pull=True, title="t", body="b"),
        [("PATCH", "repos/me/app/pulls/7", {"title": "t", "body": "b"})],
    ),
    (
        lambda g: g.create_issue("me/app", "t", "b"),
        [("POST", "repos/me/app/issues", {"title": "t", "body": "b"})],
    ),
    (
        lambda g: g.create_pull("me/app", "feat", "main", "t", "b", True),
        [
            (
                "POST",
                "repos/me/app/pulls",
                {"head": "feat", "base": "main", "title": "t", "body": "b", "draft": True},
            )
        ],
    ),
    (
        lambda g: g.review("me/app", 7, "COMMENT", "ok"),
        [("POST", "repos/me/app/pulls/7/reviews", {"event": "COMMENT", "body": "ok"})],
    ),
    (
        lambda g: g.review("me/app", 7, "REQUEST_CHANGES", "no"),
        [("POST", "repos/me/app/pulls/7/reviews", {"event": "REQUEST_CHANGES", "body": "no"})],
    ),
    (
        lambda g: g.labels("me/app", 7, ["a"], ["b c"]),
        [
            ("POST", "repos/me/app/issues/7/labels", {"labels": ["a"]}),
            ("DELETE", "repos/me/app/issues/7/labels/b%20c", None),
        ],
    ),
    (
        lambda g: g.assignees("me/app", 7, [], ["u"]),
        [("DELETE", "repos/me/app/issues/7/assignees", {"assignees": ["u"]})],
    ),
    (
        lambda g: g.assignees("me/app", 7, ["v"], []),
        [("POST", "repos/me/app/issues/7/assignees", {"assignees": ["v"]})],
    ),
    (
        lambda g: g.request_reviewers("me/app", 7, ["r"], []),
        [("POST", "repos/me/app/pulls/7/requested_reviewers", {"reviewers": ["r"]})],
    ),
    (
        lambda g: g.request_reviewers("me/app", 7, [], ["r"]),
        [("DELETE", "repos/me/app/pulls/7/requested_reviewers", {"reviewers": ["r"]})],
    ),
    (
        lambda g: g.request_reviewers("me/app", 7, ["a"], ["b"]),
        [
            ("POST", "repos/me/app/pulls/7/requested_reviewers", {"reviewers": ["a"]}),
            ("DELETE", "repos/me/app/pulls/7/requested_reviewers", {"reviewers": ["b"]}),
        ],
    ),
    (lambda g: g.request_reviewers("me/app", 7, [], []), []),
    (lambda g: g.labels("me/app", 7, [], []), []),
    (lambda g: g.assignees("me/app", 7, [], []), []),
    (
        lambda g: g.labels("me/app", 7, [], ["v1.0"]),
        [("DELETE", "repos/me/app/issues/7/labels/v1%2E0", None)],
    ),
    (
        lambda g: g.run_action("me/app", 5, "rerun"),
        [("POST", "repos/me/app/actions/runs/5/rerun", {})],
    ),
    (
        lambda g: g.run_action("me/app", 5, "rerun_failed"),
        [("POST", "repos/me/app/actions/runs/5/rerun-failed-jobs", {})],
    ),
    (
        lambda g: g.run_action("me/app", 5, "cancel"),
        [("POST", "repos/me/app/actions/runs/5/cancel", {})],
    ),
    (
        lambda g: g.label("me/app", "create", "bug", color="f00", description="d"),
        [("POST", "repos/me/app/labels", {"name": "bug", "color": "f00", "description": "d"})],
    ),
    (
        lambda g: g.label("me/app", "edit", "bug", new_name="defect"),
        [("PATCH", "repos/me/app/labels/bug", {"new_name": "defect"})],
    ),
]


@pytest.mark.parametrize(("act", "expected"), CASES)
def test_write_endpoints(act, expected):
    gh = make()
    act(gh)
    assert gh._opener.calls == expected


def test_writes_return_html_url():
    gh = make()
    assert gh.comment("me/app", 7, "x") == URL
    assert gh.edit("me/app", 7, pull=True, title="t") == URL
    assert gh.create_issue("me/app", "t", "b") == URL
    assert gh.create_pull("me/app", "f", "main", "t", "b", False) == URL
    assert gh.review("me/app", 7, "COMMENT", "x") == URL


@pytest.mark.parametrize("event", ["APPROVE", "approve", "", "DISMISS"])
def test_review_never_approves(event):
    gh = make()
    with pytest.raises(Refused, match="^Approving is the user's"):
        gh.review("me/app", 7, event, "x")
    assert gh._opener.calls == []


def test_run_action_rejects_unknown():
    gh = make()
    with pytest.raises(Refused):
        gh.run_action("me/app", 5, "delete")
    assert gh._opener.calls == []


@pytest.mark.parametrize("action", ["delete", "rename", ""])
def test_label_rejects_other_actions(action):
    gh = make()
    with pytest.raises(Refused):
        gh.label("me/app", action, "bug")
    assert gh._opener.calls == []


@pytest.mark.parametrize("name", ["..", ".", "", "..."])
def test_label_refuses_dot_segments(name):
    gh = make()
    with pytest.raises(Refused, match="segment"):
        gh.label("me/app", "edit", name, new_name="x")
    with pytest.raises(Refused):
        gh.labels("me/app", 7, [], [name])
    assert gh._opener.calls == []


def test_removing_an_absent_label_is_fine():
    gh = make({("DELETE", "repos/me/app/issues/7/labels/b"): 404})
    gh.labels("me/app", 7, [], ["b"])


def test_mark_ready_uses_graphql():
    gh = make({("GET", "repos/me/app/pulls/7"): {"node_id": "PR_x"}, ("POST", "graphql"): {"data": {}}})
    assert gh.mark_ready("me/app", 7) is None
    (m1, p1, b1), (m2, p2, b2) = gh._opener.calls
    assert (m1, p1, b1) == ("GET", "repos/me/app/pulls/7", None)
    assert (m2, p2) == ("POST", "graphql")
    assert "markPullRequestReadyForReview" in b2["query"]
    assert b2["variables"] == {"id": "PR_x"}


def test_graphql_returns_data_and_refuses_errors():
    gh = make({("POST", "graphql"): {"data": {"a": 1}}})
    assert gh.graphql("query { a }", {"x": 1}) == {"a": 1}
    assert gh._opener.calls == [("POST", "graphql", {"query": "query { a }", "variables": {"x": 1}})]
    gh = make({("POST", "graphql"): {"errors": [{"message": "nope"}]}})
    with pytest.raises(Refused, match="nope"):
        gh.graphql("query { a }", {})


def test_open_pull():
    path = "repos/me/app/pulls?state=open&head=me%3Afeat&per_page=1"
    gh = make({("GET", path): [{"html_url": URL}]})
    assert gh.open_pull("me/app", "feat") == URL
    assert gh._opener.calls == [("GET", path, None)]
    gh = make({("GET", path): []})
    assert gh.open_pull("me/app", "feat") is None


def test_every_post_sends_a_json_body():
    gh = make()
    gh.run_action("me/app", 5, "rerun")
    ((method, _, body),) = gh._opener.calls
    assert method == "POST" and body == {}


def test_run_is_read():
    gh = make({("GET", "repos/me/app/actions/runs/5"): {"id": 5, "head_branch": "feat"}})
    assert gh.run("me/app", 5)["head_branch"] == "feat"
    assert gh._opener.calls == [("GET", "repos/me/app/actions/runs/5", None)]


def test_refusal_carries_githubs_message():
    gh = make({("POST", "repos/me/app/issues/7/comments"): (422, "Validation Failed", {})})
    with pytest.raises(FromGitHub, match="422: Validation Failed"):
        gh.comment("me/app", 7, "x")


def test_githubs_message_is_scrubbed_and_cut():
    gh = make({("POST", "repos/me/app/issues/7/comments"): (422, "tok leaked\n\x1b[2J" + "y" * 900, {})})
    with pytest.raises(FromGitHub) as e:
        gh.comment("me/app", 7, "x")
    text = str(e.value)
    assert "tok leaked" not in text and "[token] leaked" in text
    assert "\n" not in text and "\x1b" not in text
    assert text.count("y") <= 500


def test_validation_errors_are_named():
    class Opener(FakeOpener):
        def open(self, req, timeout=None):
            body = {"message": "Validation Failed", "errors": [{"message": "A pull request already exists"}]}
            raise urllib.error.HTTPError(req.full_url, 422, "status", {}, io.BytesIO(json.dumps(body).encode()))

    gh = GitHub("tok")
    gh._opener = Opener()
    with pytest.raises(FromGitHub, match="Validation Failed.*A pull request already exists"):
        gh.create_pull("me/app", "feat", "main", "t", "b", False)


def test_graphql_errors_are_from_github():
    gh = make({("POST", "graphql"): {"errors": [{"message": "nope"}]}})
    with pytest.raises(FromGitHub, match="nope"):
        gh.graphql("query { a }", {})


@pytest.mark.parametrize(
    ("name", "path"),
    [
        ("v1.2.0", "repos/me/app/git/ref/tags/v1%2E2%2E0"),
        ("release/v1", "repos/me/app/git/ref/tags/release/v1"),
        ("a b#c?d", "repos/me/app/git/ref/tags/a%20b%23c%3Fd"),
    ],
)
def test_tag_exists(name, path):
    gh = make({("GET", path): {"ref": f"refs/tags/{name}"}})
    assert gh.tag_exists("me/app", name) is True
    assert gh._opener.calls == [("GET", path, None)]
    gh = make({("GET", path): 404})
    assert gh.tag_exists("me/app", name) is False


@pytest.mark.parametrize("status", [500, 403, 401])
def test_tag_lookup_failure_raises(status):
    gh = make({("GET", "repos/me/app/git/ref/tags/v1"): status})
    with pytest.raises(Refused, match=str(status)):
        gh.tag_exists("me/app", "v1")


@pytest.mark.parametrize("name", ["", "..", "a/../b", "a//b", "a/."])
def test_tag_lookup_refuses_dot_segments(name):
    gh = make()
    with pytest.raises(Refused, match="segment"):
        gh.tag_exists("me/app", name)
    assert gh._opener.calls == []


# --- rate limits ---------------------------------------------------------------------------------

RUN5 = ("GET", "repos/me/app/actions/runs/5")


@pytest.mark.parametrize(
    ("status", "message", "headers", "wait"),
    [
        (
            403,
            "API rate limit exceeded for user ID 1.",
            {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1100"},
            100,
        ),
        (403, "You have exceeded a secondary rate limit. Please wait.", {"Retry-After": "30"}, 30),
        (429, "You have exceeded a secondary rate limit.", {}, None),
        (
            403,
            "API rate limit exceeded",
            {"retry-after": "7", "x-ratelimit-remaining": "0", "x-ratelimit-reset": "1100"},
            7,
        ),
    ],
)
def test_rate_limit_is_its_own_refusal(status, message, headers, wait):
    gh = make({RUN5: (status, message, headers)})
    with pytest.raises(RateLimited) as e:
        gh.run("me/app", 5)
    assert isinstance(e.value, FromGitHub) and e.value.status == status
    assert f"returned {status}: {message}" in str(e.value)
    assert e.value.wait(now=1000.0) == wait


@pytest.mark.parametrize(
    "headers",
    [
        {"Retry-After": "nan"},
        {"Retry-After": "inf"},
        {"Retry-After": "-inf"},
        {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "nan"},
        {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "inf"},
    ],
)
def test_a_wait_that_is_no_number_names_none(headers):
    gh = make({RUN5: (403, "API rate limit exceeded", headers)})
    with pytest.raises(RateLimited) as e:
        gh.run("me/app", 5)
    assert e.value.wait(now=1000.0) is None


def test_a_spent_quota_with_a_reset_that_is_no_number_is_not_remembered():
    gh = make({RUN5: FakeResponse(b"{}", {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "inf"})})
    gh.run("me/app", 5)
    assert gh.rate_wait(now=1000.0) == 0


def test_a_429_without_a_body_is_a_rate_limit():
    gh = make({RUN5: 429})
    with pytest.raises(RateLimited, match="429"):
        gh.run("me/app", 5)


@pytest.mark.parametrize(
    ("message", "headers"),
    [
        ("Resource not accessible by personal access token", {}),
        ("Resource protected by organization SAML enforcement.", {"x-ratelimit-remaining": "4000"}),
    ],
)
def test_other_403s_are_not_rate_limits(message, headers):
    gh = make({RUN5: (403, message, headers)})
    with pytest.raises(GitHubError) as e:
        gh.run("me/app", 5)
    assert not isinstance(e.value, RateLimited)
    assert e.value.status == 403 and isinstance(e.value, FromGitHub)


def test_an_exhausted_quota_on_a_good_answer_is_remembered():
    reply = FakeResponse(b'{"id": 5}', {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1200"})
    gh = make({RUN5: reply})
    assert gh.rate_wait(now=1000.0) == 0
    gh.run("me/app", 5)
    assert gh.rate_wait(now=1000.0) == 200
    assert gh.rate_wait(now=1300.0) == 0
    gh._opener.replies[RUN5] = FakeResponse(
        b'{"id": 5}', {"X-RateLimit-Remaining": "4999", "X-RateLimit-Reset": "1200"}
    )
    gh.run("me/app", 5)
    assert gh.rate_wait(now=1000.0) == 0


# --- job logs ------------------------------------------------------------------------------------

LOGS = ("GET", "repos/me/app/actions/jobs/9/logs")
BLOB = "https://results.example.net/logs/9.txt?sig=abc"


def logs(*answers, api=None):
    gh = make({LOGS: api if api is not None else Redirected("redirected", BLOB)})
    gh._downloads = FakeDownloads(*answers)
    return gh


def test_cross_host_redirect_names_its_target():
    req = urllib.request.Request("https://api.github.com/repos/me/app/actions/jobs/9/logs")
    with pytest.raises(Redirected) as e:
        _SameHostRedirects().redirect_request(req, None, 302, "Found", {}, BLOB)
    assert e.value.url == BLOB and isinstance(e.value, FromGitHub)
    assert "not following" in str(e.value)


def test_job_log_follows_the_redirect_without_the_token():
    gh = logs(FakeResponse(b"line 1\nline 2\n", {"Content-Length": "14"}))
    assert gh.job_log("me/app", 9) == (b"line 1\nline 2\n", None)
    assert gh._opener.calls == [("GET", "repos/me/app/actions/jobs/9/logs", None)]
    ((url, headers),) = gh._downloads.calls
    assert url == BLOB
    assert "authorization" not in headers and "tok" not in str(headers)


def test_a_long_log_is_read_from_its_end():
    size = MAX_LOG + 1000
    tail = b"x" * (MAX_LOG - 4) + b"end\n"
    gh = logs(FakeResponse(b"", {"Content-Length": str(size)}), FakeResponse(tail, {}, status=206))
    data, note = gh.job_log("me/app", 9)
    assert data == tail and "last 2 MiB" in note
    first, second = gh._downloads.calls
    assert "range" not in first[1]
    assert second == (BLOB, second[1]) and second[1]["range"] == f"bytes={size - MAX_LOG}-"


def test_a_long_log_whose_host_ignores_ranges_gives_its_start():
    size = MAX_LOG * 3
    gh = logs(FakeResponse(b"", {"Content-Length": str(size)}), FakeResponse(b"y" * size, {}, status=200))
    data, note = gh.job_log("me/app", 9)
    assert len(data) == MAX_LOG and "start" in note


def test_a_log_without_a_length_is_capped():
    gh = logs(FakeResponse(b"z" * (MAX_LOG + 5), {}))
    data, note = gh.job_log("me/app", 9)
    assert len(data) == MAX_LOG and "start" in note
    assert len(gh._downloads.calls) == 1


def test_a_log_github_answers_itself_is_capped():
    gh = logs(api=FakeResponse(b"w" * (MAX_LOG + 1)))
    data, note = gh.job_log("me/app", 9)
    assert len(data) == MAX_LOG and "start" in note
    gh = logs(api=FakeResponse(b"short\n"))
    assert gh.job_log("me/app", 9) == (b"short\n", None)


def test_a_log_redirect_to_plain_http_is_refused():
    gh = logs(api=Redirected("redirected", "http://results.example.net/9.txt"))
    with pytest.raises(Refused, match="https"):
        gh.job_log("me/app", 9)
    assert gh._downloads.calls == []


@pytest.mark.parametrize(
    "error", [urllib.error.HTTPError(BLOB, 403, "Forbidden", {}, None), urllib.error.URLError("down")]
)
def test_a_failed_log_download_refuses(error):
    gh = logs(error)
    with pytest.raises(Refused, match="log"):
        gh.job_log("me/app", 9)


def test_a_missing_log_is_githubs_answer():
    gh = logs(api=(410, "Gone", {}))
    with pytest.raises(GitHubError) as e:
        gh.job_log("me/app", 9)
    assert e.value.status == 410


# --- the repository admin calls gitgatesetup makes -------------------------------------------------

RULESET = {"name": "Protect main", "target": "branch", "enforcement": "active", "rules": [{"type": "deletion"}]}
POLICY = {
    "name": "Allow pull_request_target for PR checks",
    "enforcement": "active",
    "conditions": {"workflow_path": {"include": [".github/workflows/pr-checks.yml"], "exclude": []}},
    "rules": [{"type": "restrict_action_events", "parameters": {"allowed_events": ["pull_request_target"]}}],
}


def test_viewer_is_the_users_login():
    gh = make({("GET", "user"): {"login": "me"}})
    assert gh.viewer() == "me"
    assert gh._opener.calls == [("GET", "user", None)]


def test_repo_reads_the_repository_and_404_is_none():
    gh = make({("GET", "repos/me/app"): {"full_name": "me/app", "default_branch": "main"}})
    assert gh.repo("me/app")["default_branch"] == "main"
    assert make({("GET", "repos/me/gone"): 404}).repo("me/gone") is None


@pytest.mark.parametrize("algorithm", ["sha1", "sha256"])
def test_hash_algorithm_reads_its_own_endpoint(algorithm):
    gh = make({("GET", "repos/me/app/hash-algorithm"): {"hash_algorithm": algorithm}})
    assert gh.hash_algorithm("me/app") == algorithm
    assert gh._opener.calls == [("GET", "repos/me/app/hash-algorithm", None)]


@pytest.mark.parametrize("answer", [{"hash_algorithm": "md5"}, {}, ["sha1"]])
def test_hash_algorithm_refuses_an_answer_that_names_none(answer):
    with pytest.raises(Refused, match="GitHub named no hash algorithm for me/app"):
        make({("GET", "repos/me/app/hash-algorithm"): answer}).hash_algorithm("me/app")


def test_hash_algorithm_404_refuses():
    with pytest.raises(Refused, match="404"):
        make({("GET", "repos/me/app/hash-algorithm"): 404}).hash_algorithm("me/app")


def test_repo_other_errors_refuse():
    with pytest.raises(Refused, match="500"):
        make({("GET", "repos/me/app"): 500}).repo("me/app")


ADMIN_CASES = [
    (
        lambda g: g.create_user_repo("app", "An app"),
        [
            (
                "POST",
                "user/repos",
                {"name": "app", "description": "An app", "has_issues": True, "auto_init": False, "private": False},
            )
        ],
    ),
    (
        lambda g: g.create_user_repo("app", "An app", hash_algorithm="sha256"),
        [
            (
                "POST",
                "user/repos",
                {
                    "name": "app",
                    "description": "An app",
                    "has_issues": True,
                    "auto_init": False,
                    "private": False,
                    "hash_algorithm": "sha256",
                },
            )
        ],
    ),
    (lambda g: g.edit_repo("me/app", description="d"), [("PATCH", "repos/me/app", {"description": "d"})]),
    (lambda g: g.edit_repo("me/app", has_issues=True), [("PATCH", "repos/me/app", {"has_issues": True})]),
    (
        lambda g: g.edit_repo("me/app", description="", has_issues=False),
        [("PATCH", "repos/me/app", {"description": "", "has_issues": False})],
    ),
    (lambda g: g.set_topics("me/app", ("a", "b")), [("PUT", "repos/me/app/topics", {"names": ["a", "b"]})]),
    (
        lambda g: g.enable_dependency_graph("me/app"),
        [("PATCH", "repos/me/app", {"security_and_analysis": {"dependency_graph": {"status": "enabled"}}})],
    ),
    (lambda g: g.update_ruleset("me/app", 42, RULESET), [("PUT", "repos/me/app/rulesets/42", RULESET)]),
    (lambda g: g.update_policy("me/app", 42, POLICY), [("PUT", "repos/me/app/actions/policies/42", POLICY)]),
]


@pytest.mark.parametrize(("act", "expected"), ADMIN_CASES)
def test_admin_write_endpoints(act, expected):
    gh = make()
    act(gh)
    assert gh._opener.calls == expected


def test_topics_are_the_names():
    gh = make({("GET", "repos/me/app/topics"): {"names": ["a", "b"]}})
    assert gh.topics("me/app") == ["a", "b"]
    assert gh._opener.calls == [("GET", "repos/me/app/topics", None)]


SBOM = ("GET", "repos/me/app/dependency-graph/sbom")


@pytest.mark.parametrize(("status", "on"), [("enabled", True), ("disabled", False)])
def test_dependency_graph_status_comes_from_security_and_analysis(status, on):
    live = {"security_and_analysis": {"dependency_graph": {"status": status}}}
    gh = make({("GET", "repos/me/app"): live})
    assert gh.dependency_graph_on("me/app") is on
    assert gh._opener.calls == [("GET", "repos/me/app", None)]  # no SBOM read
    gh = make()
    assert gh.dependency_graph_on("me/app", live) is on
    assert gh._opener.calls == []  # the repository object the caller already holds


@pytest.mark.parametrize(
    ("reply", "on"),
    [(b'{"sbom": {}}', True), (404, None), ((403, "Resource not accessible by integration", {}), None)],
)
def test_dependency_graph_without_a_status_reads_the_sbom(reply, on):
    gh = make({SBOM: reply})
    assert gh.dependency_graph_on("me/app", {"security_and_analysis": {"advanced_security": {}}}) is on
    assert gh._opener.calls == [(*SBOM, None)]


def test_dependency_graph_rate_limit_still_refuses():
    gh = make({SBOM: (403, "API rate limit exceeded", {})})
    with pytest.raises(RateLimited):
        gh.dependency_graph_on("me/app", {})


def test_rulesets_lists_the_repositorys_own_page_by_page():
    first = [{"id": n, "name": f"r{n}", "target": "branch"} for n in range(100)]
    gh = make({
        ("GET", "repos/me/app/rulesets?includes_parents=false&per_page=100&page=1"): first,
        ("GET", "repos/me/app/rulesets?includes_parents=false&per_page=100&page=2"): [{"id": 100}],
    })  # fmt: skip
    assert [r["id"] for r in gh.rulesets("me/app")] == list(range(101))
    assert len(gh._opener.calls) == 2


def test_ruleset_reads_one_in_full():
    gh = make({("GET", "repos/me/app/rulesets/42"): {"id": 42, **RULESET}})
    assert gh.ruleset("me/app", 42)["rules"] == RULESET["rules"]


def test_create_ruleset_posts_and_returns_the_id():
    gh = make({("POST", "repos/me/app/rulesets"): {"id": 7}})
    assert gh.create_ruleset("me/app", RULESET) == 7
    assert gh._opener.calls == [("POST", "repos/me/app/rulesets", RULESET)]


def test_policies_lists_the_repositorys_own_page_by_page():
    base = "repos/me/app/actions/policies?has_parents=false&per_page=100"
    first = [{"id": n, "name": f"p{n}"} for n in range(100)]
    gh = make({
        ("GET", f"{base}&page=1"): {"total_count": 101, "policies": first},
        ("GET", f"{base}&page=2"): {"total_count": 101, "policies": [{"id": 100}, "not a policy"]},
    })  # fmt: skip
    assert [p["id"] for p in gh.policies("me/app")] == list(range(101))
    assert len(gh._opener.calls) == 2


def test_policy_reads_one_in_full():
    gh = make({("GET", "repos/me/app/actions/policies/42"): {"id": 42, **POLICY}})
    assert gh.policy("me/app", 42)["rules"] == POLICY["rules"]


def test_create_policy_posts_and_returns_the_id():
    gh = make({("POST", "repos/me/app/actions/policies"): {"id": 7}})
    assert gh.create_policy("me/app", POLICY) == 7
    assert gh._opener.calls == [("POST", "repos/me/app/actions/policies", POLICY)]


def test_branch_rule_rulesets_keeps_the_required_checks():
    checks = {"type": "required_status_checks", "ruleset_id": 9, "ruleset_source_type": "Repository"}
    gh = make({("GET", "repos/me/app/rules/branches/main"): [{"type": "deletion", "ruleset_id": 9}, checks]})
    assert gh.branch_rule_rulesets("me/app", "main") == [checks]
    assert make({("GET", "repos/me/app/rules/branches/main"): 404}).branch_rule_rulesets("me/app", "main") == []


def test_admin_errors_name_the_status_without_the_token():
    gh = GitHub("ghu_secret")
    gh._opener = FakeOpener({("PUT", "repos/me/app/topics"): (403, "nope ghu_secret", {})})
    with pytest.raises(GitHubError) as e:
        gh.set_topics("me/app", ["a"])
    assert e.value.status == 403 and "ghu_secret" not in str(e.value)
