"""embedding-v6, STAGE A only (user 2026-12-24): random init + net forces with velocity, until stable.

Forces on every word (no groups, no levels, no target distances):
  similarity     zero-rest spring  F_i += s_ij (x_j - x_i)
  antonym        repulsive gravity F_i += a_ij u_ij / (d^2 + eps R^2)      (raw channel is signed: strength |a|)
  repulsion      the same law between random pairs (global anti-collapse)
  confinement    F_i = -C (|x_i| / R)^P  x_hat_i : negligible inside R, the strongest force at R and beyond
Integration: velocity + damping (v <- GAMMA v + DT F;  x <- x + DT v), per-step displacement capped.
Stop when the mean per-step displacement stays below STOP_EPS * R for STOP_K steps (or MAX_STEPS).
Density = how tightly N words pack in the radius-R ball = repulsion vs confinement; R = 1 (the score is scale-free).
Score: run_v5's top-K satisfaction (dev = withheld 15% edges), same sample, so numbers compare 1:1 with v5 stage A.
After stopping, the layout keeps running DRIFT_STEPS more steps and is scored again (does it stay put?).

Run from the repo root:   python -I research/embedding/v6/run_v6.py [--procs 3]
Imports research/embedding/v5/run_v5.py read-only (data + scoring).  Writes research/embedding/v6/out_a/.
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

D = 28
R = 1.0
P = 4
CONF_C = 1.0          # confinement scale (x mean degree, like the other forces)
ANT_W = 1.0
NEG_N = 8
EPS = 1e-3
DT = 0.1
GAMMA = 0.85
MAX_DISP = 0.05       # x R per step
STOP_EPS = 1e-3       # (reported only) x R mean displacement per step: sampled repulsion leaves a jitter floor
CHECK_EVERY = 50      # stability = the neighbour structure stops changing: kNN overlap between checks
STOP_DELTA = 0.01     # ... stops CHANGING: |overlap - previous overlap| < this for STOP_K consecutive checks
                      # (sampled repulsion keeps reshuffling near-tied neighbours, so the overlap plateaus ~0.65, not ~1)
STOP_K = 3
KNN_PROBE = 600       # words whose 10-NN are compared between checks
COOL_STEPS = 50       # after stability: step size shrinks to 0 (removes the jitter) before scoring
MAX_STEPS = 1500
DRIFT_STEPS = 200
SEEDS = (0, 1, 2, 3, 4)
NEG_CS = (1.0, 4.0, 16.0)   # density sweep: repulsion vs confinement
INITS = ('random', 'smooth')  # smooth: random, then SMOOTH_ROUNDS of neighbour averaging (similar words start close)
SMOOTH_ROUNDS = 10
SMOOTH_ALPHA = 0.8
V5_STAGE_A = dict(baseline_seeds=[0.1380, 0.1376, 0.1365], main_run_baseline=0.1373)   # v5 out/ + out_mini/, no levels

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


def pair_push(N, X, I, J, c):
    C = sp.coo_matrix((np.concatenate([c, c]), (np.concatenate([I, J]), np.concatenate([J, I]))), shape=(N, N)).tocsr()
    return np.asarray(C.sum(1)).ravel()[:, None] * X - C @ X


def inv_sq(N, X, I, J, w):
    d = np.linalg.norm(X[I] - X[J], axis=1) + 1e-12
    return pair_push(N, X, I, J, w / (d * (d * d + EPS * R * R)))


def layout(t):
    W = R5.W
    N = W['N']
    m = ~W['dev']
    I, J, S = W['I'][m], W['J'][m], W['S'][m]
    Wm = sp.coo_matrix((np.concatenate([S, S]), (np.concatenate([I, J]), np.concatenate([J, I]))), shape=(N, N)).tocsr()
    deg = np.asarray(Wm.sum(1)).ravel(); dm = deg.mean()
    rng = np.random.default_rng(t['seed'])
    X = rng.normal(0, 1, (N, D))
    if t.get('init', 'random') == 'smooth':
        P_ = sp.diags(1.0 / np.maximum(deg, 1e-12)) @ Wm             # row-normalised similarity (train edges only)
        for _ in range(SMOOTH_ROUNDS):
            X = (1 - SMOOTH_ALPHA) * X + SMOOTH_ALPHA * (P_ @ X)
            X -= X.mean(0)
            X /= X.std(0, keepdims=True) + 1e-12                        # keep every axis alive (no collapse to a point)
    X *= (0.5 * R) / np.linalg.norm(X, axis=1, keepdims=True).mean()
    V = np.zeros_like(X)
    neg_c = t['neg_c']
    stable, steps, hist = 0, 0, []
    t0 = time.time()

    def force(X):
        F = Wm @ X - deg[:, None] * X
        F = F + ANT_W * inv_sq(N, X, W['aI'], W['aJ'], W['aW'])
        ni = np.repeat(np.arange(N), NEG_N); nj = rng.integers(0, N, ni.size); k = ni != nj
        F = F + neg_c * dm * inv_sq(N, X, ni[k], nj[k], np.ones(int(k.sum())) / NEG_N)
        r = np.linalg.norm(X, axis=1, keepdims=True) + 1e-12
        F = F - CONF_C * dm * (r / R) ** P * (X / r)
        return F / dm

    probe = np.sort(rng.choice(N, KNN_PROBE, replace=False))

    def knn10(X):
        return R5.knn_of(X, probe, kmax=10)

    def step(X, V, dt=DT):
        V = GAMMA * V + dt * force(X)
        disp = dt * V
        n = np.linalg.norm(disp, axis=1, keepdims=True)
        cap = MAX_DISP * R
        disp = np.where(n > cap, disp * (cap / (n + 1e-12)), disp)
        return X + disp, V, float(np.linalg.norm(disp, axis=1).mean())

    prev = knn10(X)
    prev_ov = None
    while steps < MAX_STEPS:
        X, V, md = step(X, V)
        steps += 1
        if steps % CHECK_EVERY == 0:
            cur = knn10(X)
            ov = float(np.mean([len(set(a) & set(b)) / 10 for a, b in zip(prev, cur)]))
            prev = cur
            hist.append((steps, round(md / R, 5), round(ov, 3)))
            stable = stable + 1 if (prev_ov is not None and abs(ov - prev_ov) < STOP_DELTA and steps >= 3 * CHECK_EVERY) else 0
            prev_ov = ov
            if stable >= STOP_K:
                break
    for c in range(COOL_STEPS):                       # cool-down: dt -> 0 removes the sampling jitter
        X, V, md = step(X, V, dt=DT * (1 - (c + 1) / COOL_STEPS))
    s_stop = R5.scores(X)
    radius = np.linalg.norm(X, axis=1)
    res = dict(steps=steps, converged=stable >= STOP_K, secs_to_stop=round(time.time() - t0, 1),
               dev=s_stop['dev'], all=s_stop['all'], dev_k=s_stop['dev_k'], ant=R5.antonym_stats(X)['ant_partner_is_nn1'],
               r_median=float(np.median(radius)), r_p99=float(np.percentile(radius, 99)), disp_hist=hist)
    mds = []
    for _ in range(DRIFT_STEPS):
        X, V, md = step(X, V); mds.append(md)
    for c in range(COOL_STEPS):
        X, V, md = step(X, V, dt=DT * (1 - (c + 1) / COOL_STEPS))
    s_drift = R5.scores(X)
    res.update(dev_after_drift=s_drift['dev'], all_after_drift=s_drift['all'], mean_disp_drift=float(np.mean(mds)) / R)
    return res


def run_task(t):
    t0 = time.time()
    try:
        return dict(task=t, ok=True, secs=round(time.time() - t0, 1), res=layout(t))
    except Exception:
        return dict(task=t, ok=False, secs=round(time.time() - t0, 1), err=traceback.format_exc())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--procs', type=int, default=3)
    a = ap.parse_args()
    out = os.path.join(HERE, 'out_a'); os.makedirs(out, exist_ok=True)
    lp, js = os.path.join(out, 'run.log'), os.path.join(out, 'stageA.jsonl')
    tasks = [dict(neg_c=nc, seed=s, init=ini) for ini in INITS for nc in NEG_CS for s in SEEDS]
    rs = []
    with mp.get_context('spawn').Pool(a.procs, initializer=init_worker, maxtasksperchild=1) as pool:
        for k, r in enumerate(pool.imap_unordered(run_task, tasks), 1):
            rs.append(r)
            with open(js, 'a', encoding='utf-8') as f:
                f.write(json.dumps(r, default=float) + '\n')
            if r['ok']:
                x = r['res']
                msg = (f"steps {x['steps']} conv {x['converged']} | dev {x['dev']:.4f} -> after drift {x['dev_after_drift']:.4f} "
                       f"| all {x['all']:.4f} | antNN1 {x['ant']:.3f} | r med {x['r_median']:.3f} p99 {x['r_p99']:.3f}")
            else:
                msg = 'FAILED ' + r['err'].strip().splitlines()[-1]
            line = time.strftime('%H:%M:%S ') + f"[{k}/{len(tasks)}] {r['secs']}s {r['task']} :: {msg}"
            print(line, flush=True)
            with open(lp, 'a', encoding='utf-8') as f:
                f.write(line + '\n')
    L = ['# embedding-v6 stage A (velocity + damping + confinement, no groups)', '',
         f"v5 stage A reference (no levels): seeds {V5_STAGE_A['baseline_seeds']}, main-run baseline {V5_STAGE_A['main_run_baseline']}", '',
         '| neg_c | seeds | steps (mean) | converged | dev mean ± sd | dev after drift | all mean | antonym = nearest | r median | r p99 |',
         '|---|---|---|---|---|---|---|---|---|---|']
    L[-2] = '| init | neg_c | seeds | steps (mean) | converged | dev mean ± sd | dev after drift | all mean | antonym = nearest | r median | r p99 |'
    L[-1] = '|---|---|---|---|---|---|---|---|---|---|---|'
    for ini, nc in [(i, n) for i in INITS for n in NEG_CS]:
        g = [r['res'] for r in rs if r['ok'] and r['task']['neg_c'] == nc and r['task'].get('init', 'random') == ini]
        if not g:
            continue
        dv = np.array([x['dev'] for x in g]); dd = np.array([x['dev_after_drift'] for x in g])
        L.append(f"| {ini} | {nc} | {len(g)} | {np.mean([x['steps'] for x in g]):.0f} | {sum(x['converged'] for x in g)}/{len(g)} | "
                 f"{dv.mean():.4f} ± {dv.std():.4f} | {dd.mean():.4f} | {np.mean([x['all'] for x in g]):.4f} | "
                 f"{np.mean([x['ant'] for x in g]):.3f} | {np.mean([x['r_median'] for x in g]):.3f} | {np.mean([x['r_p99'] for x in g]):.3f} |")
    with open(os.path.join(out, 'REPORT.md'), 'w', encoding='utf-8', newline='\n') as f:
        f.write('\n'.join(L) + '\n')
    print('\n'.join(L))


if __name__ == '__main__':
    main()
