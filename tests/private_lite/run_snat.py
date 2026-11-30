#!/usr/bin/env python3
"""Directed SNAT/lifecycle case; owns a network-none nested daemon, never production."""
import argparse,importlib.util,json,os,subprocess
from pathlib import Path
ROOT=Path(__file__).resolve().parents[2]
p=argparse.ArgumentParser();p.add_argument('--evidence',type=Path,required=True);p.add_argument('--tools',type=Path,required=True);a=p.parse_args()
OUT=a.evidence.resolve();TOOLS=a.tools.resolve();OUT.mkdir(parents=True,exist_ok=False)
endpoint=subprocess.check_output(['docker','context','inspect','--format','{{.Endpoints.docker.Host}}'],text=True).strip()
info=json.loads(subprocess.check_output(['docker','info','--format','{{json .}}'],text=True))
assert endpoint.startswith('unix://') and not os.environ.get('DOCKER_HOST')
assert 'docker desktop' in info['OperatingSystem'].lower() or 'devpilot.isolated-test-host=true' in (info.get('Labels') or []), 'independent labelled Linux test host required'

spec=importlib.util.spec_from_file_location('owned_rig',ROOT/'tests/private_lite/coexist.py');m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
m.IMAGE='devpilot-lite-measure-dind:26.1.3';original=m.outer
# Only owned nested daemon mounts. No production/outer Docker chains touched.
def outer(*args,**kwargs):
 a=list(args)
 if a and a[0]=='create':
  a=[v.replace('/var/lib/docker:rw,nosuid,size=1536m','/var/lib/docker:rw,nosuid,size=3g') for v in a]
  i=a.index(m.IMAGE);a[i:i]=['-v',str(ROOT)+':'+str(ROOT)+':ro','-v',str(OUT)+':'+str(OUT),'-v',str(TOOLS)+':'+str(TOOLS)+':ro']
 return original(*a,**kwargs)
m.outer=outer
rig=m.Rig(OUT/'lab',False)
try:
 rig.boot()
 images=['devpilot-private-runtime:latest','devpilot-private-lite-runtime:latest','devpilot-scheduler-fixture:latest','postgres:18']
 source=json.loads(m.outer('image','inspect',*images).stdout)
 pg=next(x for x in source if 'postgres:18' in (x.get('RepoTags') or []))
 assert 'postgres@sha256:74935e72241653ca55e0414067e6d8763aceb8a810eb51b452253ec3dcfc4336' in pg['RepoDigests']
 export=subprocess.Popen(['docker','image','save',*images],stdout=subprocess.PIPE)
 try:load=subprocess.run(['docker','exec','-i',rig.cid,'docker','image','load'],stdin=export.stdout,capture_output=True,timeout=100)
 finally:export.stdout.close()
 assert export.wait(timeout=5)==0 and load.returncode==0,load.stderr.decode()[-400:]
 imported=json.loads(rig.inner('image','inspect',*images))
 for a,b in zip(source,imported):
  assert a['RootFS']==b['RootFS'] and a['Architecture']==b['Architecture']
  for key in ['Env','Cmd','Entrypoint','User','Volumes','ExposedPorts']:
   defaults={'Env':[],'Cmd':[],'Entrypoint':[],'User':'','Volumes':{},'ExposedPorts':{}}
   av=a['Config'].get(key);bv=b['Config'].get(key)
   if (defaults[key] if av is None else av)!=(defaults[key] if bv is None else bv):
    (OUT/'config-mismatch.json').write_text(json.dumps(dict(image=a['RepoTags'],field=key,source=a['Config'].get(key) if key!='Env' else '<environment withheld>',imported=b['Config'].get(key) if key!='Env' else '<environment withheld>'),indent=2))
    raise RuntimeError('image configuration import mismatch: '+key)
 pg=next(x for x in imported if 'postgres:18' in (x.get('RepoTags') or []))
 (OUT/'snat-image-provenance.json').write_text(json.dumps([dict(tags=a['RepoTags'],source_id=a['Id'],imported_id=b['Id'],same_layers_and_configuration=True) for a,b in zip(source,imported)],indent=2)+'\n')
 server="import socket;s=socket.socket();s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);s.bind(('0.0.0.0',443));s.listen();\nwhile True:\n c,_=s.accept();c.sendall(c.recv(1));c.close()"
 rig.inner('run','-d','--name','first-path-ordinary-app','--network','bridge','-p','24443:443','--cap-drop','ALL','--read-only','--memory=32m','--pids-limit=32','--entrypoint','python3','devpilot-scheduler-fixture','-u','-c',server)
 p=m.outer('exec','-e','DEVPILOT_SNAT_LAB=owned-no-upstream','-e','PYTHONDONTWRITEBYTECODE=1','-e','SNAT_PG_IMAGE_ID='+pg['Id'],rig.cid,'python3',str(ROOT/'tests/private_lite/snat_lifecycle.py'),'--tools',str(TOOLS),'--evidence',str(OUT/'lifecycle'),timeout=480,check=False)
 (OUT/'lifecycle.log').write_bytes(p.stdout+p.stderr)
 assert p.returncode==0,'new SNAT integration failed; see bounded evidence'
 rig.record('snat-lifecycle',passed=True,no_upstream=True,production_unchanged=True)
finally:rig.close()
