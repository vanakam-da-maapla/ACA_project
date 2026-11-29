#!/usr/bin/env python3
"""
multicore_independent_exp.py -- independent prefetching and LLC partitioning on 4 to 32 cores at three bandwidths
==================================================================================================================
Experiment 1 of the redone study, with ONE consistent setup for every core count:

  cores / mixes   4 / 40, 8 / 30, 16 / 20, 32 / 15 class-balanced mixes (homogeneous, two-, three- and four-class)
  LLC             512 KB per core: 2048 sets x (4 x cores) ways  -> 4 ways per core at every core count
  DRAM            cores/2 DDR4 channels (2 cores per channel, as on 4 cores); per-core bandwidth set by the transfer rate:
                    ample  2400 MT/s -> 9.6 GB/s per core
                    medium 1200 MT/s -> 4.8 GB/s per core
                    low     600 MT/s -> 2.4 GB/s per core
  prefetchers     each at the level it is designed for; a level a prefetcher does not cover gets an IP-stride prefetcher
                  (Pythia-repo stride.ini: 256 trackers, degree 2); no LLC prefetcher anywhere:
                    IPCP    L1D IPCP-L1   + L2 IPCP-L2      (ISCA'20, DPC-3)
                    Pythia  L1D IP-stride + L2 Pythia       (MICRO'21)
                    Bingo   L1D IP-stride + L2 Bingo        (HPCA'19, official Pythia-repo settings)
  length          25M warm-up + 100M simulated instructions per core (every run)

Per mix and bandwidth, the 2 x 2 factorial for every prefetcher (8 runs; the two no-prefetcher runs are shared):
  plain LRU, no PF | UCP, no PF | PF on plain LRU | PF + UCP (= independent operation)
Alone runs (for weighted / harmonic speedup, slowdown, fairness): every trace of the N-core mixes alone on the SAME
N-core machine (1 core, the whole LLC, all cores/2 channels, same transfer rate), without PF and with each prefetcher.

Nothing in the simulator sources changes: every run goes through scripts/run_4core_mixes_fixingKnob.py (throw-away build
copies; --dram-channels sets the channel count of the binary).  Results go to a NEW folder (default
multicore_independent_results/); nothing older is touched.  Re-running the same command resumes.

    python3 scripts/multicore_independent_exp.py --dry-run                     # plan + time estimate, runs nothing
    nohup python3 scripts/multicore_independent_exp.py --jobs 100 > multicore.log 2>&1 &
    python3 scripts/multicore_independent_exp.py --report-only                 # workbook from the logs (also while running)
    python3 scripts/multicore_independent_exp.py --cores 4,8 --jobs 100        # a subset of core counts first

Workbook multicore_independent_results/multicore_report.xlsx: Summary, Prefetch vs partition, Per mix, Per core,
By class, Mixes.  Definitions are in the sheet notes.
"""
import argparse
import csv
import heapq
import importlib.util
import itertools
import math
import random
import signal
import statistics as st
import subprocess
import sys
import threading
import time
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

RUNNER = "scripts/run_4core_mixes_fixingKnob.py"
SCALEUP = "scripts/4to8core_scaleup_exp.py"          # reused: log parser
CORE_MIXES = {4: 40, 8: 30, 16: 20, 32: 15}
BW = {"low": 600, "medium": 1200, "ample": 2400}      # MT/s with cores/2 channels -> 2.4 / 4.8 / 9.6 GB/s per core
GBPS = {600: 2.4, 1200: 4.8, 2400: 9.6}
LLC_SETS, WAYS_PER_CORE = 2048, 4
PFS = {"pythia": dict(ucp="ucp_pythia", lru="pythia", l1d="stride"),
       "ipcp": dict(ucp="ucp_ipcp", lru="ipcp", l1d=None),          # IPCP covers L1D itself
       "bingo": dict(ucp="ucp_bingo", lru="bingo", l1d="stride")}
L1D_STRIDE = "--l1d_prefetcher_types=stride --stride_num_trackers=256 --stride_pref_degree=2"   # Pythia-repo stride.ini
CLASSES = ["HCHP", "HCLP", "LCHP", "LCLP"]
PRINT_LOCK = threading.Lock()


def say(msg):
    with PRINT_LOCK:
        print("%s %s" % (datetime.now().strftime("%H:%M:%S"), msg), flush=True)


def load(root, rel, name):
    spec = importlib.util.spec_from_file_location(name, root / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def channels(n):
    return max(1, n // 2)


def ways(n):
    return WAYS_PER_CORE * n


# ----------------------------------------------------------------------------------------------------------------------
# Mixes: the same composition types at every core count, as fractions of the cores
# ----------------------------------------------------------------------------------------------------------------------
def mix_plan(n, count):
    """Composition types (name, {class: cores}).  Every class is the majority equally often in each type."""
    H1, H2, L1, L2 = CLASSES
    homo = [("homogeneous", {c: n}) for c in CLASSES]
    pairs = [(H1, H2), (L1, L2), (H1, L1), (H2, L2), (H1, L2), (H2, L1)]
    half = [("two-class 1/2+1/2", {a: n // 2, b: n // 2}) for a, b in pairs]
    maj = [("two-class 3/4+1/4", {a: 3 * n // 4, b: n // 4}) for k in range(3) for a, b in
           [(CLASSES[i], CLASSES[(i + 1 + k) % 4]) for i in range(4)]]                    # 12: each class majority 3x
    tri = []
    for k in range(3):                                                                    # 12: each class majority 3x
        for a in CLASSES:
            others = [x for x in CLASSES if x != a]
            b, c = [x for j, x in enumerate(others) if j != k]
            tri.append(("three-class 1/2+1/4+1/4", {a: n // 2, b: n // 4, c: n // 4}))
    four = ("four-class 1/4 each", {c: n // 4 for c in CLASSES})
    take = {40: (4, 6, 12, 12, 6), 30: (4, 6, 8, 8, 4), 20: (4, 4, 4, 4, 4), 15: (4, 3, 4, 2, 2)}.get(count)
    if take is None:                                  # any other count: round-robin over the types
        allt = homo + half + maj + tri + [four] * 4
        return [allt[i % len(allt)] for i in range(count)]
    h, p, m, t, f = take
    return homo[:h] + half[:p] + maj[:m] + tri[:t] + [four] * f


def make_mixes(R, n, count, seed):
    pools, _ = R.clear_pools(R.embedded_traces(), R.MEDIAN_CACHE, R.MEDIAN_PREFETCH, 1.75)
    rng = random.Random(seed * 1000 + n)
    use = Counter()
    mixes = []
    for i, (mtype, comp) in enumerate(mix_plan(n, count), 1):
        assert sum(comp.values()) == n, (mtype, comp)
        cores = []
        for c in CLASSES:
            k = comp.get(c, 0)
            if not k:
                continue
            pick = []
            while len(pick) < k:                     # more cores than traces in a class -> traces repeat (least-used first)
                cand = sorted(pools[c], key=lambda t: (use[t.name], rng.random()))
                fams = {R.family(t.name) for t in pick}
                nxt = next((t for t in cand if R.family(t.name) not in fams and t not in pick), None) or \
                    next((t for t in cand if t not in pick), None) or cand[0]
                pick.append(nxt)
                use[nxt.name] += 1
            cores += [(t.name, c) for t in pick]
        rng.shuffle(cores)
        label = "_".join("%dx%s" % (comp[c], c) for c in CLASSES if comp.get(c))
        mixes.append(dict(id=i, name="mix%02d_%s" % (i, label), type=mtype,
                          traces=[t for t, _ in cores], classes=[c for _, c in cores]))
    return mixes


def write_mixes(path, mixes, n):
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["mix_id", "mix_name", "type", "n_high_cache", "n_high_prefetch"]
                   + sum([["core%d_trace" % c, "core%d_class" % c] for c in range(n)], []))
        for m in mixes:
            w.writerow([m["id"], m["name"], m["type"], sum(c.startswith("HC") for c in m["classes"]),
                        sum(c.endswith("HP") for c in m["classes"])]
                       + sum([[t, c] for t, c in zip(m["traces"], m["classes"])], []))


# ----------------------------------------------------------------------------------------------------------------------
# Plan
# ----------------------------------------------------------------------------------------------------------------------
class Run:
    def __init__(self, n, kind, key, spec, lru, mix, bw, cfg, pf, prio):
        self.n, self.kind, self.key, self.spec, self.lru = n, kind, key, spec, lru
        self.mix, self.bw, self.cfg, self.pf, self.prio = mix, bw, cfg, pf, prio
        self.cores = 1 if kind == "alone" else n


def plan_runs(sets, a):
    runs = []
    order = {k: i for i, k in enumerate(a.bws)}
    for ni, n in enumerate(a.cores):
        mixes, alone = sets[n]
        for bwname in a.bws:
            bw = BW[bwname]
            sfx, knob = "_" + bwname, "+bw=%d" % bw
            for m in alone:
                pr = (ni, 0, order[bwname], m["id"])
                runs.append(Run(n, "alone", "alone_nopf" + sfx, "plain" + knob, True, m["id"], bw, "alone", None, pr))
                for p in a.pfs:
                    runs.append(Run(n, "alone", "alone_%s%s" % (p, sfx), PFS[p]["lru"] + knob, True, m["id"], bw,
                                    "alone", p, pr))
            for m in mixes:
                pr = (ni, 1, order[bwname], m["id"])
                runs.append(Run(n, "mix", "lru_nopf" + sfx, "plain" + knob, True, m["id"], bw, "none", None, pr))
                runs.append(Run(n, "mix", "ucp_nopf" + sfx, "ucp" + knob, False, m["id"], bw, "part", None, pr))
                for p in a.pfs:
                    runs.append(Run(n, "mix", "lru_%s%s" % (p, sfx), PFS[p]["lru"] + knob, True, m["id"], bw, "pf", p, pr))
                    runs.append(Run(n, "mix", "ucp_%s%s" % (p, sfx), PFS[p]["ucp"] + knob, False, m["id"], bw, "both", p,
                                    pr))
    return runs


# ----------------------------------------------------------------------------------------------------------------------
# Runner pool
# ----------------------------------------------------------------------------------------------------------------------
class Study:
    def __init__(self, a, sets, parse_log, find_log):
        self.a, self.sets = a, sets
        self.parse_log, self.find_log = parse_log, find_log
        self.mixes = {n: {m["id"]: m for m in sets[n][0]} for n in sets}
        self.alone = {n: {m["id"]: m for m in sets[n][1]} for n in sets}
        self.heap, self.cv, self.seq = [], threading.Condition(), itertools.count()
        self.stop, self.procs, self.plock = False, set(), threading.Lock()
        self.left, self.status = 0, {}
        self.walls = defaultdict(list)           # cores of the run -> minutes per M instructions per core

    def run_dir(self, r):
        return self.a.out / ("%dcore" % r.n) / r.kind / r.key / ("mix%02d" % r.mix)

    def csv_path(self, r):
        return self.a.out / ("%dcore" % r.n) / ("mixes_alone.csv" if r.kind == "alone" else "mixes.csv")

    def log_of(self, r):
        log = self.find_log(self.run_dir(r))
        if log and self.parse_log(log, r.cores)["complete"]:
            return log
        return None

    def submit(self, r):
        with self.cv:
            heapq.heappush(self.heap, (r.prio, next(self.seq), r))
            self.left += 1
            self.cv.notify()

    def worker(self):
        while True:
            with self.cv:
                if self.stop or not self.heap:
                    return
                _, _, r = heapq.heappop(self.heap)
            try:
                self.run(r)
            finally:
                with self.cv:
                    self.left -= 1

    def runner_cmd(self, r, d):
        a = self.a
        return [sys.executable, str(a.root / RUNNER), "--root", str(a.root), "--cores", str(r.cores),
                "--mixes-csv", str(self.csv_path(r)), "--llc-sets", str(LLC_SETS), "--llc-ways", str(ways(r.n)),
                "--dram-channels", str(channels(r.n)), "--experiment", r.spec, "--only", str(r.mix),
                "--warmup", "%g" % a.warmup, "--sim", "%g" % a.sim, "--results-dir", str(d), "--jobs", "1",
                "--no-verify"] + (["--repl", "lru"] if r.lru else []) + \
            (["--extra-opts=" + L1D_STRIDE] if r.pf and PFS[r.pf]["l1d"] == "stride" else []) + a.runner_args

    def run(self, r):
        d = self.run_dir(r)
        if self.log_of(r):
            self.status[str(d)] = "OK"
            return
        if self.a.dry_run or self.stop:
            return
        d.mkdir(parents=True, exist_ok=True)
        cmd = self.runner_cmd(r, d)
        (d / "study_command.txt").write_text(" ".join(cmd) + "\n")
        t0 = time.time()
        with open(d / "runner_output.txt", "w") as f:
            p = subprocess.Popen(cmd, cwd=str(self.a.root), stdout=f, stderr=subprocess.STDOUT)
            with self.plock:
                self.procs.add(p)
            try:
                p.wait()
            finally:
                with self.plock:
                    self.procs.discard(p)
        if self.stop:
            return
        wall = (time.time() - t0) / 60
        ok = self.log_of(r) is not None
        self.status[str(d)] = "OK" if ok else "FAILED"
        if ok:
            self.walls[r.cores].append(wall / (self.a.warmup + self.a.sim))
        say("%2d-core %-5s %-18s mix%02d %s %.0f min (%d queued or running)"
            % (r.n, r.kind, r.key, r.mix, "OK" if ok else "FAILED: %s" % d, wall, self.left - 1))

    def kill(self):
        with self.cv:
            self.stop = True
            self.heap.clear()
        with self.plock:
            for p in list(self.procs):
                try:
                    p.send_signal(signal.SIGTERM)
                except Exception:
                    pass

    # ------------------------------------------------------------------------------------------------------------------
    # Analysis
    # ------------------------------------------------------------------------------------------------------------------
    def analyse(self, runs):
        L = {}
        for r in runs:
            log = self.log_of(r)
            if log:
                L[(r.n, r.key, r.mix)] = (r, self.parse_log(log, r.cores))
        alone = {}                                     # (n, bw, trace, pf) -> IPC alone
        for (n, key, mid), (r, pl) in L.items():
            if r.kind == "alone":
                alone[(n, r.bw, self.alone[n][mid]["traces"][0], r.pf)] = pl["cores"][0]["ipc"]
        A = defaultdict(list)
        for (n, key, mid), (r, pl) in sorted(L.items(), key=lambda kv: (kv[0][0], kv[0][1], kv[0][2])):
            if r.kind == "alone":
                continue
            m = self.mixes[n][mid]
            bwname = next(k for k, v in BW.items() if v == r.bw)
            ref = L.get((n, "lru_nopf_" + bwname, mid))
            ind = L.get((n, "ucp_%s_%s" % (r.pf, bwname), mid)) if r.pf else None
            sp, sl = [], []
            for i, c in enumerate(pl["cores"]):
                ki = (c["ins"] or 1) / 1000.0
                al = alone.get((n, r.bw, m["traces"][i], None))
                s = c["ipc"] / ref[1]["cores"][i]["ipc"] if ref else None
                sp.append(s)
                sl.append(al / c["ipc"] if al and c["ipc"] else None)
                u, x = c["pf_useful"], c["pf_useless"]
                q = [qq[i] for qq in pl["quotas"]]
                A["core"].append(dict(
                    cores=n, bandwidth=bwname, GBps_per_core=GBPS[r.bw], prefetcher=r.pf or "-", config=r.cfg, run=key,
                    mix=mid, mix_type=m["type"], core=i, trace=m["traces"][i], cls=m["classes"][i], ipc=round(c["ipc"], 5),
                    speedup_vs_neither=round(s, 4) if s else None,
                    casualty=(s < 0.98) if s else None,
                    slowdown_vs_alone=round(sl[-1], 4) if sl[-1] else None,
                    LLC_demand_MPKI=round(((c["llc_load_miss"] or 0) + (c["llc_rfo_miss"] or 0)) / ki, 3),
                    DRAM_reads_PKI=round(((c["llc_miss"] or 0) - (c["llc_wb_miss"] or 0)) / ki, 3),
                    LLC_miss_latency=c["llc_lat"], pf_issued_PKI=round(c["pf_issued"] / ki, 3),
                    pf_accuracy=round(u / (u + x), 4) if u + x else None,
                    ucp_mean_ways=round(sum(q) / len(q), 2) if q else None))
            ok_sl = all(sl)
            ins = sum(c["ins"] or 0 for c in pl["cores"]) / 1000.0
            bwl = pl["bw"]
            lat = [c["llc_lat"] for c in pl["cores"] if c["llc_lat"]]
            nws_ind = None
            if ind:
                nws_ind = sum(c["ipc"] / b["ipc"] for c, b in zip(pl["cores"], ind[1]["cores"])) / n
            A["mix"].append(dict(
                cores=n, bandwidth=bwname, GBps_per_core=GBPS[r.bw], prefetcher=r.pf or "-", config=r.cfg, run=key,
                mix=mid, mix_type=m["type"],
                throughput_vs_neither=round(sum(sp) / n, 4) if ref else None,
                throughput_vs_independent=round(nws_ind, 4) if nws_ind else None,
                worst_core_vs_neither=round(min(sp), 4) if ref else None,
                casualties=sum(x < 0.98 for x in sp) if ref else None,
                weighted_speedup=round(sum(1 / x for x in sl), 4) if ok_sl else None,
                harmonic_speedup=round(n / sum(sl), 4) if ok_sl else None,
                max_slowdown=round(max(sl), 4) if ok_sl else None,
                fairness_min_over_max=round(min(sl) / max(sl), 4) if ok_sl else None,
                LLC_demand_MPKI=round(sum((c["llc_load_miss"] or 0) + (c["llc_rfo_miss"] or 0) for c in pl["cores"]) / ins, 3),
                DRAM_reads_PKI=round(sum((c["llc_miss"] or 0) - (c["llc_wb_miss"] or 0) for c in pl["cores"]) / ins, 3),
                LLC_miss_latency=round(st.mean(lat), 1) if lat else None,
                DRAM_busy_gt50=round((bwl[2] + bwl[3]) / sum(bwl), 4) if bwl and sum(bwl) else None))
        # ---- prefetch vs partition, per core: PF only, UCP only, both; does UCP react to the prefetcher?
        idx = {(d["cores"], d["run"], d["mix"], d["core"]): d for d in A["core"]}
        for d in A["core"]:
            if d["config"] != "both":
                continue
            n, bwname, p, mid, i = d["cores"], d["bandwidth"], d["prefetcher"], d["mix"], d["core"]
            pf_ = idx.get((n, "lru_%s_%s" % (p, bwname), mid, i))
            pa_ = idx.get((n, "ucp_nopf_" + bwname, mid, i))
            if not (pf_ and pa_ and d["speedup_vs_neither"] and pf_["speedup_vs_neither"] and pa_["speedup_vs_neither"]):
                continue
            best1 = max(pf_["speedup_vs_neither"], pa_["speedup_vs_neither"])
            dw = (d["ucp_mean_ways"] - pa_["ucp_mean_ways"]) if d["ucp_mean_ways"] is not None and \
                pa_["ucp_mean_ways"] is not None else None
            A["inter"].append(dict(cores=n, bandwidth=bwname, prefetcher=p, mix=mid, core=i, trace=d["trace"], cls=d["cls"],
                                   pf_only=pf_["speedup_vs_neither"], ucp_only=pa_["speedup_vs_neither"],
                                   both=d["speedup_vs_neither"],
                                   interaction=round(d["speedup_vs_neither"] / (pf_["speedup_vs_neither"] *
                                                                               pa_["speedup_vs_neither"]), 4),
                                   both_worse_than_best_single=d["speedup_vs_neither"] < 0.98 * best1,
                                   ucp_ways_change_with_pf=round(dw, 2) if dw is not None else None,
                                   pf_accuracy=d["pf_accuracy"]))
        # ---- summary per (cores, bandwidth, prefetcher, config)
        for (n, bwname, p, cfg), ds in sorted(_group(A["mix"], lambda d: (d["cores"], d["bandwidth"], d["prefetcher"],
                                                                          d["config"])).items(),
                                              key=lambda kv: (kv[0][0], list(BW).index(kv[0][1]), kv[0][2], kv[0][3])):
            cs = [c for c in A["core"] if c["cores"] == n and c["bandwidth"] == bwname and c["prefetcher"] == p
                  and c["config"] == cfg]
            A["sum"].append(dict(
                cores=n, bandwidth=bwname, GBps_per_core=GBPS[BW[bwname]], prefetcher=p, config=cfg, mixes=len(ds),
                throughput_vs_neither_gmean=_gm([d["throughput_vs_neither"] for d in ds]),
                throughput_vs_independent_gmean=_gm([d["throughput_vs_independent"] for d in ds]),
                harmonic_speedup_mean=_mean([d["harmonic_speedup"] for d in ds]),
                weighted_speedup_mean=_mean([d["weighted_speedup"] for d in ds]),
                max_slowdown_mean=_mean([d["max_slowdown"] for d in ds]),
                fairness_mean=_mean([d["fairness_min_over_max"] for d in ds]),
                worst_core_vs_neither_mean=_mean([d["worst_core_vs_neither"] for d in ds]),
                casualties=sum(d["casualties"] or 0 for d in ds), cores_total=len(cs),
                casualty_share=round(sum(bool(c["casualty"]) for c in cs) / len(cs), 4) if cs else None,
                DRAM_reads_PKI_mean=_mean([d["DRAM_reads_PKI"] for d in ds]),
                LLC_demand_MPKI_mean=_mean([d["LLC_demand_MPKI"] for d in ds]),
                LLC_miss_latency_mean=_mean([d["LLC_miss_latency"] for d in ds]),
                DRAM_busy_gt50_mean=_mean([d["DRAM_busy_gt50"] for d in ds]),
                pf_accuracy_median=_med([c["pf_accuracy"] for c in cs])))
        for (n, bwname, p), ds in sorted(_group(A["inter"], lambda d: (d["cores"], d["bandwidth"], d["prefetcher"])).items(),
                                         key=lambda kv: (kv[0][0], list(BW).index(kv[0][1]), kv[0][2])):
            moved = [d for d in ds if d["ucp_ways_change_with_pf"] is not None and abs(d["ucp_ways_change_with_pf"]) >= 1]
            A["pp"].append(dict(cores=n, bandwidth=bwname, prefetcher=p, cores_total=len(ds),
                                both_worse_than_best_single_share=round(sum(d["both_worse_than_best_single"] for d in ds)
                                                                        / len(ds), 4),
                                interaction_median=_med([d["interaction"] for d in ds]),
                                ucp_allocation_changed_share=round(len(moved) / len(ds), 4),
                                gainers_median_pf_accuracy=_med([d["pf_accuracy"] for d in moved
                                                                 if d["ucp_ways_change_with_pf"] > 0]),
                                all_cores_median_pf_accuracy=_med([d["pf_accuracy"] for d in ds])))
        for (n, bwname, p, cfg, cl), ds in sorted(_group(A["core"], lambda d: (d["cores"], d["bandwidth"], d["prefetcher"],
                                                                               d["config"], d["cls"])).items(),
                                                  key=lambda kv: (kv[0][0], list(BW).index(kv[0][1]), kv[0][2:])):
            A["cls"].append(dict(cores=n, bandwidth=bwname, prefetcher=p, config=cfg, cls=cl, cores_in_class=len(ds),
                                 speedup_vs_neither_gmean=_gm([d["speedup_vs_neither"] for d in ds]),
                                 casualty_share=round(sum(bool(d["casualty"]) for d in ds) / len(ds), 4),
                                 pf_accuracy_median=_med([d["pf_accuracy"] for d in ds])))
        return A, L

    def write_report(self, runs):
        A, L = self.analyse(runs)
        done = Counter((r.n, r.kind) for (r, _) in L.values())
        out = self.a.out
        for name in ("sum", "pp", "mix", "core", "cls", "inter"):
            if A[name]:
                with open(out / ("%s.csv" % name), "w", newline="") as f:
                    w = csv.DictWriter(f, fieldnames=list(A[name][0].keys()))
                    w.writeheader()
                    w.writerows(A[name])
        try:
            from openpyxl import Workbook
            from openpyxl.styles import Font
        except ImportError:
            say("report: CSVs in %s (openpyxl missing, no workbook)" % out)
            return
        bold = Font(bold=True)
        wb = Workbook()
        sheets = (
            ("Summary", A["sum"], "Per core count, bandwidth, prefetcher and configuration. config: none = plain LRU without "
             "PF | part = UCP without PF | pf = PF on plain LRU | both = PF + UCP (independent operation). throughput = "
             "mean over the cores of a mix of IPC / IPC in the reference run of the same mix (geometric mean over mixes); "
             "'neither' = plain LRU without PF, 'independent' = PF + UCP. casualty = core > 2% slower than with neither. "
             "Weighted / harmonic speedup, slowdown and fairness use the IPC of the trace alone on the same machine "
             "without PF."),
            ("Prefetch vs partition", A["pp"], "Per core with PF + UCP: share of cores where both is >2% worse than the "
             "better single mechanism, interaction = both / (PF only x UCP only), share of cores whose mean UCP allocation "
             "changes by >= 1 way when the prefetcher is on, and the median prefetch accuracy of the cores that gain ways."),
            ("Per mix", A["mix"], "One row per simulation."),
            ("Per core", A["core"], "One row per core per simulation."),
            ("By class", A["cls"], "Per-core results aggregated by workload class."),
            ("Interaction", A["inter"], "Per core: PF only, UCP only and both, each vs neither."))
        first = True
        for name, data, note in sheets:
            ws = wb.active if first else wb.create_sheet(name)
            ws.title = name
            first = False
            ws.append([note])
            ws["A1"].font = bold
            if data:
                hdr = list(data[0].keys())
                ws.append(hdr)
                for c in ws[2]:
                    c.font = bold
                for d in data:
                    ws.append([d.get(k) for k in hdr])
                ws.freeze_panes = "A3"
        ws = wb.create_sheet("Mixes")
        ws.append(["cores", "mix", "name", "type", "traces (classes)"])
        for n in self.a.cores:
            for m in self.sets[n][0]:
                ws.append([n, m["id"], m["name"], m["type"], " ".join("%s(%s)" % x for x in zip(m["traces"], m["classes"]))])
        ws = wb.create_sheet("Setup")
        for row in (["cores", "mixes", "LLC sets x ways", "LLC MB", "DRAM channels", "bandwidths (MT/s -> GB/s per core)"],
                    *[[n, len(self.sets[n][0]), "%dx%d" % (LLC_SETS, ways(n)), LLC_SETS * ways(n) * 64 / 2 ** 20,
                       channels(n), ", ".join("%s %d -> %.1f" % (k, BW[k], GBPS[BW[k]]) for k in self.a.bws)]
                      for n in self.a.cores],
                    [], ["length: %g M warm-up + %g M simulated instructions per core" % (self.a.warmup, self.a.sim)],
                    ["finished simulations: %s" % ", ".join("%d-core %s %d" % (n, k, c) for (n, k), c in sorted(done.items()))]):
            ws.append(row)
        wb.save(out / "multicore_report.xlsx")
        say("report: %s (%d simulations finished)" % (out / "multicore_report.xlsx", len(L)))


def _group(rows, keyf):
    g = defaultdict(list)
    for r in rows:
        g[keyf(r)].append(r)
    return g


def _gm(v):
    v = [x for x in v if x]
    return round(math.exp(sum(math.log(x) for x in v) / len(v)), 4) if v else None


def _mean(v):
    v = [x for x in v if x is not None]
    return round(st.mean(v), 4) if v else None


def _med(v):
    v = [x for x in v if x is not None]
    return round(st.median(v), 4) if v else None


def main():
    here = Path(__file__).resolve().parent
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1], formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    ap.add_argument("--root", type=Path, default=here.parent if here.name == "scripts" else Path.cwd())
    ap.add_argument("-j", "--jobs", type=int, default=100)
    ap.add_argument("--cores", default="4,8,16,32", help="core counts to run (mix counts: %s)" % CORE_MIXES)
    ap.add_argument("--bandwidths", dest="bws", default="low,medium,ample", help="subset of %s" % ",".join(BW))
    ap.add_argument("--prefetchers", dest="pfs", default="pythia,ipcp,bingo", help="subset of %s" % ",".join(PFS))
    ap.add_argument("--mixes", default="", help="override mix counts, e.g. 4:40,8:30,16:20,32:15")
    ap.add_argument("--warmup", type=float, default=25, help="M instructions per core")
    ap.add_argument("--sim", type=float, default=100, help="M instructions per core")
    ap.add_argument("--no-alone", action="store_true", help="skip the alone runs (no weighted / harmonic speedup)")
    ap.add_argument("--rate", type=float, default=0.35, help="first guess for the time estimate: minutes per M "
                    "instructions per core of a 4-core run (scaled by cores/4)")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--out", type=Path, default=None)
    ap.add_argument("--no-build", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--report-only", action="store_true")
    ap.add_argument("--runner-arg", action="append", default=[], dest="runner_args")
    a = ap.parse_args()
    a.root = a.root.expanduser().resolve()
    a.out = (a.out or a.root / "multicore_independent_results").resolve()
    a.cores = [int(x) for x in a.cores.split(",") if x]
    a.bws = [x for x in a.bws.split(",") if x]
    a.pfs = [x for x in a.pfs.split(",") if x]
    counts = dict(CORE_MIXES)
    for kv in filter(None, a.mixes.split(",")):
        k, v = kv.split(":")
        counts[int(k)] = int(v)
    bad = [n for n in a.cores if n % 4 or n not in counts] + [b for b in a.bws if b not in BW] + \
          [p for p in a.pfs if p not in PFS]
    if bad:
        ap.error("unsupported: %s (cores: multiples of 4 with a mix count; bandwidths %s; prefetchers %s)"
                 % (bad, list(BW), list(PFS)))
    for f in (RUNNER, SCALEUP):
        if not (a.root / f).is_file():
            ap.error("%s not found under %s" % (f, a.root))
    R = load(a.root, RUNNER, "runner")
    S_ = load(a.root, SCALEUP, "scaleup")
    sets = {}
    for n in a.cores:
        mixes = make_mixes(R, n, counts[n], a.seed)
        traces = sorted({t for m in mixes for t in m["traces"]})
        alone = [] if a.no_alone else [dict(id=i, name="mix%02d_alone_%s" % (i, t), type="alone", traces=[t],
                                            classes=["-"]) for i, t in enumerate(traces, 1)]
        sets[n] = (mixes, alone)
        d = a.out / ("%dcore" % n)
        d.mkdir(parents=True, exist_ok=True)
        for fname, ms, k in (("mixes.csv", mixes, n), ("mixes_alone.csv", alone, 1)):
            if not ms:
                continue
            f, tmp = d / fname, d / (fname + ".new")
            write_mixes(tmp, ms, k)
            if f.exists() and f.read_text() != tmp.read_text():
                tmp.unlink()
                sys.exit("[ERROR] %s already holds DIFFERENT mixes (other --mixes/--seed?). Results are stored by mix id, "
                         "so use a new --out folder instead of mixing two plans." % f)
            tmp.replace(f)
    runs = plan_runs(sets, a)
    S = Study(a, sets, S_.parse_log, S_.find_log)
    cnt = Counter((r.n, r.kind) for r in runs)
    est = defaultdict(float)
    for r in runs:
        est[r.n] += a.rate * (a.warmup + a.sim) * r.cores / 4.0
    print("Experiment 1: %d simulations (%s, %s, %s), %g+%gM instructions per core"
          % (len(runs), "cores " + ",".join(map(str, a.cores)), "bandwidths " + ",".join(a.bws),
             "prefetchers " + ",".join(a.pfs), a.warmup, a.sim))
    for n in a.cores:
        m, al = sets[n]
        print("  %2d cores: %2d mixes (%s), %d traces, LLC %dx%d (%g MB), %d channels | %4d mix runs, %4d alone runs, "
              "~%.0f thread-hours" % (n, len(m), ", ".join("%s %d" % kv for kv in Counter(x["type"] for x in m).items()),
                                       len(al), LLC_SETS, ways(n), LLC_SETS * ways(n) * 64 / 2 ** 20, channels(n),
                                       cnt[(n, "mix")], cnt[(n, "alone")], est[n] / 60))
    print("  first estimate: %.0f thread-hours -> %.1f days with %d jobs (measured speed replaces the guess; 32-core runs "
          "dominate)" % (sum(est.values()) / 60, sum(est.values()) / 60 / a.jobs / 24, a.jobs))
    if a.dry_run:
        for n in a.cores:
            m = sets[n][0][0]
            print("  %d-core mix01 %s: %s" % (n, m["name"], " ".join(m["traces"][:8]) + (" ..." if n > 8 else "")))
        ex = [r for r in runs if r.kind == "mix" and r.mix == 1 and r.n == a.cores[0]][:8]
        for r in ex:
            print("  e.g.", " ".join(S.runner_cmd(r, S.run_dir(r))[2:]))
        return
    if a.report_only:
        S.write_report(runs)
        return
    if not a.no_build:
        for n in a.cores:
            for cores, specs in ((n, ["plain", "ucp", "pythia", "ucp_pythia", "ipcp", "ucp_ipcp"]),
                                 (1, ["plain", "pythia", "ipcp"])):
                if cores == 1 and a.no_alone:
                    continue
                csvp = a.out / ("%dcore" % n) / ("mixes.csv" if cores == n else "mixes_alone.csv")
                cmd = [sys.executable, str(a.root / RUNNER), "--root", str(a.root), "--cores", str(cores),
                       "--mixes-csv", str(csvp), "--llc-sets", str(LLC_SETS), "--llc-ways", str(ways(n)),
                       "--dram-channels", str(channels(n)), "--experiment", ",".join(specs), "--repl", "lru",
                       "--build", "--build-only"] + a.runner_args
                say("building %d-core binaries for the %d-core machine" % (cores, n))
                if subprocess.call(cmd, cwd=str(a.root)) != 0:
                    sys.exit("[ERROR] build failed")
    for r in runs:
        S.submit(r)
    threads = [threading.Thread(target=S.worker, daemon=True) for _ in range(a.jobs)]
    for t in threads:
        t.start()

    def _stop(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)
    say("started: %d simulations, %d jobs, results in %s" % (len(runs), a.jobs, a.out))
    last = time.time()
    try:
        while any(t.is_alive() for t in threads):
            time.sleep(5)
            if time.time() - last > 1800:
                last = time.time()
                try:
                    S.write_report(runs)
                except Exception as e:              # a report problem must never stop the simulations
                    say("report failed: %s" % e)
    except KeyboardInterrupt:
        say("interrupted: stopping (finished runs are kept; re-run the same command to resume)")
        S.kill()
        time.sleep(3)
    S.write_report(runs)


if __name__ == "__main__":
    main()
