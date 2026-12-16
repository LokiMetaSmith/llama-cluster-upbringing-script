import base64
import json
import os
import stat
import sys
import unittest
from unittest.mock import MagicMock, patch

# Mock fuse module before importing unified_fs_agent
mock_fuse = MagicMock()
mock_fuse.FUSE = MagicMock()
mock_fuse.FuseOSError = Exception
class DummyOperations:
    pass

class DummyLoggingMixIn:
    pass

mock_fuse.Operations = DummyOperations
mock_fuse.LoggingMixIn = DummyLoggingMixIn
sys.modules['fuse'] = mock_fuse

# Add unified_fs agent path to sys.path
agent_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), '../../ansible/roles/unified_fs/files'))
if agent_dir not in sys.path:
    sys.path.insert(0, agent_dir)

import unified_fs_agent

class TestUnifiedFSAgent(unittest.TestCase):
    def test_datacache(self):
        cache = unified_fs_agent.DataCache(ttl=1)
        cache.set("key1", "val1")
        self.assertEqual(cache.get("key1"), "val1")
        self.assertIsNone(cache.get("key2"))

    @patch('requests.get')
    def test_consul_backend(self, mock_get):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"service1": []}
        mock_get.return_value = mock_resp

        backend = unified_fs_agent.ConsulBackend(base_url="http://localhost:8500/v1")
        services = backend.readdir('/services')
        self.assertIn("service1", services)

    @patch('requests.get')
    def test_memory_backend(self, mock_get):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = [{"event": "test"}]
        mock_get.return_value = mock_resp

        backend = unified_fs_agent.MemoryBackend(base_url="http://localhost:8000")
        events = backend.readdir('/events')
        self.assertEqual(events, ['recent.json'])

    def test_unified_fs_readdir(self):
        ufs = unified_fs_agent.UnifiedFS(root_storage="/tmp")
        root_dirs = ufs.readdir('/', None)
        self.assertIn('consul', root_dirs)
        self.assertIn('memory', root_dirs)
        self.assertIn('fs', root_dirs)

    def test_fusepy_fallback_import(self):
        import importlib
        with patch.dict('sys.modules', {'fuse': None, 'fusepy': mock_fuse}):
            # Verify reloading or importing succeeds with fusepy
            import unified_fs_agent as ufs_mod
            self.assertTrue(hasattr(ufs_mod, 'FUSE'))

    @patch('requests.get')
    def test_unified_model_record_readable_via_consul_kv_fuse(self, mock_get):
        record = {
            "model_id": "llama3-8b-q4",
            "cid": "QmTestCid",
            "web_seeds": ["http://10.0.0.5:8092/ipfs/QmTestCid"],
        }
        payload_bytes = json.dumps(record).encode("utf-8")
        b64_payload = base64.b64encode(payload_bytes).decode("ascii")

        def fake_get(url, timeout=2):
            resp = MagicMock()
            if "/v1/kv/models/unified/?keys=true" in url:
                resp.status_code = 200
                resp.json.return_value = ["models/unified/llama3-8b-q4"]
            elif "/v1/kv/models/unified/llama3-8b-q4/?keys=true" in url:
                resp.status_code = 404
                resp.json.return_value = []
            elif url.endswith("/v1/kv/models/unified/llama3-8b-q4"):
                resp.status_code = 200
                resp.json.return_value = [{"Value": b64_payload}]
            else:
                resp.status_code = 404
                resp.json.return_value = []
            return resp

        mock_get.side_effect = fake_get
        ufs = unified_fs_agent.UnifiedFS(root_storage="/tmp")

        entries = ufs.readdir('/consul/kv/models/unified', None)
        self.assertIn('llama3-8b-q4', entries)

        attrs = ufs.getattr('/consul/kv/models/unified/llama3-8b-q4')
        self.assertTrue(stat.S_ISREG(attrs['st_mode']))
        self.assertEqual(attrs['st_size'], len(payload_bytes))

        data = ufs.read('/consul/kv/models/unified/llama3-8b-q4', 4096, 0, None)
        self.assertEqual(data, payload_bytes)
        self.assertEqual(json.loads(data.decode("utf-8"))["cid"], "QmTestCid")

        calls_after_first_read = mock_get.call_count
        cached_data = ufs.read('/consul/kv/models/unified/llama3-8b-q4', 4096, 0, None)
        self.assertEqual(cached_data, payload_bytes)
        self.assertEqual(mock_get.call_count, calls_after_first_read)

if __name__ == '__main__':
    unittest.main()
