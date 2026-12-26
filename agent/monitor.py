"""Independent observation process. Never imported by the measurement driver."""
import json, math, time
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from .integration import LIVE,closed_loop,verify

ROOT=LIVE.parent

def event(x, expected, source):
    if x["i"]!=expected or not 1<=expected<=75:
        raise ValueError("window sequence")
    l=x["latencies"]
    busy=x["busy"]
    pending=x.get("pending",x.get("detail",{}).get("pending"))
    if (not isinstance(l,list) or len(l)>40 or not 0<=busy<=2.5 or
        not all(type(v) is int and v>=0 for v in l) or type(pending)!=int or pending<0 or
        not all(type(x[k]) is bool for k in ("before","after")) or not isinstance(x["reason"],str)):
        raise ValueError("invalid telemetry")
    return dict(schema="5.0.2",source=source,window=expected,busy=round(busy,4),
                p99=round(sorted(l)[math.ceil(len(l)*.99)-1]/1e6,4) if l else None,
                samples=len(l),pending=pending,misses=sum(y>5000000 for y in l),
                weight=1000 if x["after"] else 100,changed=x["before"]!=x["after"],
                reason=x["reason"])

def history():
    verify()
    raw=json.loads((ROOT/"data/observations.json").read_bytes())
    result={}
    for dataset,groups in raw.items():
        for k,rows in groups.items():
            verified=list(closed_loop(dataset,int(k)))
            if len(verified)!=len(rows):raise ValueError("incomplete replay")
            result[dataset+"-"+k]=[event(x,i,"replay") for i,x in enumerate(rows,1)]
    return result

def follow(path):
    # Wait for newline before parsing. Each browser owns a separate read cursor.
    offset=0
    index=1
    identity=None
    while index<=75:
        if path.is_symlink() or path.resolve()!=path.absolute():
            raise ValueError("unexpected link")
        if not path.exists():
            if identity is not None:raise ValueError("file removed")
            yield None
            continue
        stat=path.stat()
        if identity is None:identity=stat.st_ino
        if stat.st_ino!=identity or stat.st_size<offset:raise ValueError("stream replaced")
        with path.open("rb") as f:
            f.seek(offset)
            line=f.readline(65537)
        if len(line)>65536:raise ValueError("oversized record")
        if not line.endswith(bytes([10])):
            yield None
            continue
        item=event(json.loads(line),index,"guest_log")
        offset+=len(line)
        index+=1
        yield item

def page(data, plans=None, *, interactive=False):
    def embed(obj):
        return json.dumps(obj, ensure_ascii=True, allow_nan=False,
                          separators=(",", ":")).replace("<", chr(92)+"u003c")
    template = (ROOT/"dashboard/index.html").read_text(encoding="utf8")
    if "trial" not in data:
        if plans is None:
            from .copilot import presets
            from .recordings import recordings
            plans = {**recordings(), **presets()}
        from .ablation import experiment
        panel = (ROOT/"dashboard/copilot.html").read_text(encoding="utf8")
        study = (ROOT/"dashboard/ablation.html").read_text(encoding="utf8")
        panel += study.replace("/*STUDY*/null", embed(experiment()))
        if interactive:
            panel = panel.replace('id="custom" hidden', 'id="custom"')
        template = template.replace("<!--PLANNER-->", panel)
    return template.replace("/*DATA*/null",embed(data)).replace("/*PLANS*/null",embed(plans))

def serve(trial,port):
    if trial not in (2,3,5,8):raise ValueError("V4 trial required")
    log=LIVE/"formal"/f"{trial:02}-v4"/"events.jsonl"
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.headers.get("Host") not in (f"127.0.0.1:{port}",f"localhost:{port}"):
                return self.send_error(403)
            if self.path not in ("/","/events"):return self.send_error(404)
            self.send_response(200)
            self.send_header("Content-Type","text/html; charset=utf-8" if self.path=="/" else "text/event-stream")
            self.send_header("Cache-Control","no-store")
            self.send_header("Cross-Origin-Resource-Policy","same-origin")
            self.end_headers()
            if self.path=="/":
                self.wfile.write(page({"trial":trial}).encode())
                return
            def send(obj):
                self.wfile.write(("data: "+json.dumps(obj)+chr(10)*2).encode())
                self.wfile.flush()
            try:
                for row in follow(log):
                    if row is None:
                        if (log.parent/"stop.json").exists():
                            send({"stop":True})
                            return
                        time.sleep(.2)
                    else:send(row)
                send({"end":True})
            except (BrokenPipeError,ConnectionResetError):return
            except (ValueError,KeyError,TypeError,OSError):send({"stop":True})
    with ThreadingHTTPServer(("127.0.0.1",port),Handler) as server:
        print(f"http://127.0.0.1:{port} | read-only {log}",flush=True)
        server.serve_forever()
