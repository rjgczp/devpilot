import copy
import importlib.util
import tempfile
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'runtime/private_lite'))
import bootstrap


class Bootstrap(unittest.TestCase):
    def test_exact_default_drop_only_and_owned_name(self):
        name=bootstrap.table_name('pilot')
        table=dict(family='inet',name=name,handle=1)
        chain=dict(family='inet',table=name,name='forward',type='filter',hook='forward',prio=-150,policy='drop',handle=2)
        rows=[dict(table=table),dict(chain=chain)]
        bootstrap.verify(json.dumps(dict(nftables=rows)),name)
        self.assertIn('policy drop',bootstrap.script(name))
        for key,value in [('policy','accept'),('prio',0),('hook','input'),('table','foreign')]:
            bad=copy.deepcopy(rows);bad[1]['chain'][key]=value
            with self.subTest(key=key),self.assertRaises(ValueError):bootstrap.verify(json.dumps(dict(nftables=bad)),name)
        for bad in [[],rows+[dict(rule={})],rows[:1]]:
            with self.assertRaises(ValueError):bootstrap.verify(json.dumps(dict(nftables=bad)),name)
        with self.assertRaises(ValueError):bootstrap.script(name+'; flush ruleset')

    def test_production_identity_profile_is_explicit_and_needs_fence(self):
        path=Path(__file__).resolve().parents[2]/'runtime/private_lite/launcher.py'
        spec=importlib.util.spec_from_file_location('lite_profile_test',path)
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        runtime=object.__new__(module.LiteRuntime);runtime.c={}
        self.assertFalse(runtime.bound_login())
        runtime.c={'login_profile':'production'};self.assertTrue(runtime.bound_login())
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'config';p.write_text(json.dumps(dict(mode='private-lite',enabled=True,runtime_id='pilot',login_profile='production',lite=dict(resolver='1.1.1.1',host_container='a'*64,host_interface='lite0',uplink_interface='wan0',source='198.18.2.2'))));p.chmod(0o600)
            with self.assertRaisesRegex(RuntimeError,'fence'):module.load(p)


if __name__=='__main__':unittest.main()
