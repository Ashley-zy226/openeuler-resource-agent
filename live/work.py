from plan import repeats
import mmap
import os,sys,time,hashlib,json,resource
from pathlib import Path as P
clock=time.monotonic_ns
NS=10**9
def stamp():
 a=clock(); raw=time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW); b=clock()
 return [(a+b)//2,raw,b-a]
def info():
 r=resource.getrusage(0)
 return [time.process_time_ns(),r.ru_nvcsw,r.ru_nivcsw,P('/proc/self/schedstat').read_text()]
def worker(role,out):
 buf=bytes(65536)
 loc=P('/proc/self/cgroup')
 if role=='fg':
  with (P(out).parent/'live.bin').open('rb+') as f:live=memoryview(mmap.mmap(f.fileno(),0)).cast('Q')
 print('ready',flush=True)
 start,offset,length=map(int,input().split()); stop=start+(offset+length)*5000000; end=start+15*NS
 cg=loc.read_text().strip()
 assert start>clock()
 time.sleep(max(0,(start-clock())/NS))
 before=stamp()
 data=dict(pid=os.getpid(),cg=cg,before=before,usage=info(),start=start)
 if role=='bg':
  counts=[0]*15
  time.sleep(max(0,(start+offset*5000000-clock())/NS))
  while clock()<stop:
   hashlib.sha256(buf).digest()
   now=clock();i=(now-start)//NS
   if now<stop:counts[i]+=1
  time.sleep(max(0,(end-clock())/NS))
  data['counts']=counts
 else:
  rows=[]
  for i in range(3000):
   due=start+i*5000000
   left=due-clock()
   if left>0:time.sleep(left/NS)
   actual=clock()
   for _ in range(repeats(i)):
    hashlib.sha256(buf).digest()
   rows.append([due,actual,clock()]);live[i]=rows[-1][2]-due
  data['tasks']=rows
  data['repeats']=[repeats(i) for i in range(3000)]
 data.update(after=stamp(),usage_end=info())
 with open(out,'x') as f:json.dump(data,f)
if __name__=='__main__':worker(*sys.argv[1:])
