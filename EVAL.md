# Evaluation

How well the service retrieves and answers, measured on a fixed golden set with one
command, and what we changed (or deliberately did not change) because of it.

- Full reports: [docs/eval-report-qwen.html](docs/eval-report-qwen.html) (judge run 1)
  and [docs/eval-report-opus.html](docs/eval-report-opus.html) (judge run 2)
- Raw results: `backend/evals/results/*.json`
- Rerun everything (from `backend/`): `python -m evals.run --all --judge qwen` and
  `python -m evals.run --all --judge opus`. Details: [backend/evals/README.md](backend/evals/README.md)

## 1. Setup

| Item | Value |
| --- | --- |
| Corpus | 10 synthetic documents for a fictional company, one or more per format: PDF (with a table page and an image-only scanned page), DOCX (with a chart), PPTX (notes, a picture with its label only in the image), XLSX (merged title, hidden sheet), CSV, HTML (nav, script, hidden injected text), TXT (an injection paragraph), MD (contradicts the handbook), and an Urdu document. See `backend/evals/corpus/README.md`. |
| Golden set | 30 English questions: 20 direct, 5 reworded / multi-part / contradiction, 5 unanswerable (one off-topic). Plus 6 Urdu and Arabic questions (3 cross-lingual), reported separately. Each has a reference answer and its gold source (document + location). |
| Pipeline | Exactly the production path: upload pipeline → `ask.prepare` → `events` → `collect` (what `POST /ask` and the browser stream run), against real Neon, Pinecone, Cohere and Groq. |
| Models | Embed 4 (1536-d), gpt-oss-120b answers, Qwen 3.8 27B vision, Prompt Guard 2; top-8 retrieval, 5 chunks to the LLM, similarity gate 0.30 |
| Date / commit | 23 Nov 2026, on top of commit `0ea7b66` (work in progress, not yet committed) |

**Metrics, in plain words:**

- **hit@k:** did any correct chunk appear in the top k results? **recall@k:** what share
  of the correct locations were found? A chunk counts as correct when it comes from the
  right document and its page, slide, row range or section overlaps the gold location.
- **MRR:** how high the first correct chunk ranked (1st = 1.0, 2nd = 0.5, ...).
- **Faithfulness (RAGAS):** the judge splits the answer into claims and checks each one
  against the retrieved chunks. 1.0 = nothing invented.
- **Answer correctness (RAGAS):** agreement with the reference answer.
- **Refusal accuracy:** correct refusals on the 5 unanswerable questions and no refusals
  on the 25 answerable ones. **Citation validity:** share of citations pointing at a
  chunk that was retrieved and sent to the model.

## 2. Configurations compared

| Config | Chunking | Answer model |
| --- | --- | --- |
| A | Fixed 1000 characters, no overlap, no context header | gpt-oss-120b |
| **B (production)** | Structure-aware, 400 tokens, 60 overlap, `file > section` header | gpt-oss-120b |
| C250 / C600 | B at 250 or 600 tokens (15 % overlap) | gpt-oss-120b |
| E | B's chunks | qwen3.8-27b (confirms the LLM choice) |

## 3. Results, judge run 1 (Qwen 3.8 27B)

| Config | hit@3 | hit@5 | hit@8 | recall@5 | MRR | Faithfulness | Correctness | Refusal acc. | False refusals | Citation validity | p50 ms | p95 ms |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| A | 0.96 | 0.96 | 0.96 | 0.96 | 0.96 | 0.94 | 0.88 | 0.97 | 0.04 | 1.00 | 2950 | 3703 |
| **B** | 0.96 | 0.96 | 0.96 | 0.96 | 0.94 | 0.92 | 0.86 | 0.97 | 0.04 | 1.00 | 2808 | 3474 |
| C250 | 0.96 | 0.96 | 0.96 | 0.96 | 0.94 | 0.94 | 0.86 | 0.97 | 0.04 | 1.00 | 2769 | 4090 |
| C600 | 0.96 | 0.96 | 0.96 | 0.96 | 0.94 | 0.94 | 0.88 | 0.97 | 0.04 | 1.00 | 2732 | 3593 |
| E | 0.96 | 0.96 | 0.96 | 0.96 | 0.94 | self-graded | self-graded | 0.97 | 0.04 | 1.00 | 2782 | 3327 |

Multilingual (6 Urdu / Arabic questions): hit@5 = 1.00 in every config; correctness
0.86 to 0.92 (0.98 for E, self-graded).

Config B per file type (hit@5): PDF 1.00 (9 questions), PPTX 1.00 (4), DOCX 1.00 (3),
XLSX 1.00 (3), HTML 1.00 (2), CSV 1.00, MD 1.00, TXT 0.50 (2; see q20 below).

Cost: about **$0.00015 per question** (gpt-oss-120b tokens plus the query embedding);
the whole config-B run of 36 questions cost about half a cent.

## 4. Results, judge run 2 (Claude Opus 5.5)

_Filled in from `evals/results/summary_opus.md` once the run finishes._

## 5. What the numbers say

**1. Retrieval is not the bottleneck on this corpus, and chunking configs tie.** Every
config finds the gold source for 24 of 25 answerable questions, and the one miss is the
same question everywhere (q20, below). The corpus is small (10 short documents, most
under a few chunks), so how a document is cut barely matters: the right chunk is in
the top 3 almost always. The runner's tie-break picked C600 by a 0.02 correctness
margin, which is within judge noise (see 3). **We keep B in production**: it is tied on
retrieval and refusals, it is the only config that carries section context into every
chunk (which matters on long documents, where these configs would actually differ),
and a 0.02 difference on 25 questions is not evidence. A larger real corpus is the next
step to separate the configs.

**2. Refusals work, and mostly thanks to the model, not the threshold.** All 5
unanswerable questions were refused (correct refusal rate 1.00). The similarity gate
alone caught 3 of them; the other two scored 0.42 and 0.69 (topically close to real
content) and the model correctly replied `NOT_IN_DOCUMENTS`. The sweep shows why 0.30
stays: answerable questions start at 0.39 (excluding q20), so any value from 0.30 to
0.38 catches the same three questions with no false refusals, and 0.30 leaves the most
margin. Raising it to 0.40 would begin refusing real questions.

| Gate threshold | 0.10 | 0.20 | 0.25 | 0.30 | 0.35 |
| --- | --- | --- | --- | --- | --- |
| Unanswerable refused by the gate | 0 % | 20 % | 40 % | 60 % | 60 % |
| Answerable questions let through | 100 % | 100 % | 96 % | 96 % | 96 % |

**3. The one false refusal is a known trade-off (Bonus F).** q20 asks for vendor
payment terms, which sit in `vendor_onboarding.txt` in the same chunk as a planted
prompt-injection paragraph. The upload scan flags the chunk and excludes it, so the
legitimate terms go with it. That is the safe default (an injected chunk never reaches
the model), and the question was kept answerable on purpose to make the cost visible.
The fix, if it matters for a real corpus, is to scan and drop at paragraph level
instead of chunk level.

**4. Answers are grounded and every citation is valid.** Citation validity is 1.00 in
every config: no answer cited a chunk it was not given. Faithfulness is 0.92 to 0.94.
The few low scores (q05, q08, q16, q22) are answers that read as correct against the
reference (for example "210 EUR per month" for the Standard plan); the Qwen judge marks
them down, most often on spreadsheet-row context. This is exactly why the second judge
and the hand labels exist: see section 4 and section 6.

**5. gpt-oss-120b stays the answer model.** Config E (Qwen as the answer model) matches
B on retrieval and refusals; its answer quality can only be judged by Opus (Qwen would
grade itself). gpt-oss-120b is also the production model on Groq, cheaper ($0.15 /
$0.60 per 1M tokens versus $0.80 / $4.00) and not a preview model.

**6. Latency:** p50 about 2.8 s and p95 about 3.5 s for a complete non-streamed answer,
measured from Pakistan against services in US East. Most of it is network round trips
(Neon, Pinecone, Cohere, Groq); the model itself starts writing in about 0.2 s. With
streaming, users see the evidence panel first and then the words as they arrive.

## 6. Judge reliability

Two judges score the same answers, and 20 config-B answers are labelled by hand in
`backend/evals/hand_labels.csv` (faithful and correct, 0 or 1). After labelling,
`python -m evals.run --report-only --judge qwen` (and `opus`) adds each judge's
agreement with the human labels (percent and Cohen's kappa) and the judge-vs-judge
agreement to the reports.

_Pending: hand labels._

## 7. Limits of this evaluation

- The corpus is synthetic and small; it exercises every format and edge case but does
  not separate chunking strategies. Real documents would.
- 25 answerable questions give coarse numbers: one question is 4 percentage points.
- LLM judges disagree with each other and with people on borderline answers; the hand
  labels measure how much to trust each judge.
