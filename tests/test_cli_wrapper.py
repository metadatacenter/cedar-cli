"""
The shell wrapper's exit status is the CLI's exit status.

`cedar.py` exits non-zero when a plan fails, and for a long time none of that
reached the caller: the wrapper's status is that of its last command, which was
`popd` or the next-git `if`, and both succeed. A failed `build java` printed
"Execution halted because of an error!" and returned 0, so anything reading `$?`
— a script, a CI step, a `&&` chain — saw a green build.

There used to be two wrappers to get this wrong in. `cli3.sh` was a copy of
`cli.sh` naming `python3` where the original named `python`, and the capture
below was added to one of them three weeks before the other, because a test
covered only the copy no alias pointed at. `cli.sh` names `python3` now and the
copy is gone.

The fake venv provides `python3` on `PATH` the way a real one does, so the
wrapper under test resolves an interpreter without depending on what the machine
running the suite happens to offer outside a virtualenv.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]

WRAPPER = 'cli.sh'


class CliWrapperTest(unittest.TestCase):
    def make_fixture(self, directory, return_code, with_next_git=False):
        cedar_home = Path(directory)
        cli = cedar_home / 'cedar-cli'
        bin_dir = cli / '.venv' / 'bin'
        bin_dir.mkdir(parents=True)

        shim = bin_dir / 'python3'
        shim.write_text(f'#!/bin/bash\nexec "{sys.executable}" "$@"\n', encoding='utf-8')
        shim.chmod(0o755)
        (bin_dir / 'activate').write_text(
            f'export PATH="{bin_dir}:$PATH"\n', encoding='utf-8')

        (cli / 'cedar.py').write_text(
            f'import sys\nsys.exit({return_code})\n',
            encoding='utf-8',
        )

        next_git_file = cedar_home / 'next_git_repo'
        wrapper = (ROOT / WRAPPER).read_text(encoding='utf-8')
        wrapper = wrapper.replace(
            'NEXT_GIT_FILE=$HOME/.cedar/next_git_repo',
            f'NEXT_GIT_FILE="{next_git_file}"',
        )
        script = cli / WRAPPER
        script.write_text(wrapper, encoding='utf-8')

        if with_next_git:
            destination = cedar_home / 'next'
            destination.mkdir()
            next_git_file.write_text(str(destination), encoding='utf-8')
        return cedar_home, script

    def run_wrapper(self, cedar_home, script, sourced):
        environment = dict(os.environ)
        environment['CEDAR_HOME'] = str(cedar_home)
        if sourced:
            command = ['bash', '-c', 'source "$1" status; exit $?', 'test', str(script)]
        else:
            command = ['bash', str(script), 'status']
        return subprocess.run(command, env=environment, check=False).returncode

    def assert_status(self, exits, expected, sourced=True, with_next_git=False):
        with tempfile.TemporaryDirectory() as directory:
            cedar_home, script = self.make_fixture(
                directory, exits, with_next_git=with_next_git)
            self.assertEqual(expected, self.run_wrapper(cedar_home, script, sourced))

    def test_propagates_python_failure_when_sourced(self):
        """Sourced is the normal path: the `cedarcli` alias sources the wrapper."""
        self.assert_status(exits=37, expected=37)

    def test_propagates_python_failure_when_executed(self):
        self.assert_status(exits=37, expected=37, sourced=False)

    def test_navigation_does_not_replace_python_failure(self):
        """`cd` into the next git repo succeeds, and used to be the status reported."""
        self.assert_status(exits=37, expected=37, with_next_git=True)

    def test_preserves_success(self):
        self.assert_status(exits=0, expected=0)

    def test_paths_with_spaces_and_sourced_failure_preserve_the_calling_shell(self):
        with tempfile.TemporaryDirectory(prefix='cedar space ') as directory:
            home, script = self.make_fixture(directory, 37)
            result = subprocess.run(
                ['bash', '-c', 'source "$1" status; rc=$?; echo "SURVIVED:$rc:$PWD"',
                 'test', str(script)], cwd=directory,
                env={**os.environ, 'CEDAR_HOME': str(home)}, capture_output=True, text=True)
            self.assertEqual(0, result.returncode)
            self.assertIn(f'SURVIVED:37:{Path(directory).resolve()}', result.stdout)

    def test_the_cli_learns_the_directory_it_was_called_from(self):
        with tempfile.TemporaryDirectory() as directory:
            home, script = self.make_fixture(directory, 0)
            caller = home / 'caller'
            caller.mkdir()
            (home / 'cedar-cli' / 'cedar.py').write_text(
                'import os\nprint("CALLER:" + os.environ["CEDAR_CLI_CALLER_DIR"])\n')
            result = subprocess.run(
                ['bash', '-c', 'source "$1" status; echo "AFTER:${CEDAR_CLI_CALLER_DIR:-unset}"',
                 'test', str(script)], cwd=caller,
                env={**os.environ, 'CEDAR_HOME': str(home)}, capture_output=True, text=True)
            self.assertIn(f'CALLER:{caller.resolve()}', result.stdout)
            self.assertIn('AFTER:unset', result.stdout, 'the variable leaked into the calling shell')

    def test_this_commands_receive_the_callers_arguments_unchanged(self):
        """The wrapper used to append `--wd="$PWD"` to `build this` and `publish this`.

        The later option wins, so an operator's own `--wd` was always overridden by the directory
        they happened to be in. The CLI learns that directory from CEDAR_CLI_CALLER_DIR instead.
        """
        with tempfile.TemporaryDirectory() as directory:
            home, script = self.make_fixture(directory, 0)
            caller = home / 'caller'
            caller.mkdir()
            (home / 'cedar-cli' / 'cedar.py').write_text(
                'import json, sys\nprint("ARGV:" + json.dumps(sys.argv[1:]))\n')
            for arguments in (['build', 'this', '--wd', '../cedar-bridge-server'],
                              ['build', 'this', '--wd=/elsewhere', '--skip-tests'],
                              ['build', 'this'], ['publish', 'this', '--wd', 'module'],
                              ['publish', 'this']):
                with self.subTest(arguments=arguments):
                    result = subprocess.run(
                        ['bash', '-c', 'source "$1" "${@:2}"', 'test', str(script), *arguments],
                        cwd=caller, env={**os.environ, 'CEDAR_HOME': str(home)},
                        capture_output=True, text=True)
                    self.assertEqual(0, result.returncode, result.stderr)
                    self.assertIn('ARGV:' + json.dumps(arguments), result.stdout)

    def test_setup_failures_never_invoke_python_or_change_cwd(self):
        for failure in ('directory', 'activation', 'interpreter'):
            with tempfile.TemporaryDirectory() as directory:
                home, script = self.make_fixture(directory, 0)
                marker = home / 'called'
                (home / 'cedar-cli' / 'cedar.py').write_text(
                    f'from pathlib import Path; Path({str(marker)!r}).touch()')
                if failure == 'directory':
                    home = home / 'missing'
                elif failure == 'activation':
                    (home / 'cedar-cli/.venv/bin/activate').write_text('return 9\n')
                else:
                    (home / 'cedar-cli/.venv/bin/python3').unlink()
                self.assertNotEqual(0, self.run_wrapper(home, script, True))
                self.assertFalse(marker.exists())

    def test_a_broken_environment_says_how_to_rebuild_it(self):
        """On a deployment host the refusal is the only thing the operator has to work from.

        An interpreter upgrade leaves `activate` sourceable and its `python3` link dangling, so
        the missing environment has to be reported with the commands that restore it rather than
        as a bare statement of what is absent.
        """
        for failure in ('missing', 'interpreter'):
            with tempfile.TemporaryDirectory() as directory:
                home, script = self.make_fixture(directory, 0)
                venv = home / 'cedar-cli' / '.venv'
                if failure == 'missing':
                    shutil.rmtree(venv)
                else:
                    (venv / 'bin' / 'python3').unlink()
                result = subprocess.run(
                    ['bash', str(script), 'status'], capture_output=True, text=True,
                    env={**os.environ, 'CEDAR_HOME': str(home)})
                self.assertNotEqual(0, result.returncode)
                self.assertIn(str(venv), result.stderr)
                self.assertIn('python3 -m venv .venv', result.stderr)
                self.assertIn('requirements.lock', result.stderr)

    def test_navigation_handles_spaces(self):
        with tempfile.TemporaryDirectory(prefix='cedar space ') as directory:
            home, script = self.make_fixture(directory, 0, with_next_git=True)
            result = subprocess.run(
                ['bash', '-c', 'source "$1" git next; echo "$PWD"', 'test', str(script)],
                env={**os.environ, 'CEDAR_HOME': str(home)}, capture_output=True, text=True)
            self.assertIn(str(home / 'next'), result.stdout)

    def shells(self):
        """bash, and zsh where it is installed: macOS starts it by default and Ubuntu lacks it."""
        return [['bash'], *([['zsh', '-f']] if shutil.which('zsh') else [])]

    def test_an_unset_home_is_refused_with_the_estate_the_wrapper_sits_in(self):
        """zsh has no BASH_SOURCE, and used to name the parent of the caller's own directory."""
        with tempfile.TemporaryDirectory(prefix='cedar space ') as directory:
            home, script = self.make_fixture(directory, 0)
            elsewhere = home / 'caller' / 'nested'
            elsewhere.mkdir(parents=True)
            environment = {name: value for name, value in os.environ.items() if name != 'CEDAR_HOME'}
            for shell in self.shells():
                with self.subTest(shell=shell):
                    result = subprocess.run(
                        [*shell, '-c', 'source "$1" status', 'test', str(script)], cwd=elsewhere,
                        env=environment, capture_output=True, text=True)
                    self.assertEqual(1, result.returncode, result.stderr)
                    self.assertIn(f'export CEDAR_HOME={home}\n', result.stderr.replace('/private', ''))

    def test_a_next_repository_that_is_gone_fails_once(self):
        for shell in self.shells():
            with self.subTest(shell=shell), tempfile.TemporaryDirectory() as directory:
                home, script = self.make_fixture(directory, 0, with_next_git=True)
                (home / 'next').rmdir()
                command = [*shell, '-c', 'source "$1" git next', 'test', str(script)]
                environment = {**os.environ, 'CEDAR_HOME': str(home)}
                codes = [subprocess.run(command, env=environment, capture_output=True).returncode
                         for _ in range(2)]
                self.assertEqual([1, 0], codes)

    def test_only_one_wrapper_exists(self):
        """
        The duplicate is what let the exit-status fix land in one file and not the
        other. A second wrapper is not a thing to add back.
        """
        self.assertEqual([WRAPPER], sorted(p.name for p in ROOT.glob('cli*.sh')))


if __name__ == '__main__':
    unittest.main()
