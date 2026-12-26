import json,time
from pathlib import Path
def snapshot(path):
    try:return Path(path).read_text().strip()
    except OSError:return None

def record(out,i,deadline,width,planned,now,pid,fd,read,buf,root):
    row=dict(i=i,deadline=deadline,planned=planned,now=now,late_ns=now-deadline,
             already_late=planned>=deadline,stop=now-deadline>=width//2,
             raw=time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW) if hasattr(time,'CLOCK_MONOTONIC_RAW') else None,
             boot=time.clock_gettime_ns(time.CLOCK_BOOTTIME) if hasattr(time,'CLOCK_BOOTTIME') else None,
             wall=time.time_ns(),driver_cpu=time.process_time_ns(),
             driver=snapshot('/proc/self/schedstat'),foreground=snapshot(f'/proc/{pid}/schedstat'),
             stat=(snapshot('/proc/stat') or 'NA').splitlines()[0],pressure=snapshot(root/'cpu.pressure'))
    row['record_ns']=time.monotonic_ns()-now
    with (out/'timing.jsonl').open('a') as f:print(json.dumps(row),file=f)
    if row['stop']:
        with (out/'stop.json').open('x') as f:
            json.dump(dict(timing=row,latencies=list(buf),
                           groups={g:snapshot(root/g/'cpu.stat') for g in ('bg','fg','control')}),f)
        count=0 if fd is None else read(fd,0)[1]
        with (out/'partial-wakes.json').open('x') as f:
            json.dump([read(fd,k) for k in range(1,min(count,4096)+1)],f)
        raise RuntimeError(f"STOP window {i}, late_ns={now-deadline}")
