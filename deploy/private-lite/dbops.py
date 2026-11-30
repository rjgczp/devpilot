#!/usr/bin/env python3
"""Explicit local-host operations; no SSH, startup hook, Down or in-place restore."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import shutil
import stat

HERE = Path(__file__).resolve().parent
DB = 'devpilot_private'
USER = 'devpilot_migrator'
RESTORE_PG18_IDS = frozenset({
 'sha256:74935e72241653ca55e0414067e6d8763aceb8a810eb51b452253ec3dcfc4336',
 'sha256:885953109528ad3dfc90362b1a6f50a78620b5315be19f187753d267e484dc5b',
 'sha256:29754c7520f4b9654cf8ff98e19ac73b88e255c3a53f6236ebe9d52249bb6df3',
 'sha256:a63b24165ea0eacced7585766d790ac08bbaefe10a1841f87783a4505d29a69c',
 'sha256:0336095afa072c685c93021dcfa4a5fee9cbce25ecd65121b58226c787afc0d0',
})
LOCKED = {
    'private-mode.sql.candidate': '20a4c1b1f7ae9f968984d8c12aba80f3e52a5d85a126c96c21bd953aa9c18a0a',
    'continuous-capacity.sql.candidate': '78a2ac0e388ea0d4fb46e046b624315a88f07b82b58fe5784e246815197fa212',
    'approved-mode.sql.candidate': '264ddb9bcb8bf48cf305bc81d2ce58434f0e0ff2dac9ad5f2b45ae0210fcf095',
    'runtime-identities.sql.proposed': '5ad0c907821156a6e9ca1cf76d0d21e6c58323b620cbedeea8d7bb48679dc45c',
}
FINGERPRINT = "SELECT md5(string_agg(p.oid::regprocedure::text || pg_get_functiondef(p.oid) || r.rolname || COALESCE(p.proacl::text,''), E'\\n' ORDER BY p.oid::regprocedure::text)) FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace JOIN pg_roles r ON r.oid=p.proowner WHERE n.nspname='scheduler_private';"


def require(value, message):
    if not value:
        raise RuntimeError(message)


def run(args, data=None, timeout=15):
    p = subprocess.run(args, input=data, capture_output=True, timeout=timeout)
    if p.returncode:
        import re
        codes=re.findall(rb'ERROR:\s*([0-9A-Z]{5})',p.stderr)
        raise RuntimeError('command failed; SQLSTATE='+','.join(v.decode() for v in codes)+'; stop without retry or rollback DDL')
    return p.stdout


def inspect(container):
    return json.loads(run(['docker', 'inspect', container]))[0]


def source(config):
    c = inspect(config['pg_container'])
    require(c['Id'] == config['pg_container'] and c['Image'] == config['pg_image'], 'PG identity changed')
    require(c['State']['Running'], 'PG unavailable')
    mounts = [m for m in c['Mounts'] if m['Destination'] == '/var/lib/postgresql']
    require(len(mounts) == 1 and mounts[0].get('Type') == 'volume' and mounts[0]['Name'] == config['data_volume'] and mounts[0]['Source'] == config['data_source'], 'PG volume changed')
    return c


def sql(container, text, user=USER, database=DB):
    return run(['docker', 'exec', '-i', container, 'psql', '-XAt', '-v', 'ON_ERROR_STOP=1',
                '-v','VERBOSITY=sqlstate','-U', user, '-d', database], ("SET statement_timeout='2s'; SET transaction_timeout='2s'; SET lock_timeout='250ms';\n"+text).encode())


def precheck(config):
    source(config)
    result = sql(config['pg_container'], "BEGIN READ ONLY; SET LOCAL statement_timeout='2s'; "
        "SELECT json_build_object('pg_major',current_setting('server_version_num')::int/10000,"
        "'version',(SELECT max(version_id) FROM goose_db_version WHERE is_applied),"
        "'closed',EXISTS(SELECT 1 FROM scheduler_control WHERE control_id='deployment' AND gate='closed' AND emergency_stop),"
        "'unreleased',(SELECT count(*) FROM monitor_runs WHERE physical_release_confirmed_at IS NULL),"
        "'forward_column',EXISTS(SELECT 1 FROM information_schema.columns WHERE table_schema='public' AND table_name='scheduler_control' AND column_name='execution_mode'),"
        "'login_count',(SELECT count(*) FROM pg_roles WHERE rolname IN ('devpilot_private_worker','devpilot_private_worker2','devpilot_private_supervisor','devpilot_private_controller','devpilot_private_reporter'))); COMMIT;")
    value = json.loads(next(x for x in result.decode().splitlines() if x.startswith('{')))
    require(value == dict(pg_major=18, version=13, closed=True, unreleased=0,
                          forward_column=False, login_count=0), 'M13/closed/physical/LOGIN preconditions not met')
    fp = sql(config['pg_container'], 'BEGIN READ ONLY; '+FINGERPRINT+' COMMIT;').decode().splitlines()
    require(config['m13_function_owner_acl_fingerprint'] in fp, 'reviewed M13 function/owner/ACL drift')
    return value


def private_file(path, raw):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'wb') as f:
        f.write(raw)
        f.flush(); os.fsync(f.fileno())
    sync_directory(Path(path).parent)


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try: os.fsync(fd)
    finally: os.close(fd)


def file_digest(path):
    digest=hashlib.sha256()
    with Path(path).open('rb') as f:
        for block in iter(lambda:f.read(1024*1024),b''):digest.update(block)
    return digest.hexdigest()


MAX_BACKUP_FILE = 256 * 1024 * 1024
MIN_BACKUP_FREE = 1024 * 1024 * 1024


def backup_destination(directory):
    require(directory is not None, 'absolute backup directory required')
    directory = Path(directory)
    require(directory.is_absolute() and not directory.exists() and not directory.is_symlink(), 'new absolute backup directory required')
    parent = directory.parent
    info = parent.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid() and info.st_mode & 0o077 == 0,
            'existing private operator-owned backup parent required')
    require(not any(p.is_symlink() for p in directory.parents), 'symlink backup path forbidden')
    return directory


def dump_command(container, args):
    # Limits apply INSIDE the container as well as to the waiting Docker client.
    # pg_dump resets statement_timeout: use its explicit lock-wait option.
    # Detect disconnected clients in PG; do not claim a shared-server CPU/RAM cap.
    return ['docker', 'exec', '-e', 'PGOPTIONS=-c client_connection_check_interval=1000 -c work_mem=2048',
            container, 'prlimit', '--as=268435456', '--cpu=60',
            'nice', '-n', '10', 'timeout', '--signal=TERM', '--kill-after=2s', '90s', *args, '--lock-wait-timeout=250ms']


def backup_file_limit():
    import resource
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_BACKUP_FILE, MAX_BACKUP_FILE))


def stream_to(args, path):
    path = Path(path)
    require(not path.exists() and not path.is_symlink(), 'backup output already exists')
    partial = path.with_name(path.name + '.partial')
    fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, 'wb') as f:
            p = subprocess.run(args, stdout=f, stderr=subprocess.PIPE, timeout=120,
                               preexec_fn=backup_file_limit)
            require(p.returncode == 0, 'streaming backup failed; stop without retry')
            require(0 < f.tell() < MAX_BACKUP_FILE, 'empty or size-limited backup')
            f.flush(); os.fsync(f.fileno())
        # No overwrite even if another file appears after the initial check.
        os.link(partial, path)
    finally:
        partial.unlink()
        sync_directory(path.parent)


def stream_from(args, path, timeout=120):
    with Path(path).open('rb') as f:
        p=subprocess.run(args,stdin=f,capture_output=True,timeout=timeout)
    require(p.returncode==0,'archive command failed; no overwrite or automatic restore')
    return p.stdout


def approval(actual, expected):
    require(actual == expected, 'separate explicit approval required')


def verify_backup(directory, config):
    directory = Path(directory)
    require(not directory.is_symlink() and directory.stat().st_mode & 0o077 == 0, 'private backup directory required')
    meta = json.loads((directory / 'backup.json').read_text())
    require(meta['pg_container'] == config['pg_container'] and meta['pg_image'] == config['pg_image'], 'backup source mismatch')
    for name in ('database.dump', 'roles-no-passwords.sql'):
        p = directory / name
        require(p.is_file() and not p.is_symlink() and p.stat().st_mode & 0o077 == 0, 'private backup file required')
        require(file_digest(p) == meta['files'][name], 'backup digest mismatch')
    return meta


def backup(config, directory, approved):
    approval(approved, 'production-backup-only')
    directory = backup_destination(directory)
    precheck(config)
    size = int(sql(config['pg_container'], "BEGIN READ ONLY; SELECT pg_database_size(current_database()); COMMIT;").decode().splitlines()[-2])
    require(size <= MAX_BACKUP_FILE, 'database exceeds reviewed small-backup envelope')
    require(shutil.disk_usage(directory.parent).free >= max(MIN_BACKUP_FREE, 3 * size), 'insufficient conservative backup space')
    directory.mkdir(mode=0o700, parents=False, exist_ok=False)
    files = {}
    # pg_dump takes its own consistent snapshot. Owners and ACLs are retained.
    for name, args in (
        ('database.dump', ['pg_dump', '-U', USER, '-d', DB, '-Fc', '--create']),
        ('roles-no-passwords.sql', ['pg_dumpall', '-U', USER, '--roles-only', '--no-role-passwords'])):
        stream_to(dump_command(config['pg_container'], args),directory/name)
        files[name] = file_digest(directory/name)
    listing = stream_from(['docker', 'exec', '-i', config['pg_container'], 'pg_restore', '--list'], directory/'database.dump', timeout=30)
    require(b'TABLE public users' in listing and b'TABLE public scheduler_control' in listing, 'archive inventory incomplete')
    meta = dict(pg_container=config['pg_container'], pg_image=config['pg_image'], files=files,
                source_gate='closed', passwords_exported=False, restore_rehearsal_passed=False)
    private_file(directory / 'backup.json', (json.dumps(meta, indent=2)+'\n').encode())
    return dict(backup_complete=True, restore_rehearsal_required=True)


def restore_target(config, target):
    c = inspect(target)
    require(c['Id'] != config['pg_container'], 'production restore is forbidden')
    require(c['Config'].get('Labels', {}).get('devpilot.restore-rehearsal') == 'true', 'dedicated restore container required')
    require(c['HostConfig']['NetworkMode'] == 'none' and not c['HostConfig']['PortBindings'], 'restore must have no network or published ports')
    require(c['Image'] in RESTORE_PG18_IDS and config['pg_image'] in RESTORE_PG18_IDS and c['State']['Running'], 'restore PG image/state mismatch')
    require(not any(m.get('Name') == config['data_volume'] or m.get('Source') == config['data_source']
                    for m in c['Mounts']), 'production data volume forbidden')
    require(all(m.get('Type') == 'tmpfs' for m in c['Mounts']), 'restore allows disposable tmpfs mounts only')
    return c


def restore_roles(target, raw, bootstrap=USER):
    import re
    grants=[]
    for line in raw.splitlines():
        if not line.startswith(b'GRANT '):continue
        m=re.fullmatch(rb'GRANT ([a-z_][a-z_0-9]*) TO ([a-z_][a-z_0-9]*) WITH INHERIT (TRUE|FALSE) GRANTED BY '+USER.encode()+rb';',line)
        require(m is not None,'unreviewed membership syntax/grantor')
        grants.append(dict(role=m[1].decode(),member=m[2].decode(),grantor=USER,
                           admin=False,inherit=m[3]==b'TRUE',set=True))
    # PG18 superuser role grants use the bootstrap role as grantor. Keep the
    # original bootstrap name/OID10, rather than inventing another superuser
    # and changing grant authority or adding ADMIN to make restore pass.
    require(bootstrap==USER,'original bootstrap identity required')
    original=run(['docker','exec','-i',target,'psql','-XAtq','-U',USER,'-d','postgres'],
                 b"SELECT session_user='devpilot_migrator' AND current_user=session_user AND EXISTS(SELECT 1 FROM pg_roles WHERE rolname=session_user AND oid=10 AND rolsuper);").strip()
    require(original==b't','original bootstrap identity not preserved')
    create=b'CREATE ROLE '+USER.encode()+b';\n'
    require(raw.count(create)==1,'source bootstrap declaration mismatch')
    raw=raw.replace(create,b'',1)
    run(['docker','exec','-i',target,'psql','-X','-v','ON_ERROR_STOP=1','-U',bootstrap,'-d','postgres'],raw)
    if grants:
        names=','.join("'"+g+"'" for g in sorted({v['role'] for v in grants}))
        q="SELECT COALESCE(json_agg(json_build_object('role',g.rolname,'member',m.rolname,'grantor',r.rolname,'admin',a.admin_option,'inherit',a.inherit_option,'set',a.set_option) ORDER BY g.rolname,m.rolname),'[]'::json) FROM pg_auth_members a JOIN pg_roles g ON g.oid=a.roleid JOIN pg_roles m ON m.oid=a.member JOIN pg_roles r ON r.oid=a.grantor WHERE g.rolname IN ("+names+");"
        actual=json.loads(run(['docker','exec','-i',target,'psql','-XAtq','-U',bootstrap,'-d','postgres'],q.encode()))
        require(actual==sorted(grants,key=lambda v:(v['role'],v['member'])),'restored membership authority mismatch')


def restore(config, directory, target, approved):
    approval(approved, 'isolated-restore-only')
    meta = verify_backup(directory, config)
    c = restore_target(config, target)
    bootstrap = USER
    present = sql(target, "SELECT count(*) FROM pg_database WHERE datname='devpilot_private';", bootstrap, 'postgres').splitlines()[-1].strip()
    require(present == b'0', 'destination database exists; never overwrite or DROP')
    # Only the verified original bootstrap declaration is skipped. Every other
    # statement is strict; no duplicate-role errors are ignored.
    roles = (Path(directory) / 'roles-no-passwords.sql').read_bytes()
    restore_roles(target, roles, bootstrap)
    # CREATE DATABASE cannot be in one transaction. Restore only into the
    # verified EMPTY disposable instance; any failure leaves it isolated.
    # --create retains database owner/ACL/settings as well as object ACLs.
    stream_from(['docker', 'exec', '-i', target, 'pg_restore', '-U', bootstrap, '-d', 'postgres',
                 '--create', '--exit-on-error'], Path(directory)/'database.dump')
    version = sql(target, 'SELECT max(version_id) FROM goose_db_version WHERE is_applied;', bootstrap).splitlines()[-1].strip()
    require(version == b'13', 'restored schema mismatch')
    fp = sql(target, FINGERPRINT, bootstrap).decode().splitlines()
    require(config['m13_function_owner_acl_fingerprint'] in fp, 'restored functions/owners/ACL mismatch')
    receipt = dict(passed=True, isolated_container=c['Id'], backup_files=meta['files'],
                   destination_db=DB, owner_acl_restore=True, passwords_restored=False)
    private_file(Path(directory) / 'restore-rehearsal.json', (json.dumps(receipt, indent=2)+'\n').encode())
    return receipt


def apply(config, directory, approved):
    approval(approved, 'production-schema-and-five-logins-only')
    precheck(config)
    meta = verify_backup(directory, config)
    receipt = json.loads((Path(directory) / 'restore-rehearsal.json').read_text())
    require(receipt['passed'] and receipt['backup_files'] == meta['files']
            and receipt['isolated_container'] != config['pg_container'], 'verified matching isolated restore required')
    manifest_file=HERE/'sql/manifest.json'
    manifest = json.loads(manifest_file.read_text()) if manifest_file.exists() else [dict(file=name,sha256=digest) for name,digest in LOCKED.items()]
    require([i['file'] for i in manifest] == list(LOCKED)
            and all(i['sha256'] == LOCKED[i['file']] for i in manifest), 'SQL digest chain inventory mismatch')
    # Validate the WHOLE chain before the first write, not one file at a time.
    inputs = []
    for item in manifest:
        paths={'private-mode.sql.candidate':'deploy/privateloop/private-mode.sql.candidate','continuous-capacity.sql.candidate':'deploy/capacity/continuous-capacity.sql.candidate','approved-mode.sql.candidate':'deploy/targetadmission/approved-mode.sql.candidate','runtime-identities.sql.proposed':'deploy/release/runtime-identities.sql.proposed'}
        path=HERE/'sql'/item['file'] if manifest_file.exists() else HERE.parents[1]/paths[item['file']]
        raw = path.read_bytes()
        require(hashlib.sha256(raw).hexdigest() == item['sha256'], 'SQL chain digest mismatch')
        inputs.append((item['file'], raw))
    completed = []
    for name, raw in inputs:
        try:
            sql(config['pg_container'], raw.decode())
        except Exception:
            raise RuntimeError('SQL step failed: '+name+'; keep closed; no retry/Down/automatic restore') from None
        completed.append(name)
        private_file(Path(directory) / ('applied-'+name+'.json'), json.dumps(dict(file=name, committed=True)).encode())
    return dict(committed=completed, gate_opened=False, passwords_provisioned=False, registrations_created=False)


def main():
    p = argparse.ArgumentParser()
    p.add_argument('action', choices=['precheck', 'backup', 'restore', 'apply'])
    p.add_argument('--config', type=Path, default=HERE/'deployment.json')
    p.add_argument('--backup-directory', type=Path)
    p.add_argument('--restore-container')
    p.add_argument('--approved', default='')
    a = p.parse_args()
    if a.action in ('backup', 'restore', 'apply') and a.backup_directory is None:
        p.error('--backup-directory is required for this action')
    if a.action == 'restore' and not a.restore_container:
        p.error('--restore-container is required for restore')
    c = json.loads(a.config.read_text())
    if a.action == 'precheck': result = precheck(c)
    elif a.action == 'backup': result = backup(c, a.backup_directory, a.approved)
    elif a.action == 'restore': result = restore(c, a.backup_directory, a.restore_container, a.approved)
    else: result = apply(c, a.backup_directory, a.approved)
    print(json.dumps(result))


if __name__ == '__main__':
    try:
        main()
    except Exception as e:
        raise SystemExit('STOP: '+(str(e) if isinstance(e, RuntimeError) else type(e).__name__))
