"""Render publication PNGs with Pillow. Set REPORT_FONT to a Chinese TTF on Linux."""

import json
import math
import os
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

DOC = Path(__file__).resolve().parents[1] / "docs"
OUT = DOC / "figures"
S = 2
INK, MUTED, GRID = "#112D45", "#476075", "#CEDCE5"
BLUE, GREEN, ORANGE, RED = "#225CAB", "#00786D", "#B75216", "#AB353B"
PALE = {
    INK: "#EFF4F8",
    BLUE: "#EBF2FF",
    GREEN: "#E4F6F1",
    ORANGE: "#FFF1E3",
    RED: "#FCEBED",
}


@lru_cache(None)
def font(size, bold):
    custom = os.environ.get("REPORT_FONT")
    name = "Medium" if bold else "Light"
    return ImageFont.truetype(
        custom or f"/System/Library/Fonts/STHeiti {name}.ttc",
        size * S,
        index=0 if custom else 1,
    )


def label(x, y, text, size=25, color=INK, align="m", bold=False, width=None):
    f = font(size, bold)
    w = pen.textlength(text, font=f) / S
    if width and w > width:
        raise ValueError((text, w, width))
    pen.text(
        (x * S, y * S),
        text,
        font=f,
        anchor=align + "m",
        fill=color,
        stroke_width=int(bold),
        stroke_fill=color,
    )


def rect(x, y, w, h, fill, edge=None, r=10):
    pen.rounded_rectangle(
        (x * S, y * S, (x + w) * S, (y + h) * S),
        radius=r * S,
        fill=fill,
        outline=edge,
        width=2 * S,
    )


def line(points, c=GRID, lw=2):
    pen.line([(round(x * S), round(y * S)) for x, y in points], fill=c, width=lw * S)


def arrow(*points, c=BLUE):
    line(points, c, 3)
    (x0, y0), (x, y) = points[-2:]
    a = math.atan2(y - y0, x - x0)
    pen.polygon(
        [(x * S, y * S)]
        + [
            ((x - 15 * math.cos(a + k)) * S, (y - 15 * math.sin(a + k)) * S)
            for k in (-0.47, 0.47)
        ],
        fill=c,
    )



def start(n, title, sub, h):
    global img, pen
    img = Image.new("RGB", (1200 * S, h * S), "white")
    pen = ImageDraw.Draw(img)
    rect(32, 24, 72, 50, INK, r=7)
    label(68, 48, f"{n:02}", 28, "white", bold=True)
    label(126, 47, title, 35, INK, "l", True, 1030)
    label(34, 104, sub, 23, MUTED, "l", width=1140)
    line([(32, 138), (1168, 138)])


def save(name):
    img.save(OUT / (name + ".png"), optimize=True)


def row(y, items, color, height=100):
    gap = 38
    width = (1136 - (len(items)-1)*gap) / len(items)
    for i, (title, desc) in enumerate(items):
        x = 32 + i*(width+gap)
        rect(x, y, width, height, PALE[color], color, 12)
        label(x+width/2, y+height/2-19, title, 26, color, bold=True, width=width-12)
        label(x+width/2, y+height/2+19, desc, 21, INK, width=width-10)
        if i:
            arrow((x-gap+4, y+height/2), (x-4, y+height/2), c=color)


def heading(y, title, note, color):
    rect(32, y-13, 7, 26, color, r=3)
    label(52, y, title, 26, color, "l", True, 615)
    label(1168, y, note, 21, MUTED, "r", width=490)


def architecture():
    start(1, "EulerScope V5.2.0  系统架构",
          "规划给出建议，控制器依据实时观测独立决策。只有显式授权的执行入口可以改变系统状态。", 998)
    heading(178, "目标规划  /  copilot · studio", "只读建议 · execution=false", INK)
    row(207, [("目标与吞吐预算", "本地规则 · 可选 DeepSeek"),
              ("只读工具调用", "V4 回放 · CPU 配对 · 六核复测"),
              ("本地风险评估", "模拟或保持 · 证据编号")], INK)
    heading(362, "前台动态保护  /  agent live", "每窗 200 ms · 真机写入需 --apply", GREEN)
    row(392, [("eBPF 与应用观测", "唤醒等待 · 应用延迟"),
              ("前台 Skill", "识别压力 · 判断回退"),
              ("策略仲裁", "归属 · 在途请求 · 预算"),
              ("资源执行器", "写入并读回 cpu.weight")], GREEN)
    arrow((1039,492), (1039,537), (161,537), (161,496), c=GREEN)
    rect(305,515,590,45,"white")
    label(600,537,"下一窗复查前台延迟与后台用量，决定保持或释放",22,GREEN,bold=True,width=580)
    heading(608, "观测与审计  /  agent watch · loop · audit", "只读展示 · 回放使用模拟后端", INK)
    for x,t,b in [(32,"watch  ·  实时监控","日志事件 → 本机只读控制台"),
                  (416,"loop  ·  历史回放","900 个窗口 → 核对决策与权重"),
                  (800,"audit  ·  执行审计","意图与回执 → 核对请求编号")]:
        rect(x,638,368,94,PALE[INK])
        label(x+184,666,t,24,INK,bold=True,width=356)
        label(x+184,705,b,21,MUTED,width=356)
    line([(32,768),(1168,768)])
    heading(811,"CPU 调度专项  /  scx/","独立运行 · 与前台调权分开验证",BLUE)
    row(843,[("负载特征与反馈","CPU 利用率 · 运行队列 · 任务率"),
             ("规则或学习型路由","比较收益、切换成本与风险"),
             ("R2 调度后端","default · scx_rusty · scx_lavd")],BLUE)
    save("architecture")


def marker(x, y, color, diamond=False):
    r = 9
    if diamond:
        pen.polygon([(round(a*S),round(b*S)) for a,b in
                     [(x-r-2,y),(x,y-r-2),(x+r+2,y),(x,y+r+2)]], fill=color)
    else:
        pen.ellipse(((x-r)*S,(y-r)*S,(x+r)*S,(y+r)*S),fill=color)


def reversal():
    data=json.loads((DOC.parent/"results/multicore.json").read_text())
    smoke=next(c["pairs"] for c in data["smoke"]
               if c["scenario"]=="pipe_rpc" and c["policy"]=="scx_lavd")
    pairs=smoke+data["formal"]
    assert len(smoke)==2 and len(pairs)==7
    start(10,"六核管道请求：LAVD 的尾延迟优势未能持续",
          "6 vCPU  ·  18 个后台进程  ·  每 5 ms 发出四路请求  ·  前台 P99 越低越好",892)
    marker(45,178,BLUE)
    label(66,178,"default",23,INK,"l",True)
    for x,color,n in [(203,GREEN,"LAVD 改善"),(401,RED,"LAVD 退化")]:
        marker(x,178,color,True)
        label(x+22,178,n,23,color,"l",True)
    label(1166,178,"横轴为 P99（ms），每大格相差 10 倍",22,MUTED,"r")
    def axis(v):
        return 169 + 152 * math.log10(v)
    for y,txt in [(232,"短测   /   每轮 10 秒"), (431,"复测   /   每轮 15 秒")]:
        rect(32,y-22,1136,45,PALE[INK],r=6)
        label(48,y,txt,22,INK,"l",True)
        for x,n in [(892,"默认 (ms)"),(1034,"LAVD (ms)"),(1153,"时延比")]:
            label(x,y,n,20,INK,"r",True)
    for v in [1,10,100,1000,10000]:
        x=axis(v)
        for top,bottom in [(256,398),(455,785)]:
            line([(x,top),(x,bottom)])
        label(x,809,f"{v:,}",20,MUTED)
    for i,pair in enumerate(pairs):
        ref,alt=pair["default"],pair["candidate"]
        assert ref["policy"]=="default" and alt["policy"]=="scx_lavd"
        assert ref["duration_s"]==alt["duration_s"]==(10 if i<2 else 15)
        a,b=ref["p99_ms"],alt["p99_ms"]
        assert 1<=min(a,b)<=max(a,b)<=10000
        color=GREEN if b<a else RED
        y=294+67*i if i<2 else 488+66*(i-2)
        label(48,y,f"第 {pair['block']} 组",22,INK,"l",True)
        line([(axis(a),y),(axis(b),y)],color,4)
        marker(axis(a),y,BLUE)
        marker(axis(b),y,color,True)
        label(892,y,f"{a:.3f}",22,INK,"r")
        label(1034,y,f"{b:,.3f}",22,color,"r",True)
        label(1153,y,f"{b/a:.2f}×" if b<a else f"{b/a:.1f}×",22,color,"r",True)
    label(48,809,"对数轴",20,MUTED,"l")
    line([(32,837),(1168,837)])
    label(35,865,"时延比 = LAVD P99 / default P99。短测用于筛选，复测独立统计。每行对应一个区组。",21,MUTED,"l",width=1130)
    save("multicore")


if __name__=="__main__":
    architecture()
    reversal()
