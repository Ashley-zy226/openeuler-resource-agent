import ctypes as c, re
from pathlib import Path
from contextlib import contextmanager
lib=c.CDLL("libbpf.so.1",use_errno=True)
I,U,V,S=c.c_int,c.c_uint,c.c_void_p,c.c_char_p
def bind(name,r,*args):
 f=getattr(lib,name); f.restype=r; f.argtypes=args; return f
op=bind('bpf_object__open_file',V,S,V)
load=bind('bpf_object__load',I,V)
close=bind('bpf_object__close',None,V)
prog=bind('bpf_object__find_program_by_name',V,V,S)
attach=bind('bpf_program__attach',V,V)
destroy=bind('bpf_link__destroy',I,V)
fdof=bind('bpf_object__find_map_fd_by_name',I,V,S)
put=bind('bpf_map_update_elem',I,I,V,V,c.c_ulonglong)
get=bind('bpf_map_lookup_elem',I,I,V,V)
Pair=c.c_ulonglong*2
def read(fd,k):
 v=Pair(); assert get(fd,c.byref(U(k)),v)==0
 return list(v)
def target(fd,pid):
 assert put(fd,c.byref(U(0)),Pair(pid,0),0)==0
@contextmanager
def trace():
 for name,field,off in [('sched_wakeup','pid',24),('sched_switch','next_pid',56)]:
  fmt=Path('/sys/kernel/tracing/events/sched/'+name+'/format').read_text()
  assert re.search(r'field:pid_t '+field+r';\s*offset:'+str(off)+r';\s*size:4;',fmt)
 obj=op(b'wait.bpf.o',None); assert obj
 links=[]
 try:
  assert load(obj)==0
  fd=fdof(obj,b'events'); assert fd>=0
  for name in (b'wake',b'run'):
   p=prog(obj,name); assert p
   l=attach(p); assert l
   links.append(l)
  yield fd
 finally:
  for l in links: destroy(l)
  close(obj)
if __name__=='__main__':
 import time,os
 with trace() as fd:
  target(fd,os.getpid())
  for i in range(5):time.sleep(.02)
  assert read(fd,0)[1]>=4
  print("self-check wakeup pairs",read(fd,0)[1])
