"""Read-only replay on a copy of the evidence, Python 3.11."""
import json,sys
from pathlib import Path as P
from collections import Counter
from agent_v2 import p99
from controller import Decision
from plan import MODES,HIGH,repeats
from preflight import sha,verify
from weights import audit_weights
from backlog import observe
def read(p):return json.loads(p.read_bytes())
def check_trial(d,n,mode):
 m=read(d/'end.json');start=m['start']
 assert m['mode']==mode and m['n']==n
 for k in ['before','after']:
  s=m[k]
  assert s['ok'] and s['active_policy']=='default' and s['sched_ext_state']=='disabled' and s['pid']==s['in_flight_request_id']==None
  assert s['last_switch_result']==read(d.parent/'anchor.json')[0]['last_switch_result']
 assert abs(m['wall_end']-m['wall']-m['finish'][0]+m['idle'][0])<50000000
 fg,bg=m['groups_before']
 assert fg['cpu.weight']==('100' if mode in ('equal','v3','v4') else '1000') and bg['cpu.weight']=='100'
 assert all(x['cpu.max']=='max 100000' for x in [fg,bg])
 jobs=[read(d/f'{i}.json') for i in range(9)]
 assert len(set(x['pid'] for x in jobs))==9
 for i,x in enumerate(jobs):
  g='fg' if i==8 and mode in ('fixed','equal','v3','v4') else 'bg'
  assert x['start']==start and x['cg'].endswith('/'+g) and str(x['pid']) in (fg if g=='fg' else bg)['cgroup.procs'].split()
  a,b=[x['after'][k]-x['before'][k] for k in (0,1)]
  assert abs(a-b)<.001*b+(x['before'][2]+x['after'][2])/2
 tasks=jobs[8]['tasks']
 assert len(tasks)==3000
 assert all(q==start+i*5000000 and q<=a<=b and (not i or a>=tasks[i-1][2]) for i,(q,a,b) in enumerate(tasks))
 lat=[b-q for q,a,b in tasks]
 counts=[sum(x['counts']) for x in jobs[:8]]
 assert min(counts)>0
 ticks=read(d/'ticks.json');ev=read(d/'wake-switch.json')
 assert len(ticks)=={'plain':0,'v1':15}.get(mode,75)
 assert (not ev if mode=='plain' else 0<len(ev)<4096 and all(a<=b for a,b in ev))
 agent=Decision(mode);changes=[]
 if ticks:
  assert ticks==[json.loads(x) for x in (d/'events.jsonl').read_text().splitlines()]
  slots=3000//len(ticks); cpu=m['cpu0'];now=m['t0']
  for i,v in enumerate(ticks,1):
   hi=i*slots;deadline=start+hi*5000000
   assert v['i']==i and v['before']==agent.active and deadline<=v['now']<=v['done']<deadline+slots*5000000
   assert abs(v['busy']-(v['cpu']-cpu)*1000/(v['now']-now))<1e-9
   cpu,now=v['cpu'],v['now']
   assert v['latencies']==lat[hi-slots:hi-slots+v['n']] and 0<=v['n']<=slots
   assert v['now']-deadline<100000000
   actual,seen,detail=observe(ev,start,i,lat)
   assert (actual,seen,detail)==(v['waits'],v['latencies'],v['detail'])
   assert v['w']==len(actual) and v['wake']==p99(actual) and v['lat']==p99(seen)
   reason=agent.step(v['busy'],v['waits'],v['latencies']) if i<len(ticks) else 'observe'
   assert reason==v['reason'] and agent.active==v['after']
   if v['before']!=v['after']: changes.append([reason,(v['done']-start)/1e9])

 assert jobs[8]['repeats']==[repeats(i) for i in range(3000)]
 assert all(len(j['counts'])==15 and all(type(x)==int and x>=0 for x in j['counts']) for j in jobs[:8])
 assert sum(v['n']+len(v['detail']['late_completions']) for v in ticks)==3000
 timing=[json.loads(line) for line in (d/'timing.jsonl').read_text().splitlines()]
 assert len(timing)==76 and not (d/'stop.json').exists()
 for i,t in enumerate(timing):
  assert t['i']==i and t['deadline']==start+i*200000000 and not t['stop']
  assert 0<=t['late_ns']==t['now']-t['deadline']<100000000
  assert t['now']==(ticks[i-1]['now'] if i else m['t0'])
 assert not (d/'moves.jsonl').exists()
 path=d/'weights.jsonl'
 writes=[json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []
 final=m['groups_after']
 assert len(final)==2 and all(not g['cgroup.procs'] for g in final)
 if mode in ('v3','v4'):
  audit_weights(d,[v for v in ticks if v['before']!=v['after']],jobs[8]['pid'],final)
 else:
  assert not writes and [g['cpu.weight'] for g in final]==[fg['cpu.weight'],'100']
 intervals=[(a['verified_ns']-start,b['verified_ns']-start) for a,b in zip(writes[::2],writes[1::2])]
 if mode=='fixed':intervals=[(0,15000000000)]
 return dict(trial=n,mode=mode,actions=changes,cleanup=any(x['reason']=='cleanup' for x in writes),
             metrics=metrics(lat,[j['counts'] for j in jobs[:8]],intervals))

def metrics(lat,counts,intervals):
 result={}
 for label,seconds in [('all',range(15)),('high',HIGH),('low',sorted(set(range(15))-set(HIGH))),
                       ('burst1',range(3,6)),('burst2',range(9,12))]:
  part=[v for s in seconds for v in lat[s*200:s*200+200]]
  amounts=[sum(row[s] for s in seconds) for row in counts]
  assert sum(amounts)>0
  weighted=sum(max(0,min(b,(s+1)*10**9)-max(a,s*10**9)) for a,b in intervals for s in seconds)
  result[label]=dict(requests=len(part),p99_ms=p99(part)/1e6,misses=sum(x>5000000 for x in part),
                     bg_mib_s=sum(amounts)/(16*len(seconds)),min_over_mean=8*min(amounts)/sum(amounts),
                     high_weight_s=weighted/1e9)
 return result

def transitions(actions,cleanup):
 # Classify by the completed decision window, not filesystem write latency.
 entries=[i for i,r in actions if r in ('protect','backlog_protect')]
 exits=[i for i,r in actions if r=='quiet']
 low=[i for i in entries if (i-1)//5 not in HIGH]
 match=(not cleanup and len(actions)==4 and len(entries)==len(exits)==2
        and 16<=entries[0]<=30<exits[0]<=45<entries[1]<=60<exits[1]<=74)
 return dict(entry_windows=entries,quiet_windows=exits,low_entries=low,
             two_cycles=match)

