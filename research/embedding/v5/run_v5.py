"""embedding-v5: dynamic net forces from the RAW similarity graph (design: DESIGN.md, user 2026-12-24).

Forces (no target distances, no gamma, no anchors, no mover subsets):
  similarity   zero-rest spring  F_i += s_ij (x_j - x_i)          weakens as the pair closes ("nuclear-like")
  antonym      repulsive gravity F_i += a_ij u_ij / (d^2 + eps)    strong when close (kind-2 indirect x ANT_KIND2_W)
  packing      short-range repulsion between spatial neighbours (anti-collapse), same 1/(d^2+eps) law, cut at r_c
  groups       per level: tolerance-merged groups move as bodies: cross-group similarity summed onto the body, and
               mass-weighted repulsion between nearby groups (bigger groups push harder, are pushed less)
Levels: t=0 every word alone, t=1 one group; level t merges the groups of the level below while their centroids are
within tol(t) = t * L (L = median random-pair distance).  Levels chosen by midpoint search on the top-K score.
Score: top-K satisfaction -- for each word, how many of its K most similar graph words are among its K nearest
neighbours in space, K in {1,5,10,25}; DEV = withheld 15% of edges (not used as forces in stage A).
Verbs (translate class, priority order, batches of Q): a verb is a VECTOR; its cone (axis width, step band) is only the
instrument: repeat force rounds pulling each train pair's step toward the representative point axis*(r10+r90)/2 until
width <= theta_tol and band <= r_tol*median step.  If the similarity score drops > SIM_DROP, relax (add DIM_STEP axes,
raise group repulsion); at most 3/2/1 relaxations by priority tier; then note the verb and move on.
Accepted verbs keep their force (it's all net forces).  Evaluation: point prediction only (x + v), R@1/R@10, mean rank,
'wrong words nearer than the target'; controls: no verb force, shuffled verb labels.

Run from the repo root:
    python -I research/embedding/v5/run_v5.py --mini        # confidence experiments E1-E3 (short)
    python -I research/embedding/v5/run_v5.py               # full run (resumable per task)
    python -I research/embedding/v5/run_v5.py --report      # rebuild REPORT.md
Reads RAW data read-only from research/embedding/data/: graph.npz, constraints.jsonl, alias_map.json, splits/,
words.jsonl, verb_classes.jsonl.  Writes research/embedding/v5/out*/.  (Run from the repo root.)
"""
import os

for _k in ('OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS', 'NUMEXPR_NUM_THREADS', 'VECLIB_MAXIMUM_THREADS'):
    os.environ.setdefault(_k, '1')

import argparse, json, sys, time, traceback
import multiprocessing as mp
import numpy as np
import scipy.sparse as sp
from scipy.spatial import cKDTree

HERE = os.path.dirname(os.path.abspath(__file__))
LAB = os.path.dirname(HERE)
DATA = os.path.join(LAB, 'data')                    # research/embedding/data (raw inputs, copied from ke_lab)
SIM = os.path.join(DATA, 'graph.npz')
WORDS = os.path.join(DATA, 'words.jsonl')
CLASSES = os.path.join(DATA, 'verb_classes.jsonl')
SCHEMES = ('random_stratified', 'by_x')
CONF_W = {'high': 1.0, 'medium': 0.7, 'low': 0.4}
SEED = 20261225

# ---- knobs (DESIGN.md section 7)
D0 = 28
DEV_EDGE_PCT = 15
ANT_W = 1.0                  # antonym repulsion scale
ANT_KIND2_W = 0.5            # indirect antonyms are noisy
PACK_C = 0.0                 # short-range packing between spatial neighbours: OFF (probe: it pushes similar words apart)
NEG_C = 4.0                  # global repulsion between random pairs: the anti-collapse force (probe 2026-12-24)
NEG_N = 8
PACK_K = 12                  # spatial neighbours used for packing
PACK_EVERY = 5               # rebuild the spatial-neighbour list every this many steps
EPS = 1e-3
GROUP_REP = 1.0              # mass-weighted inter-group repulsion scale
GROUP_EVERY = 25             # re-merge groups every this many steps
STEP = 0.2                   # integration step (cosine-decayed in stage A)
MAX_DISP = 0.05              # per-step displacement cap (in units of L at init)
A_STEPS = 200                # stage A steps per layout
KS = (1, 5, 10, 25)
SCORE_SAMPLE = 2500
PLATEAU_FLOOR = 0.001
NOISE_SEEDS = (0, 1, 2)
PATIENCE = 2
MAX_LEVELS = 6
# verbs
VERB_K = 16.0                # verb force scale (x priority factor x row weight); probe: k>=16 closes cones in 2-3 rounds
STEP_B = 0.02                # stage B integration step (small: a full step degrades the space; probe 2026-12-24)
ROUND_STEPS = 10
MAX_ROUNDS = 10
THETA_TOL = (20.0, 10.0)     # degrees, low -> high priority
R_TOL = (0.20, 0.10)         # band / median step, low -> high priority
SIM_DROP = 0.02
RELAX_BY_TIER = (1, 2, 3)    # low / mid / high priority tier
DIM_STEP = 2
MAX_EXTRA_DIMS = 32
GROUP_REP_RELAX = 1.25
QS = (1, 4, 8)
MIN_ROWS = 3

W = {}   # per-process data


# ------------------------------------------------------------------------------------------------ utils
def log(msg, path=None):
    line = time.strftime('%H:%M:%S ') + msg
    print(line, flush=True)
    if path:
        with open(path, 'a', encoding='utf-8') as f:
            f.write(line + '\n')


def _jl(p):
    with open(p, encoding='utf-8') as f:
        return [json.loads(l) for l in f if l.strip()]


# ------------------------------------------------------------------------------------------------- data
def load_data():
    words = [r['word'] for r in _jl(WORDS)]
    idx = {w: i for i, w in enumerate(words)}
    with open(os.path.join(DATA, 'alias_map.json'), encoding='utf-8') as f:
        amap = json.load(f)
    wid = lambda w: idx.get(amap.get(w, w))
    N = len(words)
    z = np.load(SIM)
    A = sp.csr_matrix((z['data'], z['indices'], z['indptr']), shape=(N, N)).tocoo()
    m = A.row < A.col
    I, J, S = A.row[m].astype(np.int64), A.col[m].astype(np.int64), A.data[m].astype(np.float64)
    h = ((I * 1000003 + J) * 2654435761) % 100
    dev = h < DEV_EDGE_PCT
    T = sp.csr_matrix((z['ant_data'], z['ant_indices'], z['ant_indptr']), shape=(N, N)).tocoo()
    kind = np.asarray(z['ant_kind'])
    # ant_kind aligned with ant_data order in CSR; recover via a parallel csr
    K = sp.csr_matrix((kind.astype(np.float64) + 1.0, z['ant_indices'], z['ant_indptr']), shape=(N, N)).tocoo()
    ma = T.row < T.col
    aI, aJ = T.row[ma].astype(np.int64), T.col[ma].astype(np.int64)
    aW = np.abs(T.data[ma].astype(np.float64))   # the raw channel is SIGNED (all weights < 0): strength = |w|
    akind = (K.data[K.row < K.col] - 1).astype(np.int64)
    aW = aW * np.where(akind >= 2, ANT_KIND2_W, 1.0)
    cls, prio = {}, {}
    for r in _jl(CLASSES):
        cls[r['v']] = r['cls']
        prio[r['v']] = float(r['priority']['affine'])
    cons = [r for r in _jl(os.path.join(DATA, 'constraints.jsonl')) if cls.get(r['v']) == 'translate']
    verbs = sorted({r['v'] for r in cons})
    vidx = {v: i for i, v in enumerate(verbs)}
    vprio = np.array([min(max((prio.get(v, 1.0) - 0.8) / 0.4, 0.0), 1.0) for v in verbs])
    rows = {}
    for sc in SCHEMES:
        with open(os.path.join(DATA, 'splits', sc + '.json'), encoding='utf-8') as f:
            ids = {k: set(v) for k, v in json.load(f)['ids'].items()}
        rows[sc] = {}
        for spl in ('train', 'dev', 'test'):
            R = []
            for r in cons:
                if r['id'] not in ids[spl]:
                    continue
                xi, yi = wid(r['x']), wid(r['result'])
                if xi is None or yi is None or xi == yi:
                    continue
                gold = {yi} | {a for a in (wid(a) for a in r['alts']) if a is not None}
                R.append((xi, yi, vidx[r['v']], prio.get(r['v'], 1.0) * CONF_W.get(r['conf'], 0.7), gold))
            rows[sc][spl] = dict(xi=np.array([a[0] for a in R], np.int64), yi=np.array([a[1] for a in R], np.int64),
                                 vid=np.array([a[2] for a in R], np.int64), w=np.array([a[3] for a in R]),
                                 gold=[a[4] for a in R])
    rng = np.random.default_rng(SEED)
    sample = np.sort(rng.choice(N, size=min(SCORE_SAMPLE, N), replace=False))
    return dict(words=words, N=N, I=I, J=J, S=S, dev=dev, aI=aI, aJ=aJ, aW=aW, verbs=verbs, vprio=vprio,
                rows=rows, sample=sample)


def init_worker():
    W.update(load_data())
    d = W
    W['topk_all'] = topk_lists(d['N'], d['I'], d['J'], d['S'], d['sample'])
    W['topk_dev'] = topk_lists(d['N'], d['I'][d['dev']], d['J'][d['dev']], d['S'][d['dev']], d['sample'])


def topk_lists(N, I, J, S, sample, kmax=max(KS)):
    """For each sampled word: its graph neighbours sorted by weight (desc), up to kmax."""
    M = sp.coo_matrix((np.concatenate([S, S]), (np.concatenate([I, J]), np.concatenate([J, I]))), shape=(N, N)).tocsr()
    out = []
    for w in sample:
        a, b = M.indptr[w], M.indptr[w + 1]
        nb, wt = M.indices[a:b], M.data[a:b]
        out.append(nb[np.argsort(-wt, kind='stable')][:kmax])
    return out


# ----------------------------------------------------------------------------------------------- scoring
def knn_of(X, sample, kmax=max(KS)):
    out = np.empty((sample.size, kmax), np.int64)
    sq = (X * X).sum(1)
    for s in range(0, sample.size, 500):
        b = sample[s:s + 500]
        d = sq[b][:, None] - 2 * X[b] @ X.T + sq[None, :]
        d[np.arange(b.size), b] = np.inf
        part = np.argpartition(d, kmax, axis=1)[:, :kmax]
        o = np.take_along_axis(d, part, 1).argsort(1)
        out[s:s + 500] = np.take_along_axis(part, o, 1)
    return out


def topk_score(X, lists=None, knn=None):
    """Mean over K in KS and over words of |topK_graph(w) & kNN_K(w)| / min(K, n_w)."""
    lists = W['topk_all'] if lists is None else lists
    knn = knn_of(X, W['sample']) if knn is None else knn
    per_k = []
    for K in KS:
        vals = []
        for li, kn in zip(lists, knn):
            n = min(K, li.size)
            if n == 0:
                continue
            vals.append(len(set(li[:n].tolist()) & set(kn[:K].tolist())) / n)
        per_k.append(float(np.mean(vals)) if vals else 0.0)
    return float(np.mean(per_k)), per_k


def scores(X):
    knn = knn_of(X, W['sample'])
    s_all, pk_all = topk_score(X, W['topk_all'], knn)
    s_dev, pk_dev = topk_score(X, W['topk_dev'], knn)
    return dict(all=s_all, dev=s_dev, all_k=pk_all, dev_k=pk_dev)


def antonym_stats(X):
    aI, aJ = W['aI'], W['aJ']
    rng = np.random.default_rng(1)
    s = rng.choice(aI.size, size=min(800, aI.size), replace=False)
    nn1 = 0
    for k in s:
        i, j = aI[k], aJ[k]
        d = np.linalg.norm(X - X[i], axis=1); d[i] = np.inf
        nn1 += int(d.argmin() == j)
    return dict(ant_partner_is_nn1=nn1 / s.size)


# ----------------------------------------------------------------------------------------------- forces
class Layout:
    def __init__(self, X, I, J, S, levels=(), group_rep=GROUP_REP, seed=0, pack_c=PACK_C, ant_w=ANT_W, neg_c=None,
                 step=None):
        self.X = X.copy()
        self.pack_c, self.ant_w = pack_c, ant_w
        self.neg_c = NEG_C if neg_c is None else neg_c
        self.step_size = STEP if step is None else step
        self.N = X.shape[0]
        self.levels = tuple(sorted(levels))
        self.group_rep = group_rep
        self.rng = np.random.default_rng(seed)
        Wm = sp.coo_matrix((np.concatenate([S, S]), (np.concatenate([I, J]), np.concatenate([J, I]))),
                           shape=(self.N, self.N)).tocsr()
        self.Wm, self.deg = Wm, np.asarray(Wm.sum(1)).ravel()
        # top-8 similarity neighbours per word (candidates for the spatial neighbour refinement)
        sn = np.empty((self.N, 8), np.int64)
        for w in range(self.N):
            a_, b_ = Wm.indptr[w], Wm.indptr[w + 1]
            nb_, wt_ = Wm.indices[a_:b_], Wm.data[a_:b_]
            top = nb_[np.argsort(-wt_)[:8]] if b_ > a_ else np.array([], np.int64)
            sn[w] = np.resize(top, 8) if top.size else self.rng.integers(0, self.N, 8)
        self.sim_nb = sn
        self.eI, self.eJ, self.eS = I, J, S
        self.L = self.median_pair_dist()
        self.pack_nb = None
        self.groups = []      # per level: labels array
        self.step_i = 0

    def median_pair_dist(self):
        a = self.rng.integers(0, self.N, 4000); b = self.rng.integers(0, self.N, 4000)
        return float(np.median(np.linalg.norm(self.X[a] - self.X[b], axis=1))) + 1e-9

    def add_dims(self, k):
        self.X = np.hstack([self.X, self.rng.normal(0, 1e-3 * self.L, (self.N, k))])

    # pairwise inverse-square repulsion summed as sum_j c_ij (x_i - x_j)
    def _pair_push(self, I, J, c):
        C = sp.coo_matrix((np.concatenate([c, c]), (np.concatenate([I, J]), np.concatenate([J, I]))),
                          shape=(self.N, self.N)).tocsr()
        return np.asarray(C.sum(1)).ravel()[:, None] * self.X - C @ self.X

    def _inv_sq(self, I, J, w, cutoff=None):
        d = np.linalg.norm(self.X[I] - self.X[J], axis=1) + 1e-12
        c = w / (d * (d * d + EPS * self.L * self.L))
        if cutoff is not None:
            c = np.where(d < cutoff, c, 0.0)
        return self._pair_push(I, J, c)

    def _scatter(self, idx, vals, G):
        """Row scatter-add: out[g] = sum of vals[k] with idx[k] == g (sparse matmul, much faster than np.add.at)."""
        M = sp.csr_matrix((np.ones(idx.size), (idx, np.arange(idx.size))), shape=(G, idx.size))
        return M @ vals

    def _cand_pairs(self):
        """Candidate word pairs for merging / group repulsion: similarity edges + spatial packing neighbours."""
        pi = np.repeat(np.arange(self.N), self.pack_nb.shape[1]); pj = self.pack_nb.ravel()
        return np.concatenate([self.eI, pi]), np.concatenate([self.eJ, pj])

    def regroup(self):
        self.groups = []
        if self.pack_nb is None:
            self.refresh_pack()
        ci, cj = self._cand_pairs()
        prev = np.arange(self.N)
        for t in self.levels:
            lab = prev.copy()
            tol = t * self.L
            for _ in range(12):
                _, inv = np.unique(lab, return_inverse=True)
                G = inv.max() + 1
                cnt = np.bincount(inv, minlength=G).astype(float)
                cen = self._scatter(inv, self.X, G) / cnt[:, None]
                a, b = inv[ci], inv[cj]
                m = a != b
                a, b = a[m], b[m]
                close = np.linalg.norm(cen[a] - cen[b], axis=1) <= tol
                if not close.any():
                    lab = inv
                    break
                g = sp.coo_matrix((np.ones(int(close.sum())), (a[close], b[close])), shape=(G, G))
                ncomp, comp = sp.csgraph.connected_components(g, directed=False)
                lab = comp[inv]
                if ncomp == G:
                    break
            _, lab = np.unique(lab, return_inverse=True)
            self.groups.append(lab)
            prev = lab

    def group_force(self, F_sim):
        Fg = np.zeros_like(self.X)
        if not self.groups:
            return Fg
        nl = len(self.groups)
        ci, cj = self._cand_pairs()
        for t, lab in zip(self.levels, self.groups):
            G = lab.max() + 1
            if G >= self.N:
                continue
            mass = np.bincount(lab, minlength=G).astype(float)
            cross = lab[self.eI] != lab[self.eJ]
            if cross.any():
                ei, ej, es = self.eI[cross], self.eJ[cross], self.eS[cross]
                f = es[:, None] * (self.X[ej] - self.X[ei])
                body = self._scatter(lab[ei], f, G) - self._scatter(lab[ej], f, G)
                Fg += (body / mass[:, None])[lab] / nl
            cen = self._scatter(lab, self.X, G) / mass[:, None]
            a, b = lab[ci], lab[cj]
            m = (a < b) & (mass[a] > 1) & (mass[b] > 1)
            if m.any():
                pairs = np.unique(np.stack([a[m], b[m]], 1), axis=0)
                a, b = pairs[:, 0], pairs[:, 1]
                dv = cen[a] - cen[b]
                d = np.linalg.norm(dv, axis=1) + 1e-12
                mag = self.group_rep * mass[a] * mass[b] / (d * d + EPS * self.L * self.L) / d
                mag = np.where(d < 3.0 * max(t, 1e-3) * self.L, mag, 0.0)
                acc = self._scatter(a, (mag / mass[a])[:, None] * dv, G) - self._scatter(b, (mag / mass[b])[:, None] * dv, G)
                Fg += acc[lab] / nl
        return Fg

    def refresh_pack(self):
        """Approximate spatial k-NN by candidate refinement: current list + similarity neighbours + random."""
        X = self.X
        nb0 = self.pack_nb
        if nb0 is None:
            nb0 = self.rng.integers(0, self.N, (self.N, PACK_K))
        simn = self.sim_nb
        rnd = self.rng.integers(0, self.N, (self.N, 8))
        # neighbours of neighbours (one hop through the current list)
        non = nb0[nb0[:, :4]].reshape(self.N, -1)
        cand = np.concatenate([nb0, simn, rnd, non], 1)
        d = ((X[cand] - X[:, None, :]) ** 2).sum(-1)
        d[cand == np.arange(self.N)[:, None]] = np.inf
        # dedupe: sort by (cand) then mask repeats
        o = np.argsort(cand, 1, kind='stable')
        cs = np.take_along_axis(cand, o, 1); ds = np.take_along_axis(d, o, 1)
        dup = np.zeros_like(cs, bool); dup[:, 1:] = cs[:, 1:] == cs[:, :-1]
        ds[dup] = np.inf
        k = np.argpartition(ds, PACK_K, axis=1)[:, :PACK_K]
        self.pack_nb = np.take_along_axis(cs, k, 1)

    def forces(self, extra=None):
        X = self.X
        F = self.Wm @ X - self.deg[:, None] * X                                   # similarity springs
        F_sim = F
        if self.ant_w > 0:
            F = F + self.ant_w * self._inv_sq(W['aI'], W['aJ'], W['aW'])               # antonym repulsion
        if self.pack_nb is None or self.step_i % PACK_EVERY == 0:
            self.refresh_pack()
        if self.step_i % PACK_EVERY == 0:
            self.L = self.median_pair_dist()
        if self.neg_c > 0:
            ni = np.repeat(np.arange(self.N), NEG_N); nj = self.rng.integers(0, self.N, ni.size)
            k = ni != nj
            F = F + self.neg_c * self.deg.mean() * self._inv_sq(ni[k], nj[k], np.ones(int(k.sum())) / NEG_N)
        pi = np.repeat(np.arange(self.N), PACK_K); pj = self.pack_nb.ravel()
        F = F + self.pack_c * self.deg.mean() * self._inv_sq(pi, pj, np.ones(pi.size) / PACK_K, cutoff=self.L)
        if self.levels:
            if not self.groups or self.step_i % GROUP_EVERY == 0:
                self.regroup()
            F = F + self.group_force(F_sim)
        if extra is not None:
            F = F + extra
        return F

    def step(self, frac=0.0, extra=None):
        F = self.forces(extra)
        F = F / (self.deg.mean() + 1e-9)
        lr = self.step_size * (0.5 + 0.5 * np.cos(np.pi * frac))
        disp = lr * F
        n = np.linalg.norm(disp, axis=1, keepdims=True)
        cap = MAX_DISP * self.L
        disp = np.where(n > cap, disp * (cap / (n + 1e-12)), disp)
        self.X = self.X + disp
        self.step_i += 1

    def run(self, steps):
        for s in range(steps):
            self.step(s / max(steps - 1, 1))
        return self


def init_X(D, seed):
    return np.random.default_rng(seed).normal(0, 1.0, (W['N'], D))


def edges(dev_only_out=True):
    m = ~W['dev'] if dev_only_out else np.ones(W['dev'].size, bool)
    return W['I'][m], W['J'][m], W['S'][m]


# ------------------------------------------------------------------------------------------------ verbs
def cone(X, xi, yi):
    """Axis (approx. centre of the smallest enclosing cone), width (2 x 90th pct angle, deg), r10, r90, median r."""
    d = X[yi] - X[xi]
    r = np.linalg.norm(d, axis=1) + 1e-12
    u = d / r[:, None]
    ax = u.mean(0); ax /= np.linalg.norm(ax) + 1e-12
    for k in range(60):                                   # Badoiu-Clarkson style step toward the farthest direction
        ang = np.arccos(np.clip(u @ ax, -1, 1))
        far = u[ang.argmax()]
        ax = ax + (far - ax) / (k + 2)
        ax /= np.linalg.norm(ax) + 1e-12
    ang = np.degrees(np.arccos(np.clip(u @ ax, -1, 1)))
    r10, r90 = np.percentile(r, 10), np.percentile(r, 90)
    return dict(axis=ax, width=2 * float(np.percentile(ang, 90)), r10=float(r10), r90=float(r90),
                rmed=float(np.median(r)), vec=ax * (r10 + r90) / 2.0)


def tier(p):
    return 0 if p < 1 / 3 else (1 if p < 2 / 3 else 2)


def verb_force(X, groups):
    """groups: list of (xi, yi, w, vec, k)."""
    F = np.zeros_like(X)
    for xi, yi, w, vec, k in groups:
        g = (k * w)[:, None] * (X[xi] + vec[None, :] - X[yi])
        np.add.at(F, yi, g)
        np.add.at(F, xi, -g)
    return F


def run_verbs(lay, tr, Q, shuffle=False, log_path=None, limit=None):
    vid = tr['vid'].copy()
    if shuffle:
        vid = np.random.default_rng(SEED + 7).permutation(vid)
    vp = W['vprio']
    order = sorted({int(v) for v in vid}, key=lambda v: (-vp[v], v))
    if limit:
        order = order[:limit]
    accepted, notes, few = {}, {}, []
    s0 = topk_score(lay.X)[0]
    for b in range(0, len(order), Q):
        batch = order[b:b + Q]
        act = {}
        for v in batch:
            m = vid == v
            if m.sum() < MIN_ROWS:
                few.append(v); continue
            p = vp[v]
            act[v] = dict(xi=tr['xi'][m], yi=tr['yi'][m], w=tr['w'][m], k=VERB_K * (0.5 + 0.5 * p),
                          ttol=THETA_TOL[0] + (THETA_TOL[1] - THETA_TOL[0]) * p,
                          rtol=R_TOL[0] + (R_TOL[1] - R_TOL[0]) * p, relax=RELAX_BY_TIER[tier(p)], rounds=0)
        if not act:
            continue
        snap = (lay.X.copy(), lay.group_rep)
        pre = topk_score(lay.X)[0]
        while act:
            for v, a in act.items():
                c = cone(lay.X, a['xi'], a['yi']); a['vec'] = c['vec']; a['c'] = c
            fg = [(a['xi'], a['yi'], a['w'], a['vec'], a['k']) for a in act.values()]
            fg += [(a['xi'], a['yi'], a['w'], cone(lay.X, a['xi'], a['yi'])['vec'], a['k']) for a in accepted.values()]
            for _ in range(ROUND_STEPS):
                lay.step(0.0, extra=verb_force(lay.X, fg) * lay.deg.mean())
            done = []
            for v, a in act.items():
                a['rounds'] += 1
                c = cone(lay.X, a['xi'], a['yi']); a['c'] = c
                if c['width'] <= a['ttol'] and (c['r90'] - c['r10']) <= a['rtol'] * max(c['rmed'], 1e-9):
                    accepted[v] = a; done.append(v)
            for v in done:
                act.pop(v)
            if not act:
                break
            cur = topk_score(lay.X)[0]
            trigger = cur < pre * (1 - SIM_DROP) or any(a['rounds'] >= MAX_ROUNDS for a in act.values())
            if trigger:
                drop = []
                for v, a in act.items():
                    a['relax'] -= 1; a['rounds'] = 0
                    if a['relax'] < 0:
                        drop.append(v)
                for v in drop:
                    a = act.pop(v)
                    notes[v] = dict(width=round(a['c']['width'], 1), band=round(a['c']['r90'] - a['c']['r10'], 4))
                if not act:
                    if Q == 1 and drop:
                        lay.X, lay.group_rep = snap[0].copy(), snap[1]; lay.pack_nb = None; lay.groups = []
                    break
                if lay.X.shape[1] - D0 < MAX_EXTRA_DIMS:
                    lay.add_dims(DIM_STEP); lay.pack_nb = None
                lay.group_rep *= GROUP_REP_RELAX
                pre = topk_score(lay.X)[0]
        if log_path:
            log(f'  batch {b // Q + 1}: accepted {len(accepted)} noted {len(notes)} few {len(few)} D {lay.X.shape[1]}',
                log_path)
    return dict(accepted=sorted(accepted), noted=notes, few=few, D_end=int(lay.X.shape[1]),
                sim_before=s0, sim_after=topk_score(lay.X)[0])


def eval_verbs(X, sc, splits=('dev', 'test'), shuffle=False, only=None):
    tr = W['rows'][sc]['train']
    vid = tr['vid'].copy()
    if shuffle:
        vid = np.random.default_rng(SEED + 7).permutation(vid)
    vecs = {}
    for v in set(vid.tolist()):
        m = vid == v
        vecs[v] = cone(X, tr['xi'][m], tr['yi'][m])['vec']
    out = {}
    sq = (X * X).sum(1)
    for spl in splits:
        R = W['rows'][sc][spl]
        ranks, ws = [], []
        for x, v, w, gold in zip(R['xi'], R['vid'], R['w'], R['gold']):
            if v not in vecs or (only is not None and int(v) not in only):
                continue
            p = X[x] + vecs[v]
            d = sq - 2 * X @ p + p @ p
            d[x] = np.inf
            gd = min(d[g] for g in gold)
            ranks.append(int((d < gd).sum()) + 1); ws.append(w)
        r = np.array(ranks, float); w = np.array(ws)
        n_elig = int(R['xi'].size)
        if r.size == 0:
            out[spl] = dict(n=0); continue
        out[spl] = dict(n=int(r.size), coverage=r.size / max(n_elig, 1),
                        R1=float((w * (r <= 1)).sum() / w.sum()), R10=float((w * (r <= 10)).sum() / w.sum()),
                        mean_rank=float((w * r).sum() / w.sum()), median_wrong_nearer=float(np.median(r - 1)))
    return out


# ------------------------------------------------------------------------------------------------- tasks
def task_layout(t):
    """Stage A layout: train edges (dev withheld) unless t['all_edges']; returns scores (+ saves X if asked)."""
    I, J, S = edges(dev_only_out=not t.get('all_edges'))
    lay = Layout(init_X(t.get('D', D0), t.get('seed', 0)), I, J, S, levels=t.get('levels', ()), seed=t.get('seed', 0),
                 pack_c=t.get('pack_c', PACK_C), ant_w=t.get('ant_w', ANT_W), neg_c=t.get('neg_c', NEG_C))
    lay.run(t.get('steps', A_STEPS))
    res = scores(lay.X)
    res.update(antonym_stats(lay.X))
    if lay.levels:
        lay.regroup()
        res['n_groups'] = [int(g.max() + 1) for g in lay.groups]
    if t.get('save'):
        np.save(t['save'], lay.X.astype(np.float32))
    return res


def task_verbs(t):
    X = np.load(t['noun']).astype(np.float64)
    lay = Layout(X, W['I'], W['J'], W['S'], levels=t.get('levels', ()), seed=t.get('seed', 0),
                 pack_c=t.get('pack_c', PACK_C), ant_w=t.get('ant_w', ANT_W), neg_c=t.get('neg_c', NEG_C), step=STEP_B)
    sc = t['scheme']
    res = {'noun_scores': scores(lay.X)}
    if t.get('lam', 1.0) > 0:
        cur = run_verbs(lay, W['rows'][sc]['train'], t['Q'], shuffle=t.get('shuffle', False), limit=t.get('limit'))
        res['curriculum'] = cur
        res['noun_scores_after'] = scores(lay.X)
    res['eval'] = eval_verbs(lay.X, sc, shuffle=t.get('shuffle', False))
    if t.get('limit'):
        # same verb set for every run (forced, shuffled, no force): the top-`limit` train verbs by priority
        vp = W['vprio']; tv = sorted({int(v) for v in W['rows'][sc]['train']['vid']}, key=lambda v: (-vp[v], v))
        res['eval_attempted'] = eval_verbs(lay.X, sc, shuffle=t.get('shuffle', False), only=set(tv[:t['limit']]))
    return res


def run_task(t):
    t0 = time.time()
    try:
        r = task_layout(t) if t['kind'] == 'layout' else task_verbs(t)
        return dict(task=t, ok=True, secs=round(time.time() - t0, 1), res=r)
    except Exception:
        return dict(task=t, ok=False, secs=round(time.time() - t0, 1), err=traceback.format_exc())


def pool_run(tasks, out_jsonl, log_path, procs):
    done = []
    with mp.get_context('spawn').Pool(procs, initializer=init_worker, maxtasksperchild=1) as pool:
        for k, r in enumerate(pool.imap_unordered(run_task, tasks), 1):
            done.append(r)
            with open(out_jsonl, 'a', encoding='utf-8') as f:
                f.write(json.dumps(r, default=float) + '\n')
            t = r['task']
            label = {k_: v for k_, v in t.items() if k_ not in ('noun',)}
            if r['ok']:
                res = r['res']
                if t['kind'] == 'layout':
                    msg = f"dev {res['dev']:.4f} all {res['all']:.4f} antNN1 {res['ant_partner_is_nn1']:.3f} groups {res.get('n_groups')}"
                else:
                    e = res['eval']; c = res.get('curriculum', {})
                    msg = (f"acc {len(c.get('accepted', []))} noted {len(c.get('noted', {}))} D {c.get('D_end')} | "
                           f"dev R@10 {e['dev'].get('R10', float('nan')):.3f} test R@10 {e['test'].get('R10', float('nan')):.3f} "
                           f"sim {res['noun_scores']['all']:.4f}->{res.get('noun_scores_after', res['noun_scores'])['all']:.4f}")
            else:
                msg = 'FAILED ' + r['err'].strip().splitlines()[-1]
            log(f"[{k}/{len(tasks)}] {r['secs']}s {label} :: {msg}", log_path)
    return done


# -------------------------------------------------------------------------------------------- mini mode
def mini(out_dir, procs, from_e2=False):
    lp = os.path.join(out_dir, 'run.log')
    js = os.path.join(out_dir, 'mini.jsonl')
    if from_e2:
        best = dict(neg_c=NEG_C, ant_w=ANT_W)
        log(f"MINI resumed at E2 with neg_c={best['neg_c']} ant_w={best['ant_w']}", lp)
    else:
        best = mini_e1(lp, js, procs)
    _mini_e2_e3(out_dir, lp, js, procs, best)


def mini_e1(lp, js, procs):
    log('MINI E1: force laws (no levels) -- global repulsion x antonym weight', lp)
    e1 = [dict(kind='layout', tag='E1', neg_c=nc, ant_w=aw, steps=A_STEPS, seed=0)
          for nc in (2.0, 4.0, 8.0) for aw in (0.0, 1.0, 4.0)]
    r1 = pool_run(e1, js, lp, procs)
    best = max([r for r in r1 if r['ok']], key=lambda r: r['res']['dev'])['task']
    log(f"E1 best: neg_c={best['neg_c']} ant_w={best['ant_w']}", lp)
    return best


def _mini_e2_e3(out_dir, lp, js, procs, best):
    log('MINI E2: levels (tolerance merge) at the best force laws -- t in {} / {0.5} / {0.25} / {0.25,0.5}', lp)
    e2 = [dict(kind='layout', tag='E2', neg_c=best['neg_c'], ant_w=best['ant_w'], steps=A_STEPS, seed=0, levels=lv)
          for lv in ((), (0.5,), (0.25,), (0.75,), (0.25, 0.5))] + \
         [dict(kind='layout', tag='E2-noise', neg_c=best['neg_c'], ant_w=best['ant_w'], steps=A_STEPS, seed=s)
          for s in (1, 2)]
    r2 = pool_run(e2, js, lp, procs)
    lvl = max([r for r in r2 if r['ok'] and r['task']['tag'] == 'E2'], key=lambda r: r['res']['dev'])['task']['levels']
    noun = os.path.join(out_dir, 'noun_mini.npy')
    log(f'MINI E3: verbs on a saved noun space (all edges, levels {lvl}); top 16 verbs, Q=1 vs Q=4 vs shuffled vs none', lp)
    pool_run([dict(kind='layout', tag='E3-noun', neg_c=best['neg_c'], ant_w=best['ant_w'], steps=A_STEPS, seed=0,
                   levels=lvl, all_edges=True, save=noun)], js, lp, 1)
    e3 = [dict(kind='verbs', tag='E3', noun=noun, levels=lvl, neg_c=best['neg_c'], ant_w=best['ant_w'], scheme=sc, Q=q, lam=lam, shuffle=sh, limit=16)
          for sc in SCHEMES for (q, lam, sh) in ((1, 1.0, False), (4, 1.0, False), (4, 1.0, True), (1, 0.0, False))]
    pool_run(e3, js, lp, procs)
    log('MINI done', lp)


# --------------------------------------------------------------------------------------------- full mode
def stage_a(out_dir, procs, pc, aw, nc=NEG_C):
    lp = os.path.join(out_dir, 'run.log'); js = os.path.join(out_dir, 'stageA.jsonl')
    base = dict(kind='layout', pack_c=pc, ant_w=aw, neg_c=nc, steps=A_STEPS)
    noise = pool_run([dict(base, tag='noise', seed=s) for s in NOISE_SEEDS], js, lp, procs)
    sv = np.array([r['res']['dev'] for r in noise if r['ok']])
    plateau = max(PLATEAU_FLOOR, 2 * float(sv.std() / sv.mean()))
    best_s, levels, misses = float(sv.mean()), [], 0
    log(f'stage A: baseline dev {best_s:.4f}, plateau {plateau:.4%}', lp)
    tried = set()
    cur = []
    while misses < PATIENCE and len(cur) < MAX_LEVELS:
        pts = [0.0] + cur + [1.0]
        cands = sorted({round((a + b) / 2, 6) for a, b in zip(pts, pts[1:])} - set(cur))
        cands = [c for c in cands if tuple(sorted(cur + [c])) not in tried]
        if not cands:
            break
        rs = pool_run([dict(base, tag='levels', seed=0, levels=tuple(sorted(cur + [c]))) for c in cands], js, lp, procs)
        for r in rs:
            tried.add(tuple(r['task']['levels']))
        ok = [r for r in rs if r['ok']]
        top = max(ok, key=lambda r: r['res']['dev'])
        gain = top['res']['dev'] / best_s - 1
        cur = list(top['task']['levels'])     # keep exploring from the round's best positive candidate
        if gain > plateau:
            best_s, levels, misses = top['res']['dev'], list(cur), 0
            log(f'stage A: accept {cur} dev {best_s:.4f} (+{gain:.2%})', lp)
        else:
            misses += 1
            log(f'stage A: round best {cur} gain {gain:.2%} < plateau (miss {misses}/{PATIENCE})', lp)
            if gain <= 0:
                cur = list(levels)
    noun = os.path.join(out_dir, 'noun_D28.npy')
    pool_run([dict(base, tag='final', seed=0, levels=tuple(levels), all_edges=True, save=noun)], js, lp, 1)
    return noun, tuple(levels)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--mini', action='store_true')
    ap.add_argument('--from-e2', action='store_true')
    ap.add_argument('--report', action='store_true')
    ap.add_argument('--procs', type=int, default=max(1, (os.cpu_count() or 2) - 1))
    ap.add_argument('--pack-c', type=float, default=PACK_C)
    ap.add_argument('--neg-c', type=float, default=NEG_C)
    ap.add_argument('--ant-w', type=float, default=ANT_W)
    a = ap.parse_args()
    out_dir = os.path.join(HERE, 'out_mini' if a.mini else 'out')
    os.makedirs(out_dir, exist_ok=True)
    if a.report:
        write_report(out_dir); return
    t0 = time.time()
    if a.mini:
        mini(out_dir, a.procs, from_e2=a.from_e2)
    else:
        lp = os.path.join(out_dir, 'run.log')
        noun, levels = stage_a(out_dir, a.procs, a.pack_c, a.ant_w, a.neg_c)
        log(f'STAGE B: verbs on {noun}, levels {levels}', lp)
        # stage B grid (user, 2026-12-24): one verb at a time on both splits, four at a time on random only.
        # The no-force rows are not runs: they only score the stage-A space (seconds) as the baseline.
        fp = dict(noun=noun, levels=levels, pack_c=a.pack_c, ant_w=a.ant_w, neg_c=a.neg_c)
        tasks = [dict(kind='verbs', scheme='random_stratified', Q=1, lam=1.0, **fp),
                 dict(kind='verbs', scheme='by_x', Q=1, lam=1.0, **fp),
                 dict(kind='verbs', scheme='random_stratified', Q=4, lam=1.0, **fp),
                 dict(kind='verbs', scheme='random_stratified', Q=1, lam=0.0, **fp),
                 dict(kind='verbs', scheme='by_x', Q=1, lam=0.0, **fp)]
        pool_run(tasks, os.path.join(out_dir, 'stageB.jsonl'), lp, a.procs)
    write_report(out_dir)
    log(f'done in {(time.time() - t0) / 60:.1f} min', os.path.join(out_dir, 'run.log'))


def write_report(out_dir):
    L = ['# embedding-v5 results', '']
    for name in ('mini.jsonl', 'stageA.jsonl', 'stageB.jsonl'):
        p = os.path.join(out_dir, name)
        if not os.path.exists(p):
            continue
        rs = [json.loads(l) for l in open(p, encoding='utf-8') if l.strip()]
        lay = [r for r in rs if r['ok'] and r['task']['kind'] == 'layout']
        vb = [r for r in rs if r['ok'] and r['task']['kind'] == 'verbs']
        if lay:
            L += [f'## {name}: layouts', '', '| tag | neg_c | ant_w | levels | seed | dev top-K | all top-K | dev per K (1/5/10/25) | antonym = nearest | groups | secs |',
                  '|---|---|---|---|---|---|---|---|---|---|---|']
            for r in lay:
                t, s = r['task'], r['res']
                L.append(f"| {t.get('tag','')} | {t.get('neg_c','')} | {t.get('ant_w','')} | {list(t.get('levels', ()))} | {t.get('seed',0)} | "
                         f"{s['dev']:.4f} | {s['all']:.4f} | {' / '.join(f'{x:.3f}' for x in s['dev_k'])} | {s['ant_partner_is_nn1']:.3f} | {s.get('n_groups','')} | {r['secs']} |")
            L.append('')
        if vb:
            L += [f'## {name}: verbs', '', '| scheme | Q | λ | shuffled | accepted | noted | few | D end | sim before → after | dev R@1 | dev R@10 | dev wrong-nearer (median) | test R@1 | test R@10 | test wrong-nearer | secs |',
                  '|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|']
            for r in sorted(vb, key=lambda r: (r['task']['scheme'], r['task']['Q'], -r['task'].get('lam', 1), bool(r['task'].get('shuffle')))):
                t, s = r['task'], r['res']; c = s.get('curriculum', {}); dv, te = s['eval']['dev'], s['eval']['test']
                after = s.get('noun_scores_after', s['noun_scores'])['all']
                ea = s.get('eval_attempted')
                att = f" | attempted-verbs dev R@10 {ea['dev'].get('R10',0):.3f} test R@10 {ea['test'].get('R10',0):.3f}" if ea else ''
                L.append(f"| {t['scheme']} | {t['Q']} | {t.get('lam',1)} | {'yes' if t.get('shuffle') else ''} | {len(c.get('accepted', []))} | {len(c.get('noted', {}))} | {len(c.get('few', []))} | {c.get('D_end','')} | "
                         f"{s['noun_scores']['all']:.4f} → {after:.4f} | {dv.get('R1',0):.3f} | {dv.get('R10',0):.3f} | {dv.get('median_wrong_nearer',0):.0f} | "
                         f"{te.get('R1',0):.3f} | {te.get('R10',0):.3f} | {te.get('median_wrong_nearer',0):.0f} | {r['secs']}{att} |")
            L.append('')
    with open(os.path.join(out_dir, 'REPORT.md'), 'w', encoding='utf-8', newline='\n') as f:
        f.write('\n'.join(L) + '\n')


if __name__ == '__main__':
    main()
