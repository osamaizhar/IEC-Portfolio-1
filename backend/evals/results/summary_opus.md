### Results (judge: opus)

| Config | hit@3 | hit@5 | hit@8 | recall@5 | MRR | Faithfulness | Correctness | Refusal acc. | False refusals | Citation validity | p50 ms | p95 ms |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| A | 0.96 | 0.96 | 0.96 | 0.96 | 0.96 | 1.00 | – | 0.97 | 0.04 | 1.00 | 2715 | 3789 |
| B | 0.96 | 0.96 | 0.96 | 0.96 | 0.94 | 0.96 | 0.86 | 0.97 | 0.04 | 1.00 | 2672 | 3462 |
| C250 | 0.96 | 0.96 | 0.96 | 0.96 | 0.94 | 0.96 | 0.87 | 0.97 | 0.04 | 1.00 | 2737 | 3775 |
| C600 | 0.96 | 0.96 | 0.96 | 0.96 | 0.94 | 0.96 | 0.87 | 0.97 | 0.04 | 1.00 | 2624 | 3962 |
| E | 0.96 | 0.96 | 0.96 | 0.96 | 0.94 | 0.96 | 0.91 | 0.97 | 0.04 | 1.00 | 2942 | 3732 |

Winner (chunking): **A**

| Config | Multilingual hit@5 | Multilingual correctness |
| --- | --- | --- |
| A | 1.00 | – |
| B | 1.00 | 0.92 |
| C250 | 1.00 | 0.89 |
| C600 | 1.00 | 0.89 |
| E | 1.00 | 0.98 |

| Judge vs judge | n | Agreement | Cohen's kappa |
| --- | --- | --- | --- |
| faithfulness | 65 | 1.00 | 1.00 |
| answer_correctness | 65 | 1.00 | – |
