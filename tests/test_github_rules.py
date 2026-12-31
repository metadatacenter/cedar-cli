"""What GitHub's rules for main say about a release's push, and which rulesets are missing.

Every answer is a stand-in for `gh api`, in the shapes GitHub documents and returns.
"""
import io
import json
import os
from pathlib import Path
import re
import subprocess
from unittest.mock import patch

import pytest
from rich.console import Console

from org.metadatacenter import github_rules
from org.metadatacenter.github_rules import (
    FORCE_PUSH, PULL_REQUEST, RESTRICTION, GithubRulesError, protection_obstacles, push_obstacles,
    read_main_protection, read_main_rulesets, ruleset_gaps,
)
from org.metadatacenter.release_support.lifecycle import RELEASE_STAGES
from org.metadatacenter.release_support.planning import ReleasePlanner
from org.metadatacenter.release_support.preflight import ReleasePreflight
from org.metadatacenter.train_support import output, release_intent, reporting
from org.metadatacenter.train_support.survey import BranchDivergence, MainRulesets, main_ruleset_survey

APP = 4242
RATE_LIMITED = "gh: API rate limit exceeded for 192.0.2.1. (HTTP 403)"
HIDDEN = object()


def app(actor_id=APP, mode="always"):
    return {"actor_id": actor_id, "actor_type": "Integration", "bypass_mode": mode}


ADMINISTRATORS = {"actor_id": 5, "actor_type": "RepositoryRole", "bypass_mode": "always"}
RESTRICTING = ("creation", "update", "deletion")


# What `gh auth setup-git` writes, so git and gh use one account.
SHARED_ACCOUNT = {"remote": "https://github.com/metadatacenter/cedar-a.git",
                  "config": "credential.https://github.com.helper !/opt/homebrew/bin/gh auth git-credential"}


class GitHub:
    """Answers `gh api` for one repository whose main the given rulesets and classic protection cover."""

    def __init__(self, *rulesets, failures=None, protection=None, admin=True):
        self.protection = protection
        self.admin = admin
        self.rulesets = {number: ruleset for number, ruleset in enumerate(rulesets, start=11)}
        self.failures = failures or {}
        self.routes = []

    def __call__(self, command, **_kwargs):
        if command[0] == "git":
            answer = SHARED_ACCOUNT.get(command[3])
            return subprocess.CompletedProcess(command, 0 if answer else 1, answer or "", "")
        assert command[:2] == ["gh", "api"] and len(command) == 3, command
        route = command[2]
        self.routes.append(route)
        for part, stderr in self.failures.items():
            if part in route:
                return subprocess.CompletedProcess(command, 1, "", stderr)
        if match := re.search(r"/rulesets/(\d+)$", route):
            body = self.detail(int(match[1]))
        elif route == "user":
            body = {"login": "Operator"}
        elif re.fullmatch(r"repos/metadatacenter/[\w-]+", route):
            body = {"permissions": {"admin": self.admin}} if self.admin is not None else {}
        elif route.endswith("/branches/main/protection"):
            body = self.protection
        elif re.fullmatch(r"repos/metadatacenter/[\w-]+/branches/main", route):
            # GitHub reports a branch that only rulesets cover as protected, with this flag false.
            body = {"name": "main", "protected": bool(self.protection or self.rulesets),
                    "protection": {"enabled": self.protection is not None}}
        else:
            page = int(re.fullmatch(
                r"repos/metadatacenter/[\w-]+/rules/branches/main\?per_page=100&page=(\d+)", route)[1])
            body = self.rules()[(page - 1) * 100:page * 100]
        return subprocess.CompletedProcess(command, 0, json.dumps(body), "")

    def rules(self):
        return [{"type": rule, "ruleset_source_type": "Repository", "ruleset_id": number,
                 **({"parameters": ruleset["parameters"]} if "parameters" in ruleset else {})}
                for number, ruleset in self.rulesets.items() for rule in ruleset["rules"]]

    def detail(self, number):
        ruleset = self.rulesets[number]
        body = {"id": number, "name": ruleset["name"], "enforcement": "active"}
        if ruleset.get("actors", ()) is not HIDDEN:
            body["bypass_actors"] = list(ruleset.get("actors", ()))
        if "caller" in ruleset:
            body["current_user_can_bypass"] = ruleset["caller"]
        return body


def ruleset(*rules, name="Main", **answer):
    return {"name": name, "rules": rules, **answer}


def read(*rulesets, **kwargs):
    return read_main_rulesets("cedar-a", runner=GitHub(*rulesets, **kwargs), delays=())


# Reading


def test_a_branch_without_rules_reads_as_no_rulesets_and_asks_once():
    github = GitHub()

    assert read_main_rulesets("cedar-a", runner=github, delays=()) == []
    assert github.routes == ["repos/metadatacenter/cedar-a/rules/branches/main?per_page=100&page=1"]


@pytest.mark.parametrize("part", ["rules/branches", "rulesets/"])
@pytest.mark.parametrize("answer, said", [
    (RATE_LIMITED, "GitHub's API rate limit is reached"),
    ("gh: You have exceeded a secondary rate limit. (HTTP 403)", "GitHub's API rate limit is reached"),
    ("gh: Not Found (HTTP 404)", "gh: Not Found (HTTP 404)"),
    ("gh: Bad credentials (HTTP 401)", "gh: Bad credentials (HTTP 401)"),
])
def test_a_failed_request_is_never_an_absence_of_rules(part, answer, said):
    with pytest.raises(GithubRulesError) as raised:
        read(ruleset("update"), failures={part: answer})

    assert str(raised.value).startswith(said) and "192.0.2.1" not in str(raised.value)


def test_a_transient_failure_is_retried():
    github = GitHub(ruleset("update"))
    attempts = iter([subprocess.CompletedProcess([], 1, "", "gh: HTTP 502")])
    slept = []

    [found] = read_main_rulesets(
        "cedar-a", runner=lambda command, **kwargs: next(attempts, None) or github(command, **kwargs),
        sleeper=slept.append, delays=(3,))

    assert found.rule_types == {"update"} and slept == [3]


def test_a_missing_github_cli_is_unknown():
    def absent(*_args, **_kwargs):
        raise FileNotFoundError("gh")

    with pytest.raises(GithubRulesError, match="gh"):
        read_main_rulesets("cedar-a", runner=absent, delays=())


@pytest.mark.parametrize("body", [
    "{}", "null", "not json", '[{"type": "update"}]', '[{"ruleset_id": 11}]', '["update"]'])
def test_an_answer_in_another_shape_is_unknown(body):
    with pytest.raises(GithubRulesError):
        read_main_rulesets(
            "cedar-a", runner=lambda command, **_kwargs: subprocess.CompletedProcess(command, 0, body, ""),
            delays=())


def test_rules_past_the_first_page_are_read():
    found = read(ruleset(*["deletion"] * 100, name="Long"), ruleset("update", name="Second"))

    assert [each.name for each in found] == ["Long", "Second"]


# The release's push


def obstacles(*rulesets, app_id=None):
    return [(each.refuses, each.name) for each in push_obstacles(read(*rulesets), app_id)]


@pytest.mark.parametrize("rule", ["creation", "deletion", "non_fast_forward", "copilot_code_review"])
def test_a_rule_a_fast_forward_satisfies_is_no_obstacle(rule):
    assert obstacles(ruleset(rule, caller="never")) == []


# Written out rather than read from the code, so a rule cannot leave the refusing set unnoticed.
@pytest.mark.parametrize("rule", [
    "update", "pull_request", "merge_queue", "required_deployments", "required_linear_history",
    "required_signatures", "required_status_checks", "workflows"])
def test_a_rule_the_release_cannot_satisfy_refuses_it(rule):
    assert obstacles(ruleset(rule, caller="never")) == [(True, "Main")]


@pytest.mark.parametrize("rule", ["commit_message_pattern", "max_file_size", "a_rule_added_later"])
def test_a_rule_that_depends_on_the_commit_is_unknown(rule):
    assert obstacles(ruleset(rule, caller="never")) == [(False, "Main")]
    assert obstacles(ruleset(rule, caller="always")) == []


@pytest.mark.parametrize("caller, expected", [
    ("always", []), ("exempt", []), ("never", [(True, "Main")]), ("pull_requests_only", [(True, "Main")])])
def test_the_operators_own_bypass_decides_while_no_app_is_recorded(caller, expected):
    assert obstacles(ruleset("update", caller=caller, actors=HIDDEN)) == expected


def test_a_bypass_github_does_not_state_is_unknown():
    assert obstacles(ruleset("update", actors=HIDDEN)) == [(False, "Main")]
    assert obstacles(ruleset("update", caller="an_answer_added_later")) == [(False, "Main")]
    assert obstacles(ruleset("update", caller="always", actors=HIDDEN), app_id=APP) == [(False, "Main")]


@pytest.mark.parametrize("actors, expected", [
    ([app()], []),
    ([app(mode="exempt")], []),
    ([ADMINISTRATORS, app()], []),
    ([app(mode="pull_request")], [(True, "Main")]),
    ([app(actor_id=7)], [(True, "Main")]),
    ([{**app(), "actor_type": "Team"}], [(True, "Main")]),
    ([ADMINISTRATORS], [(True, "Main")]),
    ([], [(True, "Main")]),
])
def test_only_the_release_apps_bypass_counts_once_it_is_recorded(actors, expected):
    # The operator can bypass each of these, which says nothing about the app that pushes.
    assert obstacles(ruleset("update", actors=actors, caller="always"), app_id=APP) == expected


@pytest.mark.parametrize("caller", ["always", "never"])
def test_the_operators_bypass_decides_nothing_when_git_may_push_as_another_account(caller):
    [obstacle] = push_obstacles(read(ruleset("update", caller=caller)), caller_pushes=False)

    assert not obstacle.refuses and "another account" in obstacle.detail
    # The app's bypass does not depend on who asks.
    assert push_obstacles(read(ruleset("update", actors=[app()])), APP, caller_pushes=False) == []


def test_every_ruleset_has_to_admit_the_push():
    assert obstacles(ruleset("update", name="First", caller="always"),
                     ruleset("pull_request", name="Second", caller="never")) == [(True, "Second")]


# Classic branch protection


ON, OFF = {"enabled": True}, {"enabled": False}
CHECKS = {"strict": True, "contexts": ["build"], "checks": [{"context": "build", "app_id": None}]}
NOBODY = {"users": [], "teams": [], "apps": []}


def protection(enforced=True, **settings):
    """GitHub's answer for a protected branch, which returns the settings that are off as disabled."""
    return {"url": "https://api.github.com/", "enforce_admins": {"url": "", "enabled": enforced},
            "required_signatures": {"url": "", "enabled": False}, "required_linear_history": OFF,
            "allow_force_pushes": OFF, "allow_deletions": OFF, "block_creations": OFF,
            "required_conversation_resolution": OFF, "lock_branch": OFF, "allow_fork_syncing": OFF, **settings}


def read_protection(settings, **kwargs):
    return read_main_protection("cedar-a", runner=GitHub(protection=settings, **kwargs), delays=())


def classic(settings, app_id=None, caller_pushes=True, **kwargs):
    return [(each.refuses, each.detail) for each in protection_obstacles(
        read_protection(settings, **kwargs), app_id, caller_pushes=caller_pushes)]


def verdicts(settings, **kwargs):
    return [refuses for refuses, _detail in classic(settings, **kwargs)]


def test_a_branch_that_only_rulesets_cover_has_no_classic_protection():
    github = GitHub(ruleset("update"))

    assert read_main_protection("cedar-a", runner=github, delays=()) is None
    assert protection_obstacles(None) == []
    assert github.routes == ["repos/metadatacenter/cedar-a/branches/main"]


@pytest.mark.parametrize("part", ["branches/main", "branches/main/protection", "user"])
def test_protection_github_does_not_show_is_never_an_absence_of_it(part):
    with pytest.raises(GithubRulesError) as raised:
        read_protection(protection(), failures={part: "gh: Not Found (HTTP 404)"})

    assert str(raised.value).endswith("gh: Not Found (HTTP 404)")


@pytest.mark.parametrize("body", ["[]", "{}", '{"protection": {}}', '{"protection": {"enabled": "yes"}}'])
def test_a_branch_answer_in_another_shape_is_unknown(body):
    with pytest.raises(GithubRulesError, match="does not say"):
        read_main_protection("cedar-a", delays=(), runner=lambda command, **_kwargs:
                             subprocess.CompletedProcess(command, 0, body, ""))


@pytest.mark.parametrize("settings", [
    {}, {"allow_force_pushes": ON, "allow_deletions": ON, "block_creations": ON, "allow_fork_syncing": ON},
    # GitHub applies no status-check requirement that names no check.
    {"required_status_checks": {"strict": True, "contexts": [], "checks": []}},
    {"required_pull_request_reviews": None}])
def test_a_setting_a_fast_forward_satisfies_is_no_obstacle(settings):
    assert classic(protection(**settings)) == []


REFUSED = {"required_signatures": ON, "required_linear_history": ON, "lock_branch": ON,
           "required_status_checks": CHECKS, "required_pull_request_reviews": {"required_approving_review_count": 0}}


@pytest.mark.parametrize("name", REFUSED)
@pytest.mark.parametrize("app_id", [None, APP])
def test_a_setting_the_release_cannot_satisfy_refuses_it(name, app_id):
    [(refuses, detail)] = classic(protection(**{name: REFUSED[name]}), app_id=app_id)

    assert refuses and detail.startswith(f"classic branch protection ({name}): ")


@pytest.mark.parametrize("name", ["required_conversation_resolution", "a_setting_added_later"])
def test_a_setting_whose_effect_on_a_push_is_undocumented_is_unknown(name):
    assert verdicts(protection(**{name: ON})) == [False]


@pytest.mark.parametrize("admin, expected", [(True, []), (False, [True]), (None, [False])])
def test_an_administrator_is_exempt_unless_the_protection_includes_administrators(admin, expected):
    settings = {"required_signatures": ON, "restrictions": NOBODY}

    assert verdicts(protection(enforced=False, **settings), admin=admin) == expected
    assert verdicts(protection(**settings), admin=admin) == [True]
    # The app is no administrator, whoever asks.
    assert verdicts(protection(enforced=False, **settings), admin=admin, app_id=APP) == [True]


def test_whether_an_administrator_can_push_to_a_locked_branch_is_unknown():
    assert verdicts(protection(enforced=False, lock_branch=ON)) == [False]


@pytest.mark.parametrize("actors, operator, by_app", [
    ({**NOBODY, "users": [{"login": "operator"}]}, [], [True]),
    ({**NOBODY, "apps": [{"id": APP}]}, [True], []),
    ({**NOBODY, "teams": [{"slug": "release"}]}, [False], [True]),
    (NOBODY, [True], [True]),
])
def test_a_list_of_accounts_admits_only_those_it_names(actors, operator, by_app):
    for settings in ({"restrictions": actors},
                     {"required_pull_request_reviews": {"bypass_pull_request_allowances": actors}}):
        assert verdicts(protection(**settings), admin=False) == operator
        assert verdicts(protection(**settings), app_id=APP) == by_app


def test_a_list_that_leaves_out_an_administrator_is_unknown():
    assert verdicts(protection(restrictions=NOBODY)) == [False]


def test_a_list_exempts_an_account_from_its_own_setting_alone():
    [(refuses, detail)] = classic(
        protection(restrictions={**NOBODY, "apps": [{"id": APP}]}, required_signatures=ON), app_id=APP)

    assert refuses and "(required_signatures)" in detail


def test_the_operators_exemption_decides_nothing_when_git_may_push_as_another_account():
    settings = protection(enforced=False, required_signatures=ON)

    [(refuses, detail)] = classic(settings, caller_pushes=False)
    assert not refuses and "another account" in detail
    assert verdicts(settings, app_id=APP, caller_pushes=False) == [True]


# The preflight


def preflight(runner, *repositories, app_id=None, completed=None, home="/nowhere", **recorded):
    manifest = {
        "releaseVersion": "3.0.16", "nextDevelopmentVersion": "3.0.17-SNAPSHOT",
        "releaseRepositories": list(repositories),
        "sourceRepositories": {repository: "a" * 40 for repository in repositories},
        "remoteIntegration": {"completedTasks": completed or {}}, **recorded,
    }
    environment = {"CEDAR_HOME": str(home), "PATH": os.environ["PATH"], "GIT_CONFIG_NOSYSTEM": "1",
                   "GIT_CONFIG_GLOBAL": str(Path(home) / "gitconfig")}
    checks = ReleasePreflight(manifest, command_runner=runner, environment=environment,
                              ci_delays=(), ci_sleeper=lambda _seconds: None)
    with patch("org.metadatacenter.release_support.preflight.RELEASE_APP_ID", app_id):
        return checks.check_main_rules()


def test_the_preflight_passes_repositories_without_rules():
    assert preflight(GitHub(), "cedar-a", "cedar-b") == []


def test_the_preflight_refuses_a_ruleset_without_the_release_app():
    [finding] = preflight(
        GitHub(ruleset(*RESTRICTING, name="Release only", actors=[app(actor_id=7)])), "cedar-a", app_id=APP)

    assert finding.fatal
    assert "cedar-a would refuse the release's push to main" in finding.message
    assert '"Release only" (update)' in finding.message and str(APP) in finding.message


def test_the_preflight_refuses_classic_branch_protection_beside_rulesets_that_admit_the_push():
    github = GitHub(ruleset(*RESTRICTING, actors=[app()]), protection=protection(required_signatures=ON))

    [finding] = preflight(github, "cedar-a", app_id=APP)

    assert finding.fatal
    assert "cedar-a would refuse the release's push to main: classic branch protection" in finding.message
    assert "https://github.com/metadatacenter/cedar-a/settings/branches" in finding.remedy


def test_the_preflight_stops_when_classic_branch_protection_is_hidden():
    [finding] = preflight(
        GitHub(protection=protection(), failures={"/protection": "gh: Not Found (HTTP 404)"}), "cedar-a")

    assert finding.fatal
    assert "could not be determined: main has classic branch protection" in finding.message


def test_the_preflight_passes_the_rulesets_a_release_expects():
    github = GitHub(ruleset(*RESTRICTING, actors=[app()], caller="never"),
                    ruleset("non_fast_forward", caller="never"))

    assert preflight(github, "cedar-a", app_id=APP) == []


@pytest.mark.parametrize("github", [
    GitHub(failures={"rules/": RATE_LIMITED}), GitHub(ruleset("update", actors=HIDDEN))])
def test_the_preflight_stops_when_the_answer_is_unknown(github):
    [finding] = preflight(github, "cedar-a")

    assert finding.fatal
    assert "could not be determined" in finding.message and "would refuse" not in finding.message


def test_the_preflight_leaves_out_a_repository_already_integrated():
    github = GitHub(ruleset("update", caller="never"))

    findings = preflight(github, "cedar-a", "cedar-b", completed={"cedar-a": {}})

    assert ["cedar-b" in finding.message for finding in findings] == [True]
    assert not any("cedar-a/" in route for route in github.routes)


def with_git(github):
    """Real git beside the stand-in for GitHub."""
    return lambda command, **kwargs: (
        subprocess.run(command, **kwargs) if command[0] == "git" else github(command, **kwargs))


def git(root, *command):
    return subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=T", "-c", "user.email=t@example.org", *command],
        check=True, capture_output=True, text=True).stdout.strip()


HTTPS = "https://github.com/metadatacenter/cedar-a.git"
SSH = "git@github.com:metadatacenter/cedar-a.git"
KEYCHAIN = "[credential]\n\thelper = osxkeychain\n"
GH_ALONE = '[credential "https://github.com"]\n\thelper = !/usr/bin/gh auth git-credential\n'
# What `gh auth setup-git` writes. The empty value drops the helpers above it.
GH = GH_ALONE.replace("\thelper", "\thelper =\n\thelper", 1)
ELSEWHERE = '[credential "https://git.example.org"]\n\thelper = store\n'
GISTS = GH.replace("github.com", "gist.github.com")


@pytest.mark.parametrize("remote, push_url, config, admitted", [
    (HTTPS, None, GH, True),
    (HTTPS, None, KEYCHAIN + GH + ELSEWHERE, True),
    (HTTPS, None, GH_ALONE, True),
    # The keychain answers first, perhaps with another account.
    (HTTPS, None, KEYCHAIN + GH_ALONE, False),
    (HTTPS, None, GH + KEYCHAIN, False),
    (HTTPS, None, KEYCHAIN, False),
    (HTTPS, None, KEYCHAIN + GISTS, False),
    (HTTPS, None, "", False),
    (SSH, None, GH, False),
    # The integration pushes to the remote's fetch address.
    (SSH, HTTPS, GH, False),
    (HTTPS, SSH, GH, True),
])
def test_the_operators_bypass_counts_only_when_git_pushes_as_the_same_account(
        tmp_path, remote, push_url, config, admitted):
    git(tmp_path, "init", "--quiet", "cedar-a")
    git(tmp_path / "cedar-a", "remote", "add", "origin", remote)
    if push_url:
        git(tmp_path / "cedar-a", "remote", "set-url", "--push", "origin", push_url)
    (tmp_path / "gitconfig").write_text(config)

    findings = preflight(with_git(GitHub(ruleset("update", caller="always"))), "cedar-a", home=tmp_path)

    assert (findings == []) is admitted
    assert all("could not be determined" in finding.message for finding in findings)


@pytest.mark.parametrize("github", [
    GitHub(ruleset("update", caller="never")), GitHub(failures={"rules/": RATE_LIMITED})])
def test_a_resumed_release_asks_nothing_of_a_main_it_already_pushed(tmp_path, github):
    for name in ("origin.git", "work/cedar-a"):
        git(tmp_path, "init", "--quiet", "--initial-branch=main", *(["--bare"] if name.endswith(".git") else []), name)
    workspace = tmp_path / "work/cedar-a"
    git(workspace, "commit", "--quiet", "--allow-empty", "-m", "before the release")
    git(workspace, "push", "--quiet", str(tmp_path / "origin.git"), "main")
    git(tmp_path, "clone", "--quiet", str(tmp_path / "origin.git"), "cedar-a")
    recorded = {"localRefs": {"completedTasks": {"release:cedar-a": {
        "repository": "cedar-a", "variant": "release", "workspace": str(tmp_path / "work")}}}}

    def findings():
        return preflight(with_git(github), "cedar-a", home=tmp_path, **recorded)

    assert len(findings()) == 1
    git(workspace, "checkout", "--quiet", "-b", "cedar-release/integrate-main-3.0.16")
    git(workspace, "commit", "--quiet", "--allow-empty", "-m", "the release")
    assert len(findings()) == 1
    git(workspace, "push", "--quiet", str(tmp_path / "origin.git"), "HEAD:main")
    asked = len(github.routes)
    assert findings() == [] and len(github.routes) == asked


def test_every_gate_before_the_push_reads_the_rules():
    assert "check_main_rules" in ReleasePreflight.CHECKS
    # The stages after the push are left out: artifacts and acceptance write nothing to main.
    read_at = {stage.name for stage in RELEASE_STAGES if "check_main_rules" in
               ReleasePreflight.resume_check_names({"phase": sorted(stage.entry_phases)[0]})}
    assert {stage.name for stage in RELEASE_STAGES} - read_at == {"artifacts", "acceptance"}


def test_a_train_dispatched_for_a_release_reads_the_rules(tmp_path):
    asked = []

    class Checker:
        def __init__(self, *_args, **_kwargs):
            pass

        def _run_checks(self, checks):
            asked.extend(checks)
            return []

    config = tmp_path / "cedar-development/ops/build/build-train.json"
    config.parent.mkdir(parents=True)
    config.write_text("{}")
    with patch.object(ReleasePlanner, "_release_repositories", return_value=([], [])), \
            patch.object(ReleasePlanner, "_maven_phases", return_value=[]), \
            patch.object(ReleasePlanner, "_publication_plan", return_value={}):
        release_intent.preflight({"releaseVersion": "3.0.16"}, source={"repositories": {"cedar-a": "a" * 40}},
                                 environment={"CEDAR_HOME": str(tmp_path)}, preflight_factory=Checker)

    assert "check_main_rules" in asked and "check_push_permission" in asked


# The rulesets main should have


def gaps(*rulesets, repository="cedar-a", app_id=APP):
    return [(gap.ruleset, gap.missing) for gap in ruleset_gaps(repository, read(*rulesets), app_id)]


RELEASE_ONLY = ruleset(*RESTRICTING, actors=[app()])
NO_FORCE = ruleset("non_fast_forward")


def test_both_rulesets_leave_no_gap_in_either_order():
    assert gaps(RELEASE_ONLY, NO_FORCE) == gaps(NO_FORCE, RELEASE_ONLY) == []


@pytest.mark.parametrize("rulesets, expected", [
    ([], [(RESTRICTION, True), (FORCE_PUSH, True)]),
    ([RELEASE_ONLY], [(FORCE_PUSH, True)]),
    ([NO_FORCE], [(RESTRICTION, True)]),
    # One ruleset cannot do both jobs, because the app's bypass would skip the force-push rule too.
    ([ruleset(*RESTRICTING, "non_fast_forward", actors=[app()])], [(FORCE_PUSH, True)]),
    ([ruleset("update", "deletion", actors=[app()]), NO_FORCE], [(RESTRICTION, True)]),
    ([ruleset(*RESTRICTING, actors=[app(), ADMINISTRATORS]), NO_FORCE], [(RESTRICTION, True)]),
    ([ruleset(*RESTRICTING, actors=[app(actor_id=7)]), NO_FORCE], [(RESTRICTION, True)]),
    ([ruleset(*RESTRICTING, actors=[app(mode="pull_request")]), NO_FORCE], [(RESTRICTION, True)]),
    ([ruleset(*RESTRICTING, actors=HIDDEN), NO_FORCE], [(RESTRICTION, False)]),
    ([RELEASE_ONLY, ruleset("non_fast_forward", actors=HIDDEN)], [(FORCE_PUSH, False)]),
])
def test_a_missing_ruleset_and_a_hidden_answer_are_told_apart(rulesets, expected):
    assert gaps(*rulesets) == expected


def test_an_unrecorded_app_cannot_be_confirmed():
    assert gaps(RELEASE_ONLY, NO_FORCE, app_id=None) == [(RESTRICTION, False)]


def test_a_repository_released_by_pull_request_needs_that_rule_instead():
    pull_request = ruleset("pull_request", parameters={"required_approving_review_count": 0})
    approved = ruleset("pull_request", parameters={"required_approving_review_count": 1})
    editor = "cedar-embeddable-editor"

    assert gaps(pull_request, NO_FORCE, repository=editor) == []
    assert gaps(approved, NO_FORCE, repository=editor) == [(PULL_REQUEST, True)]
    assert gaps(RELEASE_ONLY, NO_FORCE, repository=editor) == [(PULL_REQUEST, True)]


@pytest.mark.parametrize("parameters, expected", [
    ({"required_approving_review_count": 0, "allowed_merge_methods": ["merge", "squash"],
      "require_code_owner_review": False, "required_reviewers": []}, []),
    ({"required_approving_review_count": 0, "require_code_owner_review": True}, [(PULL_REQUEST, True)]),
    ({"required_approving_review_count": 0, "require_last_push_approval": True}, [(PULL_REQUEST, True)]),
    ({"required_approving_review_count": 0, "required_reviewers": [{}]}, [(PULL_REQUEST, True)]),
    ({"required_approving_review_count": 0, "allowed_merge_methods": ["squash"]}, [(PULL_REQUEST, True)]),
    ({}, [(PULL_REQUEST, False)]),
    (None, [(PULL_REQUEST, False)]),
])
def test_the_pull_request_rule_has_to_let_the_npm_release_merge(parameters, expected):
    rule = ruleset("pull_request", **({} if parameters is None else {"parameters": parameters}))

    assert gaps(rule, NO_FORCE, repository="cedar-embeddable-editor") == expected


# The report


def report(answers, show_all=False):
    stream = io.StringIO()
    with patch("org.metadatacenter.train_support.survey.main_ruleset_survey", return_value=answers), \
            patch.object(output, "console", Console(file=stream, width=200)):
        assert reporting.report_main_rulesets([each.repository for each in answers], show_all) is None
    return stream.getvalue()


def surveyed(repository, *rulesets, error=""):
    return MainRulesets(repository, tuple(ruleset_gaps(repository, read(*rulesets), APP)) if not error else (),
                        error)


def test_repositories_without_either_ruleset_are_named_on_one_line():
    answers = [surveyed("cedar-a"), surveyed("cedar-b"), surveyed("cedar-c", RELEASE_ONLY, NO_FORCE)]

    text = report(answers)
    assert "Neither ruleset for main exists in: cedar-a, cedar-b\n" in text
    assert "cedar-c" not in text and "1 of 3 repositories have both, 2 lack one or both" in text
    assert "cedar-c" in report(answers, show_all=True)


def test_the_report_names_what_is_missing_and_what_is_unknown():
    text = report([surveyed("cedar-a", RELEASE_ONLY, NO_FORCE), surveyed("cedar-b", RELEASE_ONLY),
                   surveyed("cedar-c", error="no answer"), surveyed("cedar-d", error="no answer")])

    assert "cedar-a" not in text and "Neither ruleset" not in text
    assert f"{FORCE_PUSH}: missing" in text
    assert "Could not be determined (no answer): cedar-c, cedar-d\n" in text
    assert "1 of 4 repositories have both, 1 lack one or both, 2 could not be determined" in text


def test_a_ruleset_that_falls_short_is_explained_rather_than_called_absent():
    text = report([surveyed("cedar-a", ruleset("update", "creation", "deletion", actors=[ADMINISTRATORS],
                                               name="Restrict main"))])

    assert '"Restrict main" does not have one GitHub App' in text and "Neither ruleset" not in text


@pytest.mark.parametrize("runner, said", [
    (GitHub(), "Neither ruleset for main exists in: cedar-a"),
    (GitHub(failures={"rules/": RATE_LIMITED}), "Could not be determined (GitHub's API rate limit is reached"),
    (GitHub(ruleset(*RESTRICTING, actors=HIDDEN)), "GitHub hides the bypass actors"),
])
@pytest.mark.parametrize("state, code", [("merged", 0), ("ahead", 1)])
def test_the_rulesets_never_change_what_the_main_check_returns(runner, said, state, code):
    divergence = BranchDivergence("cedar-a", (), "", state)
    stream = io.StringIO()
    with patch("org.metadatacenter.train_support.survey.main_ahead_survey", return_value=[divergence]), \
            patch("org.metadatacenter.train_support.survey.main_ruleset_survey", main_ruleset_survey), \
            patch.object(github_rules, "read_main_rulesets",
                         lambda repository, **_kwargs: read_main_rulesets(
                             repository, runner=runner, delays=())), \
            patch.object(output, "console", Console(file=stream, width=200)):
        assert reporting.report_main_ahead() == code
    assert said in stream.getvalue()
