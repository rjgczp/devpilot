import hashlib
import importlib.util
import json
from pathlib import Path
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[2]


def load(name,path):
    spec=importlib.util.spec_from_file_location(name,path);m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);return m


class ImageContent(unittest.TestCase):
    def test_allowlist_is_exact_official_oci_digest_chain_not_tags(self):
        pre=load('release_content',ROOT/'deploy/release/preflight.py')
        ops=load('restore_content',ROOT/'deploy/private-lite/dbops.py')
        base=Path(__file__).with_name('fixtures')
        raw=(base/'pg18-index.json').read_bytes();index=json.loads(raw)
        digest='sha256:'+hashlib.sha256(raw).hexdigest()
        self.assertEqual(digest,pre.PG18.split('@')[1]);expected={digest}
        for arch in ['amd64','arm64']:
            item=next(x for x in index['manifests'] if x['platform'].get('architecture')==arch and x['platform'].get('os')=='linux')
            raw=(base/('pg18-'+arch+'.json')).read_bytes()
            self.assertEqual('sha256:'+hashlib.sha256(raw).hexdigest(),item['digest'])
            expected.update([item['digest'],json.loads(raw)['config']['digest']])
        self.assertEqual(pre.PG18_CONTENT_IDS,expected)
        self.assertEqual(ops.RESTORE_PG18_IDS,expected)

    def test_unknown_role_grantor_cannot_be_silently_replayed(self):
        ops=load('restore_grantor',ROOT/'deploy/private-lite/dbops.py')
        raw=b'GRANT devpilot_scheduler_api TO devpilot_private_app WITH INHERIT TRUE GRANTED BY other_admin;\n'
        with patch.object(ops,'run') as run:
            with self.assertRaisesRegex(RuntimeError,'grantor'):ops.restore_roles('disposable',raw)
            run.assert_not_called()

    def test_restore_production_identity_rejected_before_any_write(self):
        ops=load('restore_boundary',ROOT/'deploy/private-lite/dbops.py')
        with patch.object(ops,'inspect',return_value=dict(Id='production')):
            with self.assertRaisesRegex(RuntimeError,'production restore'):
                ops.restore_target(dict(pg_container='production'),'some-alias')


if __name__=='__main__':unittest.main()
