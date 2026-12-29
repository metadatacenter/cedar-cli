import re
import subprocess
import tempfile
import unittest
import os
from pathlib import Path
from unittest.mock import patch

from org.metadatacenter.config.SubdomainsFactory import SubdomainsFactory
from org.metadatacenter.worker.DevWorker import DevWorker


class DevHostsTest(unittest.TestCase):

    @patch('org.metadatacenter.worker.DevWorker.Worker.execute_generic_shell_commands')
    def test_add_hosts_uses_the_central_subdomain_inventory(self, execute):
        with patch.dict(os.environ, {"CEDAR_HOST": "metadatacenter.orgx"}):
            DevWorker.add_hosts()

        command = execute.call_args.args[0][0]
        configured = {name for name in SubdomainsFactory.build_subdomains().map if name}
        for name in configured:
            self.assertIn(f'    "{name}"', command)

        self.assertIn('    "workspace"', command)
        self.assertIn('    "designer"', command)
        self.assertIn('    "shared"', command)
        self.assertIn('sudo tee -a /etc/hosts', command)

    def run_script(self, hosts, reachable=()):
        """The script against a hosts file of its own, with ping and sudo replaced."""
        with patch('org.metadatacenter.worker.DevWorker.Worker.execute_generic_shell_commands') as execute, \
             patch.dict(os.environ, {"CEDAR_HOST": "metadatacenter.orgx"}):
            DevWorker.add_hosts()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'hosts').write_text(hosts)
            for name, body in (('ping', f'echo "$@" >> {root}/pings; for host; do :; done\n'
                                        f'case " {" ".join(reachable)} " in *" $host "*) exit 0;; esac; exit 2'),
                               ('sudo', 'exec "$@"')):
                (root / name).write_text(f'#!/bin/bash\n{body}\n')
                (root / name).chmod(0o755)
            script = execute.call_args.args[0][0].replace('/etc/hosts', str(root / 'hosts'))
            subprocess.run(['bash', '-c', script], check=True, capture_output=True, env={
                **os.environ, 'PATH': f'{root}:{os.environ["PATH"]}', 'CEDAR_HOST': 'metadatacenter.orgx'})
            pings = (root / 'pings').read_text().splitlines() if (root / 'pings').exists() else []
            return (root / 'hosts').read_text(), pings

    def test_a_listed_name_is_not_added_again_when_it_does_not_answer(self):
        listed = '127.0.0.1\tlocalhost WORKSPACE.metadatacenter.orgx # shared.metadatacenter.orgx\n'
        hosts, pings = self.run_script(listed, reachable=['designer.metadatacenter.orgx'])
        self.assertTrue(hosts.startswith(listed))
        added = [line.split('\t')[1] for line in hosts[len(listed):].splitlines() if line.startswith('127.')]
        configured = {f'{name}.metadatacenter.orgx' for name in SubdomainsFactory.build_subdomains().map if name}
        self.assertEqual(configured - {'workspace.metadatacenter.orgx', 'designer.metadatacenter.orgx'}, set(added))
        self.assertEqual(len(added), len(set(added)))
        self.assertTrue(all(re.search(r'-[tw] 5 ', line) for line in pings), pings)
        self.assertEqual(hosts, self.run_script(hosts, reachable=['designer.metadatacenter.orgx'])[0])


if __name__ == '__main__':
    unittest.main()
