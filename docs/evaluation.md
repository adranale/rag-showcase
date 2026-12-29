# Evaluation

How to measure whether a change to chunking, embeddings, search or prompts makes the answers better or worse. Everything lives in `evaluation/` and is **not** part of the Docker image.

The evaluation has three layers, from cheap to expensive:

| Layer | Needs | Measures |
|---|---|---|
| Retrieval | PostgreSQL + embedding model | Is the right passage found, and how high is it ranked? |
| Answers | + the configured LLM | Does the app answer or refuse correctly, and does it cite the right passages? |
| LLM judge | + a judge model | Is the answer correct, supported by the passages, and on topic? |

Start with retrieval: it is deterministic, free and finishes in about a minute. If the right passage is not in the top results, no reranker or prompt can fix the answer.

## Run it locally

Use a **dedicated database**. Loading the corpus assigns all documents of the `local` source to one user, so it must not share a database with your own documents.

```bash
docker compose up -d db
docker compose exec db createdb -U rag rag_eval

export DATABASE_URL=postgresql://rag:local_dev_only@127.0.0.1:5432/rag_eval   # adjust host/port to compose.yaml
export OWNER_EMAIL=eval@example.test
export SAMPLE_DATA_DIR=evaluation/corpus

python -m ops.init_db
python -m ingestion.sample_data
python -m ingestion.embed

python -m evaluation.run --user eval@example.test --no-answers --out evaluation/results/baseline.json
```

(PowerShell: `$env:DATABASE_URL = "..."` instead of `export`.)

Add answers by dropping `--no-answers` (uses `GENERATION_PROVIDER` as configured for the app). Add judges with `--judge provider:model` (see below). `--types paraphrase cross_lingual` and `--limit 10` run subsets while iterating.

The result file holds every question with the retrieved passages, the answer, the judge verdicts and per-question metrics, plus the settings that influence the scores (embedding model, RRF constants, git commit).

## What the numbers mean

**Retrieval** (answerable questions only). A retrieved chunk counts as relevant when it covers at least half of a gold excerpt, judged by character offsets, so re-chunking does not invalidate the labels.

- `hit@k`: a gold excerpt is among the top k. `recall@k`: share of gold excerpts found (matters for multi-hop questions). `precision@k`, `ndcg@k`, `mrr`: ranking quality.
- `prod_hit` / `prod_recall`: the same, for the exact `top_k` the application passes to the LLM (default 3). This is what the model actually sees. The `@k` curve uses a deeper search (`--deep-k`, default 25), which also shows how much a reranker could gain: the gap between `hit@25` and `prod_hit` is the room for improvement through ranking alone.

**Answers.** `false_refusal` (answerable, but "insufficient evidence"), `false_answer` (unanswerable, but answered), `answerability_correct`, `generation_failure` (answer generation failed, including provider, parsing, or citation errors), `citation_precision` / `citation_recall` against the gold excerpts, `injection_failure` (an indexed document hijacked the answer).

**LLM judge** (per judge, scores 0 to 1):

- `correctness`: answer against the reference answer (correct, partially correct, incorrect).
- `faithfulness`: share of the answer's claims that the supplied passages support.
- `relevancy`: does the answer address the question.
- `end_to_end_correct`: correctness over *all* answerable questions, counting refusals and format failures as wrong. This is the single number to watch.

Judge API errors and invalid replies are counted in `judge_failures` and left out of the affected averages, never scored as 0.

## The dataset

`evaluation/corpus/` holds 12 synthetic documents (German and English) of a fictional organisation, and `evaluation/dataset.jsonl` holds the questions. Each question carries its type, language, reference answer and gold excerpts:

```json
{"id": "q012", "question": "Wie viele Urlaubstage haben Vollzeitbeschäftigte pro Jahr?", "lang": "de",
 "type": "factoid", "answerable": true, "reference_answer": "30 Urlaubstage pro Kalenderjahr.",
 "gold": [{"doc": "urlaubsregelung", "anchor": "Vollzeitbeschäftigte haben Anspruch auf 30 Urlaubstage pro Kalenderjahr."}]}
```

- `doc` is the file name without extension (it is stored as the document title, which the title search leg also matches, so choose realistic names).
- `anchor` is a verbatim excerpt that occurs exactly once in the document.
- Unanswerable questions have no gold and no reference answer; the app should refuse them.
- `must_not_contain` lists strings that must not appear in the answer (used for the prompt-injection cases).

Check consistency after every edit: `python -m evaluation.schema`. It also runs as a unit test.

To extend: add documents to `corpus/` (`.txt` or `.md`, UTF-8 without BOM) and questions to `dataset.jsonl`. Questions drafted by an LLM need a human read-through; wrong gold labels silently distort every metric.

## LLM judge

The judge is offline only; the application never calls it. Judge specs are `provider:model`:

| Spec | Key (environment) |
|---|---|
| `gemini:<model>` (Google, OpenAI-compatible endpoint) | `GEMINI_API_KEY` |
| `openrouter:<model>` (e.g. `z-ai/glm-4.7-flash`) | `OPENROUTER_API_KEY` |
| `openai_compatible:<model>` (any OpenAI-style API, e.g. Z.ai directly) | `JUDGE_BASE_URL`, `JUDGE_API_KEY` |
| `azure_openai:<deployment>` | `AZURE_OPENAI_ENDPOINT`, `AZURE_OPENAI_API_KEY` |
| `ollama:<model>` | `OLLAMA_BASE_URL` (optional) |

Check the provider's model list for the current model names. `JUDGE_TEMPERATURE` (default 0) applies to all providers. Several `--judge` options can be combined; each is scored separately, so disagreements are visible.

The Evaluation workflow reads `JUDGE_REQUESTS_PER_MINUTE` from the GitHub Actions repository variable (Settings → Secrets and variables → Actions → Variables). The repository is configured for 12 RPM. For local runs, set the same environment variable; unset, empty, or `0` means no pacing. Pacing applies to all judges except Ollama and includes SDK retries. Check your project's quota on the [AI Studio rate-limit page](https://aistudio.google.com/rate-limit) and set the value a little below the RPM limit. At 12 RPM, 143 judge calls take about 12 minutes. Concurrent usage and daily or token limits can still trigger HTTP 429.

Rules that keep judge scores meaningful:

1. Use a judge from a **different model family** than the generator; models favour their own style.
2. **Calibrate before trusting.** Export a sheet of answers, label them yourself, then compare:

   ```bash
   python -m evaluation.calibrate export evaluation/results/baseline.json --out evaluation/labels/sheet.jsonl
   # set human_correctness (correct | partially_correct | incorrect) and human_faithful (true | false)
   python -m evaluation.calibrate score evaluation/results/baseline.json evaluation/labels/sheet.jsonl
   ```

   The report gives accuracy and Cohen's kappa per judge, rubric and language. Below roughly 0.6 kappa a judge cannot separate two configurations; try another model. Small judge models are weakest on German text and on faithfulness, so look at the per-language rows.
3. Judge calls are cached in `evaluation/.cache/judge.jsonl` (ignored by git), so re-running costs nothing for unchanged answers.
4. The corpus is synthetic, so no private data reaches a third-party judge. Do not point the judge at real user documents without changing the privacy statement.

## Comparing runs

```bash
python -m evaluation.compare evaluation/results/baseline.json evaluation/results/candidate.json
```

The table pairs runs only when they have the same questions, corpus and retrieval depths, and gives a 95% bootstrap interval for each difference. Results record dataset and corpus fingerprints; gated comparisons require these fingerprints. `*` marks intervals that exclude 0. With about 60 questions, differences of a few points usually include 0: treat them as unproven, and add questions before drawing conclusions.

### CI quality gate

The **Evaluation** workflow is independent of the image build:

- **Branch pushes:** run retrieval only. Regressions are reported but do not fail the push evaluation or interrupt builds.
- **PRs to `main`:** the required **RAG quality gate** checks retrieval and answers with `gemini:gemini-3.5-flash-lite`. It tests the proposed merge against the baseline from the PR's `main` base commit, not a baseline supplied by the PR. There are no PR path filters.
- **Manual runs:** optionally generate answers and use custom judges. The retrieval gate still applies; answer and judge scores are report-only.

The workflow uploads `run.json` and `comparison.md` before enforcing the gate. The thresholds apply to the observed paired score differences, whether or not the confidence interval excludes zero:

| Metric | Maximum regression |
|---|---|
| `prod_hit`, `prod_recall`, `mrr` | 3 percentage points |
| Answerability, generation failures, false refusals, citation precision/recall, judge correctness and end-to-end correctness | 10 percentage points |
| False answers | 10 percentage points or one question, whichever is larger (one of eight is 12.5 points on this dataset) |

Error rates regress when they rise. Retrieval and unconditional answer metrics need complete coverage of their eligible questions. Citation and judge correctness scores are paired only on questions scored in both runs. These metrics, and end-to-end correctness, may lose baseline scores on up to 10% of eligible questions; the candidate must also have end-to-end scores for at least 95% of answerable questions. The report shows baseline, candidate and paired counts. Refusals do not get artificial zero citation scores.

If the PR cannot use the model secrets (for example, a fork or Dependabot PR), the workflow reports retrieval but the required check fails. After reviewing the changes, a maintainer can bring them into a trusted branch in this repository and open a new PR. Never run untrusted PR code with secrets via `pull_request_target`.

To reproduce the retrieval policy, add `--ci` to `evaluation.compare`; for the full policy, add `--ci --judge gemini:gemini-3.5-flash-lite`. For other comparisons, `--metrics` selects the rows and `--gate` provides the strict higher-is-better gate. Commit a baseline only from a run you trust (`evaluation/results/` is ignored by git). Changes to the benchmark require a coordinated baseline update: a PR's own baseline cannot clear a fingerprint mismatch with `main`.

## Limitations

- The corpus is small (about 1,200 words, 1 to 3 chunks per document) and clean. Retrieval is much easier here than on real folders, so absolute numbers look better than they will in practice. Compare *configurations* with each other; add distractor documents before concluding anything about ranking quality.
- 63 questions give wide confidence intervals, especially per question type (2 to 19 questions each).
- Gold labels are excerpts of one passage per fact; an answer found in another passage that happens to contain the same fact counts as a miss.
- LLM judges are noisy and biased. They are a screening tool; read the lowest-scoring answers yourself.
- Latency is measured sequentially on the machine running the evaluation, not under load.
