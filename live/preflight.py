import json,os,sys,hashlib,subprocess as sp
from pathlib import Path as P
def sha(p):return hashlib.sha256(P(p).read_bytes()).hexdigest()
def require(ok,message):
 if not ok:raise ValueError(message)
def verify():
 for line in P('SHA256SUMS').read_text().splitlines():
  h,name=line.split('  ',1)
  require(sha(name)==h,name)
def status():
 c=json.loads(P('machine.json').read_bytes())
 require(sys.flags.optimize==0 and sys.version_info[:2]==(3,11) and os.geteuid()==0,'root Python 3.11 without -O')
 require(os.sched_getaffinity(0)=={0,1} and os.cpu_count()==2,'expected two CPUs')
 cli=P(c['cli'])
 require(cli.is_absolute() and sha(cli)=='6ca7c00ef62bb9f3a22c6085e5b4431d37aba1dd8ae934a5484a070a4ed381ed' and sha(cli.with_name('request_snapshot.py'))=='7c780b8bd7f750034fe0f869b90b7d1f147c28bf1a0ec852eea1478f9f656239','unexpected R2')
 s=json.loads(sp.check_output([str(cli),'sched','status'],timeout=5))
 require(s['ok'] and s['active_policy']=='default' and s['sched_ext_state']=='disabled' and s['pid']==s['in_flight_request_id']==None and not s['managed_by_agent'],'not idle')
 require((s['last_switch_result'] or {}).get('request_id')==c['request_id'],'snapshot changed')
 require(P('/sys/kernel/sched_ext/enable_seq').read_text().strip()==str(c['seq']) and P('/sys/kernel/sched_ext/state').read_text().strip()=='disabled','kernel state')
 require(P('/proc/sys/kernel/random/boot_id').read_text().strip()==c['boot'],'boot')
 require('cpu' in P('/sys/fs/cgroup/cgroup.controllers').read_text().split(),'cpu controller')
 require(sp.check_output(['timedatectl','show','-p','NTPSynchronized','--value'],text=True,timeout=5).strip()=='yes','clock')
 return s
if __name__=='__main__':
 verify()
 print(json.dumps(dict(status=status(),machine=json.loads(P('machine.json').read_bytes()),kernel=os.uname().release,manifest=sha('SHA256SUMS'),start_authorized=False),indent=2))
