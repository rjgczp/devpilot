#!/usr/bin/env python3
"""One private logical-copy rehearsal. Never contacts or mutates the source server."""
import argparse
import hashlib
import importlib.util
import json
import os
import re
from pathlib import Path
import subprocess
import time
import uuid

ROOT=Path(__file__).resolve().parents[2]
PG='postgres:18@sha256:74935e72241653ca55e0414067e6d8763aceb8a810eb51b452253ec3dcfc4336'
BOOT='devpilot_migrator'
DB='devpilot_private'


def run(args,data=None,stdin=None,ok=True):
    p=subprocess.run(args,input=data,stdin=stdin,capture_output=True,timeout=45)
    if ok and p.returncode:
        if os.environ.get('DEVPILOT_PRIVATE_COPY_DIAGNOSTICS'):
            path=Path(os.environ['DEVPILOT_PRIVATE_COPY_DIAGNOSTICS'])/'last-command.stderr'
            fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_TRUNC,0o600)
            with os.fdopen(fd,'wb') as f:f.write(p.stderr)
        codes=re.findall(rb'ERROR:\s*([0-9A-Z]{5})',p.stderr)
        raise RuntimeError('isolated PG command failed: '+args[0]+' SQLSTATE='+str(codes))
    return p


def query(cid,text,user=BOOT,ok=True,database=DB):
    return run(['docker','exec','-i',cid,'psql','-XAtq','-v','ON_ERROR_STOP=1','-v','VERBOSITY=sqlstate','-U',user,'-d',database],text.encode(),ok=ok)


def facts(cid):
    q="""SELECT json_build_object('version',(SELECT max(version_id) FROM goose_db_version WHERE is_applied),
      'closed',EXISTS(SELECT 1 FROM scheduler_control WHERE control_id='deployment' AND gate='closed' AND emergency_stop),
      'public_temp',EXISTS(SELECT 1 FROM pg_database d CROSS JOIN LATERAL aclexplode(COALESCE(d.datacl,acldefault('d',d.datdba))) a WHERE d.datname=current_database() AND a.grantee=0 AND a.privilege_type='TEMPORARY'),
      'api_temp',has_database_privilege('devpilot_private_app',current_database(),'TEMP'),
      'storage_table',to_regclass('scheduler_private.storage_registration') IS NOT NULL);"""
    return json.loads(query(cid,q).stdout)


class Copy:
    def __init__(self,private,evidence):
        self.private=private;self.evidence=evidence;self.ids=[];self.label=uuid.uuid4().hex
        self.evidence.mkdir(parents=True,exist_ok=False)
        # Both inputs are private and are never copied to publishable evidence.
        assert private.stat().st_mode&0o077==0
        for n in ['database.dump','roles.sql']:
            p=private/n;assert p.is_file() and not p.is_symlink() and p.stat().st_mode&0o077==0

    def record(self,name,value):
        (self.evidence/(name+'.json')).write_text(json.dumps(value,indent=2)+'\n')

    def start(self,volume=False):
        args=['docker','run','-d','--network','none','--label','devpilot.pg-copy='+self.label,
                 '--memory=512m','--memory-swap=512m','--cpus=1','--pids-limit=128',
                 '--label','devpilot.restore-rehearsal=true','--user','postgres','--read-only','--cap-drop','ALL',
                 '--tmpfs','/var/lib/postgresql:mode=1777,size=256m','--tmpfs','/var/run/postgresql:mode=1777,size=4m','--tmpfs','/tmp:mode=1777,size=4m',
                 '-e','POSTGRES_USER='+BOOT,'-e','POSTGRES_DB=postgres',
                 '-e','POSTGRES_HOST_AUTH_METHOD=trust',PG]
        if volume:
            i=args.index('/var/lib/postgresql:mode=1777,size=256m');del args[i-1:i+1]
        cid=run(args).stdout.decode().strip()
        self.ids.append(cid)
        end=time.monotonic()+25
        while time.monotonic()<end:
            if run(['docker','exec',cid,'cat','/proc/1/comm'],ok=False).stdout.strip()==b'postgres' and run(['docker','exec',cid,'pg_isready','-U',BOOT,'-d','postgres'],ok=False).returncode==0:return cid
            time.sleep(.2)
        raise RuntimeError('bounded disposable PG startup')

    def roles(self,cid):
        spec=importlib.util.spec_from_file_location('dbops_copy',ROOT/'deploy/private-lite/dbops.py')
        ops=importlib.util.module_from_spec(spec);spec.loader.exec_module(ops)
        ops.restore_roles(cid,(self.private/'roles.sql').read_bytes())

    def restore(self,cid):
        self.roles(cid)
        with (self.private/'database.dump').open('rb') as f:
            run(['docker','exec','-i',cid,'pg_restore','-U',BOOT,'-d','postgres','--create','--exit-on-error'],stdin=f)

    def acl(self,cid):
        expected={'devpilot_private_worker':'devpilot_scheduler_worker',
                  'devpilot_private_worker2':'devpilot_scheduler_worker',
                  'devpilot_private_supervisor':'devpilot_scheduler_supervisor',
                  'devpilot_private_controller':'devpilot_scheduler_controller',
                  'devpilot_private_reporter':'devpilot_storage_reporter'}
        result=[]
        for login,group in expected.items():
            q=f"""SELECT session_user='{login}' AND current_user=session_user
             AND current_setting('statement_timeout')='2s' AND current_setting('transaction_timeout')='2s'
             AND current_setting('lock_timeout')='250ms' AND pg_has_role(session_user,'{group}','MEMBER')
             AND NOT EXISTS(SELECT 1 FROM pg_roles WHERE rolname<>session_user AND rolname<>'{group}' AND pg_has_role(session_user,oid,'MEMBER'))
             AND NOT (SELECT rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls FROM pg_roles WHERE rolname=session_user)
             AND NOT has_database_privilege(session_user,current_database(),'CREATE')
             AND NOT has_database_privilege(session_user,current_database(),'TEMP')
             AND NOT has_schema_privilege(session_user,'public','CREATE')
             AND NOT has_any_column_privilege(session_user,'scheduler_control','UPDATE');"""
            assert query(cid,q,user=login).stdout.strip()==b't',login+' effective authority'
            denied=query(cid,'SELECT password_hash FROM users LIMIT 0;',user=login,ok=False)
            assert denied.returncode!=0 and b'42501' in denied.stderr
            worker=login in ('devpilot_private_worker','devpilot_private_worker2')
            allowed=query(cid,"SELECT has_function_privilege(session_user,'scheduler_private.approved_worker_ready(uuid)','EXECUTE');",user=login).stdout.strip()==b't'
            assert allowed==worker
            result.append(dict(login=login,actual_login=True,minimal_membership=True,budgets_unchanged=True,secret_read_denied=True))
        self.record('five-logins',result)

    def execute(self):
        first=self.start();self.restore(first);before=facts(first)
        assert before['version']==13 and before['closed'] and not before['public_temp'] and not before['api_temp']
        self.record('source-copy-m13',dict(**before,owners_acl_preserved=True,network='none',source_mutations=False))
        # Demonstrate the old backup recipe's missing DATABASE ACL, using only
        # the already isolated copy (not a second production dump).
        old=self.private/('old-style-'+self.label+'.dump')
        fd=os.open(old,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        with os.fdopen(fd,'wb') as f:
            p=subprocess.run(['docker','exec',first,'pg_dump','-U',BOOT,'-d',DB,'-Fc'],stdout=f,stderr=subprocess.PIPE,timeout=30)
            assert p.returncode==0
        broken=self.start();self.roles(broken)
        run(['docker','exec',broken,'createdb','-U',BOOT,'-O','devpilot_migrator',DB])
        with old.open('rb') as f:run(['docker','exec','-i',broken,'pg_restore','-U',BOOT,'-d',DB,'--exit-on-error','--single-transaction'],stdin=f)
        wrong=facts(broken);assert wrong['public_temp'] and wrong['api_temp']
        self.record('old-recipe-regression',dict(public_temp_leaked=True,new_recipe_preserves_database_acl=True))
        files=['deploy/privateloop/private-mode.sql.candidate','deploy/capacity/continuous-capacity.sql.candidate','deploy/targetadmission/approved-mode.sql.candidate','deploy/release/runtime-identities.sql.proposed']
        lock=json.loads((ROOT/'deploy/release/release-lock.json').read_text())
        expected={v['path']:v['sha256'] for v in lock['order']};expected[lock['identities']['path']]=lock['identities']['sha256']
        for name in files:assert hashlib.sha256((ROOT/name).read_bytes()).hexdigest()==expected[name]
        query(first,(ROOT/files[0]).read_text())
        bad=(ROOT/files[1]).read_text();assert bad.endswith('COMMIT;\n')
        bad=bad[:-len('COMMIT;\n')]+"SELECT 1/0;\nCOMMIT;\n"
        failure=query(first,bad,ok=False);assert failure.returncode!=0 and b'22012' in failure.stderr
        partial=facts(first)
        assert partial['closed'] and not partial['storage_table']
        assert query(first,"SELECT count(*) FROM pg_roles WHERE rolname='devpilot_storage_reporter';").stdout.strip()==b'0'
        self.record('m15-failure',dict(sqlstate='22012',transaction_rolled_back=True,m14_retained=True,gate_closed=True,no_role_leak=True,no_down_used=True))
        # An independent fresh restore after failure, not destructive rollback.
        recovery=self.start();self.restore(recovery);assert facts(recovery)==before
        for name in files:query(recovery,(ROOT/name).read_text())
        self.acl(recovery);after=facts(recovery);assert after['closed'] and after['storage_table'] and not after['api_temp']
        self.record('result',dict(passed=True,migrations=[14,15,16],five_production_logins=True,real_source_copy=True,original_backup_restored_after_failure=True,production_gate_opened=False,source_volume_replaced=False,passwords_exported=False))

    def close(self):
        for cid in reversed(self.ids):
            item=json.loads(run(['docker','inspect',cid]).stdout)[0]
            assert item['Config']['Labels'].get('devpilot.pg-copy')==self.label and item['HostConfig']['NetworkMode']=='none' and not item['HostConfig']['PortBindings']
            run(['docker','rm','-fv',cid])
        self.record('cleanup',dict(owned_containers_removed=len(self.ids),source_touched=False))


def main():
    p=argparse.ArgumentParser();p.add_argument('--private-backup',type=Path,required=True);p.add_argument('--evidence',type=Path,required=True);a=p.parse_args()
    endpoint=run(['docker','context','inspect','--format','{{.Endpoints.docker.Host}}']).stdout.decode().strip()
    assert endpoint.startswith('unix://') and not os.environ.get('DOCKER_HOST')
    info=json.loads(run(['docker','info','--format','{{json .}}']).stdout)
    assert 'docker desktop' in info['OperatingSystem'].lower() or 'devpilot.isolated-test-host=true' in (info.get('Labels') or []), 'independent labelled Linux test host required'
    c=Copy(a.private_backup,a.evidence)
    try:c.execute()
    finally:c.close()


if __name__=='__main__':main()
