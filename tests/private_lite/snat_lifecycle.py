#!/usr/bin/env python3
"""One new SNAT-to-signed-release integration, only inside an owned no-upstream daemon."""
import argparse
import datetime
import importlib.util
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import time

ROOT=Path(__file__).resolve().parents[2]
spec=importlib.util.spec_from_file_location('lite_lifecycle',ROOT/'tests/private_lite/lifecycle.py')
lite=importlib.util.module_from_spec(spec);spec.loader.exec_module(lite)
sys.path.insert(0,str(ROOT/'runtime/private_lite'))
import bootstrap
from egress import HostFilter
from namespace import NamespaceExecutor


def local(*args,data=None):
    p=subprocess.run(args,input=data,capture_output=True,timeout=5)
    if p.returncode:raise RuntimeError('owned SNAT command failed: '+args[0])
    return p.stdout


class SNATHarness(lite.LiteHarness):
    def __init__(self,*args):
        super().__init__(*args,case='allow');self.path_verified=False

    def run(self,cmd,data=None):
        if cmd[:3]==['docker','network','create'] and '--internal' in cmd and '--ipv6' in cmd:
            cmd=cmd[:-1]+['--subnet=172.28.42.0/24','--subnet=fd70:300::/64',cmd[-1]]
        return super().run(cmd,data)

    def control_command(self,*args,**kwargs):
        cmd=super().control_command(*args,**kwargs)
        if kwargs.get('source'):
            # Native builder uses /src; retain the actual frozen source tree.
            i=cmd.index('--entrypoint');cmd[i:i]=['-v',str(ROOT)+':/src:ro']
        return cmd

    def receiver_source(self):
        data=super().receiver_source();needle=b"event('get', target=local[0]"
        assert data.count(needle)==1
        # Reuse the accepted stream witness; joint_receiver normally closes
        # after headers and would not demonstrate an established TCP flow.
        original=(ROOT/'tests/scheduler/network_receiver.py').read_bytes()
        start=original.index(b"        if data.startswith(b'GET /fixture/stream")
        end=original.index(b"        event('get',",start)
        data=data.replace(b"        "+needle,original[start:end]+b"        "+needle)
        return data.replace(needle,b"event('get', peer=peer[0], target=local[0]")

    def peer_to_owned_root(self,cid,inside,outside):
        pid=json.loads(self.run(['docker','inspect',cid]))[0]['State']['Pid']
        assert pid>1
        # Allocate from the trusted owned root into the less-privileged namespace.
        # Do not give a helper SYS_PTRACE/SYS_ADMIN merely to open root PID1's NS.
        local('ip','link','add',outside,'type','veth','peer','name',inside,'netns',str(pid))

    def make_fence(self):
        p=subprocess.run(['docker','exec',self.edge,'nft','-j','list','table','inet',self.fence],capture_output=True,timeout=3)
        if p.returncode==0:bootstrap.verify(p.stdout,self.fence)
        else:self.exec(self.edge,'nft','-f','-',data=bootstrap.script(self.fence).encode())

    def ordinary_nat(self):
        gateway=next(v['Gateway'] for v in json.loads(local('docker','network','inspect','bridge'))[0]['IPAM']['Config'] if ':' not in v.get('Gateway',':'))
        code="import socket,sys;s=socket.create_connection((sys.argv[1],24443),2);s.sendall(b'x');assert s.recv(1)==b'x'"
        self.run(['docker','run','--rm','--network','bridge','--user','65534:65534','--cap-drop','ALL',
                  '--read-only','--entrypoint','python3','devpilot-scheduler-fixture','-c',code,gateway])

    def timeout_path(self):
        # No business Run exists yet. These cap0 packet witnesses are not a
        # Supervisor, release receipt, or substitute for the lifecycle below.
        pid=json.loads(self.run(['docker','inspect',self.edge]))[0]['State']['Pid']
        inode=self.exec(self.edge,'readlink','/proc/self/ns/net').decode().strip()
        pending=HostFilter(None,'snat-preflight','lite0','198.18.2.2','1.1.1.1','93.184.216.34','wan0')
        executor=NamespaceExecutor(pid,inode,['lite0','wan0'],pending.tables)
        f=HostFilter(executor.run,'snat-preflight','lite0','198.18.2.2','1.1.1.1','93.184.216.34','wan0')
        actor=None
        def denied():
            code="import socket\ntry:s=socket.create_connection(('93.184.216.34',443),.3)\nexcept OSError:pass\nelse:raise SystemExit('unexpected permit')"
            self.run(['docker','exec','--user','65534:65534',self.holder,'python3','-c',code])
        try:
            denied();f.install();denied()
            f.check();self.exec(self.edge,'nft','delete','table','inet',self.fence);denied()
            until=(datetime.datetime.now(datetime.timezone.utc)+datetime.timedelta(seconds=6)).isoformat()
            f.grant(until,True)
            code="""import socket,ssl,sys,json
ctx=ssl.create_default_context(cadata=sys.argv[1]);s=ctx.wrap_socket(socket.create_connection(('93.184.216.34',443),1),server_hostname=sys.argv[2]);s.settimeout(1)
s.sendall(('GET /fixture/stream HTTP/1.1\\r\\nHost: '+sys.argv[2]+'\\r\\n\\r\\n').encode());assert s.recv(4096).startswith(b'HTTP/1.1 200')
s.sendall(b'before-stop\\n');print('ready',flush=True);sys.stdin.readline()
try:s.sendall(b'after-stop\\n')
except OSError:pass
try:other=socket.create_connection(('93.184.216.34',443),.3)
except OSError:print('new-denied',flush=True)
else:raise SystemExit('expired permit connected')
s.close()
"""
            actor=subprocess.Popen(['docker','exec','-i','--user','65534:65534',self.holder,'python3','-u','-c',code,self.certificate,lite.a.HOST],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
            assert select.select([actor.stdout],[],[],4)[0] and actor.stdout.readline()==b'ready\n'
            assert any(v.get('peer')=='198.18.4.1' for v in self.events('accept')),'receiver did not see SNAT address'
            time.sleep(4.5)  # real expiry; original grant subtracts its 2s margin
            actor.stdin.write(b'go\n');actor.stdin.flush()
            assert select.select([actor.stdout],[],[],2)[0] and actor.stdout.readline()==b'new-denied\n'
            assert actor.wait(timeout=2)==0;time.sleep(.4)
            frames=self.events('stream_frame')
            assert any(v['frame']=='before-stop' for v in frames) and not any(v['frame']=='after-stop' for v in frames)
            denied();self.ordinary_nat()
            self.record('snat-timeout',dict(default_deny_before_allow=True,receiver_peer='198.18.4.1',real_timeout=True,established_and_new_denied=True,ordinary_docker_nat_unchanged=True,business_run=False))
        finally:
            if actor is not None and actor.poll() is None:actor.kill();actor.wait(timeout=2)
            if actor is not None:(self.dest/'snat-stream.stderr').write_bytes(actor.stderr.read())
            self.make_fence()
            f.close()
            # The diagnostic actor shares the persistent holder, unlike a real
            # Probe whose namespace is retired by the original Supervisor.
            # Destroy only its orphaned test sockets before any future grant.
            self.exec(self.holder,'ss','-K','dst','93.184.216.34','dport','=','443')
            f.retire();executor.close()

    def pg_operation(self,instance,op,payload,selected,mode):
        result=super().pg_operation(instance,op,payload,selected,mode)
        if op=='service-config':
            c=json.loads(self.config.read_text());self.edge=c['lite']['host_container'];self.holder=c['target_container']
            self.fence=bootstrap.table_name(c['runtime_id']);self.make_fence()
            self.exec(self.edge,'ip','link','delete','wan0')
            self.peer_to_owned_root(self.edge,'wan0','snat_in')
            self.peer_to_owned_root(self.receiver,'edge0','snat_out')
            for cid,dev,ip in [(self.edge,'wan0','198.18.3.1'),(self.receiver,'edge0','198.18.4.2')]:
                self.exec(cid,'ip','addr','add',ip+'/30','dev',dev);self.exec(cid,'ip','link','set',dev,'up')
            for dev,ip in [('snat_in','198.18.3.2'),('snat_out','198.18.4.1')]:
                local('ip','addr','add',ip+'/30','dev',dev);local('ip','link','set',dev,'up')
            for ip in ['1.1.1.1','93.184.216.34']:
                # Replacing wan0 also removed its old host routes.
                self.exec(self.edge,'ip','route','add',ip+'/32','via','198.18.3.2','dev','wan0')
                local('ip','route','add',ip+'/32','via','198.18.4.2','dev','snat_out')
            # Conntrack un-SNAT restores the holder destination on replies.
            # The owned host needs this exact return host route, not a default.
            local('ip','route','add','198.18.2.2/32','via','198.18.3.1','dev','snat_in')
            for ip in ['1.1.1.1','93.184.216.34']:
                assert json.loads(self.exec(self.edge,'ip','-j','route','get',ip))[0]['dev']=='wan0'
                assert json.loads(local('ip','-j','route','get',ip))[0]['dev']=='snat_out'
            assert json.loads(local('ip','-j','route','get','198.18.2.2'))[0]['dev']=='snat_in'
            # No receiver route to 198.18.2.0/30: the reply requires actual SNAT.
            local('nft','-f','-',data=b'table ip dpl_first_snat {\n chain post {\n type nat hook postrouting priority 100; policy accept;\n iifname "snat_in" oifname "snat_out" ip saddr 198.18.2.2 ip daddr . tcp dport { 1.1.1.1 . 53, 93.184.216.34 . 443 } counter masquerade\n }\n}\n')
            # Only the new isolated daemon's own chain. Never production Docker.
            local('iptables','-N','DPL-FIRST-PATH')
            for ip,port in [('1.1.1.1','53'),('93.184.216.34','443')]:
                local('iptables','-A','DPL-FIRST-PATH','-i','snat_in','-o','snat_out','-s','198.18.2.2','-d',ip,'-p','tcp','--dport',port,'-j','ACCEPT')
                local('iptables','-A','DPL-FIRST-PATH','-i','snat_out','-o','snat_in','-d','198.18.2.2','-s',ip,'-p','tcp','--sport',port,'-m','conntrack','--ctstate','ESTABLISHED','-j','ACCEPT')
            local('iptables','-I','DOCKER-USER','1','-j','DPL-FIRST-PATH')
            c['lite']['bootstrap_table']=self.fence;self.config.write_text(json.dumps(c))
            self.timeout_path()
        elif op=='service-stop' and hasattr(self,'fence'):
            # Start/restart must re-establish DROP before the original startup.
            try:self.exec(self.edge,'nft','-j','list','table','inet',self.fence)
            except Exception:self.make_fence()
        elif op=='service-lose-supervisor':
            owners=list(self.state.glob('*.owner.json'))
            assert any(not (self.state/(json.loads(v.read_text())['line']['run_id']+'.database-accepted')).exists() for v in owners)
            local('nft','-j','list','table','ip','dpl_first_snat')
            try:self.retire_path()
            except AssertionError:pass
            else:raise AssertionError('unknown physical acceptance retired the path')
            self.record('snat-release-held',dict(unknown_sql_acceptance=True,path_retired=False,receipt_file_alone_is_not_acceptance=True))
            self.make_fence()
        elif op=='service-assert':
            gets=self.events('get');assert len(gets)==3 and all(v.get('peer')=='198.18.4.1' for v in gets)
            self.ordinary_nat();self.path_verified=True
            self.record('snat-complete',dict(gets=3,all_receiver_peers_snat=True,original_physical_acceptances=3,ordinary_docker_nat_unchanged=True))
            self.retire_path()
        return result

    def retire_path(self):
        # service-assert is reached only after the original Go coordinator's
        # PG18 physical-acceptance checks and signed Supervisor recovery.
        # A receipt file without the original acceptance/recovery cannot pass.
        for p in self.state.glob('*.owner.json'):
            run=json.loads(p.read_text())['line']['run_id']
            assert all((self.state/(run+suffix)).exists() for suffix in ['.receipt','.database-accepted','.recovered'])
        local('iptables','-D','DOCKER-USER','-j','DPL-FIRST-PATH')
        local('iptables','-F','DPL-FIRST-PATH');local('iptables','-X','DPL-FIRST-PATH')
        local('nft','delete','table','ip','dpl_first_snat')
        local('ip','link','delete','snat_in');local('ip','link','delete','snat_out')
        self.ordinary_nat()
        self.record('snat-retired',dict(original_sql_physical_acceptance_before_teardown=True,owned_links_removed=True))


def main():
    p=argparse.ArgumentParser();p.add_argument('--tools',type=Path,required=True);p.add_argument('--evidence',type=Path,required=True);a=p.parse_args()
    assert sys.platform=='linux' and Path('/.dockerenv').exists() and os.environ.get('DEVPILOT_SNAT_LAB')=='owned-no-upstream'
    assert not Path('/home/ubuntu/devpilot-mvp').exists()
    for family in ['-4','-6']:assert not json.loads(local('ip',family,'-j','route','show','default'))
    import periodic91
    # Outer importer verifies the official OCI index/config/layers before load.
    periodic91.PG=os.environ['SNAT_PG_IMAGE_ID']
    h=SNATHarness(a.evidence.resolve(),a.tools.resolve(),'normal')
    try:h.pg(a.tools/'approved-pg.test','normal')
    finally:h.close()


if __name__=='__main__':main()
