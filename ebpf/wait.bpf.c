#include <linux/bpf.h>
#include <bpf/bpf_helpers.h>
struct event { __u64 a,b; };
struct { __uint(type,BPF_MAP_TYPE_ARRAY); __uint(max_entries,4097);
 __type(key,__u32); __type(value,struct event); } events SEC(".maps");
// index 0: monitored TID, count. Schedule event offsets checked before loading.
static __always_inline int note(int tid,int switching) {
 __u32 zero=0;
 struct event *meta=bpf_map_lookup_elem(&events,&zero);
 if(!meta || !tid || meta->a != tid) return 0;
 __u32 i=meta->b+1;
 struct event *v=bpf_map_lookup_elem(&events,&i);
 if(!v) return 0;
 if(!switching) v->a=bpf_ktime_get_ns();
 else if(v->a){ v->b=bpf_ktime_get_ns(); meta->b=i; }
 return 0;
}
SEC("tracepoint/sched/sched_wakeup") int wake(void *ctx){return note(*(__s32 *)(ctx+24),0);}
SEC("tracepoint/sched/sched_switch") int run(void *ctx){return note(*(__s32 *)(ctx+56),1);}
char LICENSE[] SEC("license")="GPL";
