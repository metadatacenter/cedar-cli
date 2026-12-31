"""GitHub's rules for `main`: whether they refuse a release's push, and which rulesets are missing.

`git push --dry-run` sends no ref update, so GitHub never evaluates its rules against one. The rules
in force on a branch have to be read from the REST API instead. They come from rulesets and from classic
branch protection, which GitHub answers separately. GitHub returns a ruleset's bypass actors only to an
account that can edit the ruleset, so an answer can be hidden. A hidden answer and a failed request are
reported as unknown, never as an absence of rules.
"""

from __future__ import annotations

from dataclasses import dataclass
import time
from typing import Callable

from org.metadatacenter.github_ci import GithubCIProbeError, _gh_api_json
from org.metadatacenter.npm_release_support.definitions import PACKAGES


ORGANIZATION = "metadatacenter"

# The ID of the GitHub App a release pushes as. While it is unset, a release pushes with the
# operator's own credentials, and GitHub is asked whether the signed-in account may bypass a rule.
RELEASE_APP_ID: int | None = None

# `cedarcli release npm` merges a pull request into main in these repositories.
PULL_REQUEST_REPOSITORIES = frozenset(package.repository for package in PACKAGES.values())

# A release advances an existing main by a fast-forward, which none of these rules refuse.
PERMITTING_RULES = frozenset({"creation", "deletion", "non_fast_forward", "copilot_code_review"})

# A release pushes an unsigned merge commit that no pull request, status check or deployment has
# seen, so each of these rules refuses it. The effect of any other rule depends on the content of
# the commit, or on a rule type this list does not know, and is reported as unknown.
REFUSING_RULES = frozenset({
    "update", "pull_request", "merge_queue", "required_deployments", "required_linear_history",
    "required_signatures", "required_status_checks", "workflows",
})

# The same division for classic branch protection, by the keys of GitHub's answer. The permitting ones
# include the keys that only describe the answer. `required_conversation_resolution` is in neither set,
# because GitHub documents its effect on a merge and not on a push.
PERMITTING_SETTINGS = frozenset({
    "allow_deletions", "allow_force_pushes", "allow_fork_syncing", "block_creations", "enforce_admins",
    "enabled", "name", "protection_url", "url",
})
REFUSING_SETTINGS = frozenset({
    "lock_branch", "required_linear_history", "required_pull_request_reviews", "required_signatures",
    "required_status_checks", "restrictions",
})

# A `pull_request` bypass admits a merged pull request and refuses a direct push.
PUSH_BYPASS_MODES = frozenset({"always", "exempt"})

# Every answer GitHub documents for `current_user_can_bypass`. Another one decides nothing.
CALLER_BYPASS_ANSWERS = PUSH_BYPASS_MODES | {"never", "pull_requests_only"}

RESTRICTION = "restricts pushes to the release app"
PULL_REQUEST = "requires a pull request"
FORCE_PUSH = "blocks force pushes"

NO_RULESET = "no ruleset has the rules"


class GithubRulesError(RuntimeError):
    """The rules could not be read, so nothing is known about them."""


@dataclass(frozen=True)
class Ruleset:
    """One ruleset in force on main."""

    identifier: int
    name: str
    rules: tuple[dict, ...]
    # None when GitHub withheld the list. An empty list is an answer: nobody bypasses the ruleset.
    bypass_actors: tuple[dict, ...] | None
    # GitHub's answer for the account that asked, or None when it gave none.
    caller_bypass: str | None

    @property
    def rule_types(self) -> frozenset[str]:
        return frozenset(rule["type"] for rule in self.rules)


@dataclass(frozen=True)
class BranchProtection:
    """The classic branch protection in force on main."""

    settings: dict
    # The account that asked, and whether it administers the repository. None when GitHub did not say.
    caller: str | None
    caller_administers: bool | None


@dataclass(frozen=True)
class PushObstacle:
    """A ruleset or a classic branch protection that refuses the release's push to main, or may refuse it."""

    name: str
    # Where GitHub shows it, below the repository's own address.
    page: str
    refuses: bool
    detail: str


@dataclass(frozen=True)
class RulesetGap:
    """A ruleset `main` should have, which is missing or could not be judged."""

    ruleset: str
    missing: bool
    detail: str


def _fetcher(runner, environment, sleeper, delays):
    """A reader of GitHub API routes that raises GithubRulesError when GitHub does not answer."""
    def fetch(route):
        try:
            return _gh_api_json(
                route, runner=runner, environment=environment, sleeper=sleeper, delays=delays)
        except GithubCIProbeError as error:
            detail = str(error).removeprefix(f"{route}: ")
            if "rate limit" in detail.lower():
                # GitHub's own sentence carries the caller's address and account.
                detail = "GitHub's API rate limit is reached; a signed-in account has a higher one"
            raise GithubRulesError(detail) from error
    return fetch


def read_main_rulesets(
    repository: str,
    *,
    runner=None,
    environment=None,
    sleeper: Callable[[float], None] = time.sleep,
    delays: tuple[float, ...] = (1, 2, 4),
) -> list[Ruleset]:
    """The rulesets in force on a repository's main, or GithubRulesError when GitHub does not say."""
    base = f"repos/{ORGANIZATION}/{repository}"
    fetch = _fetcher(runner, environment, sleeper, delays)

    in_force: dict[int, list[dict]] = {}
    for page in range(1, 101):
        batch = fetch(f"{base}/rules/branches/main?per_page=100&page={page}")
        if not isinstance(batch, list):
            raise GithubRulesError("GitHub's rules for main are not a list")
        for rule in batch:
            if (not isinstance(rule, dict) or not isinstance(rule.get("type"), str)
                    or type(rule.get("ruleset_id")) is not int):
                raise GithubRulesError("a rule for main has no type or ruleset")
            in_force.setdefault(rule["ruleset_id"], []).append(rule)
        if len(batch) < 100:
            break
    else:
        raise GithubRulesError("GitHub's rules for main do not end")

    rulesets = []
    for identifier, rules in in_force.items():
        detail = fetch(f"{base}/rulesets/{identifier}")
        if not isinstance(detail, dict) or detail.get("id") != identifier:
            raise GithubRulesError(f"GitHub did not return ruleset {identifier}")
        actors = detail.get("bypass_actors")
        if actors is not None and not (
                isinstance(actors, list) and all(isinstance(actor, dict) for actor in actors)):
            raise GithubRulesError(f"ruleset {identifier} has unreadable bypass actors")
        bypass = detail.get("current_user_can_bypass")
        rulesets.append(Ruleset(
            identifier, str(detail.get("name") or identifier), tuple(rules),
            None if actors is None else tuple(actors),
            bypass if bypass in CALLER_BYPASS_ANSWERS else None))
    return rulesets


def read_main_protection(
    repository: str,
    *,
    runner=None,
    environment=None,
    sleeper: Callable[[float], None] = time.sleep,
    delays: tuple[float, ...] = (1, 2, 4),
) -> BranchProtection | None:
    """Main's classic branch protection, None when it has none, or GithubRulesError when GitHub does not say.

    The branch says whether it has classic protection to any account that can read the repository, and
    `protection.enabled` stays false for a branch that only rulesets cover. The settings need more access.
    """
    base = f"repos/{ORGANIZATION}/{repository}"
    fetch = _fetcher(runner, environment, sleeper, delays)

    branch = fetch(f"{base}/branches/main")
    protection = branch.get("protection") if isinstance(branch, dict) else None
    enabled = protection.get("enabled") if isinstance(protection, dict) else None
    if type(enabled) is not bool:
        raise GithubRulesError("GitHub does not say whether main has classic branch protection")
    if not enabled:
        return None
    try:
        settings = fetch(f"{base}/branches/main/protection")
    except GithubRulesError as error:
        raise GithubRulesError(
            f"main has classic branch protection, and GitHub did not return its settings: {error}") from error
    if not isinstance(settings, dict):
        raise GithubRulesError("the settings of main's classic branch protection are unreadable")
    account = fetch("user")
    details = fetch(base)
    permissions = details.get("permissions") if isinstance(details, dict) else None
    administers = permissions.get("admin") if isinstance(permissions, dict) else None
    login = account.get("login") if isinstance(account, dict) else None
    return BranchProtection(
        settings, login if isinstance(login, str) else None,
        administers if type(administers) is bool else None)


def push_obstacles(
    rulesets: list[Ruleset], app_id: int | None = None, *, caller_pushes: bool = True,
) -> list[PushObstacle]:
    """The rulesets that refuse a release's push to main, or may refuse it.

    A ruleset the release's identity bypasses is no obstacle, because a bypass skips every rule in it.
    With no app, that identity is the account signed in to `gh` only when git pushes as that account,
    which `caller_pushes` says.
    """
    obstacles = []
    for ruleset in rulesets:
        binding = ruleset.rule_types - PERMITTING_RULES
        if not binding:
            continue
        bypasses, why = _release_bypasses(ruleset, app_id, caller_pushes)
        if bypasses:
            continue
        rules = ", ".join(sorted(binding))
        refuses = bypasses is False and bool(binding & REFUSING_RULES)
        if bypasses is False and not refuses:
            why = f"{why}, and whether these rules refuse the release's commit is unknown until it is pushed"
        obstacles.append(PushObstacle(
            ruleset.name, f"rules/{ruleset.identifier}", refuses, f'ruleset "{ruleset.name}" ({rules}): {why}'))
    return obstacles


def protection_obstacles(
    protection: BranchProtection | None, app_id: int | None = None, *, caller_pushes: bool = True,
) -> list[PushObstacle]:
    """The classic branch protection that refuses a release's push to main, or may refuse it.

    Each setting exempts its own list of accounts, so each is judged alone, and one that admits the
    release's identity is no obstacle. GitHub's answer has no key for required deployments.
    """
    if protection is None:
        return []
    refused: dict[str, str] = {}
    unknown: dict[str, str] = {}
    for name, value in sorted(protection.settings.items()):
        if name in PERMITTING_SETTINGS or not _in_force(name, value):
            continue
        admits, why = _setting_admits(protection, name, app_id, caller_pushes)
        if not admits:
            (refused if admits is False else unknown)[name] = why
    judged = refused or unknown
    if not judged:
        return []
    return [PushObstacle(
        "classic branch protection", "settings/branches", bool(refused),
        f"classic branch protection ({', '.join(judged)}): {'; '.join(dict.fromkeys(judged.values()))}")]


def _in_force(name: str, value) -> bool:
    """Whether a setting is on. GitHub leaves some out when they are off and returns others disabled."""
    if not isinstance(value, dict):
        return bool(value)
    if name == "required_status_checks":
        return bool(value.get("contexts") or value.get("checks"))
    return value.get("enabled") is not False


def _setting_admits(
    protection: BranchProtection, name: str, app_id: int | None, caller_pushes: bool,
) -> tuple[bool | None, str]:
    """Whether one setting lets the release's identity push its commit, or None when that is unknown."""
    if app_id is None and not caller_pushes:
        return None, "git may push as another account than the one signed in to gh"
    administers = protection.caller_administers if app_id is None else False
    enforced = protection.settings.get("enforce_admins")
    if not (isinstance(enforced, dict) and enforced.get("enabled") is False):
        exempt = False
    elif administers is None:
        return None, "GitHub does not say whether the signed-in account administers the repository"
    else:
        exempt = administers
    if exempt:
        if name == "lock_branch":
            return None, "GitHub does not document whether an administrator can push to a locked branch"
        return True, ""
    actor = "the signed-in account" if app_id is None else f"the release app {app_id}"
    setting = protection.settings[name]
    if name in ("restrictions", "required_pull_request_reviews"):
        actors = setting if name == "restrictions" else setting.get("bypass_pull_request_allowances")
        listed = _lists_release(actors, protection.caller, app_id)
        if listed:
            return True, ""
        if listed is None:
            return None, f"a team it lists may include {actor}"
        if name == "restrictions" and administers is not False:
            return None, "GitHub's documentation is unclear on whether its list of accounts binds an administrator"
    if name in REFUSING_SETTINGS:
        return False, f"{actor} is not exempt from it"
    return None, "whether it refuses the release's commit is unknown until it is pushed"


def _lists_release(actors, caller: str | None, app_id: int | None) -> bool | None:
    """Whether a setting's users, teams and apps include the release's identity. None when a team may."""
    if not isinstance(actors, dict):
        return False
    if app_id is not None:
        return any(app.get("id") == app_id for app in actors.get("apps") or [])
    if caller is not None and any(
            str(user.get("login")).lower() == caller.lower() for user in actors.get("users") or []):
        return True
    return None if actors.get("teams") else False


def _release_bypasses(
    ruleset: Ruleset, app_id: int | None, caller_pushes: bool,
) -> tuple[bool | None, str]:
    """Whether the release's identity bypasses the ruleset, or None when that is unknown."""
    if app_id is None:
        if not caller_pushes:
            return None, "git may push as another account than the one signed in to gh"
        if ruleset.caller_bypass is None:
            return None, "GitHub does not say whether the signed-in account bypasses it"
        return (ruleset.caller_bypass in PUSH_BYPASS_MODES,
                "the signed-in account does not bypass it for a push")
    if ruleset.bypass_actors is None:
        return None, "GitHub hides its bypass actors from an account that cannot edit it"
    return (any(_is_release_app(actor, app_id) for actor in ruleset.bypass_actors),
            f"the release app {app_id} does not bypass it for a push")


def _is_release_app(actor: dict, app_id: int) -> bool:
    return (actor.get("actor_type") == "Integration" and actor.get("actor_id") == app_id
            and actor.get("bypass_mode", "always") in PUSH_BYPASS_MODES)


def ruleset_gaps(
    repository: str, rulesets: list[Ruleset], app_id: int | None = None,
) -> list[RulesetGap]:
    """The rulesets main should have that it lacks, or whose bypass actors could not be judged.

    One ruleset restricts creation, updates and deletion to the release app. A repository whose npm
    release merges a pull request has one that requires a pull request with no approvals instead,
    because the restriction would refuse that merge. The other ruleset blocks force pushes and has
    no bypass actors, because a bypass skips every rule in its ruleset.
    """
    if repository in PULL_REQUEST_REPOSITORIES:
        first = _gap(PULL_REQUEST, rulesets, _requires_unapproved_pull_request, _nobody_bypasses)
    else:
        first = _gap(
            RESTRICTION, rulesets,
            lambda ruleset: {"creation", "update", "deletion"} <= ruleset.rule_types,
            lambda actors: _only_release_app_bypasses(actors, app_id))
    second = _gap(
        FORCE_PUSH, rulesets, lambda ruleset: "non_fast_forward" in ruleset.rule_types, _nobody_bypasses)
    return [gap for gap in (first, second) if gap is not None]


def _gap(requirement, rulesets, has_rules, judge_actors) -> RulesetGap | None:
    """None when one ruleset meets the requirement. An unknown outranks a ruleset that fails it."""
    failed = []
    unknown = []
    for ruleset in rulesets:
        applies = has_rules(ruleset)
        if applies is False:
            continue
        if applies is None:
            unknown.append(f'GitHub does not say what "{ruleset.name}" requires')
            continue
        if ruleset.bypass_actors is None:
            unknown.append(f'GitHub hides the bypass actors of "{ruleset.name}"')
            continue
        met, why = judge_actors(ruleset.bypass_actors)
        if met:
            return None
        (failed if met is False else unknown).append(f'"{ruleset.name}" {why}')
    return RulesetGap(requirement, not unknown, "; ".join(unknown or failed or [NO_RULESET]))


def _requires_unapproved_pull_request(ruleset: Ruleset) -> bool | None:
    """Whether the ruleset requires a pull request that the npm release can merge unattended."""
    required = [rule.get("parameters") for rule in ruleset.rules if rule["type"] == "pull_request"]
    if not required:
        return False
    if not all(isinstance(parameters, dict) and "required_approving_review_count" in parameters
               for parameters in required):
        return None
    return all(
        parameters["required_approving_review_count"] == 0
        and not parameters.get("require_code_owner_review")
        and not parameters.get("require_last_push_approval")
        and not parameters.get("required_reviewers")
        and "merge" in (parameters.get("allowed_merge_methods") or ["merge"])
        for parameters in required)


def _nobody_bypasses(actors: tuple[dict, ...]) -> tuple[bool, str]:
    return not actors, "has bypass actors and should have none"


def _only_release_app_bypasses(
    actors: tuple[dict, ...], app_id: int | None,
) -> tuple[bool | None, str]:
    if len(actors) != 1 or actors[0].get("actor_type") != "Integration":
        return False, "does not have one GitHub App as its only bypass actor"
    if app_id is None:
        return None, "admits a GitHub App, and the release app's ID is not recorded in cedar-cli"
    return _is_release_app(actors[0], app_id), f"does not let the release app {app_id} push"
