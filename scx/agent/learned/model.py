"""One ridge regressor per SCX expert and scene. No third-party runtime."""
from dataclasses import asdict
import json
from math import dist, fsum, log2
from statistics import mean

from agent.decision.prediction import bound_rank
from agent.decision.scoring import forecast, select
from baseline.r2 import POLICIES

EXPERTS = POLICIES[1:]
FEATURES = ["cpu_util", "runq_per_cpu", "log2_ctxt_plus_one", "releases_per_s"]
SCALES = [0.10, 1.0, 1.0, 100.0]
RIDGE = 1.0
MAX_DISTANCE = 1.5


def vector(recognition, scene, cpus):
    """Match the exact three-window measurements used in fitting."""
    if not recognition or recognition["scene"] != scene or recognition["consecutive"] < 3:
        return None
    stats = recognition["rolling"]
    if (not cpus or recognition["features"]["logical_cpus"] != cpus
            or stats["windows"] != 3 or stats["runq_per_cpu_count"] != 3
            or stats["ctxt_per_cpu_s_count"] != 3 or stats["releases_per_s_median"] is None):
        return None
    return [stats["cpu_util_median"], stats["runq_per_cpu_median"],
            log2(1 + stats["ctxt_per_cpu_s_median"]), stats["releases_per_s_median"]]


def scale(row, center):
    return [(x - c) / s for x, c, s in zip(row, center, SCALES)]


def dot(a, b):
    return fsum(x * y for x, y in zip(a, b))


def regress(xs, ys):
    """Solve (X'X + lambda I)b = X'(y - mean(y)); X already centered."""
    intercept = mean(ys)
    centered = [y - intercept for y in ys]
    columns = list(zip(*xs))
    matrix = [[dot(u, v) + (RIDGE if i == j else 0) for j, v in enumerate(columns)]
              + [dot(u, centered)] for i, u in enumerate(columns)]
    # The regularized Gram matrix is positive definite even for constant inputs.
    for i, row in enumerate(matrix):
        pivot = row[i]
        row[:] = [x / pivot for x in row]
        for j, other in enumerate(matrix):
            if i != j:
                other[:] = [x - other[i] * y for x, y in zip(other, row)]
    return dict(intercept=intercept, weights=[row[-1] for row in matrix])


def examples(profiles, scene, rules):
    items = profiles.block_items(scene)
    if not items or any(set(g) != set(POLICIES) for _, g in items):
        raise ValueError(f"Expected complete three-policy blocks for {scene}")
    cpus = len(profiles.environment.get("cpus", []))
    rows = []
    for key, group in items:
        context = profiles.contexts.get((scene, key))
        x = vector(context, scene, cpus)
        outcome = forecast([group], scene, "default", rules)
        rows.append(dict(block=key, x=x, group=group, span=profiles.intervals[scene, key],
                         gain={p: outcome[p]["net_gain_pct"] for p in EXPERTS},
                         rejected={p: outcome[p]["rejected"] for p in POLICIES}))
    return sorted(rows, key=lambda r: r["span"])


def fit_scene(rows, rules):
    usable = [r for r in rows if r["x"] is not None]
    required = max(5, rules.min_blocks, bound_rank(1, rules.confidence_level)[1])
    result = dict(required=required, used=[r["block"] for r in usable],
                  excluded=[r["block"] for r in rows if r["x"] is None], regressors={})
    if len(usable) < required:
        return result
    center = [mean(col) for col in zip(*(r["x"] for r in usable))]
    xs = [scale(r["x"], center) for r in usable]
    result.update(center=center, support=xs)
    for expert in EXPERTS:
        result["regressors"][expert] = regress(xs, [r["gain"][expert] for r in usable])
    return result


def fit(profiles, rules):
    if profiles.split not in ("train", "synthetic"):
        raise ValueError("Only train data can produce a model")
    scenes = sorted({s for s, _ in profiles.groups})
    models = {s: fit_scene(examples(profiles, s, rules), rules) for s in scenes}
    if not any(m["regressors"] for m in models.values()):
        raise ValueError("Insufficient usable training blocks for all scenes")
    return dict(version="ridge-v1", split=profiles.split, run_ids=list(profiles.run_ids),
                workers=profiles.workers, logical_cpus=len(profiles.environment["cpus"]),
                objectives=asdict(rules), features=FEATURES, scales=SCALES,
                ridge=RIDGE, max_distance=MAX_DISTANCE, scenes=models)


def verified_model(path, profiles, rules):
    """Small models are reproducible; verify against the supplied training archives."""
    saved = json.loads(path.read_text())
    expected = fit(profiles, rules)
    if json.dumps(saved, sort_keys=True, allow_nan=False) != json.dumps(expected, sort_keys=True, allow_nan=False):
        raise ValueError("Model differs from recomputed training data or objectives")
    return expected


def rank(model, x, scores, rules):
    """Rerank only admissible, supported improvements originating from default."""
    base, reason = select(scores, "default", rules)
    info = dict(baseline=base, baseline_reason=reason, candidate=None, predictions_pct={})
    if not model or not model["regressors"]:
        return dict(info, reason="insufficient_training_blocks")
    if x is None:
        return dict(info, reason="missing_or_unstable_features")
    z = scale(x, model["center"])
    nearest = min(dist(z, row) for row in model["support"])
    info["nearest_distance"] = nearest
    if nearest > MAX_DISTANCE:
        return dict(info, reason="out_of_distribution")
    predictions = {p: r["intercept"] + dot(z, r["weights"])
                   for p, r in model["regressors"].items()}
    info["predictions_pct"] = predictions
    if reason != "improve":
        return dict(info, reason=reason)
    eligible = [p for p in EXPERTS if not scores[p]["rejected"]
                and scores[p]["confidence"]["status"] == "supported"
                and predictions[p] > 0 and predictions[p] >= rules.min_gain_pct]
    if not eligible:
        return dict(info, reason="learned_gain_too_low")
    top = max(predictions[p] for p in eligible)
    winners = [p for p in eligible if top - predictions[p] < 1e-8]
    if len(winners) != 1:
        return dict(info, reason="learned_tie")
    return dict(info, reason="learned_improve", candidate=winners[0])
