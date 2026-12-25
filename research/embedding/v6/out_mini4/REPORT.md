# v6 mini: four scenarios, real vs shuffled verb labels (first 24 verbs)

| scenario | labels | closed / partial / few | dims | noun score before -> after | mean rounds | forced rows R@1 | unforced rows R@10 (before -> after) | validation R@1 / R@10 (before -> after) | min |
|---|---|---|---|---|---|---|---|---|---|
| weak | real | 1 / 19 / 4 | 60 | 0.3791 -> 0.3684 | 9.7 | 1.000 | 0.332 -> 0.373 |  | 14.7 |
| weak | shuffled | 1 / 19 / 4 | 60 | 0.3791 -> 0.3651 | 8.3 | 1.000 | 0.228 -> 0.254 |  | 13.7 |
| weak+Q4 | real | 1 / 19 / 4 | 46 | 0.3791 -> 0.3735 | 9.8 | 1.000 | 0.332 -> 0.370 |  | 4.8 |
| weak+Q4 | shuffled | 1 / 19 / 4 | 46 | 0.3791 -> 0.3661 | 8.8 | 1.000 | 0.228 -> 0.241 |  | 4.1 |
| Q4 | real | 18 / 2 / 4 | 38 | 0.3791 -> 0.3672 | 4.2 | 0.995 | 0.332 -> 0.347 |  | 3.9 |
| Q4 | shuffled | 16 / 4 / 4 | 40 | 0.3791 -> 0.3684 | 5.3 | 1.000 | 0.228 -> 0.252 |  | 3.9 |
| split70 | real | 15 / 1 / 8 | 34 | 0.3791 -> 0.3726 | 3.7 | 1.000 | 0.404 -> 0.413 | 0.030/0.161 -> 0.049/0.179 | 3.7 |
| split70 | shuffled | 15 / 1 / 8 | 34 | 0.3791 -> 0.3677 | 3.9 | 1.000 | 0.305 -> 0.317 | 0.021/0.070 -> 0.003/0.078 | 3.8 |
