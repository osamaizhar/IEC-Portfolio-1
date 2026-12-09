# Evaluation

Run every command from `backend/`, with the repo's `.venv` active. The `.env` file must
contain `DATABASE_URL`, `PINECONE_API_KEY`, `COHERE_API_KEY` and `GROQ_API_KEY`.

```powershell
# 0. (Optional) Regenerate the synthetic corpus in evals/corpus/
python -m evals.make_corpus

# 1. Retrieval and refusal metrics only: no judge, cheapest, about 3 minutes
python -m evals.run --all --judge none

# 2. Run 1: RAGAS judged by Qwen 3.8 27B on Groq
python -m evals.run --all --judge qwen

# 3. Run 2: RAGAS judged by Claude Opus 5.5 on your Claude Code subscription
#    (ANTHROPIC_API_KEY must NOT be set; the runner refuses to start if it is)
python -m evals.run --all --judge opus

# Quick check on a few questions, or a single config
python -m evals.run --config B --judge qwen --limit 5

# Rebuild a report from saved results (for example after filling in hand_labels.csv)
python -m evals.run --report-only --judge opus
```

## What a run does

1. **Sync the corpus.** Each config gets its own owner id, so it also gets its own
   Pinecone namespace and its own Postgres rows. New files go through the real upload
   pipeline, changed or removed files are deleted, and unchanged files are reused.
2. **Score retrieval.** For each question the runner takes the top 8 chunks and
   computes hit@k, recall@k and MRR at k = 3, 5 and 8.
3. **Get the answer** through `ask.prepare` → `events` → `collect`. This is the exact
   path behind `POST /ask` and the browser stream.
4. **Judge the answers** with RAGAS faithfulness and answer correctness. Verdicts are
   cached in `evals/cache/<judge>/`, so a rerun only judges answers that changed.
5. **Write the outputs:**
   - `evals/results/<timestamp>_<config>_<judge>.json`
   - `docs/eval-report-<judge>.html`
   - `evals/results/summary_<judge>.md`, the tables for EVAL.md

## The configs

| Config | Chunking | Answer model |
| --- | --- | --- |
| A | Fixed 1000 characters, no overlap, no context header | gpt-oss-120b |
| B | Structure-aware 400 tokens, 60 overlap (production) | gpt-oss-120b |
| C250 / C600 | B at 250 or 600 tokens, 15% overlap | gpt-oss-120b |
| E | B's chunks | qwen3.8-27b |

For config E, count **only the Opus judge's scores**. Under the Qwen judge, Qwen
would be grading its own answers, and the report marks those scores as self-graded.

## Judge reliability

1. Open `hand_labels.csv` (20 config-B answers) and fill in `faithful` and `correct`
   with 0 or 1, after reading the answers in the report.
2. Rebuild both reports with `--report-only`.
3. Each report now shows judge-vs-human agreement and Cohen's kappa. Once both runs
   exist, it also shows judge-vs-judge agreement.

## Files

| File | What it is |
| --- | --- |
| `golden_set.jsonl` | 30 English questions (20 direct, 5 reworded, multi-part or contradiction, 5 unanswerable including 1 off-topic), plus 6 Urdu/Arabic questions reported separately |
| `metrics.py` | The matching rule and every metric, written here so each number can be audited |
| `chunkers.py` | Config A's fixed-size chunker, and the size variants for C |
| `judges.py` | The Qwen and Opus adapters for RAGAS, and the on-disk cache |
| `run.py` | The command line, corpus sync, per-question run and summaries |
| `report.py` | The HTML report and the Markdown tables |
| `make_corpus.py`, `corpus/` | The synthetic corpus (see `corpus/README.md`) |
