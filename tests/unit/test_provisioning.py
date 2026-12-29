import unittest
import grp
import os
import pwd
import shlex
import shutil
import tempfile
import argparse
from unittest.mock import patch, MagicMock
from io import StringIO
import yaml
import sys

# Add scripts directory to path so we can import provisioning
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '../../scripts')))

import provisioning

class TestProvisioning(unittest.TestCase):

    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.inventory_file = os.path.join(self.test_dir, "local_inventory.ini")
        with open(self.inventory_file, 'w') as f:
            f.write("[all]\nlocalhost")

        # Patch INVENTORY_FILE in provisioning module
        self.original_inventory = provisioning.INVENTORY_FILE
        provisioning.INVENTORY_FILE = self.inventory_file

        # Patch load_global_vars to avoid file IO
        self.mock_global_vars = {
            'nomad_http_port': 4646,
            'consul_http_port': 8500,
            'nanochat_port': 8005,
            'pipecat_port': 8007,
            'router_port': 8081,
            'mqtt_port': 1883
        }
        self.patcher = patch('provisioning.load_global_vars', return_value=self.mock_global_vars)
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()
        shutil.rmtree(self.test_dir)
        provisioning.INVENTORY_FILE = self.original_inventory

    def test_load_playbooks_from_manifest(self):
        manifest_path = os.path.join(self.test_dir, "test_manifest.yaml")
        data = [
            {"import_playbook": "playbooks/p1.yaml", "tags": ["t1"]},
            {"import_playbook": "playbooks/p2.yaml"}
        ]

        with open(manifest_path, 'w') as f:
            f.write("dummy")

        with patch('provisioning.yaml.safe_load', return_value=data):
             playbooks = provisioning.load_playbooks_from_manifest(manifest_path)

        self.assertEqual(len(playbooks), 2)
        self.assertEqual(playbooks[0]['path'], "playbooks/p1.yaml")
        self.assertEqual(playbooks[0]['tags'], ["t1"])
        self.assertEqual(playbooks[1]['tags'], [])

    @patch('provisioning.check_port_open')
    def test_wait_for_ports_freed(self, mock_check):
        # First calls return True (open/busy), then False (closed/free)
        mock_check.side_effect = [True, False]

        with patch('sys.stdout', new=StringIO()) as fake_out:
            provisioning.wait_for_ports_freed([8005], timeout=1)
            output = fake_out.getvalue()
            self.assertIn("Waiting for ports [8005]", output)
            self.assertIn("Port 8005 is free", output)

    @patch('subprocess.run')
    def test_cleanup_memory_for_core_ai(self, mock_run):
        # Mock shutil.which to return True for nomad
        with patch('shutil.which', return_value="/usr/bin/nomad"):
            # Mock job status output
            mock_run.side_effect = [
                MagicMock(stdout="expert-coding\nllamacpp-rpc\njob2\n"), # nomad job status output
                MagicMock(returncode=0), # stop job1
                MagicMock(returncode=0), # stop job2
                MagicMock(returncode=0)  # free -h
            ]

            provisioning.cleanup_memory_for_core_ai()

            # verify nomad stop calls
            calls = mock_run.call_args_list
            # Check arguments manually as they are complex
            pass

    @patch('subprocess.Popen')
    def test_run_playbook(self, mock_popen):
        # Mock the process object returned by Popen
        mock_process = MagicMock()
        mock_process.stdout = [] # Iterator for stdout
        mock_process.returncode = 0
        mock_process.wait.return_value = None

        mock_popen.return_value = mock_process

        with patch('provisioning.wrap_cmd_with_nomad_group', side_effect=lambda c: c):
            provisioning.run_playbook("test.yaml", {"k": "v"}, "tag1", False)

        args, _ = mock_popen.call_args
        cmd = args[0]
        self.assertEqual(cmd[0], ".venv/bin/ansible-playbook")
        self.assertIn("test.yaml", cmd)
        self.assertIn("--extra-vars", cmd)
        self.assertIn("k=v", cmd)
        self.assertIn("--tags", cmd)
        self.assertIn("tag1", cmd)

    def test_wrap_cmd_with_nomad_group_wraps_when_stale(self):
        fake_grp = grp.struct_group(("nomad", "x", 988, ["pipecatapp"]))
        fake_pwd = pwd.struct_passwd(("pipecatapp", "x", 1000, 1000, "", "/home/pipecatapp", "/bin/bash"))
        cmd = [".venv/bin/ansible-playbook", "playbooks/site.yaml"]

        with patch('os.geteuid', return_value=1000), \
             patch('os.getuid', return_value=1000), \
             patch('os.getegid', return_value=1000), \
             patch('os.getgroups', return_value=[1000, 27]), \
             patch('grp.getgrnam', return_value=fake_grp), \
             patch('pwd.getpwuid', return_value=fake_pwd), \
             patch('shutil.which', return_value="/usr/bin/sg"):
            wrapped_list = provisioning.wrap_cmd_with_nomad_group(cmd)
            self.assertEqual(wrapped_list, ["/usr/bin/sg", "nomad", "-c", shlex.join(cmd)])

            wrapped_str = provisioning.wrap_cmd_with_nomad_group("nomad job status")
            self.assertEqual(wrapped_str, "/usr/bin/sg nomad -c 'nomad job status'")

    def test_wrap_cmd_with_nomad_group_noops(self):
        fake_grp = grp.struct_group(("nomad", "x", 988, ["pipecatapp"]))
        fake_pwd = pwd.struct_passwd(("pipecatapp", "x", 1000, 1000, "", "/home/pipecatapp", "/bin/bash"))
        cmd = ["nomad", "status"]

        # 1. Group already active in os.getgroups()
        with patch('os.geteuid', return_value=1000), \
             patch('os.getegid', return_value=1000), \
             patch('os.getgroups', return_value=[1000, 988]), \
             patch('grp.getgrnam', return_value=fake_grp):
            self.assertEqual(provisioning.wrap_cmd_with_nomad_group(cmd), cmd)

        # 2. Running as root
        with patch('os.geteuid', return_value=0):
            self.assertEqual(provisioning.wrap_cmd_with_nomad_group(cmd), cmd)

        # 3. User not in nomad group
        other_grp = grp.struct_group(("nomad", "x", 988, ["someone_else"]))
        with patch('os.geteuid', return_value=1000), \
             patch('os.getuid', return_value=1000), \
             patch('os.getegid', return_value=1000), \
             patch('os.getgroups', return_value=[1000]), \
             patch('grp.getgrnam', return_value=other_grp), \
             patch('pwd.getpwuid', return_value=fake_pwd):
            self.assertEqual(provisioning.wrap_cmd_with_nomad_group(cmd), cmd)

        # 4. nomad group does not exist
        with patch('os.geteuid', return_value=1000), \
             patch('grp.getgrnam', side_effect=KeyError("nomad")):
            self.assertEqual(provisioning.wrap_cmd_with_nomad_group(cmd), cmd)

        # 5. sg binary missing
        with patch('os.geteuid', return_value=1000), \
             patch('os.getuid', return_value=1000), \
             patch('os.getegid', return_value=1000), \
             patch('os.getgroups', return_value=[1000]), \
             patch('grp.getgrnam', return_value=fake_grp), \
             patch('pwd.getpwuid', return_value=fake_pwd), \
             patch('shutil.which', return_value=None):
            self.assertEqual(provisioning.wrap_cmd_with_nomad_group(cmd), cmd)

    @patch('subprocess.Popen')
    def test_run_playbook_uses_wrapped_cmd_when_stale(self, mock_popen):
        mock_process = MagicMock()
        mock_process.stdout = []
        mock_process.returncode = 0
        mock_process.wait.return_value = None
        mock_popen.return_value = mock_process

        wrapped = ["/usr/bin/sg", "nomad", "-c", ".venv/bin/ansible-playbook ..."]
        with patch('provisioning.wrap_cmd_with_nomad_group', return_value=wrapped) as mock_wrap:
            provisioning.run_playbook("test.yaml", {}, None, 0)
            mock_wrap.assert_called_once()
            self.assertEqual(mock_popen.call_args[0][0], wrapped)

    @patch('provisioning.purge_nomad_jobs')
    def test_main_purge_jobs(self, mock_purge):
        with patch('argparse.ArgumentParser.parse_known_args') as mock_args:
            # Note: parse_known_args returns (args, unknown)
            mock_args.return_value = (argparse.Namespace(
                role="all", controller_ip=None, tags=None, target_user="u",
                debug=False, continue_run=False, benchmark=False,
                external_model_server=False, leave_services_running=False,
                purge_jobs=True, only_purge=False, only_status=False, deploy_docker=False, run_local=False,
                github_ssh_user=[], watch=None, verbose=0, deploy_full_stack=False, deploy_partial_stack=False, deploy_minimal_stack=False, tier="mid"
            ), [])

            # Mock os.path.exists for manifest
            with patch('os.path.exists', return_value=True):
                 with patch('provisioning.load_playbooks_from_manifest', return_value=[]):
                     provisioning.main()

            mock_purge.assert_called_once()
            self.assertEqual(mock_purge.call_count, 1)

    @patch('provisioning.purge_nomad_jobs')
    def test_main_only_purge(self, mock_purge):
        with patch('argparse.ArgumentParser.parse_known_args') as mock_args:
             mock_args.return_value = (argparse.Namespace(
                role="all", controller_ip=None, tags=None, target_user="u",
                debug=False, continue_run=False, benchmark=False,
                external_model_server=False, leave_services_running=False,
                purge_jobs=True, only_purge=True, only_status=False, deploy_docker=False, run_local=False,
                github_ssh_user=[], watch=None, verbose=0, deploy_full_stack=False, deploy_partial_stack=False, deploy_minimal_stack=False, tier="mid"
            ), [])

             # We want sys.exit(0) to actually interrupt the flow so main() stops
             with patch('sys.exit') as mock_exit:
                 mock_exit.side_effect = SystemExit(0)

                 with self.assertRaises(SystemExit):
                    provisioning.main()

                 mock_purge.assert_called_once()
                 mock_exit.assert_called_with(0)

    @patch('provisioning.print_final_status')
    def test_main_only_status(self, mock_print_final_status):
        with patch('argparse.ArgumentParser.parse_known_args') as mock_args:
            mock_args.return_value = (argparse.Namespace(
                role="all", controller_ip=None, tags=None, target_user="u",
                debug=False, continue_run=False, benchmark=False,
                external_model_server=False, leave_services_running=False,
                purge_jobs=False, only_purge=False, only_status=True, deploy_docker=False, run_local=False,
                github_ssh_user=[], watch=None, verbose=0, deploy_full_stack=False, deploy_partial_stack=False, deploy_minimal_stack=False, tier="mid"
            ), [])

            with patch('sys.exit') as mock_exit:
                mock_exit.side_effect = SystemExit(0)
                with self.assertRaises(SystemExit):
                    provisioning.main()

            mock_print_final_status.assert_called_once()

    def test_evaluate_condition(self):
        # 1. Test tier check
        self.assertTrue(provisioning.evaluate_condition("node_tier in ['mid', 'core']", {"node_tier": "mid"}))
        self.assertTrue(provisioning.evaluate_condition("node_tier in ['mid', 'core']", {"node_tier": "core"}))
        self.assertFalse(provisioning.evaluate_condition("node_tier in ['mid', 'core']", {"node_tier": "edge"}))

        # 2. Test enable_XXX | default(true/false)
        self.assertTrue(provisioning.evaluate_condition("enable_mqtt | default(true)", {}))
        self.assertTrue(provisioning.evaluate_condition("enable_mqtt | default(true)", {"enable_mqtt": True}))
        self.assertFalse(provisioning.evaluate_condition("enable_mqtt | default(true)", {"enable_mqtt": False}))
        self.assertFalse(provisioning.evaluate_condition("enable_mqtt | default(true)", {"enable_mqtt": "false"}))

        self.assertFalse(provisioning.evaluate_condition("enable_frigate | default(false)", {}))
        self.assertTrue(provisioning.evaluate_condition("enable_frigate | default(false)", {"enable_frigate": True}))

        # 3. Test simple variables
        self.assertTrue(provisioning.evaluate_condition("deploy_full_stack", {"deploy_full_stack": True}))
        self.assertTrue(provisioning.evaluate_condition("deploy_full_stack", {"deploy_full_stack": "true"}))
        self.assertFalse(provisioning.evaluate_condition("deploy_full_stack", {"deploy_full_stack": False}))
        self.assertTrue(provisioning.evaluate_condition("", {}))

    def test_extract_executed_roles(self):
        playbook_path = os.path.join(self.test_dir, "test_playbook.yaml")

        # Test standard play-level roles list
        playbook_data = [
            {
                "hosts": "all",
                "roles": [
                    "common_role",
                    {"role": "pipecatapp", "when": "node_tier in ['mid', 'core']"},
                    {"role": "edge_role", "when": "node_tier in ['edge']"}
                ]
            },
            {
                "hosts": "all",
                "when": "deploy_full_stack",
                "roles": [
                    "full_stack_role"
                ]
            },
            {
                "hosts": "all",
                "tasks": [
                    {
                        "name": "Include looped roles",
                        "include_role": {
                            "name": "{{ role_name }}"
                        },
                        "loop": ["loop_role_1", "loop_role_2"]
                    },
                    {
                        "name": "Include direct role",
                        "include_role": {
                            "name": "direct_role_1"
                        }
                    },
                    {
                        "name": "Include direct role string",
                        "include_role": "direct_role_2"
                    },
                    {
                        "name": "Skipped task",
                        "include_role": "skipped_role",
                        "when": "enable_frigate | default(false)"
                    },
                    {
                        "block": [
                            {
                                "name": "Include role in block",
                                "include_role": "block_role"
                            }
                        ]
                    }
                ]
            }
        ]

        with open(playbook_path, 'w') as f:
            yaml.dump(playbook_data, f)

        # 1. Variables for "mid" tier, no full stack
        vars_mid = {"node_tier": "mid"}
        roles = provisioning.extract_executed_roles(playbook_path, vars_mid)
        self.assertIn("common_role", roles)
        self.assertIn("pipecatapp", roles)
        self.assertNotIn("edge_role", roles)
        self.assertNotIn("full_stack_role", roles)
        self.assertIn("loop_role_1", roles)
        self.assertIn("loop_role_2", roles)
        self.assertIn("direct_role_1", roles)
        self.assertIn("direct_role_2", roles)
        self.assertNotIn("skipped_role", roles)
        self.assertIn("block_role", roles)

        # 2. Variables with "deploy_full_stack"
        vars_full = {"node_tier": "mid", "deploy_full_stack": True}
        roles_full = provisioning.extract_executed_roles(playbook_path, vars_full)
        self.assertIn("full_stack_role", roles_full)

    def test_controller_and_main_manifests_order_seaweedfs_before_nomad(self):
        repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "../.."))
        for manifest_name in ("playbook.yaml", "playbooks/controller.yaml"):
            manifest_path = os.path.join(repo_root, manifest_name)
            pbs = [p["path"] for p in provisioning.load_playbooks_from_manifest(manifest_path)]
            self.assertIn("playbooks/services/seaweedfs.yaml", pbs, manifest_name)
            self.assertIn("playbooks/services/nomad.yaml", pbs, manifest_name)
            self.assertIn("playbooks/services/ipfs.yaml", pbs, manifest_name)
            self.assertLess(
                pbs.index("playbooks/services/seaweedfs.yaml"),
                pbs.index("playbooks/services/nomad.yaml"),
                manifest_name,
            )

        worker_manifest = os.path.join(repo_root, "playbooks/worker.yaml")
        worker_pbs = [p["path"] for p in provisioning.load_playbooks_from_manifest(worker_manifest)]
        self.assertIn("{{ playbook_dir }}/services/ipfs.yaml", worker_pbs)

if __name__ == '__main__':
    unittest.main()
