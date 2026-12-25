# embedding-v6 full (all data, verbs one at a time, best-effort partial verbs)

## real verbs

verbs: {'closed': 8, 'few': 3, 'partial': 1}; dimensions 28 -> 34; noun score 0.3791 -> 0.3691; 2 min

| rows | n | R@1 | R@10 | wrong words nearer (median) |
|---|---|---|---|---|
| all, before verbs | 825 | 0.119 | 0.332 | 52 |
| all, after | 825 | 0.216 | 0.439 | 23 |
| closed, after | 62 | 1.000 | 1.000 | 0 |
| few, after | 6 | 0.631 | 1.000 | 0 |
| partial, after | 7 | 1.000 | 1.000 | 0 |
| none, after | 750 | 0.122 | 0.370 | 38 |

## shuffled verb labels (control)

verbs: {'closed': 8, 'few': 3, 'partial': 1}; dimensions 28 -> 34; noun score 0.3791 -> 0.3683; 2 min

| rows | n | R@1 | R@10 | wrong words nearer (median) |
|---|---|---|---|---|
| all, before verbs | 825 | 0.062 | 0.228 | 154 |
| all, after | 825 | 0.147 | 0.304 | 79 |
| none, after | 750 | 0.068 | 0.239 | 109 |
| closed, after | 60 | 1.000 | 1.000 | 0 |
| partial, after | 9 | 1.000 | 1.000 | 0 |
| few, after | 6 | 0.310 | 0.420 | 12 |

