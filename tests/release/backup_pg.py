#!/usr/bin/env python3
"""Directed backup acceptance on isolated PG18; never connects to the source host."""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import select
import time

ROOT=Path(__file__).resolve().parents[2]
def load(name,path):
    s=importlib.util.spec_from_file_location(name,path);m=importlib.util.module_from_spec(s);s.loader.exec_module(m);return m


def main():
    p=argparse.ArgumentParser();p.add_argument('--private-backup',type=Path,required=True);p.add_argument('--work',type=Path,required=True);a=p.parse_args()
    assert a.work.is_absolute() and not a.work.exists()
    endpoint=subprocess.check_output(['docker','context','inspect','--format','{{.Endpoints.docker.Host}}'],text=True).strip()
    info=json.loads(subprocess.check_output(['docker','info','--format','{{json .}}'],text=True))
    assert endpoint.startswith('unix://') and not os.environ.get('DOCKER_HOST')
    assert 'docker desktop' in info['OperatingSystem'].lower() or 'devpilot.isolated-test-host=true' in (info.get('Labels') or [])
    a.work.mkdir(mode=0o700);a.work.chmod(0o700)
    ops=load('backup_ops',ROOT/'deploy/private-lite/dbops.py');pg=load('backup_pg_copy',ROOT/'tests/release/pg_copy.py')
    c=pg.Copy(a.private_backup,a.work/'evidence');config_path=a.work/'config.json'
    try:
        source=c.start(volume=True);c.restore(source)
        # Extra deterministic binary/Unicode/null rows distinguish data checks
        # from a mere pg_restore exit code or schema-only comparison.
        pg.query(source,"CREATE TABLE backup_acceptance(id integer PRIMARY KEY, text_value text, bytes bytea); INSERT INTO backup_acceptance VALUES (1,repeat('验收',10000),decode('00ff0127','hex')),(2,NULL,NULL); REVOKE ALL ON backup_acceptance FROM PUBLIC;")
        inspected=ops.inspect(source);mount=next(x for x in inspected['Mounts'] if x['Destination']=='/var/lib/postgresql')
        config=dict(pg_container=source,pg_image=inspected['Image'],data_volume=mount['Name'],data_source=mount['Source'],m13_function_owner_acl_fingerprint=pg.query(source,ops.FINGERPRINT).stdout.decode().strip())
        config_path.write_text(json.dumps(config));config_path.chmod(0o600)
        def cli(*args):
            return subprocess.run([sys.executable,str(ROOT/'deploy/private-lite/dbops.py'),*args,'--config',str(config_path)],capture_output=True,text=True,timeout=300,env={**os.environ,'PYTHONDONTWRITEBYTECODE':'1'})
        destination=a.work/'backup'
        refused=cli('backup','--backup-directory',str(destination))
        assert refused.returncode!=0 and not destination.exists()
        before=pg.facts(source);t=time.monotonic()
        backed=cli('backup','--backup-directory',str(destination),'--approved','production-backup-only')
        assert backed.returncode==0,backed.stderr
        assert json.loads(backed.stdout)['backup_complete'];duration=time.monotonic()-t
        assert destination.stat().st_mode&0o777==0o700
        ops.verify_backup(destination,config)
        assert all(f.stat().st_mode&0o777==0o600 for f in destination.iterdir())
        original={f.name:ops.file_digest(f) for f in destination.iterdir()}
        duplicate=cli('backup','--backup-directory',str(destination),'--approved','production-backup-only')
        assert duplicate.returncode!=0 and original=={f.name:ops.file_digest(f) for f in destination.iterdir()}
        # An actual held table lock must fail quickly through pg_dump's own
        # lock-wait option (PGOPTIONS statement_timeout would be reset).
        app='backup_lock_'+c.label
        holder=subprocess.Popen(['docker','exec','-i','-e','PGAPPNAME='+app,source,'psql','-XAtq','-U',pg.BOOT,'-d',pg.DB],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
        try:
            holder.stdin.write(b"BEGIN; LOCK TABLE backup_acceptance IN ACCESS EXCLUSIVE MODE; SELECT 'held'; SELECT pg_sleep(20); ROLLBACK;\n");holder.stdin.flush()
            assert select.select([holder.stdout],[],[],3)[0] and holder.stdout.readline()==b'held\n'
            blocked=a.work/'blocked-backup';bt=time.monotonic()
            failure=cli('backup','--backup-directory',str(blocked),'--approved','production-backup-only')
            assert failure.returncode!=0 and time.monotonic()-bt<5
            assert blocked.exists() and not list(blocked.iterdir())
        finally:
            pg.query(source,"SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE application_name='"+app+"';")
            holder.communicate(timeout=3)
        recovered=c.start()
        restored=cli('restore','--backup-directory',str(destination),'--restore-container',recovered,'--approved','isolated-restore-only')
        assert restored.returncode==0,restored.stderr
        tables=json.loads(pg.query(source,"SELECT json_agg(format('%I.%I',n.nspname,c.relname) ORDER BY n.nspname,c.relname) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE c.relkind='r' AND n.nspname NOT IN ('pg_catalog','information_schema') AND n.nspname NOT LIKE 'pg_toast%';").stdout)
        for table in tables:
            q="SELECT count(*)::text || ':' || COALESCE(md5(string_agg(v,E'\\n' ORDER BY v)),'empty') FROM (SELECT row_to_json(t)::text v FROM "+table+" t) s;"
            assert pg.query(source,q).stdout==pg.query(recovered,q).stdout,'restored table data mismatch'
        assert pg.facts(recovered)==before==pg.facts(source)
        # Corruption is a refusal, never a successful restore receipt.
        with (destination/'database.dump').open('ab') as f:f.write(b'corrupt')
        try:ops.verify_backup(destination,config)
        except RuntimeError:pass
        else:raise AssertionError('corrupt backup accepted')
        c.record('result',dict(passed=True,source='independent_restored_copy',backup_exit=backed.returncode,restore_exit=restored.returncode,duplicate_exit=duplicate.returncode,unapproved_exit=refused.returncode,all_table_data_matches=True,tables_checked=len(tables),database_and_object_acl_preserved=True,source_unchanged=True,private_permissions=True,corruption_rejected=True,actual_lock_timeout_exit=failure.returncode,failed_dump_cleaned=True,backup_seconds=round(duration,3),file_sizes={f.name:f.stat().st_size for f in destination.iterdir()},production_contacted=False))
        print(json.dumps(dict(passed=True,tables_checked=len(tables),backup_seconds=round(duration,3))))
    finally:c.close()

if __name__=='__main__':main()
