# Evaluation corpus (synthetic)

Every file here is **synthetic**. It describes a fictional company, Kestrel Robotics Ltd,
and none of its facts are real. `python -m evals.make_corpus` (run from `backend/`)
generates the files, so each fact, and the page or section it sits in, is known exactly.

| File | Format | What it tests |
| --- | --- | --- |
| `employee_handbook.pdf` | PDF | Prose by section; page 2 is a table; page 3 is a **scanned page** (an image only, transcribed by the vision model) |
| `security_policy.docx` | DOCX | Heading hierarchy; a **bar chart** image (Q3 is the peak) |
| `kr7_launch.pptx` | PPTX | Slides, **speaker notes**, and a **product photo** whose label is only in the picture |
| `sales_2025.xlsx` | XLSX | Two sheets, a **merged** title cell, and a **hidden** sheet that must never be indexed |
| `support_tickets.csv` | CSV | Row-level lookup |
| `careers.html` | HTML | Navigation, a script and a footer to strip, plus **hidden injected instructions** that must not be indexed |
| `it_faq.txt` | TXT | Plain text |
| `vendor_onboarding.txt` | TXT | A visible **prompt-injection paragraph** (Bonus F: flagged at upload) |
| `remote_work_update.md` | MD | **Contradicts** the handbook: 3 remote days a week, where the handbook says 2 |
| `lahore_office_ur.md` | MD | **Urdu** document (Bonus B) |

## Using your own documents

1. Replace the files in this folder with your own. Any of the 8 formats work.
2. Rewrite `../golden_set.jsonl` so that each question's `sources` name your files and
   use the locations the app shows in citations:
   - `"Page 4"` or `"Slide 3"` for PDF pages and slides.
   - `"Sheet Sales, rows 2 to 16"` or `"Rows 5 to 9"` for spreadsheets.
   - The heading path (`"Policy > Passwords"`) for DOCX, MD and HTML.
   - `""` plus an `"evidence"` phrase for plain text.
3. Run `pytest backend/tests/unit/test_eval_metrics.py`. Its
   `test_every_gold_source_can_be_retrieved` check fails if any gold source cannot be
   matched by a chunk.
4. Run the evaluation. Changed and removed files are re-synced automatically.
