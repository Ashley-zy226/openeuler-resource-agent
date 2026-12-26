import mmap
from backlog import observe
from diagnostics import record
from agent_v2 import p99
from eulerscope.foreground import live_foreground
from contextlib import ExitStack
import subprocess as sp,sys,time,json,os,hashlib
from pathlib import Path as P
from probe import trace,read,target
from work import clock,stamp,NS
def save(path,x):
 with path.open('x') as f:json.dump(x,f,indent=1)
from contextlib import nullcontext
from plan import MODES

from preflight import verify,status,sha
def write(p,v):p.write_text(str(v))
def stats(p):
 return {f:(p/f).read_text().strip() for f in ('cpu.weight','cpu.max','cpu.stat','cpu.pressure','cgroup.procs')}
def trial(n,mode):
 out=base / (f'{n:02}-{mode}');out.mkdir()
 meta=dict(n=n,mode=mode,idle=stamp(),wall=time.time_ns(),before=status(),unit=str(root))
 save(out/'start.json',meta)
 time.sleep(10.05)
 initial=1000 if mode=='fixed' else 100
 assert (fg/'cpu.weight').read_text().strip()=='100'
 assert (bg/'cpu.max').read_text().strip()=='max 100000'
 assert (bg/'cpu.weight').read_text().strip()=='100'
 jobs=[]
 try:
  with (nullcontext() if mode=='plain' else trace()) as fd:
   with (out/'live.bin').open('xb+') as stream:
    stream.truncate(24000)
    mm=mmap.mmap(stream.fileno(),0)
   buf=memoryview(mm).cast('Q')
   for i in range(9):
    role='fg' if i==8 else 'bg'
    p=sp.Popen(['python3','-EsB','work.py',role,str(out/f'{i}.json')],stdin=sp.PIPE,stdout=sp.PIPE,text=True)
    jobs.append(p)
    assert p.stdout.readline().strip()=='ready'
    group=fg if i==8 else bg
    write(group/'cgroup.procs',p.pid)
    assert str(p.pid) in (group/'cgroup.procs').read_text().split()
   if fd is not None:target(fd,jobs[-1].pid)
   meta['groups_before']=[stats(x) for x in (fg,bg)]
   start=clock()+NS
   meta['start']=start
   for p in jobs:p.stdin.write(f"{start} {offset} {length}"+'\n');p.stdin.close()
   ticks=[];events=[];active=False
   def usage():return int(dict(x.split() for x in (bg/'cpu.stat').read_text().splitlines())['usage_usec'])
   with ExitStack() as stack:
    if mode=='v4':
     session=stack.enter_context(live_foreground(pid=jobs[-1].pid,start_ns=start,apply=True))
    windows=15 if mode=="v1" else 75
    width=NS//(windows//15); slots=3000//windows
    for i in range(windows+1):
     deadline=start+i*width
     planned=clock()
     time.sleep(max(0,(deadline-clock())/NS))
     now=clock();cpu=usage()
     record(out,i,deadline,width,planned,now,jobs[-1].pid,fd,read,buf,root)
     if not i:meta.update(cpu0=cpu,t0=now)
     if i and fd is not None:
      pid,count=read(fd,0)
      if pid!=jobs[-1].pid or not len(events)<=count<4096:raise RuntimeError('probe metadata')
      events.extend(read(fd,k) for k in range(len(events)+1,count+1))
      waits,lat,detail=observe(events,start,i,buf)
      busy=(cpu-prev)*1000/(now-last)
      wake=p99(waits);app=p99(lat)
      before=active;reason='observe'
      if mode=='v4':
       result=session.tick(index=i,end_ns=now,busy=busy,waits=waits,latencies=lat,pending=detail['pending'],terminal=i==windows)
       reason=result.decision.reason
       if result.decision.intent:
        if not result.ack or result.ack.action!='ack':raise RuntimeError('unresolved intent')
        r=result.receipt
        active=r.readback.current==1000
        with (out/'weights.jsonl').open('a') as f:
         print(json.dumps(dict(pid=jobs[-1].pid,old=result.decision.intent.prior.current,new=r.readback.current,reason=reason,verified_ns=r.verified_ns,request_id=r.request_id)),file=f)
      elif (fg/'cpu.weight').read_text().strip()!='100':raise RuntimeError('equal drift')
      row=dict(detail=detail,cpu=cpu,waits=waits,latencies=lat,done=clock(),i=i,now=now,busy=busy,wake=wake,lat=app,n=len(lat),w=len(waits),before=before,after=active,reason=reason,elapsed_ns=clock()-now)
      ticks.append(row)
      with (out/'events.jsonl').open('a') as f:print(json.dumps(row),file=f)
     prev=cpu;last=now
   buf.release()
   mm.close()
   save(out/'ticks.json',ticks)
   for p in jobs:assert p.wait(timeout=4)==0
   count=0
   if fd is not None:
    pid,count=read(fd,0)
    assert pid==jobs[-1].pid and 0<count<4096
    events=[read(fd,i) for i in range(1,count+1)]
   save(out/'wake-switch.json',events)
   assert all(a<=b for a,b in events)
  assert (fg/'cpu.weight').read_text().strip()=='100'
  meta.update(groups_after=[stats(x) for x in (fg,bg)],after=status(),finish=stamp(),wall_end=time.time_ns())
  save(out/'end.json',meta)
  assert abs(meta['wall_end']-meta['wall']-meta['finish'][0]+meta['idle'][0])<50_000_000
  for i in range(9):
   r=json.loads((out/f'{i}.json').read_text())
   assert r['pid']==jobs[i].pid and r['start']==start
   a,b=[r['after'][k]-r['before'][k] for k in (0,1)]
   assert abs(a-b)<.001*b+(r['before'][2]+r['after'][2])/2
   if i<8:assert sum(r['counts'])>0
   else:assert len(r['tasks'])==3000
  print('DONE',n,mode,count,flush=True)
 finally:
  for p in jobs:
   if p.poll() is None:p.kill()
   p.wait()
if len(sys.argv)!=3 or sys.argv.pop()!='--apply' or not P('ready.json').is_file():raise SystemExit('use run.sh')
verify()
from pilot import ORDERS
if sys.argv[1:] not in [[str(k)] for k in range(1,5)]:raise SystemExit('blocks 1-8')
block=int(sys.argv[1])
offset,length=0,3000
base=P('formal')
anchor=[status(),sha('machine.json'),sha('wait.bpf.o'),sha('SHA256SUMS')]
if block==1:
 base.mkdir()
 save(base/'anchor.json',anchor)
else:
 prev=json.loads((base/'anchor.json').read_bytes())
 assert prev[1:]==anchor[1:] and prev[0]['last_switch_result']==anchor[0]['last_switch_result']
 assert (base/f'block{block-1}.json').exists()
assert not (base/f'block{block}.json').exists()
rel=P('/proc/self/cgroup').read_text().strip().split('::')[1]
assert rel=='/agentv4-'+sys.argv[1]+'.service' and rel.endswith('.service') and rel.count('/')==1
root=P('/sys/fs/cgroup'+rel)
ctl,fg,bg=[root/k for k in ('control','fg','bg')]
assert (root/'cgroup.procs').read_text().split()==[str(os.getpid())]
ctl.mkdir();write(ctl/'cgroup.procs',os.getpid())
write(root/'cgroup.subtree_control','+cpu')
fg.mkdir();bg.mkdir()
try:
 for n,mode in enumerate(ORDERS[block-1],2*block-1):trial(n,mode)
 save(base/f'block{block}.json',status())
finally:
 fg.rmdir();bg.rmdir()
 write(root/'cgroup.subtree_control','-cpu')
 write(root/'cgroup.procs',os.getpid());ctl.rmdir()
