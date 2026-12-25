"""embedding-v6 full: noun space (stage A) + verbs one at a time (stage B), on ALL data (user 2026-12-24).

No splits: every similarity edge and every translate verb row is used; evaluation is fit quality on everything,
plus the noun cost of the verbs, plus one control (verb labels shuffled) that shows the fit is not trivial.

STAGE A  (as chosen from run_v6.py's sweep): similarity-smoothed init, then net forces with velocity + damping:
         similarity springs, antonym repulsion, random-pair repulsion (NEG_C=4), confinement to radius R=1.
         Stop when the 10-NN structure stops changing, then a cool-down.
STAGE B  verbs one at a time, highest priority first.  A verb is a vector; its cone (axis width, step band) is the
         instrument.  Each round: forces of every KEPT verb + this verb pull each pair's step toward its
         representative point axis*(r10+r90)/2, ROUND_STEPS steps, then measure.
         - closed:  width <= theta_tol and band <= r_tol * median step, with the noun score within SIM_DROP.
         - relax:   the noun score dropped more than SIM_DROP, or no improvement for STALL_ROUNDS rounds, or
                    MAX_ROUNDS rounds: add DIM_STEP axes (3/2/1 relaxations by priority tier).
         - partial: out of relaxations -> keep the BEST state reached (narrowest cone while the noun score held),
                    nothing is reverted (user, 2026-12-24).
         Closed and partial verbs keep their force at full strength afterwards.

Run from the repo root:
    python -I research/embedding/v6/run_v6_full.py                 # full run
    python -I research/embedding/v6/run_v6_full.py --limit 12      # smoke: first 12 verbs only
Writes research/embedding/v6/out_full/ (out_smoke/ with --limit): run.log (one line per verb), noun.npy,
stageB.jsonl, REPORT.md.  Imports research/embedding/v5/run_v5.py read-only (data + top-K score + cone).
"""
import os

for _k in ('OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS', 'NUMEXPR_NUM_THREADS', 'VECLIB_MAXIMUM_THREADS'):
    os.environ.setdefault(_k, '1')

import argparse, importlib.util, json, sys, time, traceback
import multiprocessing as mp
import numpy as np
import scipy.sparse as sp

HERE = os.path.dirname(os.path.abspath(__file__))
LAB = os.path.dirname(HERE)
V5 = os.path.join(LAB, 'v5', 'run_v5.py')

# ---- stage A (run_v6.py sweep winner: smooth init, repulsion 4)
D0 = 28
R = 1.0
P = 4
CONF_C = 1.0
ANT_W = 1.0
NEG_C = 4.0
NEG_N = 8
EPS = 1e-3
DT = 0.1
GAMMA = 0.85
MAX_DISP = 0.05
SMOOTH_ROUNDS = 10
SMOOTH_ALPHA = 0.8
CHECK_EVERY = 50
STOP_DELTA = 0.01
STOP_K = 3
KNN_PROBE = 600
COOL_STEPS = 50
MAX_STEPS = 1500
SEED = 0
# ---- stage B
VERB_K = 16.0
ROUND_STEPS = 10
MAX_ROUNDS = 10
STALL_ROUNDS = 3
IMPROVE_MIN = 0.02          # a round must cut the cone gap by this much to count as progress
THETA_TOL = (20.0, 10.0)    # degrees, low -> high priority
R_TOL = (0.20, 0.10)        # band / median step
SIM_DROP = 0.02
RELAX_BY_TIER = (1, 2, 3)
DIM_STEP = 2
MAX_EXTRA_DIMS = 32
MIN_ROWS = 3
CONF_W = {'high': 1.0, 'medium': 0.7, 'low': 0.4}

R5 = None


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    m = importlib.util.module_from_spec(spec)
    sys.modules[name] = m
    spec.loader.exec_module(m)
    return m


def init_worker():
    global R5
    R5 = _load('run_v5_ro', V5)
    R5.init_worker()


def log(msg, path):
    line = time.strftime('%H:%M:%S ') + msg
    print(line, flush=True)
    with open(path, 'a', encoding='utf-8') as f:
        f.write(line + '\n')


def all_rows():
    """Every translate verb row once (random_stratified train + dev + test covers all ids)."""
    rs = R5.W['rows']['random_stratified']
    out = {k: [] for k in ('xi', 'yi', 'vid', 'w')}
    gold = []
    for spl in ('train', 'dev', 'test'):
        r = rs[spl]
        for k in out:
            out[k].append(r[k])
        gold += r['gold']
    rows = {k: np.concatenate(v) for k, v in out.items()}
    rows['gold'] = gold
    return rows


# ------------------------------------------------------------------------------------------------- forces
def pair_push(N, X, I, J, c):
    C = sp.coo_matrix((np.concatenate([c, c]), (np.concatenate([I, J]), np.concatenate([J, I]))), shape=(N, N)).tocsr()
    return np.asarray(C.sum(1)).ravel()[:, None] * X - C @ X


def inv_sq(N, X, I, J, w):
    d = np.linalg.norm(X[I] - X[J], axis=1) + 1e-12
    return pair_push(N, X, I, J, w / (d * (d * d + EPS * R * R)))


class Space:
    def __init__(self, X, seed=SEED):
        W = R5.W
        self.N = W['N']
        I, J, S = W['I'], W['J'], W['S']                 # ALL edges (no withheld set)
        self.Wm = sp.coo_matrix((np.concatenate([S, S]), (np.concatenate([I, J]), np.concatenate([J, I]))),
                                shape=(self.N, self.N)).tocsr()
        self.deg = np.asarray(self.Wm.sum(1)).ravel()
        self.dm = self.deg.mean()
        self.X = X
        self.V = np.zeros_like(X)
        self.rng = np.random.default_rng(seed)
        self.probe = np.sort(self.rng.choice(self.N, KNN_PROBE, replace=False))

    @classmethod
    def smooth_init(cls, seed=SEED):
        W = R5.W
        rng = np.random.default_rng(seed)
        sp_ = cls.__new__(cls)
        cls.__init__(sp_, rng.normal(0, 1, (W['N'], D0)), seed)
        P_ = sp.diags(1.0 / np.maximum(sp_.deg, 1e-12)) @ sp_.Wm
        X = sp_.X
        for _ in range(SMOOTH_ROUNDS):
            X = (1 - SMOOTH_ALPHA) * X + SMOOTH_ALPHA * (P_ @ X)
            X -= X.mean(0)
            X /= X.std(0, keepdims=True) + 1e-12
        sp_.X = X * (0.5 * R) / np.linalg.norm(X, axis=1, keepdims=True).mean()
        sp_.V = np.zeros_like(sp_.X)
        return sp_

    def force(self, extra=None):
        X, N, W = self.X, self.N, R5.W
        F = self.Wm @ X - self.deg[:, None] * X
        F = F + ANT_W * inv_sq(N, X, W['aI'], W['aJ'], W['aW'])
        ni = np.repeat(np.arange(N), NEG_N); nj = self.rng.integers(0, N, ni.size); k = ni != nj
        F = F + NEG_C * self.dm * inv_sq(N, X, ni[k], nj[k], np.ones(int(k.sum())) / NEG_N)
        r = np.linalg.norm(X, axis=1, keepdims=True) + 1e-12
        F = F - CONF_C * self.dm * (r / R) ** P * (X / r)
        if extra is not None:
            F = F + extra
        return F / self.dm

    def step(self, dt=DT, extra=None):
        self.V = GAMMA * self.V + dt * self.force(extra)
        disp = dt * self.V
        n = np.linalg.norm(disp, axis=1, keepdims=True)
        cap = MAX_DISP * R
        disp = np.where(n > cap, disp * (cap / (n + 1e-12)), disp)
        self.X = self.X + disp

    def add_dims(self, k):
        self.X = np.hstack([self.X, self.rng.normal(0, 1e-3 * R, (self.N, k))])
        self.V = np.hstack([self.V, np.zeros((self.N, k))])

    def cool(self):
        for c in range(COOL_STEPS):
            self.step(dt=DT * (1 - (c + 1) / COOL_STEPS))

    def settle(self):
        prev = R5.knn_of(self.X, self.probe, kmax=10)
        prev_ov, stable, steps = None, 0, 0
        while steps < MAX_STEPS:
            self.step(); steps += 1
            if steps % CHECK_EVERY == 0:
                cur = R5.knn_of(self.X, self.probe, kmax=10)
                ov = float(np.mean([len(set(a) & set(b)) / 10 for a, b in zip(prev, cur)]))
                prev = cur
                stable = stable + 1 if (prev_ov is not None and abs(ov - prev_ov) < STOP_DELTA and steps >= 3 * CHECK_EVERY) else 0
                prev_ov = ov
                if stable >= STOP_K:
                    break
        self.cool()
        return steps

    def snapshot(self):
        return self.X.copy(), self.V.copy()

    def restore(self, snap):
        self.X, self.V = snap[0].copy(), snap[1].copy()


def noun_score(X):
    return R5.topk_score(X, R5.W['topk_all'])[0]


# -------------------------------------------------------------------------------------------------- verbs
class Kept:
    """Rows of every kept (closed or partial) verb, for one vectorised force per step."""

    def __init__(self):
        self.groups = []            # (verb, xi, yi, kw)

    def add(self, v, xi, yi, kw):
        self.groups.append((v, xi, yi, kw))

    def vectors(self, X):
        return [R5.cone(X, xi, yi)['vec'] for _, xi, yi, _ in self.groups]


def verb_force(X, groups, vecs):
    F = np.zeros_like(X)
    for (xi, yi, kw), vec in zip(groups, vecs):
        g = kw[:, None] * (X[xi] + vec[None, :] - X[yi])
        np.add.at(F, yi, g)
        np.add.at(F, xi, -g)
    return F


def gap_of(c, ttol, rtol):
    return max(c['width'] / ttol, (c['r90'] - c['r10']) / (rtol * max(c['rmed'], 1e-9)))


def tier(p):
    return 0 if p < 1 / 3 else (1 if p < 2 / 3 else 2)


def run_verbs(space, rows, log_path, limit=None, tag='', k=VERB_K, q=1):
    """Verbs in priority order, Q at a time (Q=1: one at a time). Each active verb closes on its own; a batch
    shares the relaxation budget (the max of its members' tiers) and, when it runs out, restores the batch's BEST
    state (lowest mean cone gap while the noun score held): its still-open verbs become 'partial'. Closed and
    partial verbs keep their force at full strength afterwards."""
    vp = R5.W['vprio']
    vid = rows['vid']
    order = sorted({int(v) for v in vid}, key=lambda v: (-vp[v], v))
    if limit:
        order = order[:limit]
    kept, status = Kept(), {}
    s0 = noun_score(space.X)
    done = 0
    for b in range(0, len(order), q):
        t0 = time.time()
        act = {}
        for v in order[b:b + q]:
            m = vid == v
            if m.sum() < MIN_ROWS:
                status[v] = dict(status='few', rows=int(m.sum()))
                continue
            p = vp[v]
            xi, yi = rows['xi'][m], rows['yi'][m]
            c0 = R5.cone(space.X, xi, yi)
            act[v] = dict(xi=xi, yi=yi, kw=k * (0.5 + 0.5 * p) * rows['w'][m] * space.dm,
                          ttol=THETA_TOL[0] + (THETA_TOL[1] - THETA_TOL[0]) * p,
                          rtol=R_TOL[0] + (R_TOL[1] - R_TOL[0]) * p, p=p, c0=c0, c=c0, rows=int(m.sum()))
        done += len(order[b:b + q])
        if not act:
            continue
        relax_left = max(RELAX_BY_TIER[tier(a['p'])] for a in act.values())
        pre = noun_score(space.X)
        mean_gap = lambda: float(np.mean([gap_of(a['c'], a['ttol'], a['rtol']) for a in act.values()]))
        best = dict(gap=mean_gap(), snap=space.snapshot(), cs={v: a['c'] for v, a in act.items()})
        since, rounds, total_rounds, relaxes = 0, 0, 0, 0
        closed_now = []
        while act:
            groups = [(g[1], g[2], g[3]) for g in kept.groups] + [(a['xi'], a['yi'], a['kw']) for a in act.values()]
            vecs = kept.vectors(space.X) + [R5.cone(space.X, a['xi'], a['yi'])['vec'] for a in act.values()]
            for _ in range(ROUND_STEPS):
                space.step(extra=verb_force(space.X, groups, vecs))
            rounds += 1; total_rounds += 1
            for a in act.values():
                a['c'] = R5.cone(space.X, a['xi'], a['yi'])
            s = noun_score(space.X)
            ok_sim = s >= pre * (1 - SIM_DROP)
            if ok_sim:
                for v in [v for v, a in act.items() if gap_of(a['c'], a['ttol'], a['rtol']) <= 1.0]:
                    a = act.pop(v)
                    kept.add(v, a['xi'], a['yi'], a['kw'])
                    status[v] = dict(status='closed', rows=a['rows'], width0=round(a['c0']['width'], 1),
                                     width=round(a['c']['width'], 1), ttol=round(a['ttol'], 1), rounds=total_rounds)
                    closed_now.append(v)
                if not act:
                    break
            g = mean_gap()
            if ok_sim and g < best['gap'] - IMPROVE_MIN:
                best.update(gap=g, snap=space.snapshot(), cs={v: a['c'] for v, a in act.items()})
                since = 0
            else:
                since += 1
            if (not ok_sim) or since >= STALL_ROUNDS or rounds >= MAX_ROUNDS:
                relax_left -= 1
                if relax_left < 0:
                    space.restore(best['snap'])          # best effort: keep the batch's best state
                    for v, a in act.items():
                        c = best['cs'].get(v, a['c'])
                        kept.add(v, a['xi'], a['yi'], a['kw'])
                        status[v] = dict(status='partial', rows=a['rows'], width0=round(a['c0']['width'], 1),
                                         width=round(c['width'], 1), ttol=round(a['ttol'], 1), rounds=total_rounds)
                    act = {}
                    break
                relaxes += 1
                if space.X.shape[1] - D0 < MAX_EXTRA_DIMS:
                    space.add_dims(DIM_STEP)
                    best['snap'] = (np.hstack([best['snap'][0], np.zeros((space.N, DIM_STEP))]),
                                    np.hstack([best['snap'][1], np.zeros((space.N, DIM_STEP))]))
                since, rounds = 0, 0
        names = ', '.join(f"{R5.W['verbs'][v]}:{status[v]['status'][0]}{status[v].get('width', 0):.0f}"
                          for v in order[b:b + q] if v in status)
        log(f"{tag}[{done}/{len(order)}] {names} | rounds {total_rounds} relax {relaxes} D {space.X.shape[1]} "
            f"noun {noun_score(space.X):.4f} | {time.time() - t0:.0f}s", log_path)
    return dict(status={R5.W['verbs'][k_]: v for k_, v in status.items()}, noun_before=s0, noun_after=noun_score(space.X),
                D_end=int(space.X.shape[1]))


def evaluate(X, rows, status=None, fit_rows=None, limit_verbs=None):
    """Rank of the nearest gold word to x + v. v is fit on fit_rows (default: the same rows, i.e. fit quality);
    with fit_rows = training rows and rows = validation rows it measures held-out prediction."""
    fr = rows if fit_rows is None else fit_rows
    fv = fr['vid']
    vecs = {int(v): R5.cone(X, fr['xi'][fv == v], fr['yi'][fv == v])['vec'] for v in set(fv.tolist())}
    vid = rows['vid']
    sq = (X * X).sum(1)
    by = {}
    for x, v, w, gold in zip(rows['xi'], vid, rows['w'], rows['gold']):
        if int(v) not in vecs:
            continue
        p = X[x] + vecs[int(v)]
        d = sq - 2 * X @ p + p @ p
        d[x] = np.inf
        r = int((d < min(d[g] for g in gold)).sum()) + 1
        st = 'all'
        keys = ['all']
        if status is not None:
            keys.append(status.get(R5.W['verbs'][int(v)], {}).get('status', 'none'))
        for k in keys:
            by.setdefault(k, ([], []))
            by[k][0].append(r); by[k][1].append(w)
    out = {}
    for k, (rk, ws) in by.items():
        r, w = np.array(rk, float), np.array(ws)
        out[k] = dict(n=int(r.size), R1=float((w * (r <= 1)).sum() / w.sum()), R10=float((w * (r <= 10)).sum() / w.sum()),
                      median_wrong_nearer=float(np.median(r - 1)))
    return out


def task_b(t):
    t0 = time.time()
    try:
        space = Space(np.load(t['noun']).astype(np.float64), seed=t.get('seed', SEED))
        rows = all_rows()
        if t.get('shuffle'):
            rows = dict(rows); rows['vid'] = np.random.default_rng(SEED + 7).permutation(rows['vid'])
        val = None
        if t.get('split'):
            # deterministic 70/30 split of rows (hash of x, y, verb): train on 70%, measure on the 30%
            h = ((rows['xi'] * 1000003 + rows['yi'] * 7919 + rows['vid'] * 104729) * 2654435761) % 100
            tr = h < int(round(100 * t['split']))
            pick = lambda m: dict(xi=rows['xi'][m], yi=rows['yi'][m], vid=rows['vid'][m], w=rows['w'][m],
                                  gold=[g for g, k_ in zip(rows['gold'], m) if k_])
            val = pick(~tr)
            rows = pick(tr)
        tag = f"[{t.get('name', '')}{' shuffled' if t.get('shuffle') else ''}] "
        base = evaluate(space.X, rows)
        base_val = evaluate(space.X, val, fit_rows=rows) if val is not None else None
        cur = run_verbs(space, rows, t['log'], limit=t.get('limit'), tag=tag, k=t.get('k', VERB_K), q=t.get('q', 1))
        if t.get('save'):
            np.save(t['save'], space.X.astype(np.float32))
        res = dict(eval_before=base, eval_after=evaluate(space.X, rows, cur['status']), curriculum=cur)
        if val is not None:
            res.update(val_before=base_val, val_after=evaluate(space.X, val, cur['status'], fit_rows=rows))
        return dict(task=t, ok=True, secs=round(time.time() - t0, 1), res=res)
    except Exception:
        return dict(task=t, ok=False, secs=round(time.time() - t0, 1), err=traceback.format_exc())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--limit', type=int, default=None)
    ap.add_argument('--mini4', action='store_true', help='four scenarios x (real, shuffled) on the first 24 verbs')
    ap.add_argument('--final', action='store_true',
                    help='weak force + Q4 on ALL verbs: all data and 70/30 split, each with its shuffled control')
    a = ap.parse_args()
    if a.mini4:
        mini4(); return
    if a.final:
        mini4(limit=None, out_name='out_final', scenarios=FINAL, noun_dir='out_final'); return
    out = os.path.join(HERE, 'out_smoke' if a.limit else 'out_full'); os.makedirs(out, exist_ok=True)
    lp = os.path.join(out, 'run.log')
    t0 = time.time()
    init_worker()
    noun = os.path.join(out, 'noun.npy')
    if not os.path.exists(noun):
        log('STAGE A: smooth init, repulsion 4, all edges', lp)
        sa = Space.smooth_init()
        steps = sa.settle()
        np.save(noun, sa.X.astype(np.float32))
        log(f'STAGE A: settled in {steps} steps, noun score (all edges) {noun_score(sa.X):.4f}', lp)
    else:
        log(f'STAGE A: reusing {noun}', lp)
    log('STAGE B: verbs one at a time (real and shuffled-label control in parallel)', lp)
    tasks = [dict(noun=noun, log=lp, limit=a.limit, save=os.path.join(out, 'space_after_verbs.npy')),
             dict(noun=noun, log=lp, limit=a.limit, shuffle=True)]
    rs = []
    with mp.get_context('spawn').Pool(2, initializer=init_worker, maxtasksperchild=1) as pool:
        for r in pool.imap_unordered(task_b, tasks):
            rs.append(r)
            with open(os.path.join(out, 'stageB.jsonl'), 'a', encoding='utf-8') as f:
                f.write(json.dumps(r, default=float) + '\n')
            if not r['ok']:
                log('FAILED ' + r['err'].strip().splitlines()[-1], lp)
    L = ['# embedding-v6 full (all data, verbs one at a time, best-effort partial verbs)', '']
    for r in sorted([r for r in rs if r['ok']], key=lambda r: bool(r['task'].get('shuffle'))):
        x = r['res']; c = x['curriculum']
        cnt = {}
        for s in c['status'].values():
            cnt[s['status']] = cnt.get(s['status'], 0) + 1
        L += [f"## {'shuffled verb labels (control)' if r['task'].get('shuffle') else 'real verbs'}", '',
              f"verbs: {cnt}; dimensions {D0} -> {c['D_end']}; noun score {c['noun_before']:.4f} -> {c['noun_after']:.4f}; {r['secs'] / 60:.0f} min", '',
              '| rows | n | R@1 | R@10 | wrong words nearer (median) |', '|---|---|---|---|---|']
        b = x['eval_before']['all']
        L.append(f"| all, before verbs | {b['n']} | {b['R1']:.3f} | {b['R10']:.3f} | {b['median_wrong_nearer']:.0f} |")
        for k, e in x['eval_after'].items():
            L.append(f"| {k}, after | {e['n']} | {e['R1']:.3f} | {e['R10']:.3f} | {e['median_wrong_nearer']:.0f} |")
        L.append('')
    with open(os.path.join(out, 'REPORT.md'), 'w', encoding='utf-8', newline='\n') as f:
        f.write('\n'.join(L) + '\n')
    log(f'done in {(time.time() - t0) / 60:.1f} min', lp)


SCENARIOS = [dict(name='weak', k=4.0, q=1), dict(name='weak+Q4', k=4.0, q=4),
             dict(name='Q4', k=VERB_K, q=4), dict(name='split70', k=VERB_K, q=1, split=0.7)]


FINAL = [dict(name='weakQ4_all', k=4.0, q=4), dict(name='weakQ4_split70', k=4.0, q=4, split=0.7)]


def mini4(limit=24, out_name='out_mini4', scenarios=None, noun_dir='out_smoke'):
    scenarios = scenarios or SCENARIOS
    out = os.path.join(HERE, out_name); os.makedirs(out, exist_ok=True)
    lp = os.path.join(out, 'run.log')
    init_worker()
    noun = os.path.join(HERE, noun_dir, 'noun.npy')
    if not os.path.exists(noun):
        sa = Space.smooth_init(); sa.settle(); os.makedirs(os.path.dirname(noun), exist_ok=True)
        np.save(noun, sa.X.astype(np.float32))
    log(f"{out_name}: {len(scenarios)} scenarios x (real, shuffled), {'first %d' % limit if limit else 'all'} verbs, noun space {noun}", lp)
    tasks = [dict(sc, noun=noun, log=lp, limit=limit, shuffle=sh, save=os.path.join(out, f"space_{sc['name']}.npy") if not sh else None)
             for sc in scenarios for sh in (False, True)]
    rs = []
    with mp.get_context('spawn').Pool(4, initializer=init_worker, maxtasksperchild=1) as pool:
        for r in pool.imap_unordered(task_b, tasks):
            rs.append(r)
            with open(os.path.join(out, 'mini4.jsonl'), 'a', encoding='utf-8') as f:
                f.write(json.dumps(r, default=float) + '\n')
            if not r['ok']:
                log('FAILED ' + r['task']['name'] + ' ' + r['err'].strip().splitlines()[-1], lp)
    L = ['# v6 %s: real vs shuffled verb labels (%s verbs)' % (out_name, ('first %d' % limit) if limit else 'all'), '',
         '| scenario | labels | closed / partial / few | dims | noun score before -> after | mean rounds | '
         'forced rows R@1 | unforced rows R@10 (before -> after) | validation R@1 / R@10 (before -> after) | min |',
         '|---|---|---|---|---|---|---|---|---|---|']
    for r in sorted([r for r in rs if r['ok']], key=lambda r: ([s_['name'] for s_ in scenarios].index(r['task']['name']), bool(r['task'].get('shuffle')))):
        x = r['res']; c = x['curriculum']; st = list(c['status'].values())
        cnt = lambda k_: sum(1 for s_ in st if s_['status'] == k_)
        rnd = [s_['rounds'] for s_ in st if 'rounds' in s_]
        ea, eb = x['eval_after'], x['eval_before']
        forced = [ea[k_] for k_ in ('closed', 'partial') if k_ in ea]
        fr1 = (sum(e['R1'] * e['n'] for e in forced) / max(sum(e['n'] for e in forced), 1)) if forced else float('nan')
        unf_b = eb['all']['R10']; unf_a = ea.get('none', {}).get('R10', float('nan'))
        val = ''
        if 'val_after' in x:
            vb, va = x['val_before']['all'], x['val_after']['all']
            val = f"{vb['R1']:.3f}/{vb['R10']:.3f} -> {va['R1']:.3f}/{va['R10']:.3f}"
        L.append(f"| {r['task']['name']} | {'shuffled' if r['task'].get('shuffle') else 'real'} | {cnt('closed')} / {cnt('partial')} / {cnt('few')} | "
                 f"{c['D_end']} | {c['noun_before']:.4f} -> {c['noun_after']:.4f} | {np.mean(rnd) if rnd else 0:.1f} | {fr1:.3f} | "
                 f"{unf_b:.3f} -> {unf_a:.3f} | {val} | {r['secs'] / 60:.1f} |")
    with open(os.path.join(out, 'REPORT.md'), 'w', encoding='utf-8', newline='\n') as f:
        f.write('\n'.join(L) + '\n')
    log(f'{out_name} done', lp)


if __name__ == '__main__':
    main()
