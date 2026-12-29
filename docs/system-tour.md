# System tour

> **September 2026 snapshot.** Current numbers: [numbers-of-record.md](numbers-of-record.md); current known limitations: [eval-methodology.md](eval-methodology.md#known-limitations-from-the-cold-read-review-2026-10-09).

A guided tour of the financial research agent for someone joining the
project. It walks the system in six stops — what it is for, how it is
deployed on the OCI A10 nodes, the one experiment that carries the biggest
decision, the retrieval defect that reshaped the numbers, how the judge
that produces every rate is calibrated, and how to run and observe all of
it — and closes with the known limitations. The deeper references are
[architecture.md](architecture.md), [eval-methodology.md](eval-methodology.md),
[numbers-of-record.md](numbers-of-record.md), and
[deploy-runbook.md](deploy-runbook.md). The model choice drawn from the
four-arm comparison is in [Model recommendation](model-recommendation.md).

**Numbers policy.** Every number here is copied from
[numbers-of-record.md](numbers-of-record.md) with its judge-version tag
and date; nothing is quoted that is not on record there. Three scope
statements hold throughout: OKE is authored in Terraform (`fmt` +
`validate` pass) and has never been applied; nothing has run on more than
one node; the Haiku synthesis change is an experiment
(`scripts/compare_synthesis.py`) whose switch is held back, so synthesis
ships on Sonnet.

## 1. Purpose

The agent takes a ticker, pulls live stock data, news, and the SEC 10-K,
writes four sections (Financial Health, SEC Filing Highlights, Risk
Factors, Recent Developments), and synthesizes an Executive Summary and
Outlook. It serves someone who needs a first-pass research brief and
needs to know which sentences are backed by a source.

The question the project actually answers is the second half of that:
*can an LLM agent write briefs grounded in real sources, and how would
you know?* The measurement layer is therefore as much the deliverable as
the agent. Every quantitative or forward-looking claim in a brief is
audited by a judge model against the retrieved context and labeled
SUPPORTED, UNSUPPORTED, or INFERENCE; the unsupported-claim rate is a
gate that fails a run visibly.

Headline figures (numbers-of-record, "Current"):

- Grounding: **12/392 = 3.06% unsupported (Wilson 95% CI 1.8–5.3%)**,
  hosted baseline `j4cnp` (2026-09-05/06), judge v2, fixed retrieval, 40
  tickers. That is the judge-flagged rate; the reweighted true-rate estimate 5.7% (CI 3.5–9.9%)
  (section 5). September calibration (2026-09-24): precision 60% (9/15, CI 35.7–80.2%); population-weighted recall 32.5% on the baseline run (CI 16.0–52.4%), with the judge-SUPPORTED stratum from a blind relabel of 123 claims (4 human-UNSUPPORTED). The former headline, "49% pre-fix → 0/84" (judge
  v1, pre-retrieval-fix, 2026-08-24), is a dated record only.
- Cost per brief: **$0.0366** (2026-09-06, post-retrieval-fix; 3-ticker
  mean over AAPL/NVDA/JPM from the committed `scripts/cost_report.py`).
- Pipeline latency: **26.29 s mean (~26 s) per brief** (Phase 0
  re-measure). A repeat request for the same ticker within 24 h is
  served from the exact-key cache.

## 2. The single-node k3s topology on OCI

*Dated: this section describes the September k3s topology. Where the system runs for the November demo — the provided OKE cluster plus node 2's A10 endpoint, with `vm-a10-inst-1` as frozen standby — is in [architecture.md, "Deployed topology (October 2026)"](architecture.md#deployed-topology-october-2026).*

The full designed topology runs on single-node k3s on OCI A10 VMs,
reachable only by ssh. It first ran on a VM.GPU.A10.2 (two A10 24 GB
cards, 2026-09-02/03, since retired) and was rebuilt from the runbook on
2026-09-23 on two VM.GPU.A10.1 nodes (one A10 each): `vm-a10-inst-1`, the
demo target, and `vm-a10-inst-2`, the fallback — each its own single-node
cluster. It is the first environment where the whole topology runs
together. The ECS deployment is a single FastAPI container plus RDS, with
no Celery, Redis, Streamlit, or MCP; it normally runs at 0 tasks, was last
deployed at `c602e99`, and was verified on 2026-09-24.

Six services in namespace `financial-agent`:

| Service | Role |
|---|---|
| FastAPI | sync `POST /research`, async `POST /research/async` |
| Celery worker | request-time async only (`/research/async` → Redis broker → worker) |
| Redis | exact-key cache per ticker (`research:{TICKER}`, 24 h TTL) and the Celery broker/results; deliberately PVC-less on every target |
| Postgres | `research_briefs`; the one PVC, 50 Gi on k3s's `local-path` StorageClass |
| Streamlit | UI; runs the pipeline in-process (no Streamlit→FastAPI hop) |
| MCP server | streamable-HTTP at `/mcp`; ClusterIP on every target |

Beside them:

- **vLLM** (`k8s/vllm/overlays/k3s-gpu`): vLLM v0.10.2 serving the merged
  Qwen2.5-1.5B fine-tune from a hostPath, `nvidia.com/gpu: 1`, pinned to
  one A10 with `CUDA_VISIBLE_DEVICES=0` (on the A10.1 nodes, the only
  one), the same image and serving args the oke-gpu overlay commits to.
  On record: served in plain Docker (2026-09-02) and in-cluster on k3s
  (2026-09-03) on the A10.2, both confirmed from the box, and re-served
  on both A10.1 nodes on 2026-09-23 with no manifest changes. It backs the default-off `USE_LOCAL_MODEL`
  flag through the `LOCAL_MODEL_BACKEND=openai` seam.
- **Argo Workflows** (namespace `argo`): the `grounding-eval`
  WorkflowTemplate (fan-out of one pod per ticker, `parallelism: 2`, an
  aggregate step that is the gate) and the `grounding-eval-nightly`
  CronWorkflow (`30 3 * * *` America/New_York).

Four of the app pods run one image with four commands (Dockerfile.k8s);
the eval pods run the same image. Two boundaries are fixed: Celery is
request-time async only and Argo is eval orchestration only, never
merged; and eval pods set `BYPASS_CACHE=true`, so an eval measures the
pipeline, never the cache.

The manifests are one kustomize base with four overlays — `kind`
(local), `k3s` (this VM), `oke` (Phase 2) and `oke-provided` (the
provided OKE cluster, added 2026-10-02) — and `scripts/render_diff.py`
proves the kind render never drifts when an overlay changes. The k3s
overlay's deltas are environmental only: NodePorts behind ssh tunnels
(mcp stays ClusterIP), an imported local image with `imagePullPolicy:
Never`, Postgres on `local-path`, hostPath weights, and the GPU pin.
The oke overlay and the Terraform for the OKE cluster, both node pools,
OCIR, the bucket, and the Block Volume storage class exist and validate
but have not been applied.

On record for the A10.2: the gated eval DAG ran green there on 2026-09-03
(`grounding-eval-6zwqf`, hosted models, judge v1: 2/66 = 3.03% unsupported,
Wilson 95% CI 0.8–10.4%, a lower bound), and every run in section 3
executed on that VM.

## 3. The 40-ticker A/B: hosted models vs the fine-tuned local model

**Setup.** The fine-tune is Qwen2.5-1.5B-Instruct, QLoRA, trained on
deterministic, Claude-free pairs built from real filings and financial
data. When `USE_LOCAL_MODEL` is on it writes two of the four sections
(Financial Health, Risk Factors); Haiku keeps the other two in both
arms, and Sonnet writes the synthesis in both arms. The question was
whether it could replace Haiku on those two sections without losing
grounding. The gate is the unsupported-claim rate: at most 5%, with a
minimum claim count so a quiet run cannot pass vacuously. Both arms ran
on the VM with the same image, the same post-retrieval-fix index, and
the same judge (v2), over 40 tickers chosen to stress coverage
(`eval/tickers_extended.txt`: large-cap, volatile-earnings, small-cap,
clinical-stage biotech, and five non-US ADRs that ran on stock + news
only, in both arms).

**Result** (numbers-of-record, "40-ticker A/B, hosted vs in-cluster vLLM
fine-tune", 2026-09-05/06, judge v2):

| Arm | Workflow | Unsupported | Wilson 95% CI | Gate (≤ 5%) | Est. cost |
|---|---|---|---|---|---|
| baseline (hosted) | `grounding-eval-extended-j4cnp` | 12/392 = **3.06%** | 1.8–5.3% | PASSED | $2.36 |
| local-model (in-cluster vLLM fine-tune, 2 sections) | `grounding-eval-extended-local-lsnnc` | 30/368 = **8.15%** | 5.8–11.4% | FAILED | $2.44 |

Fisher exact **p = 0.0023**, claim-level. The intervals are disjoint and
the local arm's interval sits entirely above the gate. At the ticker level
(claims cluster within briefs; `eval/finetune_ab_ticker_level.py`) the
paired interval on ticker-averaged rates (8.68% vs 2.32%) is +2.08 to
+10.95 points and the sign test p = 0.078: the decision rests on the gate
failure, not on one p-value.

**Where the failure lives** (numbers-of-record, "Per-section attribution
of the 40-ticker A/B", 2026-09-05/06, judge v2; `eval/section_attribution.py`).
Each judged claim is attributed to the pre-written section it restates
(normalized containment, else word-overlap ≥ 0.6, else unattributed — a
heuristic over paraphrased text, coverage ~78–79%):

| Arm | Fine-tune-owned (FH + RF) | Other sections | Unattributed |
|---|---|---|---|
| baseline | 1/202 = 0.50% (0.1–2.8%) | 3/104 = 2.88% (1.0–8.1%) | 8/86 = 9.30% (4.8–17.3%) |
| local-model | **22/111 = 19.82%** (13.5–28.2%) | 2/180 = 1.11% (0.3–4.0%) | 6/77 = 7.79% (3.6–16.0%) |
| Fisher exact (claim-level) | **p = 4.6e-10** | p = 0.36 | p = 0.79 |
| *Sensitivity: reweighted true-rate estimate, baseline vs local-model* | *3.6% (1.5–7.9%) vs 14.6% (9.5–20.0%)* | *5.0% (2.8–9.2%) vs 4.1% (2.0–8.3%)* | *11.2% (7.3–18.3%) vs 9.0% (6.0–13.8%)* |

The headline is the judge-flagged comparison above (0.50% vs 19.82%,
p = 4.6e-10). The sensitivity row reweights each bucket with
`eval/reweight_calibration.py --by-section`, which assumes one
judge-SUPPORTED miss rate (4/123 in the September calibration (2026-09-24)) shared across
both arms and all sections; the sample cannot say whether misses
differ by arm or section. Under that assumption the baseline's FH + RF
estimate is almost entirely the assumed miss rate applied to its 199
judge-SUPPORTED claims, which is why the gap narrows.

The excess unsupported rate is concentrated entirely in the content the
fine-tune authored; the arms are statistically indistinguishable
everywhere else (p = 0.36 and p = 0.79). The buckets are diagnostic; the
overall A/B is the measured result. The attribution counts carry a
second signal: the baseline's synthesis restates FH/RF content
near-verbatim (202 attributed claims) while the fine-tune's phrasing is
restated less (111) — its sections diverge from their sources.

**Earlier measurements agree in direction** (numbers-of-record, dated
records):

- 10-ticker A/B on the VM, 2026-09-03, judge v1: 3.03% (2/66, CI
  0.8–10.4%) vs 12.31% (8/65, CI 6.4–22.5%), Fisher p = 0.0545 — the
  intervals overlap, so that run could not separate the arms alone.
- Aug 2026, 9-ticker balanced, grounding score (supported share): 86.2%
  hosted (56/65, CI 75.7–92.5%) vs 77.8% local-hybrid (56/72, CI
  66.9–85.8%); judge v1, pre-retrieval-fix, local run with no workflow run
  ID.
- Cost, hosted vs hybrid on the pre-retrieval-fix pipeline: $0.0316 vs
  $0.0321 per brief — the sections saving is within run-to-run variance
  because Sonnet synthesis dominates the bill.

**Decision.** `USE_LOCAL_MODEL` ships off, as a measured negative
result: the model serves, the harness measured it, and it fails the gate
in exactly the text it owns.

**Caveat that travels with the table.** These are judge-flagged v2
rates. September calibration (2026-09-24): precision 60% (9/15, CI 35.7–80.2%); population-weighted recall 32.5% on the baseline run (CI 16.0–52.4%), with the judge-SUPPORTED stratum from a blind relabel of 123 claims (4 human-UNSUPPORTED).
Reweighted true-rate estimates: `j4cnp` 5.7% (CI 3.5–9.9%), `lsnnc`
8.3% (CI 5.5–12.5%). The A/B direction and the per-section attribution
stand because both arms share the judge. Also on record: the
baseline's interval (1.8–5.3%) still includes the 5% gate at N = 392.

## 4. The 2026-09-04 retrieval defect and its effect on earlier numbers

**Mechanism.** On EDGAR filing index pages, inline-XBRL filers link the
primary document through an `/ix?doc=` viewer wrapper. The fetcher's
href regex matched only plain `.htm` links, the exhibit-name filter then
rejected every remaining file, and the fallback selected the first
file left — an Exhibit 4.x (Apple's was its bylaws). Two more layers hid
the problem: undecoded HTML entities broke the "Item 1A" heading anchor,
and a bare `item 1a` anchor also matched forward-looking-statement
cross-references. For weeks the automated eval scored a pipeline whose
"10-K" context was, for most tickers, an exhibit.

**How it was found.** Not by the eval. The human labeling pass for the
judge validation (2026-09-04) read retrieved contexts claim by claim and
found RSU agreements, indentures, and bonus plans where risk factors
should have been. The judge cannot notice this on its own: it judges a
claim against whatever context it is given.

**Fix and verification** (numbers-of-record, "Retrieval defect fix"). The
fetcher now resolves the primary document from the SEC submissions JSON
(`primaryDocument`, scrape kept as fallback, `/ix?doc=` unwrapped),
cleaning decodes entities, and the section anchor requires title
adjacency. `scripts/reindex_filings.py` verifies that top-3 risk-factor
retrieval carries risk prose and no exhibit/TOC boilerplate: **pre-fix
3/40 tickers passed; post-fix 32/40.** The remaining 8 are itemized in
eval-methodology.md: the five ADRs (20-F filers, the deliberate coverage
gap), two tickers whose windows still include a TOC-listing chunk, and
one verifier false positive.

**Effect on earlier numbers.**

- Every grounding number dated before 2026-09-04 measured the pipeline
  against exhibit text for most tickers. They stand as dated records of
  that pipeline, including the former 0/84 (judge v1) number of record,
  retired as current for that reason.
- Post-fix baselines, judge v2, 40 tickers: 3.10% unsupported (12 U of
  387 claims, CI 1.8–5.3%) on `9j2dj` (2026-09-05, 27 min, est. $2.35)
  and 3.06% (12/392) on `j4cnp` after an image rebuild, Fisher p = 1.0 —
  the baseline is stable run to run.
- Cost moved from $0.0316/brief (pre-fix pipeline) to $0.0366/brief
  (2026-09-06), because real Item 1A prose is longer than exhibit text.
  $0.0316 is quoted only as a dated pre-fix record.

## 5. Judge validation and the calibration caveat every rate carries

An LLM judge is a measurement instrument, so it is calibrated against
human labels, and the calibration is stated next to every rate it
produces.

**Judge v1** (numbers-of-record, "Judge validation (v1, 50-claim sample,
2026-09-04)"). 50 claims, author-labeled, not blind: Cohen's kappa
**0.321**; recall on UNSUPPORTED **1/9 = 11.1%** (CI 2.0–43.5%);
precision **1/3 = 33.3%** (CI 6.1–79.2%). The failure mode: INFERENCE
was a catch-all — most human-UNSUPPORTED claims were filed as
INFERENCE, which the gate does not count. Consequence: every judge-v1
rate in this repository (0/84, 3.03%, 12.31%) is a lower bound on what a
human reading would find.

**Judge v2** (numbers-of-record, "Judge v2 September calibration
(2026-09-24)"). Five rules written from v1's failure modes and frozen
before the sample existed; 50 claims drawn from the 40-ticker A/B runs
with zero overlap with the dev set, labeled without seeing the judge's
verdicts but with label suggestions from a Claude chat model (corrected
2026-12-28; it earlier said no model was consulted): kappa **0.580**; precision on UNSUPPORTED **9/15 =
60.0%** (CI 35.7–80.2%); population-weighted recall on UNSUPPORTED
**32.5%** on the baseline run (CI 16.0–52.4%). The sample was
stratified by judge label, so recall is reweighted to the run's
judge-label counts (`eval/reweight_calibration.py`); the unweighted
9/12 = 75.0% first published is superseded. The judge-SUPPORTED
stratum, which decides most of the reweighting, comes from a blind
relabel of 123 claims (4 human-UNSUPPORTED). That relabel also caught
an over-strict first labeling pass on a 150-claim calibration batch
(test-retest kappa 0.242); those labels are discarded and kept on
record (numbers-of-record, dated records). v2 over-flags INFERENCE as
UNSUPPORTED (5 of 6 false positives) but misses more than it over-flags
once weighted. Consequence: every v2 rate is a judge-flagged rate and
the true rate is estimated higher (baseline 5.7%, CI 3.5–9.9%). A/B
directions are unaffected when both arms share the judge.

**Injected-failure check** (numbers-of-record, "Critic recall on injected
failures", 2026-09-04). Orthogonal to human labels: twenty fixtures with
known ground truth (a number swapped in the audited text, supporting
lines dropped, a plausible claim inserted). Recall **20/20 = 100%** (CI
83.9–100%) on both runs; raw precision against the injection tags
20/24 = 83.3%, and **adjudicated precision 24/24 = 100%** (CI
86.2–100%) — every off-needle flag was a genuine unsupported claim,
either a cascade from the injection or pre-existing. A CI job
(`.github/workflows/critic-injection.yml`) re-runs this on manual dispatch
only (the weekly Sunday schedule was removed 2026-09-28), never on push, PR
or a schedule because it spends judge credits, and asserts recall ≥ 0.8; if
it regresses, the bar does
not move — the number gets reported.

**How to read any rate in this repository.** A judge-v1 rate is a lower
bound. A judge-v2 rate is an approximate point estimate whose errors run
both ways. Either way, an A/B direction is trustworthy when both arms
share the judge, and every rate carries its Wilson interval and every
two-arm comparison its Fisher p-value (`eval/stats.py`).

## 6. Running and observing the system

**Locally, on kind** (from the `financial-agent` WSL2 distro, repo root,
filled-in `.env`; details in [deploy-runbook.md](deploy-runbook.md)):

```bash
make cluster-up        # single-node kind (idempotent; restarts a stopped node)
make deploy            # build, kind load, secrets from .env, apply k8s/overlays/kind, wait
make smoke-test        # 13/13 assertions on record: sync brief, Celery async, cache hit + miss, MCP
make argo-install      # Argo controller + server, pinned via argo/install
make argo-deploy       # RBAC, grounding-eval WorkflowTemplate, nightly CronWorkflow
make eval-run          # submit the 10-ticker eval DAG and follow it to the gate verdict
make cost-report       # re-runnable cost/brief harness (needs .env)
```

Endpoints on kind: API http://localhost:30080, Streamlit
http://localhost:30501, MCP http://localhost:30800/mcp. kind has no GPU
and the dev CPU cannot run vLLM (no AVX-512); `USE_LOCAL_MODEL` is
exercised locally through Ollama, the committed fallback backend.

**On an A10 node** (single-VM section of the runbook). A fresh box is
brought to readiness by `scripts/vm_bootstrap.sh` (executed on both A10.1
nodes on 2026-09-23, green after a one-line sudo-check fix, 92f5b45), the
weights are rsynced to `/home/ubuntu/models/qwen-ft`, then:

```bash
make vm-images                       # build the app image and import it into k3s containerd
make vm-up                           # app overlay + secrets, Argo, then vLLM
make vm-eval                         # the eval DAG on the VM (same submit/follow as eval-run)
make vm-local-model ON=true|false    # toggle app-plane routing to vLLM; eval arms are unaffected
```

The VM binds nothing publicly; reach it through an ssh tunnel with
non-30xxx local ports (kind owns 30080/30501/30800 on the laptop):

```bash
ssh -L 31080:localhost:30080 -L 31501:localhost:30501 -L 31880:localhost:30880 ubuntu@<vm-ip>
```

**Observing the topology:**

```bash
kubectl -n financial-agent get pods,svc,pvc     # six services + vllm; mcp ClusterIP; postgres PVC Bound
kubectl -n argo get pods                         # workflow-controller + argo-server
kubectl -n financial-agent get cronworkflow      # grounding-eval-nightly, 30 3 * * * America/New_York; suspended on k3s
kubectl -n financial-agent get workflows         # retained run history
nvidia-smi                                       # vLLM's process on the node's A10
curl -s http://localhost:31880/v1/models         # lists financial-lora (through the tunnel)
```

**Observing a brief and the cache.** A first request for a ticker is a
cold run (~26 s mean on record); a repeat within 24 h returns the same
bytes from the Redis key `research:<TICKER>`. This is an exact-key
cache, not a semantic one.

```bash
curl -s -X POST http://localhost:31080/research -H 'Content-Type: application/json' -d '{"ticker":"<TICKER>"}'
```

**Observing the eval plane.** `make eval-run` (or `make vm-eval`) submits
`argo/eval-run.yaml` and follows it; the aggregate output carries the
gate verdict, the rate with its Wilson interval, and a labeled per-run
cost estimate. The 40-ticker variants are
`argo/eval-run-extended.yaml` and `argo/eval-run-extended-local.yaml`;
one 40-ticker arm took 27 min on record (`9j2dj`, 2026-09-05, est.
$2.35), and the two A/B arms were estimated at $2.36 + $2.44. Every run
spends Anthropic credits in every arm (Haiku sections and the Sonnet
judge); a low balance fails the run loudly rather than skipping tickers.
After any run, capture the per-claim findings while the pods exist
(runbook, "Findings capture"). The nightly gate's first fire (2026-08)
failed at 5.62% (judge v1; no denominator or run ID on record, so no
interval) on one NVDA outlier draft; the re-measure was 0/10, so
the threshold stayed at 5% — a red run is examined, not tuned away.

**Recomputing the recorded numbers from committed artifacts.** All three
run offline in seconds and were re-run on 2026-09-09:

```bash
# 40-ticker A/B rates, intervals, and Fisher p (12/392 vs 30/368)
python -c "from eval.stats import format_rate_ci, fisher_exact; \
print(format_rate_ci(12, 392), format_rate_ci(30, 368), fisher_exact(12, 380, 30, 338))"

# three-bucket section attribution (prints p-values at four decimals; the
# fine-tune-owned bucket shows as p = 0.0000, the record's 4.6e-10)
python eval/section_attribution.py \
  --run eval/runs/j4cnp-claims.jsonl eval/runs/raw/j4cnp-findings \
  --run eval/runs/lsnnc-claims.jsonl eval/runs/raw/lsnnc-findings

# judge v2 held-out agreement: kappa 0.580, precision 60%
python eval/agreement.py --labeled eval/judge_validation/holdout_sample.csv \
                         --key eval/judge_validation/holdout_key.csv

# population-weighted recall (32.5% on j4cnp) and true-rate estimates,
# September calibration (2026-09-24): relabeled judge-SUPPORTED + held-out U and I
python eval/reweight_calibration.py \
  --labeled eval/judge_validation/relabel_S.csv \
  --key eval/judge_validation/relabel_S_key.csv --use ALL \
  --labeled eval/judge_validation/holdout_sample.csv \
  --key eval/judge_validation/holdout_key.csv --use UNSUPPORTED,INFERENCE \
  --run j4cnp eval/runs/j4cnp-claims.jsonl eval/runs/raw/j4cnp-findings \
  --run lsnnc eval/runs/lsnnc-claims.jsonl eval/runs/raw/lsnnc-findings
```

**Tests.** `python -m pytest tests/`: 8821 lines, 692 tests collected:
691 passed + 1 skipped, the credit-gated judge test that runs only under
`CRITIC_INJECTION=1` (as of 2026-10-19).

## Known limitations and next steps

**The fine-tune fails, and why.** Three things, all on record. It is a
1.5B model trained on a small, deterministic, Claude-free pair set, and
it owns the two sections where the failure concentrates: 19.82% vs 0.50%
unsupported on attributed claims (p = 4.6e-10, judge v2, 2026-09-05/06),
while the sections Haiku writes are indistinguishable between arms. The
held-out labeling also showed what the failure looks like in prose: a
scale-conversion error on a market cap and a literal unfilled template
placeholder in a local-arm section — neither invented from nothing, both
wrong. And the direction reproduced across three independent
measurements: grounding 86.2% vs 77.8% (Aug 2026, judge v1, local run, CIs
in section 3), unsupported `6zwqf` 3.03% (2/66, CI 0.8–10.4%) vs `dkghz`
12.31% (8/65, CI 6.4–22.5%) (2026-09-03, judge v1), and `j4cnp` 3.06%
(12/392, CI 1.8–5.3%) vs `lsnnc` 8.15% (30/368, CI 5.8–11.4%)
(2026-09-05/06, judge v2).

The four-arm comparison (2026-09-23; a dated comparison set, not numbers
of record; 40 tickers, judge v2, identical pinned sampling) then asked
whether the training or the model was the cause. Each local model writes
the same two sections (Financial Health, Risk Factors) while Haiku writes
the other two and Sonnet the synthesis in every arm. The fine-tune matched
its own untuned base: `v924f` 6.49% (25/385, CI 4.4–9.4%) vs `4nfsm` 7.75%
(31/400, CI 5.5–10.8%), p = 0.58, so the training did not cause the
failure. Within Qwen2.5, 1.5B → 7B improved with borderline significance:
`cnkp2` 4.58% (18/393, CI 2.9–7.1%), p = 0.076 vs the 1.5B, at 3.7x lower
serving throughput on the same A10. And every open-weight arm trailed the
hosted baseline, `kcf7s` 1.04% (4/383, CI 0.4–2.7%); 7B vs hosted p =
0.0039. The Sep 23 image's second hosted run, `dvvxk` (2026-09-24 rerun, same
settings), gave 1.80% (7/389, CI 0.9–3.7%), p = 0.55 vs `kcf7s`. Details: eval-methodology.md, "Four-arm model comparison".

**Is the current configuration ship-ready?** The hosted path, yes, as it
runs on the A10 nodes: gated, cache bypassed in eval, secrets never in
git, one image for every role, and the test suite above. The fine-tune,
no — it ships default-off as a measured negative result. Two qualifiers
belong in any ship note: the hosted baseline's interval (1.8–5.3% at N =
392) still includes the 5% gate, and the judge that produces the rate
has 60% precision and 32.5% population-weighted recall (CI 16.0–52.4%) on
the class the gate rides on, so the reweighted true rate is estimated
at 5.7% (CI 3.5–9.9%).
And these are single-node clusters: nothing has run on OKE or across
nodes.

**The section-audit gap.** The judge audits the synthesis (Executive
Summary + Outlook), not the four pre-written sections. A fine-tune
section error that the synthesis drops never reaches the gate — the
CRBU market-cap and placeholder errors above were both absent from the
audited text. The measured 8.15% therefore understates the fine-tune's
raw section error rate. Since 2026-10-01 the deterministic numeric check
covers the stock-data figures in every section, the four pre-written ones
included, with every flag adjudicated (eval-methodology.md, ["Numeric
check: adjudicated flags and the W4A16
replication"](eval-methodology.md#numeric-check-adjudicated-flags-and-the-w4a16-replication-2026-10-01-dated)).
Non-numeric claims in the four middle sections remain unaudited.

**Judge reliability.** Nobody knows the judge is right; what is known is
how wrong it is, and that travels with every number. v1 measured kappa
0.321 and 1/9 recall on UNSUPPORTED, so every v1 rate is a lower bound.
v2, validated held-out and blind on a sample it had never seen, measures
kappa 0.580 and 60% precision; population-weighted, its recall is 32.5%
on the baseline (CI 16.0–52.4%), so it misses more than it over-flags.
On injected failures with known ground truth it caught 20/20, every
off-needle flag adjudicated as a real unsupported claim. The limits: one
labeler (the author), 15 labels each in the judge-UNSUPPORTED and
judge-INFERENCE strata so the intervals stay wide, and the v1 labels were not blind. The human
labeling pass is also what found the retrieval defect the judge had been
blind to for weeks — the strongest evidence in the project that the
labels, not the judge, are the ground truth.

**Next steps, in the order the data asks for them.**

1. Widen the judge calibration: more judge-UNSUPPORTED and
   judge-INFERENCE labels (15 each today; `relabel_UI.csv` is built but
   unlabeled), then a second labeler, because single-author labels on
   small strata leave the intervals wide.
2. Close the retrieval coverage gap the reindex verification itemizes:
   five ADRs on 20-F filings, two tickers with TOC chunks in the window.
3. Land the Haiku synthesis change only after a quality re-eval on the
   VM, then re-measure cost with `scripts/cost_report.py` before quoting
   any new figure; until then $0.0366 stands.
4. OKE: apply the authored Terraform and run the same DAG there (Phase 2
   in the runbook). *Partly done since:* the DAG has run on the provided
   OKE cluster since 2026-10-03, and cost per brief on OCI was measured
   2026-10-05 and 2026-10-07 (numbers-of-record, dated run records); the
   Terraform is still never applied, and vLLM serving on OKE: not run.
5. The local model: the four-arm comparison (2026-09-23, dated set)
   points away from more training data — the fine-tune matched its
   untuned base (p = 0.58), so training was not the cause. Model size is
   the lever the data points at, and only weakly: 1.5B → 7B was
   borderline (p = 0.076), and every open-weight arm still trailed hosted
   (7B vs hosted p = 0.0039). Paired inputs: done for the two fine-tune
   precisions. The [pre-registered
   replication](eval-methodology.md#numeric-check-adjudicated-flags-and-the-w4a16-replication-2026-10-01-dated)
   replayed `v924f`'s recorded contexts to BF16 and W4A16 and scored
   them with the numeric check: W4A16 − BF16 = +5.3 pts (paired
   ticker-cluster bootstrap CI −1.1 to +11.6, p = 0.098), the W4A16
   regression does not replicate (numbers-of-record, dated run records).
   The other arms were not replayed. Next: test larger models on
   Financial Health, where every local error in that set sat. The serving
   path is proven; no local model tested so far matches hosted.
6. Fix the two upstream stock-data defects (foreign-filer currency,
   profit margin as a raw fraction), then rerun the hosted eval before
   quoting new rates (`eval/numeric_check/upstream-findings.md`).
   *Done 2026-10-06:* fixed in image `f3043751` and rerun on every arm
   (currency-label findings 22 and 11 before, 0 and 0 after;
   numbers-of-record, "Current").
7. Switch the numeric check from warn to block once the data defects are
   fixed.
8. Evaluate GGUF quantization quality on CPU; only W4A16 went through the
   grounding eval.
9. Benchmark other CPU targets (AMD EPYC, AMX-capable Xeon), and add OCI
   Generative AI as a hosted arm on the same harness. *AMD EPYC done
   2026-10-08* (llama-bench on the OKE E5 node, AMD EPYC 9J14; numbers-of-record,
   "CPU core scaling"); an AMX-capable Xeon and OCI Generative AI have not
   run.
10. Test whether a multi-agent supervisor improves a small open-weight
    model on CPU.
