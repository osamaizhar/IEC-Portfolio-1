"""Build the self-contained HTML report (docs/eval-report-<judge>.html) and EVAL.md tables.

Reads the latest saved result per configuration for one judge from evals/results/,
plus, when available, the other judge's latest results (judge-vs-judge agreement)
and evals/hand_labels.csv (judge-vs-human agreement, Cohen's kappa).
"""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any

from jinja2 import Environment

from app.config import MIN_SIMILARITY
from evals import metrics

EVALS_DIR = Path(__file__).parent
RESULTS_DIR = EVALS_DIR / "results"
HAND_LABELS = EVALS_DIR / "hand_labels.csv"
DOCS_DIR = EVALS_DIR.parent.parent / "docs"
CONFIG_ORDER = ["A", "B", "C250", "C600", "E"]
CHUNKING_CONFIGS = ["A", "B", "C250", "C600"]  # E compares answer models, not chunking
# A judge score at or above this counts as "faithful" / "correct" when comparing with
# binary hand labels and with the other judge.
BINARY_CUTOFF = 0.5


def latest_results(judge: str, results_dir: Path = RESULTS_DIR) -> dict[str, dict[str, Any]]:
    """The newest result file per config for one judge (file names start with a timestamp)."""
    latest: dict[str, dict[str, Any]] = {}
    for path in sorted(results_dir.glob(f"*_{judge}.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        latest[data["config"]] = data  # sorted by name = by time, so later wins
    return {c: latest[c] for c in CONFIG_ORDER if c in latest}


def _binary(value: float | None) -> int | None:
    return None if value is None else int(value >= BINARY_CUTOFF)


def _agreement(pairs: list[tuple[int, int]]) -> dict[str, float | int | None]:
    a, b = [p[0] for p in pairs], [p[1] for p in pairs]
    return {
        "n": len(pairs),
        "agreement": metrics.percent_agreement(a, b),
        "kappa": metrics.cohen_kappa(a, b),
    }


def judge_vs_judge(
    mine: dict[str, dict[str, Any]], other: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    """Agreement between two judges on the same (config, question) answers."""
    out: dict[str, Any] = {}
    for metric in ("faithfulness", "answer_correctness"):
        pairs = []
        for config, result in mine.items():
            if config not in other:
                continue
            other_rows = {r["id"]: r for r in other[config]["rows"]}
            for row in result["rows"]:
                twin = other_rows.get(row["id"])
                if not twin or twin["answer"] != row["answer"]:
                    continue  # only compare verdicts on the identical answer
                x = _binary((row.get("scores") or {}).get(metric))
                y = _binary((twin.get("scores") or {}).get(metric))
                if x is not None and y is not None:
                    pairs.append((x, y))
        out[metric] = _agreement(pairs)
    return out


def load_hand_labels(path: Path = HAND_LABELS) -> list[dict[str, str]]:
    """Rows of the hand-label sheet that have at least one label filled in."""
    if not path.exists():
        return []
    with path.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    return [r for r in rows if r.get("faithful", "").strip() or r.get("correct", "").strip()]


def judge_vs_human(
    results: dict[str, dict[str, Any]], labels: list[dict[str, str]]
) -> dict[str, Any]:
    """Agreement and Cohen's kappa between the judge and the hand labels."""
    columns = {"faithfulness": "faithful", "answer_correctness": "correct"}
    out: dict[str, Any] = {}
    for metric, column in columns.items():
        pairs = []
        for label in labels:
            human = label.get(column, "").strip()
            result = results.get(label["config"])
            if human not in {"0", "1"} or result is None:
                continue
            row = next((r for r in result["rows"] if r["id"] == label["question_id"]), None)
            judged = _binary(((row or {}).get("scores") or {}).get(metric))
            if judged is not None:
                pairs.append((judged, int(human)))
        out[metric] = _agreement(pairs)
    return out


def pick_winner(results: dict[str, dict[str, Any]]) -> str | None:
    """Best chunking config: recall@5, then faithfulness, then lower p50 latency."""

    def key(name: str) -> tuple[float, float, float]:
        summary = results[name]["summary"]
        return (
            summary["retrieval"].get("recall@5") or 0.0,
            summary.get("faithfulness") or 0.0,
            -(summary["latency_ms"].get("p50") or 0.0),
        )

    candidates = [c for c in CHUNKING_CONFIGS if c in results]
    return max(candidates, key=key) if candidates else None


def sweep_svg(curve: list[dict[str, float | None]], current: float = MIN_SIMILARITY) -> str:
    """Inline SVG line chart of the threshold sweep (no external libraries)."""
    width, height, pad = 640, 260, 40
    lo, hi = metrics.SWEEP_THRESHOLDS[0], metrics.SWEEP_THRESHOLDS[-1]

    def x(t: float) -> float:
        return pad + (t - lo) / (hi - lo) * (width - 2 * pad)

    def y(v: float) -> float:
        return height - pad - v * (height - 2 * pad)

    series = [
        ("balanced_accuracy", "Balanced accuracy", "var(--accent)"),
        ("correct_refusal_rate", "Unanswerable gated", "var(--warn)"),
        ("answer_rate", "Answerable let through", "var(--ok)"),
    ]
    parts = [
        f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="Threshold sweep" '
        'class="chart">'
    ]
    for v in (0, 0.25, 0.5, 0.75, 1):
        parts.append(
            f'<line x1="{pad}" x2="{width - pad}" y1="{y(v):.1f}" y2="{y(v):.1f}" '
            'class="grid"/>'
            f'<text x="{pad - 8}" y="{y(v) + 4:.1f}" class="tick" text-anchor="end">{v:.2f}</text>'
        )
    for t in metrics.SWEEP_THRESHOLDS[::2]:
        parts.append(
            f'<text x="{x(t):.1f}" y="{height - pad + 18}" class="tick" '
            f'text-anchor="middle">{t:.2f}</text>'
        )
    parts.append(
        f'<line x1="{x(current):.1f}" x2="{x(current):.1f}" y1="{pad - 10}" '
        f'y2="{height - pad}" class="current"/>'
        f'<text x="{x(current) + 4:.1f}" y="{pad - 14}" class="tick">current {current:.2f}</text>'
    )
    for key, label, color in series:
        points = " ".join(
            f"{x(p['threshold'] or 0):.1f},{y(p[key]):.1f}" for p in curve if p[key] is not None
        )
        parts.append(
            f'<polyline points="{points}" fill="none" stroke="{color}" stroke-width="2.5">'
            f"<title>{label}</title></polyline>"
        )
    parts.append("</svg>")
    legend = "".join(
        f'<span class="key"><i style="background:{c}"></i>{label}</span>' for _, label, c in series
    )
    return "".join(parts) + f'<div class="legend">{legend}</div>'


def _fmt(value: Any, digits: int = 2) -> str:
    if value is None:
        return "–"
    if isinstance(value, float):
        return f"{value:.{digits}f}"
    return str(value)


def markdown_tables(judge: str, results: dict[str, dict[str, Any]], extra: dict[str, Any]) -> str:
    """The tables to paste into EVAL.md."""
    lines = [
        f"### Results (judge: {judge})",
        "",
        "| Config | hit@3 | hit@5 | hit@8 | recall@5 | MRR | Faithfulness | Correctness | "
        "Refusal acc. | False refusals | Citation validity | p50 ms | p95 ms |",
        "| --- | " + " | ".join(["---"] * 12) + " |",
    ]
    for name, result in results.items():
        s = result["summary"]
        self_graded = judge == "qwen" and name == "E"
        faith = "self-graded" if self_graded else _fmt(s["faithfulness"])
        correct = "self-graded" if self_graded else _fmt(s["answer_correctness"])
        r = s["retrieval"]
        lines.append(
            f"| {name} | {_fmt(r.get('hit@3'))} | {_fmt(r.get('hit@5'))} | "
            f"{_fmt(r.get('hit@8'))} | {_fmt(r.get('recall@5'))} | {_fmt(r.get('mrr'))} | "
            f"{faith} | {correct} | {_fmt(s['refusal']['refusal_accuracy'])} | "
            f"{_fmt(s['refusal']['false_refusal_rate'])} | {_fmt(s['citation_validity'])} | "
            f"{_fmt(s['latency_ms']['p50'], 0)} | {_fmt(s['latency_ms']['p95'], 0)} |"
        )
    lines += ["", f"Winner (chunking): **{extra['winner'] or '–'}**", ""]
    lines += [
        "| Config | Multilingual hit@5 | Multilingual correctness |",
        "| --- | --- | --- |",
    ]
    for name, result in results.items():
        m = result["summary"]["multilingual"]
        lines.append(
            f"| {name} | {_fmt(m['retrieval'].get('hit@5'))} | {_fmt(m['answer_correctness'])} |"
        )
    for title, block in (("Judge vs human", extra["human"]), ("Judge vs judge", extra["judges"])):
        if not block:
            continue
        lines += ["", f"| {title} | n | Agreement | Cohen's kappa |", "| --- | --- | --- | --- |"]
        for metric, stats in block.items():
            lines.append(
                f"| {metric} | {stats['n']} | {_fmt(stats['agreement'])} | {_fmt(stats['kappa'])} |"
            )
    return "\n".join(lines)


_TEMPLATE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>RAG Evaluation Report</title>
<style>
:root{--bg:#f7f7f5;--card:#fff;--ink:#1d1f23;--muted:#62666d;--line:#e3e3df;
--accent:#2f5bd3;--ok:#1f8a5b;--warn:#c07a12;--bad:#c0392b;}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){--bg:#121316;--card:#1b1d21;
--ink:#e8e8e6;--muted:#9a9ea6;--line:#2c2f35;--accent:#7b9cff;--ok:#4cc38a;--warn:#e3a43b;
--bad:#f07167;}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);
font:15px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:1180px;margin:0 auto;padding:32px 16px 64px}
h1{font-size:28px;margin:0 0 4px}h2{font-size:19px;margin:36px 0 10px}
.sub{color:var(--muted);margin:0 0 20px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px;
overflow-x:auto}
table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}
th,td{text-align:left;padding:7px 10px;border-bottom:1px solid var(--line);vertical-align:top}
th{font-size:12px;text-transform:uppercase;letter-spacing:.04em;color:var(--muted)}
.win{color:var(--ok);font-weight:600}.muted{color:var(--muted)}
.tag{display:inline-block;padding:1px 8px;border-radius:99px;font-size:12px;
border:1px solid var(--line)}
.tag.ok{color:var(--ok)}.tag.bad{color:var(--bad)}.tag.warn{color:var(--warn)}
.chart{width:100%;max-width:640px;height:auto}.grid{stroke:var(--line)}
.tick{fill:var(--muted);font-size:11px}.current{stroke:var(--muted);stroke-dasharray:4 4}
.legend{display:flex;gap:16px;flex-wrap:wrap;font-size:13px;color:var(--muted)}
.key i{display:inline-block;width:12px;height:3px;margin-right:6px;vertical-align:middle}
details{margin:10px 0}summary{cursor:pointer;font-weight:600}
.grid2{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:12px}
dl{margin:0;display:grid;grid-template-columns:max-content 1fr;gap:4px 14px}
dt{color:var(--muted)}dd{margin:0}
</style></head><body><main>
<h1>RAG evaluation report</h1>
<p class="sub">Judge: <b>{{ judge }}</b>{% if settings %} · {{ settings.date }} · commit
{{ settings.git_commit }}{% endif %} · {{ results|length }} configuration(s)</p>

<h2>Run settings</h2>
<div class="card"><dl>
{% for k, v in settings.items() %}<dt>{{ k }}</dt><dd>{{ v if v is not iterable or v is string
else v|join(", ") }}</dd>{% endfor %}
</dl></div>

<h2>Summary</h2>
<div class="card"><table><thead><tr><th>Config</th><th>Description</th><th>hit@3</th>
<th>hit@5</th><th>hit@8</th><th>recall@5</th><th>MRR</th><th>Faithfulness</th>
<th>Correctness</th><th>Refusal acc.</th><th>False refusals</th><th>Citation validity</th>
<th>p50 ms</th><th>p95 ms</th><th>Cost / q</th></tr></thead><tbody>
{% for name, r in results.items() %}{% set s = r.summary %}
<tr><td class="{{ 'win' if name == winner else '' }}">{{ name }}
{%- if name == winner %} ★{% endif %}</td>
<td>{{ r.description }}<br><span class="muted">{{ r.llm_model }}</span></td>
<td>{{ fmt(s.retrieval['hit@3']) }}</td><td>{{ fmt(s.retrieval['hit@5']) }}</td>
<td>{{ fmt(s.retrieval['hit@8']) }}</td><td>{{ fmt(s.retrieval['recall@5']) }}</td>
<td>{{ fmt(s.retrieval.mrr) }}</td>
{% if judge == 'qwen' and name == 'E' %}
<td colspan="2" class="muted">self-graded: use the Opus run</td>
{% else %}<td>{{ fmt(s.faithfulness) }}</td>
<td>{{ fmt(s.answer_correctness) }}</td>{% endif %}
<td>{{ fmt(s.refusal.refusal_accuracy) }}</td><td>{{ fmt(s.refusal.false_refusal_rate) }}</td>
<td>{{ fmt(s.citation_validity) }}</td><td>{{ fmt(s.latency_ms.p50, 0) }}</td>
<td>{{ fmt(s.latency_ms.p95, 0) }}</td>
<td>{{ ('$%.5f' % s.cost_per_question_usd)
   if s.cost_per_question_usd is not none else '–' }}</td></tr>
{% endfor %}</tbody></table>
<p class="muted">English questions only; the multilingual set is below. ★ = best chunking
config by recall@5, then faithfulness, then latency. Faithfulness and correctness are
RAGAS scores (0 to 1) from the {{ judge }} judge on answered, answerable questions.</p></div>

<h2>Retrieval by file type (hit@5)</h2>
<div class="card"><table><thead><tr><th>Config</th>{% for t in file_types %}<th>{{ t }}</th>
{% endfor %}</tr></thead><tbody>{% for name, r in results.items() %}<tr><td>{{ name }}</td>
{% for t in file_types %}
<td>{{ fmt((r.summary.retrieval_by_file_type.get(t) or {}).get('hit@5')) }}</td>
{% endfor %}</tr>{% endfor %}</tbody></table></div>

<h2>Multilingual (Urdu and Arabic, reported separately)</h2>
<div class="card"><table><thead><tr><th>Config</th><th>n</th><th>hit@5</th><th>MRR</th>
<th>False refusals</th><th>Correctness</th></tr></thead><tbody>
{% for name, r in results.items() %}{% set m = r.summary.multilingual %}<tr><td>{{ name }}</td>
<td>{{ fmt(m.retrieval.n, 0) }}</td><td>{{ fmt(m.retrieval['hit@5']) }}</td>
<td>{{ fmt(m.retrieval.mrr) }}</td><td>{{ fmt(m.refusal.false_refusal_rate) }}</td>
<td>{{ fmt(m.answer_correctness) }}</td></tr>{% endfor %}</tbody></table></div>

<h2>Similarity threshold sweep{% if sweep_config %} (config {{ sweep_config }}){% endif %}</h2>
<div class="card">{{ sweep | safe }}<p class="muted">What the relevance gate alone would do
at each threshold: the share of unanswerable questions refused before the LLM, the share
of answerable questions let through, and their mean. The LLM can still refuse questions
that pass the gate.</p></div>

<h2>Judge reliability</h2>
<div class="grid2">
<div class="card"><b>Judge vs hand labels</b>{% if human %}<table><thead><tr><th>Metric</th>
<th>n</th><th>Agreement</th><th>Kappa</th></tr></thead><tbody>{% for m, a in human.items() %}
<tr><td>{{ m }}</td><td>{{ a.n }}</td><td>{{ fmt(a.agreement) }}</td><td>{{ fmt(a.kappa) }}</td>
</tr>{% endfor %}</tbody></table>{% else %}<p class="muted">Fill in evals/hand_labels.csv
(0 or 1 per answer) and rebuild the report.</p>{% endif %}</div>
<div class="card"><b>Judge vs the other judge</b>{% if judges %}<table><thead><tr>
<th>Metric</th><th>n</th><th>Agreement</th><th>Kappa</th></tr></thead><tbody>
{% for m, a in judges.items() %}<tr><td>{{ m }}</td><td>{{ a.n }}</td>
<td>{{ fmt(a.agreement) }}</td><td>{{ fmt(a.kappa) }}</td></tr>{% endfor %}</tbody></table>
{% else %}<p class="muted">Appears once both judge runs exist.</p>{% endif %}</div>
</div>

<h2>Failure classes</h2>
<div class="card"><table><thead><tr><th>Config</th>{% for f in failure_names %}<th>{{ f }}</th>
{% endfor %}</tr></thead><tbody>{% for name, r in results.items() %}<tr><td>{{ name }}</td>
{% for f in failure_names %}<td>{{ r.summary.failure_classes.get(f, 0) }}</td>{% endfor %}</tr>
{% endfor %}</tbody></table><p class="muted">retrieval miss: no correct chunk in the top 8 ·
ranking miss: correct chunk retrieved but not among the 5 sent · generation error: right
chunk sent but refused or judged incorrect · false answer: answered an unanswerable
question.</p></div>

<h2>Per question</h2>
{% for name, r in results.items() %}<details{% if loop.first %} open{% endif %}>
<summary>Config {{ name }}: {{ r.description }}</summary><div class="card"><table><thead>
<tr><th>Id</th><th>Question</th><th>Answer</th><th>Top sim.</th><th>Faith.</th>
<th>Correct.</th><th>Latency</th><th>Outcome</th></tr></thead><tbody>
{% for row in r.rows %}<tr><td>{{ row.id }}</td><td>{{ row.question }}<br>
<span class="muted">{{ row.category }} · {{ row.language }}</span></td>
<td>{% if row.refused %}<span class="tag warn">refused: {{ row.refusal_reason or row.error }}</span>
{% else %}{{ row.answer[:400] }}{% endif %}</td><td>{{ fmt(row.top_similarity) }}</td>
<td>{{ fmt((row.scores or {}).get('faithfulness')) }}</td>
<td>{{ fmt((row.scores or {}).get('answer_correctness')) }}</td>
<td>{{ fmt(row.latency_ms, 0) }}</td>
<td><span class="tag {{ 'ok' if row.failure_class == 'ok' else 'bad' }}">
{{- row.failure_class }}</span></td>
</tr>{% endfor %}</tbody></table></div></details>{% endfor %}
</main></body></html>
"""


def build_report(judge: str, results_dir: Path = RESULTS_DIR, docs_dir: Path = DOCS_DIR) -> str:
    """Write docs/eval-report-<judge>.html; return the Markdown tables for EVAL.md."""
    results = latest_results(judge, results_dir)
    if not results:
        return f"No saved results for judge {judge!r} in {results_dir}."
    other_name = {"qwen": "opus", "opus": "qwen"}.get(judge)
    other = latest_results(other_name, results_dir) if other_name else {}
    extra = {
        "winner": pick_winner(results),
        "human": judge_vs_human(results, load_hand_labels()) if judge != "none" else {},
        "judges": judge_vs_judge(results, other) if other else {},
    }
    if not any(block["n"] for block in extra["human"].values()):
        extra["human"] = {}
    sweep_config = "B" if "B" in results else next(iter(results))
    file_types = sorted(
        {t for r in results.values() for t in r["summary"]["retrieval_by_file_type"]}
    )
    failure_names = sorted({f for r in results.values() for f in r["summary"]["failure_classes"]})
    first = next(iter(results.values()))
    env = Environment(autoescape=True)
    html = env.from_string(_TEMPLATE).render(
        judge=judge,
        settings=first.get("settings", {}),
        results=results,
        winner=extra["winner"],
        human=extra["human"],
        judges=extra["judges"],
        sweep=sweep_svg(results[sweep_config]["summary"]["threshold_sweep"]),
        sweep_config=sweep_config,
        file_types=file_types,
        failure_names=failure_names,
        fmt=_fmt,
    )
    docs_dir.mkdir(parents=True, exist_ok=True)
    (docs_dir / f"eval-report-{judge}.html").write_text(html, encoding="utf-8")
    tables = markdown_tables(judge, results, extra)
    (results_dir / f"summary_{judge}.md").write_text(tables + "\n", encoding="utf-8")
    return tables
