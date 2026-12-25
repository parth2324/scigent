# embedding-v6 stage A (velocity + damping + confinement, no groups)

v5 stage A reference (no levels): seeds [0.138, 0.1376, 0.1365], main-run baseline 0.1373

| init | neg_c | seeds | steps (mean) | converged | dev mean ± sd | dev after drift | all mean | antonym = nearest | r median | r p99 |
|---|---|---|---|---|---|---|---|---|---|---|
| random | 1.0 | 5 | 460 | 5/5 | 0.1431 ± 0.0008 | 0.1430 | 0.3732 | 0.000 | 0.908 | 0.962 |
| random | 4.0 | 5 | 390 | 5/5 | 0.1426 ± 0.0013 | 0.1423 | 0.3743 | 0.000 | 1.165 | 1.209 |
| random | 16.0 | 5 | 400 | 5/5 | 0.1367 ± 0.0009 | 0.1390 | 0.3595 | 0.001 | 1.481 | 1.530 |
| smooth | 1.0 | 5 | 370 | 5/5 | 0.1434 ± 0.0010 | 0.1439 | 0.3739 | 0.000 | 0.908 | 0.963 |
| smooth | 4.0 | 5 | 380 | 5/5 | 0.1437 ± 0.0010 | 0.1436 | 0.3763 | 0.000 | 1.165 | 1.209 |
| smooth | 16.0 | 5 | 320 | 5/5 | 0.1384 ± 0.0013 | 0.1386 | 0.3642 | 0.001 | 1.482 | 1.530 |
