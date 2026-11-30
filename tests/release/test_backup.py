import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[2]
def load():
    s=importlib.util.spec_from_file_location('backup_acceptance',ROOT/'deploy/private-lite/dbops.py')
    m=importlib.util.module_from_spec(s);s.loader.exec_module(m);return m

class Backup(unittest.TestCase):
    def test_missing_action_parameters_fail_before_reading_config_or_docker(self):
        m=load()
        for args in [['backup'],['restore'],['apply']]:
            with patch.object(sys,'argv',['dbops.py',*args]),patch.object(m,'inspect') as inspect,patch.object(Path,'read_text') as read:
                with self.assertRaises(SystemExit) as exc:m.main()
                self.assertEqual(exc.exception.code,2);inspect.assert_not_called();read.assert_not_called()

    def test_invalid_path_is_rejected_before_database_access(self):
        m=load()
        with tempfile.TemporaryDirectory() as d:
            base=Path(d);(base/'existing').mkdir();(base/'link').symlink_to(base,target_is_directory=True)
            (base/'public').mkdir(mode=0o755)
            for path in [Path('relative'),base/'existing',base/'link'/'new',base/'public'/'new',base/'missing'/'new']:
                with patch.object(m,'precheck') as check:
                    with self.assertRaises((RuntimeError,FileNotFoundError)):m.backup({},path,'production-backup-only')
                    check.assert_not_called()

    def test_failed_and_empty_streams_remove_only_own_incomplete_file(self):
        m=load()
        with tempfile.TemporaryDirectory() as d:
            target=Path(d)/'dump'
            for code in ["import sys;sys.stdout.write('partial');sys.exit(3)","pass"]:
                with self.assertRaises(RuntimeError):m.stream_to([sys.executable,'-c',code],target)
                self.assertFalse(target.exists());self.assertFalse(target.with_name('dump.partial').exists())
            target.write_bytes(b'old')
            with self.assertRaises(RuntimeError):m.stream_to([sys.executable,'-c',"print('new')"],target)
            self.assertEqual(target.read_bytes(),b'old')

    def test_timeout_removes_partial_and_never_creates_success_marker(self):
        m=load()
        with tempfile.TemporaryDirectory() as d:
            target=Path(d)/'dump'
            with patch.object(m.subprocess,'run',side_effect=subprocess.TimeoutExpired('export',120)):
                with self.assertRaises(subprocess.TimeoutExpired):m.stream_to(['export'],target)
            self.assertEqual(list(Path(d).iterdir()),[])

    def test_space_refusal_precedes_output_creation(self):
        m=load()
        with tempfile.TemporaryDirectory() as d:
            target=Path(d).resolve()/'new'
            with patch.object(m,'precheck'),patch.object(m,'sql',return_value=b'BEGIN\n1000\nCOMMIT\n'),patch.object(m.shutil,'disk_usage',return_value=type('Disk',(),{'free':1024})()):
                with self.assertRaisesRegex(RuntimeError,'space'):m.backup({'pg_container':'test'},target,'production-backup-only')
            self.assertFalse(target.exists())

    def test_file_size_limit_stops_and_cleans_partial(self):
        m=load()
        with tempfile.TemporaryDirectory() as d,patch.object(m,'MAX_BACKUP_FILE',1024):
            target=Path(d)/'dump'
            with self.assertRaises(RuntimeError):m.stream_to([sys.executable,'-c',"import os;os.write(1,b'x'*16384)"],target)
            self.assertFalse(target.exists());self.assertEqual(list(Path(d).iterdir()),[])

    def test_success_is_private_and_exclusive(self):
        m=load()
        with tempfile.TemporaryDirectory() as d:
            target=Path(d)/'dump';m.stream_to([sys.executable,'-c',"print('complete')"],target)
            self.assertEqual(target.read_bytes(),b'complete\n');self.assertEqual(target.stat().st_mode&0o777,0o600)
            self.assertFalse(target.with_name('dump.partial').exists())

    def test_dump_commands_have_server_and_process_limits(self):
        m=load();cmd=m.dump_command('a'*64,['pg_dump','-U',m.USER,'-d',m.DB,'-Fc','--create'])
        self.assertIn('client_connection_check_interval=1000',cmd[cmd.index('-e')+1]);self.assertIn('--lock-wait-timeout=250ms',cmd);self.assertIn('--cpu=60',cmd)
        self.assertIn('--as=268435456',cmd);self.assertIn('--kill-after=2s',cmd);self.assertIn('90s',cmd)

if __name__=='__main__':unittest.main()
