import argparse, json
from .integration import audit,run,closed_loop,verify
from pathlib import Path
from dataclasses import asdict
from .contracts import Window
from .runtime import Agent
from skills.latency import SafetySkill,LatencyProtectionSkill
from tools.ports import MemoryWeight,status

ROOT=Path(__file__).resolve().parents[1]

def replay(k,dataset="block"):
    if dataset not in ("block","integration") or k not in range(1,5 if dataset=="integration" else 9):
        raise ValueError("dataset or block")
    a=Agent(MemoryWeight(),[SafetySkill(),LatencyProtectionSkill()])
    rows=[json.loads(x) for x in (ROOT/f"data/{dataset}{k}.jsonl").read_text().splitlines()]
    if len(rows)!=75:
        raise ValueError("incomplete block")
    try:
        for x in rows:
            w=Window(x["i"],x["busy"],tuple(x["waits"]),tuple(x["latencies"]),x["i"]==75)
            intent,r=a.step(w)
            if (intent.reason,r.old==1000,r.actual==1000)!=(x["reason"],x["before"],x["after"]):
                raise ValueError((k,w.i,"V4 mismatch"))
            yield dict(schema="5.0",dataset=dataset,mode="replay",block=k,window=w.i,busy=w.busy,
                       intent=asdict(intent),receipt=asdict(r))
    finally:
        a.restore()

def main():
    import sys
    if sys.argv[1:2]==["ablation"]:
        from .ablation import main as ablation
        return ablation(sys.argv[2:])
    if sys.argv[1:2]==["copilot"]:
        from .copilot import main as copilot
        return copilot(sys.argv[2:])
    if sys.argv[1:2]==["plan"]:
        from .planner import main as plan
        return plan(sys.argv[2:])
    p=argparse.ArgumentParser(epilog="离线消融请用 python3 -m agent ablation。智能规划请用 python3 -m agent copilot --help，兼容入口为 plan")
    p.add_argument("command",choices=["replay","status","loop","audit","live","dashboard","watch","studio"])
    p.add_argument("--block",type=int,choices=range(1,9))
    p.add_argument("--dataset",choices=["block","integration"],default="block")
    p.add_argument("--events",type=Path)
    p.add_argument("--journal",type=Path)
    p.add_argument("--stage",choices=["ready","pair","continue","pack"])
    p.add_argument("--apply",action="store_true")
    p.add_argument("--trial",type=int,choices=(2,3,5,8))
    p.add_argument("--port",type=int,default=8765)
    args=p.parse_args()
    if args.command=="live":
        run(args.stage,args.apply)
        return
    if args.apply or args.stage:
        p.error("live options require live")
    if args.command=="studio":
        from .studio import serve
        serve(args.port)
        return
    if args.command in ("dashboard","watch"):
        from .monitor import history,page,serve
        if args.command=="watch":
            if not args.trial:p.error("--trial required")
            serve(args.trial,args.port)
        else:
            target=ROOT/"EulerScope.html"
            target.write_bytes(page(history()).encode())
            print(target)
        return
    if args.command=="audit":
        if not args.journal:p.error("--journal required")
        print(json.dumps(audit(args.journal)))
        return
    if args.command=="loop":
        verify()
    if args.dataset=="integration" and args.block and args.block>4:p.error("integration blocks 1-4")
    engine=closed_loop if args.command=="loop" else replay
    if args.command=="status":
        print(json.dumps(status()))
        return
    rows=[v for k in ([args.block] if args.block else range(1,5 if args.dataset=="integration" else 9)) for v in (engine(k,args.dataset) if args.command=="replay" else engine(args.dataset,k))]
    if args.events:
        with args.events.open("x",encoding="utf8") as f:
            for row in rows:
                print(json.dumps(row),file=f)
    print("V4 parity OK | windows",len(rows),"| simulated changes",sum(r["receipt"]["changed"] for r in rows))

if __name__=="__main__":
    main()
