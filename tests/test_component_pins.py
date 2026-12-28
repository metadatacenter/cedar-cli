import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from org.metadatacenter import component_pins
from org.metadatacenter.component_pins import (
    ComponentPinError,
    _apply,
    _repoint,
    _require_clean,
    _stamp_lock,
    _version_of,
    declared,
    development_version,
    plan,
)

CONFIG = {
    "registry": "https://nexus.example/repository/npm-cedar/",
    "components": [
        {
            "id": "ced",
            "repository": "cedar-embeddable-designer",
            "publishedName": "@org.metadatacenter/cedar-embeddable-designer",
            "sourceManifest": "package.json",
            "sourceLock": "package-lock.json",
            "stagedPackage": "dist-npm/cedar-embeddable-designer",
            "distCommand": ["npm", "run", "dist"],
            "consumers": [{
                "repository": "cedar-template-designer",
                "dependency": "cedar-embeddable-designer",
                "manifest": "package.json",
                "lock": "package-lock.json",
                "restageCommand": ["npm", "run", "prepare:components"],
            }],
        }
    ]
}


class DevelopmentVersionTest(unittest.TestCase):

    def test_the_base_the_component_carries_then_the_commit_date_and_the_head(self):
        self.assertEqual("0.1.0-dev.20260917.cddaa0ce",
                         development_version("0.1.0-dev.20260916.2593d382", "cddaa0ce", "20260917"))

    def test_a_base_version_with_no_suffix_gains_one(self):
        self.assertEqual("2.0.16-dev.20260917.abcd1234",
                         development_version("2.0.16", "abcd1234", "20260917"))

    def test_the_same_head_and_commit_date_always_name_the_same_version(self):
        """Whatever the manifest carries, so a head published once is recognised later."""
        self.assertEqual(development_version("0.1.0-dev.20260916.2593d382", "2593d382", "20260916"),
                         development_version("0.1.0", "2593d382", "20260916"))

    def test_an_all_digit_head_loses_its_leading_zeros_as_npm_publishes_it(self):
        """CEE 0900316 published as 2.0.37-dev.20261119.900316; a hex head keeps its zeros."""
        self.assertEqual("2.0.37-dev.20261119.900316",
                         development_version("2.0.37-dev.20261119.4310b6a", "0900316", "20261119"))
        self.assertEqual("2.0.37-dev.20261119.0a9f316",
                         development_version("2.0.37", "0a9f316", "20261119"))

    def test_a_version_whose_head_lost_its_leading_zeros_can_still_be_advanced(self):
        """0000042 publishes as 42, and the next head advances from the version that carries it."""
        carried = development_version("0.1.0", "0000042", "20261119")
        self.assertEqual("0.1.0-dev.20261119.42", carried)
        self.assertEqual("0.1.0-dev.20261120.abcd1234",
                         development_version(carried, "abcd1234", "20261120"))

    def test_a_version_this_cannot_advance_is_refused(self):
        with self.assertRaises(ComponentPinError):
            development_version("^0.1.0", "abcd1234", "20260917")


class DeclaredDependencyTest(unittest.TestCase):

    def test_the_alias_form_yields_the_version_it_reaches(self):
        value = "npm:@org.metadatacenter/cedar-embeddable-designer@0.1.0-dev.20260916.2593d382"

        self.assertEqual("0.1.0-dev.20260916.2593d382",
                         _version_of(value, "@org.metadatacenter/cedar-embeddable-designer"))

    def test_a_plain_version_is_its_own_answer(self):
        self.assertEqual("2.0.15", _version_of("2.0.15", "cedar-embeddable-editor"))

    def test_an_undeclared_dependency_has_no_version(self):
        self.assertIsNone(_version_of(None, "anything"))


class RepointTest(unittest.TestCase):

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "package.json"

    def test_the_alias_form_is_kept(self):
        self.path.write_text(json.dumps({"dependencies": {
            "cedar-embeddable-designer":
                "npm:@org.metadatacenter/cedar-embeddable-designer@0.1.0-dev.20260916.2593d382"}}))

        _repoint(self.path, "cedar-embeddable-designer",
                 "@org.metadatacenter/cedar-embeddable-designer", "0.1.0-dev.20260917.cddaa0ce")

        written = json.loads(self.path.read_text())["dependencies"]["cedar-embeddable-designer"]
        self.assertEqual(
            "npm:@org.metadatacenter/cedar-embeddable-designer@0.1.0-dev.20260917.cddaa0ce",
            written)

    def test_a_plain_version_stays_plain(self):
        self.path.write_text(json.dumps({"dependencies": {"cedar-embeddable-editor": "2.0.15"}}))

        _repoint(self.path, "cedar-embeddable-editor", "cedar-embeddable-editor", "2.0.16")

        self.assertEqual("2.0.16",
                         json.loads(self.path.read_text())["dependencies"]["cedar-embeddable-editor"])

    def test_a_development_dependency_is_found_too(self):
        self.path.write_text(json.dumps({"devDependencies": {"@org.metadatacenter/x": "1.0.0"}}))

        _repoint(self.path, "@org.metadatacenter/x", "@org.metadatacenter/x", "1.0.1")

        self.assertEqual("1.0.1",
                         json.loads(self.path.read_text())["devDependencies"]["@org.metadatacenter/x"])

    def test_text_outside_ascii_is_kept_as_npm_writes_it(self):
        self.path.write_text('{"author": "Zoë", "dependencies": {"x": "1.0.0"}}', encoding="utf-8")

        _repoint(self.path, "x", "x", "1.0.1")

        self.assertIn('"author": "Zoë"', self.path.read_text(encoding="utf-8"))

    def test_a_manifest_that_does_not_declare_it_is_refused(self):
        self.path.write_text(json.dumps({"dependencies": {}}))

        with self.assertRaises(ComponentPinError):
            _repoint(self.path, "missing", "missing", "1.0.0")


class StampLockTest(unittest.TestCase):

    def test_both_places_a_lockfile_carries_its_own_version_are_written(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "package-lock.json"
            path.write_text(json.dumps({"version": "0.1.0", "packages": {"": {"version": "0.1.0"}}}))

            _stamp_lock(path, "0.1.0-dev.20260917.cddaa0ce")

            lock = json.loads(path.read_text())
            self.assertEqual("0.1.0-dev.20260917.cddaa0ce", lock["version"])
            self.assertEqual("0.1.0-dev.20260917.cddaa0ce", lock["packages"][""]["version"])

    def test_an_absent_lockfile_is_not_an_error(self):
        with tempfile.TemporaryDirectory() as directory:
            _stamp_lock(Path(directory) / "package-lock.json", "1.0.0")


class WorkspaceTest(unittest.TestCase):
    """Planning and applying against a workspace shaped like the real one."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        config = self.root / "cedar-development" / "ops"
        config.mkdir(parents=True)
        (config / "build/frontend-train.json").parent.mkdir(parents=True, exist_ok=True)
        (config / "build/frontend-train.json").write_text(json.dumps(CONFIG))

        self.component = self._repo("cedar-embeddable-designer", {
            "name": "cedar-embeddable-designer", "version": "0.1.0-dev.20260916.aaaaaaaa"})
        self.head = self._commit(self.component, "Add the field designer")
        self._push(self.component)
        self.host = self._repo("cedar-template-designer", {
            "name": "cedar-template-designer",
            "dependencies": {"cedar-embeddable-designer":
                             "npm:@org.metadatacenter/cedar-embeddable-designer@0.1.0-dev.20260916.aaaaaaaa"}})
        holds = patch.object(component_pins, "_registry_holds", return_value=False)
        self.registry = holds.start()
        self.addCleanup(holds.stop)

    def _push(self, directory):
        subprocess.run(["git", "-C", str(directory), "update-ref", "refs/remotes/origin/develop",
                        "develop"], check=True)

    def _commit_date(self, directory):
        return subprocess.run(
            ["git", "-C", str(directory), "show", "-s", "--format=%cd", "--date=format:%Y%m%d",
             "develop"], capture_output=True, text=True, check=True).stdout.strip()

    def _repo(self, name, package):
        directory = self.root / name
        directory.mkdir(parents=True)
        (directory / "package.json").write_text(json.dumps(package))
        for command in (["init", "--initial-branch", "develop"],
                        ["config", "user.email", "t@t.com"], ["config", "user.name", "t"],
                        ["add", "-A"], ["commit", "-m", "Publish"]):
            subprocess.run(["git", "-C", str(directory)] + command, capture_output=True, check=True)
        return directory

    def _commit(self, directory, message):
        subprocess.run(["git", "-C", str(directory), "commit", "--allow-empty", "-m", message],
                       capture_output=True, check=True)
        return subprocess.run(
            ["git", "-C", str(directory), "rev-parse", "--short=8", "develop"],
            capture_output=True, text=True, check=True).stdout.strip()

    def test_the_plan_names_the_component_and_the_pin_that_follows_it(self):
        plans = plan(str(self.root))

        self.assertEqual(1, len(plans))
        item = plans[0]
        self.assertTrue(item.publishes)
        # npm drops the leading zeros of an all-digit head, such as 03671695.
        head = str(int(self.head)) if self.head.isdigit() else self.head
        self.assertEqual(f"0.1.0-dev.{self._commit_date(self.component)}.{head}", item.target)
        self.assertEqual("0.1.0-dev.20260916.aaaaaaaa", item.consumers[0].current)
        self.assertEqual(item.target, item.consumers[0].target)
        self.assertTrue(item.consumers[0].moves)

    def test_selecting_one_component_by_id(self):
        self.assertEqual(1, len(declared(str(self.root), only="ced")))
        with self.assertRaises(ComponentPinError):
            declared(str(self.root), only="nope")

    def test_applying_builds_publishes_repoints_and_restages_in_that_order(self):
        commands = []
        built_as = []
        plans = plan(str(self.root))
        manifest = self.component / "package.json"
        before = manifest.read_bytes()

        def run(directory, command):
            commands.append((directory.name, command))
            if command[:2] == ["npm", "publish"]:
                built_as.append(json.loads(manifest.read_text())["version"])

        with patch.object(component_pins, "console"):
            _apply(str(self.root), plans, run=run)

        target = plans[0].target
        self.assertEqual([
            ("cedar-embeddable-designer", ["npm", "ci"]),
            ("cedar-embeddable-designer", ["npm", "run", "dist"]),
            ("cedar-embeddable-designer",
             ["npm", "publish", "./dist-npm/cedar-embeddable-designer", "--tag=dev"]),
            ("cedar-template-designer", ["npm", "install"]),
            ("cedar-template-designer", ["npm", "run", "prepare:components"]),
        ], commands)
        # Stamped while it built, and restored after: a committed stamp would be a new head.
        self.assertEqual([target], built_as)
        self.assertEqual(before, manifest.read_bytes())
        self.assertEqual(
            f"npm:@org.metadatacenter/cedar-embeddable-designer@{target}",
            json.loads((self.host / "package.json").read_text())
            ["dependencies"]["cedar-embeddable-designer"])

    def test_private_workspace_pin_uses_the_registry_plan_and_an_isolated_lock(self):
        config = self.root / component_pins.CONFIG
        declaration = json.loads(config.read_text())
        item = declaration["components"][0]
        package = item["publishedName"]
        item["workspaceConsumers"] = [{"repository": "scratch", "name": "evidence"}]
        config.write_text(json.dumps(declaration))
        self.assertEqual(1, len(plan(self.root)[0].consumers))
        private = self._repo("scratch", {
            "name": "evidence", "private": True, "cedarWorkspacePins": [package],
            "dependencies": {package: "0.1.0"},
        })
        lock = private / "package-lock.json"
        lock.write_text("{}")
        plans = plan(self.root)
        self.assertEqual(["cedar-template-designer", "scratch"],
                         [p.repository for p in plans[0].consumers])
        isolated = []

        def run(path, command):
            self.assertNotEqual(private, path)
            if "--package-lock-only" in command:
                isolated.append(command)
                self.assertNotIn(self.root, path.parents)
                (path / "package-lock.json").write_text("refreshed")

        with patch.object(component_pins, "console"):
            moved, _ = _apply(self.root, plans, run=run)
        self.assertEqual([["npm", "install", "--package-lock-only", "--ignore-scripts"]], isolated)
        self.assertEqual({"package.json", "package-lock.json"}, moved["scratch"]["files"])
        self.assertEqual(plans[0].target, json.loads((private / "package.json").read_text())
                         ["dependencies"][package])
        self.assertEqual("refreshed", lock.read_text())

    def test_pin_updates_preserve_an_active_development_reactor(self):
        (self.root / '.reactor').mkdir()
        (self.root / '.reactor/runtime.json').write_text('{"packages": {}}')
        hidden = self.host / 'node_modules/.package-lock.json'
        hidden.parent.mkdir()
        hidden.write_text('reactor install')
        lock = self.host / 'package-lock.json'
        lock.write_text('original resolutions')
        (self.host / '.npmrc').write_text('ignore-scripts=true')
        commands = []
        plans = plan(str(self.root))

        def run(directory, command):
            commands.append((directory, command))
            if command[:2] != ['npm', 'install']:
                return
            self.assertEqual(['--package-lock-only', '--ignore-scripts'], command[2:])
            self.assertNotEqual(self.host, directory)
            self.assertEqual('ignore-scripts=true', (directory / '.npmrc').read_text())
            self.assertEqual('original resolutions', (directory / 'package-lock.json').read_text())
            self.assertIn(plans[0].target, (directory / 'package.json').read_text())
            # npm 11 also writes the hidden lock in this mode.
            (directory / 'node_modules').mkdir(exist_ok=True)
            (directory / 'node_modules/.package-lock.json').write_text('registry install')
            (directory / 'package-lock.json').write_text('new resolutions')

        with patch.object(component_pins, 'console'), patch.object(
            component_pins, 'invocation_environment', return_value={'CEDAR_PROFILE': 'develop'}
        ):
            _apply(str(self.root), plans, run=run)
        self.assertEqual('reactor install', hidden.read_text())
        self.assertEqual('new resolutions', lock.read_text())
        self.assertIn(plans[0].target, (self.host / 'package.json').read_text())
        self.assertNotIn((self.host, ['npm', 'install']), commands)
        self.assertNotIn((self.host, ['npm', 'run', 'prepare:components']), commands)
        self.assertLess(commands.index((self.component, ['npm', 'ci'])),
                        commands.index((self.component, ['npm', 'run', 'dist'])))

    def test_failed_registry_resolution_preserves_the_consumer_manifest_and_lock(self):
        manifest = self.host / 'package.json'
        before = manifest.read_bytes()
        lock = self.host / 'package-lock.json'
        lock.write_text('original resolutions')

        def fail(directory, command):
            (directory / 'package-lock.json').write_text('partial')
            raise ComponentPinError('offline')

        with self.assertRaisesRegex(ComponentPinError, 'offline'):
            component_pins._repoint_with_isolated_lock(
                manifest, [('cedar-embeddable-designer',
                            '@org.metadatacenter/cedar-embeddable-designer', '1.0.0')], fail)
        self.assertEqual(before, manifest.read_bytes())
        self.assertEqual('original resolutions', lock.read_text())

    def test_a_failed_install_leaves_the_consumer_as_it_was(self):
        """Edits left behind would make the next run refuse the repository as unclean."""
        manifest, lock = self.host / 'package.json', self.host / 'package-lock.json'
        lock.write_text('original resolutions')
        lock.chmod(0o600)
        before = manifest.read_bytes()

        def run(directory, command):
            if directory == self.host:
                lock.write_text('partial')
                raise ComponentPinError('offline')

        with patch.object(component_pins, 'console'), self.assertRaisesRegex(ComponentPinError, 'offline'):
            _apply(str(self.root), plan(str(self.root)), run=run)
        self.assertEqual(before, manifest.read_bytes())
        self.assertEqual('original resolutions', lock.read_text())
        self.assertEqual(0o600, lock.stat().st_mode & 0o777)

    def test_a_failed_publication_moves_no_consumer(self):
        before = (self.host / 'package.json').read_bytes()

        def run(directory, command):
            if command[:2] == ['npm', 'publish']:
                raise ComponentPinError('registry refused it')

        with patch.object(component_pins, 'console'), self.assertRaisesRegex(ComponentPinError, 'refused'):
            _apply(str(self.root), plan(str(self.root)), run=run)
        self.assertEqual(before, (self.host / 'package.json').read_bytes())

    def test_a_head_whose_commit_cannot_be_dated_is_refused_rather_than_named(self):
        real = component_pins._git

        def git(directory, arguments, environment=None):
            return None if arguments[0] == 'show' else real(directory, arguments, environment)

        with patch.object(component_pins, '_git', side_effect=git), \
                self.assertRaisesRegex(ComponentPinError, "cannot read the date"):
            plan(str(self.root))

    def test_a_clone_without_the_pushed_branch_publishes_nothing(self):
        """Two unreadable heads are not two equal ones."""
        subprocess.run(['git', '-C', str(self.component), 'update-ref', '-d',
                        'refs/remotes/origin/develop'], check=True)
        real = component_pins._git

        def git(directory, arguments, environment=None):
            return None if arguments[0] == 'rev-parse' and '--short=8' not in arguments \
                else real(directory, arguments, environment)

        with patch.object(component_pins, '_git', side_effect=git):
            item, = plan(str(self.root))
        self.assertIn('not the pushed origin/develop', item.blocked)
        self.assertFalse(item.publishes)

    def test_an_unanswered_pushed_question_never_amends(self):
        self._push(self.host)
        real = component_pins._git

        with patch.object(component_pins, '_git',
                          side_effect=lambda directory, arguments, environment=None:
                          component_pins.TRAILER if arguments[0] == 'log'
                          else real(directory, arguments, environment)), \
                patch.object(component_pins, '_git_checked', side_effect=ComponentPinError('broken')), \
                self.assertRaisesRegex(ComponentPinError, 'broken'):
            component_pins._own_unpushed_commit(self.host)

    def test_server_publication_does_not_use_a_development_reactor_marker(self):
        (self.root / '.reactor').mkdir()
        (self.root / '.reactor/runtime.json').write_text('{"packages": {}}')
        commands = []
        with patch.object(component_pins, 'console'), patch.object(
            component_pins, 'invocation_environment', return_value={'CEDAR_PROFILE': 'server'}
        ):
            _apply(str(self.root), plan(str(self.root)), run=lambda d, c: commands.append((d, c)))
        self.assertIn((self.host, ['npm', 'install']), commands)
        self.assertIn((self.host, ['npm', 'run', 'prepare:components']), commands)

    def test_nested_consumer_installs_beside_its_manifest(self):
        nested = self.host / 'frontend-src'
        nested.mkdir()
        (self.host / 'package.json').rename(nested / 'package.json')
        subprocess.run(['git', '-C', str(self.host), 'add', '.'], check=True)
        subprocess.run(['git', '-C', str(self.host), 'commit', '-qm', 'Nest frontend'], check=True)
        config_path = self.root / 'cedar-development/ops/build/frontend-train.json'
        config = json.loads(config_path.read_text())
        consumer = config['components'][0]['consumers'][0]
        consumer['manifest'] = 'frontend-src/package.json'
        consumer['lock'] = 'frontend-src/package-lock.json'
        config_path.write_text(json.dumps(config))
        commands = []
        with patch.object(component_pins, 'console'):
            _apply(str(self.root), plan(str(self.root)), run=lambda d, c: commands.append((d, c)))
        self.assertIn((nested, ['npm', 'install']), commands)
        self.assertNotIn((self.host, ['npm', 'install']), commands)
        self.assertIn((self.host, ['npm', 'run', 'prepare:components']), commands)

    def test_a_head_the_registry_already_holds_is_not_published_again(self):
        """Its consumers still follow it, on any later day."""
        self.registry.return_value = True

        item = plan(str(self.root))[0]

        self.assertFalse(item.publishes)
        self.assertTrue(item.moves)
        self.assertTrue(item.consumers[0].moves)

    def test_an_unpushed_head_is_not_published(self):
        """The package would name a commit no other checkout can reach."""
        self._commit(self.component, "Not yet pushed")

        item = plan(str(self.root))[0]

        self.assertIn("not the pushed origin/develop", item.blocked)
        self.assertFalse(item.publishes)
        self.assertFalse(item.moves)

    def test_a_checkout_away_from_develop_is_not_published(self):
        """The build reads the checkout, and the version names develop's head."""
        subprocess.run(["git", "-C", str(self.component), "checkout", "-b", "feature"],
                       capture_output=True, check=True)
        subprocess.run(["git", "-C", str(self.component), "commit", "--allow-empty", "-m", "Elsewhere"],
                       capture_output=True, check=True)

        item = plan(str(self.root))[0]

        self.assertIn("not at develop's head", item.blocked)
        self.assertFalse(item.publishes)
        self.assertFalse(item.moves)

    def test_the_stamp_is_undone_even_when_the_build_fails(self):
        manifest = self.component / "package.json"
        before = manifest.read_bytes()

        def run(directory, command):
            if command == ["npm", "run", "dist"]:
                raise ComponentPinError("dist failed")

        with patch.object(component_pins, "console"), self.assertRaises(ComponentPinError):
            _apply(str(self.root), plan(str(self.root)), run=run)

        self.assertEqual(before, manifest.read_bytes())

    def test_a_repository_with_uncommitted_tracked_changes_is_refused(self):
        """The diffs this leaves must be its own, so a review sees nothing else."""
        (self.host / "package.json").write_text(json.dumps({"name": "edited"}))

        with self.assertRaises(ComponentPinError) as refused:
            _require_clean(str(self.root), plan(str(self.root)))

        self.assertIn("cedar-template-designer", str(refused.exception))
        # The refusal names the file and says how to proceed, so nothing has to be set aside blind.
        self.assertIn("cedar-template-designer (package.json)", str(refused.exception))
        self.assertIn("Commit those changes first", str(refused.exception))

    def test_a_workspace_with_no_declared_components_is_refused(self):
        (self.root / "cedar-development" / "ops" / "build" / "frontend-train.json").write_text("{}")

        with self.assertRaises(ComponentPinError):
            declared(str(self.root))

    def test_no_workspace_at_all_is_refused(self):
        with self.assertRaises(ComponentPinError):
            declared(None)



    def _log(self, directory):
        return subprocess.run(["git", "-C", str(directory), "log", "--format=%B%x00"],
                              capture_output=True, text=True, check=True).stdout.split("\x00")

    def test_committing_amends_its_own_unpushed_commit_and_never_a_pushed_one(self):
        def move(version):
            manifest = self.host / "package.json"
            package = json.loads(manifest.read_text())
            package["dependencies"]["cedar-embeddable-designer"] = (
                f"npm:@org.metadatacenter/cedar-embeddable-designer@{version}")
            manifest.write_text(json.dumps(package))
            return {"cedar-template-designer": {"files": {"package.json", "package-lock.json"},
                                                "pins": {"cedar-embeddable-designer": version}}}

        self._push(self.host)
        component_pins._commit_moves(str(self.root), move("0.1.2-dev.20261112.794e6dd4"))
        self.assertEqual(2, len([m for m in self._log(self.host) if m.strip()]))

        # A second pass before any push amends the first, so the consumer takes one commit.
        component_pins._commit_moves(str(self.root), move("0.1.2-dev.20261112.f0d87c8e"))
        messages = [m for m in self._log(self.host) if m.strip()]
        self.assertEqual(2, len(messages))
        self.assertIn("- cedar-embeddable-designer 0.1.2-dev.20261112.f0d87c8e", messages[0])
        self.assertIn(component_pins.TRAILER, messages[0])

        # Once pushed, the commit is history, and the next move takes a commit of its own.
        self._push(self.host)
        component_pins._commit_moves(str(self.root), move("0.1.2-dev.20261113.1cf64640"))
        self.assertEqual(3, len([m for m in self._log(self.host) if m.strip()]))


class PinCommitMessageTest(unittest.TestCase):

    def test_the_subject_names_each_pin_and_the_body_each_version(self):
        message = component_pins.pin_commit_message({
            "cedar-model-typescript-library": "1.0.29-dev.20261112.2ce3ffb",
            "cedar-embeddable-editor": "2.0.35-dev.20261112.d9a9381",
            "cedar-design-tokens": "0.1.0-dev.20261111.c0dd06d3"})
        lines = message.splitlines()
        self.assertEqual("Update the shared token, CEE and model library development pins", lines[0])
        self.assertIn("- cedar-embeddable-editor 2.0.35-dev.20261112.d9a9381", lines)
        self.assertEqual(component_pins.TRAILER, lines[-1])

    def test_one_pin_is_named_in_the_singular(self):
        message = component_pins.pin_commit_message({"cedar-design-tokens": "0.1.0-dev.20261111.c0dd06d3"})
        self.assertTrue(message.startswith("Update the shared token development pin\n"))


class SettleTest(unittest.TestCase):
    """--settle passes until nothing moves, pushing each component a pass wrote first."""

    def test_a_component_written_in_one_pass_is_pushed_and_awaited_before_the_next(self):
        cee = lambda moves, blocked=None: SimpleNamespace(
            repository="cedar-embeddable-editor", moves=moves, awaiting_ci=bool(blocked), blocked=blocked)
        plans = iter([
            [cee(True)],                                  # first pass: CEE's model pin moves
            [cee(False, "2.0.35-dev.x is not in the registry yet")],  # waiting for CEE's CI
            [cee(False)],                                 # CI has published
            [cee(True)],                                  # second pass: CEE's consumers move
            [cee(False)],                                 # nothing left to move
        ])
        applied = iter([
            ({"cedar-embeddable-editor": {}, "cedar-workspace": {}}, []),
            ({"cedar-workspace": {}}, []),
        ])
        pushes, sleeps = [], []
        with patch.object(component_pins, "plan", side_effect=lambda *a, **k: next(plans)), \
             patch.object(component_pins, "_report"), patch.object(component_pins, "console"), \
             patch.object(component_pins, "_apply", side_effect=lambda *a, **k: next(applied)), \
             patch.object(component_pins, "_commit_moves", side_effect=lambda home, moved: set(moved)), \
             patch.object(component_pins, "_push",
                          side_effect=lambda home, repos: pushes.append(list(repos)) or set(repos)):
            result = component_pins.advance_component_pins(
                apply=True, push=True, settle=True, sleep=sleeps.append, clock=lambda: 0)

        self.assertEqual(0, result)
        self.assertEqual([["cedar-embeddable-editor"], ["cedar-workspace"]], pushes)
        self.assertEqual(1, len(sleeps))

    def test_the_wait_asks_again_when_a_remote_does_not_answer(self):
        waiting = SimpleNamespace(repository="cee", awaiting_ci=True, blocked="not published yet")
        published = SimpleNamespace(repository="cee", awaiting_ci=False, blocked=None)
        answers = iter([ComponentPinError("cannot reach the registry"), [waiting], [published]])

        def answer(*_args, **_kwargs):
            value = next(answers)
            if isinstance(value, Exception):
                raise value
            return value

        sleeps = []
        with patch.object(component_pins, "plan", side_effect=answer), patch.object(component_pins, "console"):
            component_pins._wait_for_ci("/home", {"cee"}, None, 30, sleeps.append, lambda: 0)
        self.assertEqual(2, len(sleeps))

    def test_the_wait_ends_with_the_reason_it_was_still_waiting_for(self):
        ticks = iter([0, 0, 1800])
        with patch.object(component_pins, "plan", side_effect=ComponentPinError("cannot reach the registry")), \
                patch.object(component_pins, "console"), \
                self.assertRaisesRegex(ComponentPinError, "after 30 minutes: cannot reach the registry"):
            component_pins._wait_for_ci("/home", {"cee"}, None, 30, lambda _s: None, lambda: next(ticks))

    def test_settling_needs_push_and_committing_needs_apply(self):
        with patch.object(component_pins, "console"), patch.object(component_pins, "plan") as planned:
            self.assertEqual(1, component_pins.advance_component_pins(apply=True, settle=True))
            self.assertEqual(1, component_pins.advance_component_pins(commit=True))
            planned.assert_not_called()


class PushBehindMovedDevelopTest(unittest.TestCase):
    """A pin push that develop moved under is rebased and retried only when that is safe."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.remote = self.root / "remote.git"
        self._git(self.root, "init", "--quiet", "--bare", "--initial-branch", "develop", str(self.remote))
        seed = self._clone("seed")
        (seed / "package.json").write_text('{"name": "host"}\n')
        (seed / "README.md").write_text("host\n")
        self._git(seed, "add", "-A")
        self._git(seed, "commit", "--quiet", "-m", "Start")
        self._git(seed, "push", "--quiet", "origin", "develop")
        self.host = self._clone("cedar-workspace")
        (self.host / "package.json").write_text('{"name": "host", "pin": "2"}\n')
        self._git(self.host, "commit", "--quiet", "-am", "Update the CEE development pin")
        self.other = self._clone("other")

    def _git(self, directory, *arguments):
        return subprocess.run(["git", "-C", str(directory), *arguments], capture_output=True,
                              text=True, check=True).stdout.strip()

    def _clone(self, name):
        directory = self.root / name
        self._git(self.root, "clone", "--quiet", str(self.remote), str(directory))
        self._git(directory, "config", "user.email", "t@t.com")
        self._git(directory, "config", "user.name", "t")
        return directory

    def _land_elsewhere(self, path, content):
        (self.other / path).write_text(content)
        self._git(self.other, "add", path)
        self._git(self.other, "commit", "--quiet", "-m", f"Change {path}")
        self._git(self.other, "push", "--quiet", "origin", "develop")

    def _remote_develop_log(self):
        return self._git(self.remote, "log", "--format=%s", "develop")

    def test_an_unrelated_upstream_commit_is_followed_and_the_pin_lands_on_top(self):
        self._land_elsewhere("README.md", "moved\n")

        self.assertEqual({"cedar-workspace"}, component_pins._push(self.root, ["cedar-workspace"]))

        self.assertEqual(["Update the CEE development pin", "Change README.md", "Start"],
                         self._remote_develop_log().splitlines())

    def test_an_upstream_change_to_a_pinned_file_stops_the_push(self):
        self._land_elsewhere("package.json", '{"name": "host", "pin": "3"}\n')

        with self.assertRaises(ComponentPinError) as refused:
            component_pins._push(self.root, ["cedar-workspace"])

        self.assertIn("changed package.json", str(refused.exception))
        self.assertNotIn("Update the CEE development pin", self._remote_develop_log())

    def test_uncommitted_edits_in_the_checkout_are_never_stashed_for_a_rebase(self):
        self._land_elsewhere("README.md", "moved\n")
        (self.host / "README.md").write_text("someone else's edit\n")

        with self.assertRaises(ComponentPinError) as refused:
            component_pins._push(self.root, ["cedar-workspace"])

        self.assertIn("uncommitted changes", str(refused.exception))
        self.assertEqual("someone else's edit\n", (self.host / "README.md").read_text())
        self.assertNotIn("Update the CEE development pin", self._remote_develop_log())


class InstallRetryTest(unittest.TestCase):
    """The real runner installs again when npm drops an optional dependency, and only for an install."""

    def run_with(self, command, drops):
        drops = iter(drops)
        seen = []

        def fake_run(args, cwd, check, env):
            self.assertEqual("/pinned/bin", env["PATH"])
            seen.append(list(args))
            logs = next((a.split("=", 1)[1] for a in args if a.startswith("--logs-dir=")), None)
            if logs and next(drops):
                (Path(logs) / "2026-10-06T03_00_00_000Z-debug-0.log").write_text(
                    "21 verbose reify failed optional dependency /r/node_modules/@esbuild/darwin-arm64\n")
            return subprocess.CompletedProcess(args, 0)

        shell = {"PATH": "/shell/bin"}
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(component_pins, "invocation_environment", return_value=shell), \
                patch.object(component_pins, "ToolchainResolver") as resolver, \
                patch.object(component_pins, "require_build_node") as verify, \
                patch.object(component_pins.subprocess, "run", side_effect=fake_run), \
                patch.object(component_pins, "console"):
            def resolve():
                resolver.call_args.args[0]["PATH"] = "/pinned/bin"
                return []

            resolver.return_value.resolve.side_effect = resolve
            run = component_pins._component_runner(directory)
            verify.assert_called_once_with(Path(directory) / "cedar-workspace", {"PATH": "/pinned/bin"})
            self.assertEqual(("node",), resolver.call_args.kwargs["tools"])
            run(Path(directory), command)
            self.assertEqual("/shell/bin", shell["PATH"])
        return seen

    def test_an_unavailable_build_node_stops_before_publication_or_repointing(self):
        with patch.object(component_pins, "_require_clean"), \
                patch.object(component_pins, "ToolchainResolver"), \
                patch.object(component_pins, "require_build_node",
                             side_effect=component_pins.BuildSafetyError("wrong Node")), \
                patch.object(component_pins, "_publish") as publish, \
                patch.object(component_pins, "_repoint") as repoint:
            with self.assertRaisesRegex(ComponentPinError, "wrong Node"):
                _apply("/project", [SimpleNamespace(moves=True, publishes=True, repository="designer")])
            publish.assert_not_called()
            repoint.assert_not_called()

    def test_an_install_that_dropped_a_dependency_runs_again(self):
        seen = self.run_with(["npm", "ci"], [True, False])
        self.assertEqual([["npm", "ci"], ["npm", "ci"]], [args[:2] for args in seen])

    def test_a_second_drop_is_a_component_pin_error(self):
        with self.assertRaises(component_pins.ComponentPinError):
            self.run_with(["npm", "install"], [True, True])

    def test_any_other_command_runs_once_as_given(self):
        self.assertEqual([["npm", "run", "dist"]], self.run_with(["npm", "run", "dist"], []))


if __name__ == "__main__":
    unittest.main()


class PublishTargetTest(unittest.TestCase):
    """A component whose package is its checkout root, such as the design tokens."""

    def test_a_staged_subdirectory_is_published_from_there(self):
        self.assertEqual("./dist-npm/cedar-embeddable-designer",
                         component_pins._publish_target("dist-npm/cedar-embeddable-designer"))

    def test_a_root_published_component_is_published_in_place(self):
        for declared in (".", "", "./", " . "):
            self.assertEqual(".", component_pins._publish_target(declared))


FOLLOWED = {
    "components": [
        {
            "id": "model",
            "repository": "cedar-model-typescript-library",
            "publishedName": "@org.metadatacenter/cedar-model-typescript-library",
            "sourceManifest": "package.json",
            "publishedBy": "build train",
            "reference": {
                "repository": "cedar-embeddable-editor",
                "manifest": "package.json",
                "dependency": "cedar-model-typescript-library",
            },
            "consumers": [{
                "repository": "cedar-embeddable-designer",
                "dependency": "cedar-model-typescript-library",
                "manifest": "package.json",
                "lock": "package-lock.json",
            }],
        }
    ]
}


class FollowedComponentTest(unittest.TestCase):
    """A component something else publishes: the train owns the model library's snapshots."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        config = self.root / "cedar-development" / "ops"
        config.mkdir(parents=True)
        (config / "build/frontend-train.json").parent.mkdir(parents=True, exist_ok=True)
        (config / "build/frontend-train.json").write_text(json.dumps(FOLLOWED))
        WorkspaceTest._repo(self, "cedar-model-typescript-library", {
            "name": "cedar-model-typescript-library", "version": "1.0.13-dev.20260915.5cbf9da"})
        WorkspaceTest._repo(self, "cedar-embeddable-editor", {
            "name": "cedar-embeddable-editor",
            "dependencies": {"cedar-model-typescript-library":
                             "npm:@org.metadatacenter/cedar-model-typescript-library@1.0.13-dev.20260915.757d636"}})
        WorkspaceTest._repo(self, "cedar-embeddable-designer", {
            "name": "cedar-embeddable-designer",
            "dependencies": {"cedar-model-typescript-library":
                             "npm:@org.metadatacenter/cedar-model-typescript-library@1.0.12-dev.20260915.076d468"}})

    def test_the_target_is_the_version_the_reference_consumer_carries(self):
        """Not the library's own manifest, which names its last stamp rather than the newest
        snapshot the train published."""
        item = plan(str(self.root))[0]

        self.assertEqual("1.0.13-dev.20260915.757d636", item.target)
        self.assertEqual("1.0.13-dev.20260915.5cbf9da", item.published)

    def test_it_never_publishes_however_far_its_own_manifest_has_drifted(self):
        item = plan(str(self.root))[0]

        self.assertFalse(item.publishes)
        self.assertEqual("build train", item.published_by)
        self.assertTrue(item.moves)

    def test_applying_repoints_the_consumer_and_runs_no_build_or_publish(self):
        commands = []
        plans = plan(str(self.root))

        with patch.object(component_pins, "console"):
            _apply(str(self.root), plans, run=lambda d, c: commands.append((d.name, c)))

        self.assertEqual([("cedar-embeddable-designer", ["npm", "install"])], commands)
        self.assertEqual(
            "npm:@org.metadatacenter/cedar-model-typescript-library@1.0.13-dev.20260915.757d636",
            json.loads((self.root / "cedar-embeddable-designer" / "package.json").read_text())
            ["dependencies"]["cedar-model-typescript-library"])

    def test_a_followed_component_needs_a_reference_rather_than_a_package_to_build(self):
        config = self.root / "cedar-development" / "ops" / "build" / "frontend-train.json"
        payload = json.loads(config.read_text())
        del payload["components"][0]["reference"]
        config.write_text(json.dumps(payload))

        with self.assertRaises(ComponentPinError) as refused:
            declared(str(self.root))

        self.assertIn("reference", str(refused.exception))

    def test_a_reference_that_does_not_declare_the_dependency_is_refused(self):
        editor = self.root / "cedar-embeddable-editor" / "package.json"
        editor.write_text(json.dumps({"name": "cedar-embeddable-editor", "dependencies": {}}))

        with self.assertRaises(ComponentPinError) as refused:
            plan(str(self.root))

        self.assertIn("no version to follow", str(refused.exception))


class RepointAcrossNamesTest(unittest.TestCase):

    def test_a_public_pin_moves_to_the_scoped_development_package_through_an_alias(self):
        """After a release CEE's consumers name the public editor plainly, and its development
        package is scoped, so the form follows the names rather than the pin being replaced."""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "package.json"
            path.write_text(json.dumps({"dependencies": {"cedar-embeddable-editor": "2.0.19"}}))

            _repoint(path, "cedar-embeddable-editor",
                     "@org.metadatacenter/cedar-embeddable-editor", "2.0.20-dev.20261002.a9eab88")

            self.assertEqual(
                "npm:@org.metadatacenter/cedar-embeddable-editor@2.0.20-dev.20261002.a9eab88",
                json.loads(path.read_text())["dependencies"]["cedar-embeddable-editor"])


CI_PUBLISHED = {
    "registry": "https://nexus.example/repository/npm-cedar/",
    "components": [{
        "id": "tokens",
        "repository": "cedar-design-tokens",
        "publishedName": "@org.metadatacenter/cedar-design-tokens",
        "stagedPackage": ".",
        "distCommand": ["npm", "run", "build"],
        "consumers": [{
            "repository": "cedar-embeddable-editor",
            "dependency": "@org.metadatacenter/cedar-design-tokens",
            "manifest": "package.json",
            "lock": "package-lock.json",
        }],
    }],
    "cee": {
        "repository": "cedar-embeddable-editor",
        "sourceManifest": "package.json",
        "publishedName": "@org.metadatacenter/cedar-embeddable-editor",
    },
    "frontends": [
        {"id": "workspace", "repository": "cedar-workspace",
         "ceeConsumer": {"manifest": "package.json", "lock": "package-lock.json"}},
        {"id": "monitoring", "repository": "cedar-monitoring"},
    ],
    "additionalCeeConsumers": [
        {"repository": "cedar-component-demo", "label": "react-demo",
         "manifest": "react/package.json", "lock": "react/package-lock.json"},
    ],
}


class CiPublishedComponentTest(unittest.TestCase):
    """CEE, whose CI publishes a development package from every push to develop."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        config = self.root / "cedar-development" / "ops"
        config.mkdir(parents=True)
        (config / "build/frontend-train.json").parent.mkdir(parents=True, exist_ok=True)
        (config / "build/frontend-train.json").write_text(json.dumps(CI_PUBLISHED))
        self.tokens = WorkspaceTest._repo(self, "cedar-design-tokens", {
            "name": "@org.metadatacenter/cedar-design-tokens", "version": "0.1.0-dev.20261001.aaaaaaaa"})
        self.cee = WorkspaceTest._repo(self, "cedar-embeddable-editor", {
            "name": "cedar-embeddable-editor", "version": "2.0.20-dev.20261002.d48218d3",
            "devDependencies": {"@org.metadatacenter/cedar-design-tokens": "0.1.0-dev.20261001.aaaaaaaa"}})
        self._push(self.cee)
        self.workspace = WorkspaceTest._repo(self, "cedar-workspace", {
            "name": "cedar-workspace", "dependencies": {"cedar-embeddable-editor": "2.0.19"}})
        demo = self.root / "cedar-component-demo"
        (demo / "react").mkdir(parents=True)
        (demo / "react" / "package.json").write_text(json.dumps({"dependencies": {
            "cedar-embeddable-editor":
                "npm:@org.metadatacenter/cedar-embeddable-editor@2.0.19-dev.20261001.1111111"}}))
        for command in (["init", "--initial-branch", "develop"],
                        ["config", "user.email", "t@t.com"], ["config", "user.name", "t"],
                        ["add", "-A"], ["commit", "-m", "Publish"]):
            subprocess.run(["git", "-C", str(demo)] + command, capture_output=True, check=True)
        self.demo = demo
        holds = patch.object(component_pins, "_registry_holds", return_value=True)
        self.registry = holds.start()
        self.addCleanup(holds.stop)

    def _push(self, directory):
        subprocess.run(["git", "-C", str(directory), "update-ref", "refs/remotes/origin/develop",
                        "develop"], check=True)

    def _git(self, *arguments, environment=None):
        import os
        return subprocess.run(["git", "-C", str(self.cee), *arguments], capture_output=True,
                              text=True, check=True,
                              env={**os.environ, **(environment or {})}).stdout.strip()

    def _expected(self):
        """What CEE's CI names the package it publishes, by its own commands."""
        date = self._git("show", "-s", "--format=%cd", "--date=format:%Y%m%d", "develop",
                         environment={"TZ": "UTC"})
        sha = component_pins.commit_identifier(self._git("rev-parse", "--short=7", "develop"))
        return f"2.0.20-dev.{date}.{sha}"

    def _cee(self):
        return plan(str(self.root), only="cee")[0]

    def test_the_target_is_the_package_its_ci_names_after_the_develop_head(self):
        item = self._cee()

        self.assertEqual(self._expected(), item.target)
        self.assertTrue(item.follows_head)
        self.assertFalse(item.publishes)
        self.assertIsNone(item.blocked)
        self.registry.assert_called_once_with(
            CI_PUBLISHED["registry"], "@org.metadatacenter/cedar-embeddable-editor", item.target)

    def test_all_digit_short_sha_strips_leading_zero_to_match_npm_semver(self):
        self.assertEqual("436873", component_pins.commit_identifier("0436873"))
        self.assertEqual("0", component_pins.commit_identifier("0000000"))
        self.assertEqual("043687a", component_pins.commit_identifier("043687a"))
        real_git_checked = component_pins._git_checked
        with patch.object(component_pins, "_git_checked",
                          side_effect=lambda directory, args, **kwargs: (
                              "0436873" if args[:2] == ["rev-parse", "--short=7"]
                              else real_git_checked(directory, args, **kwargs))):
            item = self._cee()
        date = self._git("show", "-s", "--format=%cd", "--date=format:%Y%m%d", "develop",
                         environment={"TZ": "UTC"})
        self.assertEqual(f"2.0.20-dev.{date}.436873", item.target)

    def test_its_consumers_are_the_release_inventory_known_by_the_public_name(self):
        """Each frontend's ceeConsumer and the additional ones; a frontend with none is not one."""
        consumers = self._cee().consumers

        self.assertEqual(["cedar-workspace", "cedar-component-demo"],
                         [consumer.repository for consumer in consumers])
        self.assertEqual({"cedar-embeddable-editor"}, {consumer.dependency for consumer in consumers})
        self.assertEqual("2.0.19", consumers[0].current)
        self.assertTrue(all(consumer.moves for consumer in consumers))

    def test_applying_repoints_every_consumer_and_builds_or_publishes_nothing(self):
        commands = []
        plans = plan(str(self.root), only="cee")

        with patch.object(component_pins, "console"):
            _apply(str(self.root), plans, run=lambda d, c: commands.append((d, c)))

        target = plans[0].target
        self.assertEqual([(self.workspace, ["npm", "install"]),
                          (self.demo / "react", ["npm", "install"])], commands)
        for manifest in (self.workspace / "package.json", self.demo / "react" / "package.json"):
            self.assertEqual(f"npm:@org.metadatacenter/cedar-embeddable-editor@{target}",
                             json.loads(manifest.read_text())["dependencies"]["cedar-embeddable-editor"])

    def _assert_stays(self, reason):
        item = self._cee()

        self.assertIsNone(item.target)
        self.assertIn(reason, item.blocked)
        self.assertFalse(item.moves)
        self.assertFalse(any(consumer.moves for consumer in item.consumers))

    def test_local_work_does_not_hold_the_consumers_back(self):
        """They follow the newest package, built from the pushed head, as a newer snapshot would win.

        An unpushed commit and an uncommitted edit are in no package. A development build takes them
        from the checkout, so a pin has no reason to wait for them.
        """
        pushed = self._cee().target
        WorkspaceTest._commit(self, self.cee, "Not yet pushed")
        manifest = self.cee / "package.json"
        manifest.write_text(manifest.read_text().replace("aaaaaaaa", "bbbbbbbb"))

        item = self._cee()

        self.assertEqual(pushed, item.target)
        self.assertIsNone(item.blocked)
        self.assertTrue(all(consumer.moves for consumer in item.consumers))

    def test_a_stale_clone_still_follows_the_newest_pushed_head(self):
        """The head is fetched first, so a clone that has not fetched cannot pin an older snapshot."""
        origin = self.root / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
        subprocess.run(["git", "-C", str(self.cee), "remote", "add", "origin", str(origin)], check=True)
        WorkspaceTest._commit(self, self.cee, "Pushed from here")
        subprocess.run(["git", "-C", str(self.cee), "push", "-q", "origin", "develop"], check=True)
        newest = self._cee().target
        subprocess.run(["git", "-C", str(self.cee), "update-ref", "refs/remotes/origin/develop", "HEAD~1"],
                       check=True)

        self.assertEqual(newest, self._cee().target)

    def test_a_head_that_cannot_be_fetched_is_an_error_rather_than_an_older_target(self):
        subprocess.run(["git", "-C", str(self.cee), "remote", "add", "origin",
                        str(self.root / "gone.git")], check=True)
        with self.assertRaisesRegex(ComponentPinError, "git fetch --quiet failed"):
            self._cee()

    def test_an_all_digit_head_is_looked_up_as_npm_published_it(self):
        real = component_pins._git_checked

        def checked(directory, arguments):
            return "0900316" if "--short=7" in arguments else real(directory, arguments)

        with patch.object(component_pins, "_git_checked", side_effect=checked):
            target = self._cee().target
        self.assertTrue(target.endswith(".900316"), target)
        self.assertEqual(target, self.registry.call_args.args[2])

    def test_a_release_preparation_head_leaves_the_consumers_where_they_are(self):
        """Its CI publishes nothing: the release publishes itself to npmjs."""
        manifest = self.cee / "package.json"
        manifest.write_text(json.dumps({"name": "cedar-embeddable-editor", "version": "2.0.20"}))
        subprocess.run(["git", "-C", str(self.cee), "commit", "-qam", "Prepare 2.0.20"], check=True)
        self._push(self.cee)

        self._assert_stays("release version 2.0.20")

    def test_a_version_the_registry_does_not_hold_yet_leaves_the_consumers_where_they_are(self):
        self.registry.return_value = False

        self._assert_stays("not in the registry yet")

    def test_cee_is_skipped_when_this_run_has_just_moved_its_own_pins(self):
        """The CI package for its head was built before the tokens this run gave it."""
        WorkspaceTest._commit(self, self.tokens, "Change a token")
        self._push(self.tokens)
        commands = []
        plans = plan(str(self.root))

        with patch.object(component_pins, "console"):
            _apply(str(self.root), plans, run=lambda d, c: commands.append((d, c)))

        self.assertIn((self.cee, ["npm", "install"]), commands)
        self.assertNotIn((self.workspace, ["npm", "install"]), commands)
        self.assertEqual("2.0.19", json.loads((self.workspace / "package.json").read_text())
                         ["dependencies"]["cedar-embeddable-editor"])



TWO_COMPONENTS = {
    "registry": "https://nexus.example/repository/npm-cedar/",
    "components": [
        {"id": "tokens", "repository": "cedar-design-tokens",
         "publishedName": "@org.metadatacenter/cedar-design-tokens",
         "stagedPackage": ".", "distCommand": ["npm", "run", "build"],
         "consumers": [{"repository": "cedar-embeddable-designer",
                        "dependency": "@org.metadatacenter/cedar-design-tokens",
                        "manifest": "package.json", "lock": "package-lock.json"}]},
        {"id": "ced", "repository": "cedar-embeddable-designer",
         "publishedName": "@org.metadatacenter/cedar-embeddable-designer",
         "stagedPackage": "dist-npm/cedar-embeddable-designer", "distCommand": ["npm", "run", "dist"],
         "consumers": [{"repository": "cedar-template-designer", "dependency": "cedar-embeddable-designer",
                        "manifest": "package.json", "lock": "package-lock.json"}]},
    ],
}


class ChainedComponentTest(unittest.TestCase):
    """A component that consumes another: the designer takes the design tokens."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        config = self.root / "cedar-development" / "ops"
        config.mkdir(parents=True)
        (config / "build/frontend-train.json").parent.mkdir(parents=True, exist_ok=True)
        (config / "build/frontend-train.json").write_text(json.dumps(TWO_COMPONENTS))
        for name, package in (
                ("cedar-design-tokens", {"name": "@org.metadatacenter/cedar-design-tokens",
                                         "version": "0.1.0-dev.20261001.aaaaaaaa"}),
                ("cedar-embeddable-designer", {
                    "name": "cedar-embeddable-designer", "version": "0.1.0-dev.20261001.bbbbbbbb",
                    "devDependencies": {"@org.metadatacenter/cedar-design-tokens": "0.1.0-dev.20261001.aaaaaaaa"}}),
                ("cedar-template-designer", {
                    "name": "cedar-template-designer",
                    "dependencies": {"cedar-embeddable-designer":
                                     "npm:@org.metadatacenter/cedar-embeddable-designer@0.1.0-dev.20261001.bbbbbbbb"}})):
            directory = WorkspaceTest._repo(self, name, package)
            subprocess.run(["git", "-C", str(directory), "update-ref", "refs/remotes/origin/develop",
                            "develop"], check=True)
        holds = patch.object(component_pins, "_registry_holds", return_value=False)
        holds.start()
        self.addCleanup(holds.stop)

    def test_a_component_whose_pins_this_run_moved_is_not_published_from_a_head_without_them(self):
        """Its package would be named after a commit that does not hold the pins it was built with."""
        commands = []

        with patch.object(component_pins, "console"):
            _apply(str(self.root), plan(str(self.root)),
                   run=lambda d, c: commands.append((d.name, c)))

        self.assertIn(("cedar-design-tokens", ["npm", "publish", ".", "--tag=dev"]), commands)
        self.assertIn(("cedar-embeddable-designer", ["npm", "install"]), commands)
        self.assertNotIn(("cedar-embeddable-designer", ["npm", "run", "dist"]), commands)
        self.assertFalse(any(directory == "cedar-template-designer" for directory, _ in commands))


class ConsumerOfTwoComponentsTest(unittest.TestCase):
    """A consumer that follows two components takes one install and one restage."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        config = self.root / component_pins.CONFIG
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({
            "registry": "https://nexus.example/repository/npm-cedar/",
            "components": [{
                "id": name, "repository": f"cedar-{name}", "publishedName": f"@org.metadatacenter/{name}",
                "stagedPackage": ".", "distCommand": ["npm", "run", "build"],
                "consumers": [{"repository": "cedar-host", "dependency": f"@org.metadatacenter/{name}",
                               "manifest": "package.json", "lock": "package-lock.json",
                               "restageCommand": ["npm", "run", "prepare:components"]}],
            } for name in ("tokens", "picker")]}))
        for name in ("tokens", "picker"):
            directory = WorkspaceTest._repo(self, f"cedar-{name}", {
                "name": f"@org.metadatacenter/{name}", "version": "0.1.0"})
            subprocess.run(["git", "-C", str(directory), "update-ref", "refs/remotes/origin/develop",
                            "develop"], check=True)
        self.host = WorkspaceTest._repo(self, "cedar-host", {"name": "host", "dependencies": {
            "@org.metadatacenter/tokens": "0.1.0", "@org.metadatacenter/picker": "0.1.0"}})
        holds = patch.object(component_pins, "_registry_holds", return_value=False)
        holds.start()
        self.addCleanup(holds.stop)

    def apply(self):
        commands = []

        def run(directory, command):
            commands.append((directory.name if directory.is_relative_to(self.root) else "isolated", command))
            if "--package-lock-only" in command:
                (directory / "package-lock.json").write_text("resolved")

        with patch.object(component_pins, "console"):
            plans = plan(str(self.root))
            moved, _ = _apply(str(self.root), plans, run=run)
        dependencies = json.loads((self.host / "package.json").read_text())["dependencies"]
        self.assertEqual({item.package: item.target for item in plans}, dependencies)
        self.assertEqual({"tokens", "picker"}, set(moved["cedar-host"]["pins"]))
        return commands

    def test_the_consumer_is_installed_and_restaged_once_after_both_are_published(self):
        commands = self.apply()
        self.assertEqual([("cedar-host", ["npm", "install"]),
                          ("cedar-host", ["npm", "run", "prepare:components"])], commands[-2:])
        self.assertEqual(2, sum(command[:2] == ["npm", "publish"] for _, command in commands))
        self.assertEqual(2, sum(name == "cedar-host" for name, _ in commands))

    def test_beside_an_active_reactor_both_pins_resolve_in_one_isolated_lock(self):
        (self.root / ".reactor").mkdir()
        (self.root / ".reactor/runtime.json").write_text("{}")
        with patch.object(component_pins, "invocation_environment",
                          return_value={"CEDAR_PROFILE": "develop", "PATH": "/usr/bin:/bin"}):
            commands = self.apply()
        self.assertEqual(1, sum(name == "isolated" for name, _ in commands))
        self.assertEqual("resolved", (self.host / "package-lock.json").read_text())


MODEL_FOLLOWS_HEAD = {
    "registry": "https://nexus.example/repository/npm-cedar/",
    "components": [{
        "id": "model",
        "repository": "cedar-model-typescript-library",
        "publishedName": "@org.metadatacenter/cedar-model-typescript-library",
        "sourceManifest": "package.json",
        "publishedBy": "repository's CI",
        "followsHead": True,
        "consumers": [
            {"repository": "cedar-embeddable-editor", "dependency": "cedar-model-typescript-library",
             "manifest": "package.json", "lock": "package-lock.json"},
            {"repository": "cedar-embeddable-designer", "dependency": "cedar-model-typescript-library",
             "manifest": "package.json", "lock": "package-lock.json"},
        ],
    }],
    "cee": {
        "repository": "cedar-embeddable-editor",
        "publishedName": "@org.metadatacenter/cedar-embeddable-editor",
        "modelDependency": "cedar-model-typescript-library",
        "additionalModelConsumers": [{"manifest": "visual/package.json", "lock": "visual/package-lock.json"}],
    },
}


class ModelFollowsItsHeadTest(unittest.TestCase):
    """The model library's CI publishes from every push, as CEE's does."""

    OLD = "npm:@org.metadatacenter/cedar-model-typescript-library@1.0.16-dev.20260926.069bfeb"

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        config = self.root / "cedar-development" / "ops"
        config.mkdir(parents=True)
        (config / "build/frontend-train.json").parent.mkdir(parents=True, exist_ok=True)
        (config / "build/frontend-train.json").write_text(json.dumps(MODEL_FOLLOWS_HEAD))
        self.model = WorkspaceTest._repo(self, "cedar-model-typescript-library", {
            "name": "cedar-model-typescript-library", "version": "1.0.16-dev.20260926.aafcfc6"})
        self.cee = WorkspaceTest._repo(self, "cedar-embeddable-editor", {
            "name": "cedar-embeddable-editor", "version": "2.0.20-dev.20261002.c4c43ce0",
            "dependencies": {"cedar-model-typescript-library": self.OLD}})
        (self.cee / "visual").mkdir()
        (self.cee / "visual" / "package.json").write_text(json.dumps(
            {"dependencies": {"cedar-model-typescript-library": self.OLD}}))
        subprocess.run(["git", "-C", str(self.cee), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(self.cee), "commit", "-qm", "Add the visual suite"], check=True)
        self.ced = WorkspaceTest._repo(self, "cedar-embeddable-designer", {
            "name": "cedar-embeddable-designer", "dependencies": {"cedar-model-typescript-library": self.OLD}})
        for directory in (self.model, self.cee):
            subprocess.run(["git", "-C", str(directory), "update-ref", "refs/remotes/origin/develop",
                            "develop"], check=True)
        holds = patch.object(component_pins, "_registry_holds", return_value=True)
        holds.start()
        self.addCleanup(holds.stop)

    def test_the_target_is_its_ci_package_and_ceees_visual_pin_follows_its_root_pin(self):
        item = plan(str(self.root), only="model")[0]

        sha = subprocess.run(["git", "-C", str(self.model), "rev-parse", "--short=7", "develop"],
                             capture_output=True, text=True, check=True).stdout.strip()
        self.assertTrue(item.follows_head)
        self.assertFalse(item.publishes)
        self.assertTrue(item.target.startswith("1.0.16-dev.") and item.target.endswith(f".{sha}"))
        self.assertEqual([("cedar-embeddable-editor", "package.json"),
                          ("cedar-embeddable-designer", "package.json"),
                          ("cedar-embeddable-editor", "visual/package.json")],
                         [(consumer.repository, consumer.manifest) for consumer in item.consumers])

    def test_applying_repoints_all_three_pins(self):
        plans = plan(str(self.root), only="model")

        with patch.object(component_pins, "console"):
            _apply(str(self.root), plans, run=lambda d, c: None)

        expected = f"npm:@org.metadatacenter/cedar-model-typescript-library@{plans[0].target}"
        for manifest in (self.cee / "package.json", self.cee / "visual" / "package.json",
                         self.ced / "package.json"):
            self.assertEqual(expected, json.loads(manifest.read_text())
                             ["dependencies"]["cedar-model-typescript-library"])
