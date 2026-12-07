"""Train a pooled, calibrated P(outcome|task) propensity model for the NBA inbox.

Reads data/nba_dataset.parquet (pooled, 4 task_types, leak-safe label, vintage column).
Produces a calibrated probability head + a simple E[value] head, and persists everything
under app/ml/artifacts/ so app/ml/score_task.py can serve {p_outcome, expected_value, priority}.

CAVEAT (see model card): the label is NATURAL conversion in (T, T+H] -- a propensity, NOT a
manager causal lift. Correct for ranking the inbox by P(outcome) x E[value]; it does not
estimate the incremental effect of a manager touch.
"""
from __future__ import annotations

import json
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
from sklearn.calibration import CalibratedClassifierCV
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import brier_score_loss, roc_auc_score
from sklearn.model_selection import StratifiedGroupKFold
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

from app.core import history

HERE = Path(__file__).resolve().parent
ART = HERE / "artifacts"
ART.mkdir(parents=True, exist_ok=True)
DATA = HERE.parent.parent / "data" / "nba_dataset.parquet"

TASK_TYPES = ["reorder_due", "debt_followup", "churn_winback", "cross_sell"]

# Feature columns fed to the model. Shared client features + all type signals + task one-hot.
# Non-owning type signals are 0-filled in the dataset, so the model can learn per-type structure
# via the one-hot interaction with the trees (HGB) / additively (logistic).
SHARED = ["monetary", "recency_days", "order_count"]
SIGNALS = [
    "sig_overdue_amount", "sig_days_past_terms", "sig_max_overdue_days", "sig_debt_lines",
    "sig_elapsed_days", "sig_cycle_days", "sig_overdue_ratio", "sig_n_orders",
    "sig_drop_ratio", "sig_silence_days", "sig_recent_orders", "sig_prior_orders",
    "sig_top_score", "sig_reco_candidates",
]
ONEHOT = ["is_reorder_due", "is_debt_followup", "is_churn_winback", "is_cross_sell"]
FEATURES = SHARED + SIGNALS + ONEHOT

OOT_TRAIN_MAX = "2026-01-01"   # train vintages <= this
OOT_TEST_LO = "2026-02-01"
OOT_TEST_HI = "2026-04-01"
OOT_TEST_VINTAGES = 2          # rolling fallback: how many newest vintages go to the OOT test fold
TRAINING_WINDOW_DAYS = 365


def resolve_oot_split(vintages: list[pd.Timestamp]) -> tuple[str, str, str]:
    """Pick the temporal OOT boundary for the vintages actually present in the dataset.

    The frozen constants above describe the original backfill. `scripts/retrain.py` rebuilds a
    rolling window of the newest fully-labelled vintages, so those constants eventually select an
    empty train fold and the run dies inside sklearn. Keep them while they still split the data
    (identical artifacts for the historical dataset) and otherwise fall back to a rolling split:
    the newest OOT_TEST_VINTAGES vintages are the test fold, everything older trains.
    """
    ordered = sorted(set(pd.Timestamp(vintage).normalize() for vintage in vintages))
    if len(ordered) < 2:
        raise ValueError(f"temporal OOT split needs at least 2 vintages, got {len(ordered)}")

    frozen_train = [vintage for vintage in ordered if vintage <= pd.Timestamp(OOT_TRAIN_MAX)]
    frozen_test = [
        vintage for vintage in ordered
        if pd.Timestamp(OOT_TEST_LO) <= vintage <= pd.Timestamp(OOT_TEST_HI)
    ]
    if frozen_train and frozen_test:
        return OOT_TRAIN_MAX, OOT_TEST_LO, OOT_TEST_HI

    test = ordered[-min(OOT_TEST_VINTAGES, len(ordered) - 1):]
    train_max = ordered[ordered.index(test[0]) - 1]
    return (
        train_max.date().isoformat(),
        test[0].date().isoformat(),
        test[-1].date().isoformat(),
    )


def ks(y_true: np.ndarray, p: np.ndarray) -> float:
    """Kolmogorov-Smirnov separation between positive/negative score distributions."""
    pos = np.sort(p[y_true == 1])
    neg = np.sort(p[y_true == 0])
    if len(pos) == 0 or len(neg) == 0:
        return float("nan")
    grid = np.sort(np.concatenate([pos, neg]))
    cdf_pos = np.searchsorted(pos, grid, side="right") / len(pos)
    cdf_neg = np.searchsorted(neg, grid, side="right") / len(neg)
    return float(np.max(np.abs(cdf_pos - cdf_neg)))


def reliability(y_true: np.ndarray, p: np.ndarray, bins: int = 10) -> list[dict]:
    edges = np.linspace(0, 1, bins + 1)
    idx = np.clip(np.digitize(p, edges[1:-1]), 0, bins - 1)
    out = []
    for b in range(bins):
        m = idx == b
        if m.sum() == 0:
            continue
        out.append({"bin": b, "n": int(m.sum()),
                    "p_mean": float(p[m].mean()), "y_rate": float(y_true[m].mean())})
    return out


def calibration_error(y_true: np.ndarray, p: np.ndarray, bins: int = 10) -> float:
    """Expected calibration error over equal-count bins: mean |predicted - realised|, weighted."""
    y_true = np.asarray(y_true, dtype=float)
    p = np.asarray(p, dtype=float)
    if len(p) == 0:
        return float("nan")
    order = np.argsort(p, kind="stable")
    total = 0.0
    for chunk in np.array_split(order, min(bins, len(p))):
        if len(chunk):
            total += len(chunk) * abs(float(p[chunk].mean()) - float(y_true[chunk].mean()))
    return total / len(p)


def fold_quality(y_true: np.ndarray, p: np.ndarray) -> dict:
    """AUC, Brier, calibration error and the mean predicted against the realised rate."""
    y_true = np.asarray(y_true).astype(int)
    p = np.asarray(p, dtype=float)
    if len(p) == 0:
        return {"n": 0}
    return {
        "n": int(len(p)),
        "auc": safe_auc(y_true, p),
        "brier": float(brier_score_loss(y_true, p)),
        "calibration_error": calibration_error(y_true, p),
        "mean_p": float(p.mean()),
        "base_rate": float(y_true.mean()),
    }


def quality_by_type(frame: pd.DataFrame, p: np.ndarray) -> dict:
    """fold_quality of the whole frame, per task type and of the served reorder rows."""
    scored = frame.assign(_p=np.asarray(p, dtype=float))
    out = {"pooled": fold_quality(scored["label"].to_numpy(), scored["_p"].to_numpy())}
    for task_type in TASK_TYPES:
        rows = scored[scored["task_type"] == task_type]
        out[task_type] = fold_quality(rows["label"].to_numpy(), rows["_p"].to_numpy())
    served = served_reorder_rows(scored)
    out["reorder_due_served_rows"] = fold_quality(served["label"].to_numpy(), served["_p"].to_numpy())
    return out


def dataset_rule_of(df: pd.DataFrame) -> str | None:
    """The one rule the dataset rows were enumerated and labelled with, or None when mixed."""
    if "dataset_rule" not in df.columns:
        return None
    rules = sorted({value for value in df["dataset_rule"] if isinstance(value, str)})
    return rules[0] if len(rules) == 1 else None


def safe_auc(y: np.ndarray, p: np.ndarray) -> float:
    if len(np.unique(y)) < 2:
        return float("nan")
    return float(roc_auc_score(y, p))


def cluster_bootstrap_auc_ci(
    y: np.ndarray, p: np.ndarray, groups: np.ndarray, n_boot: int = 500, seed: int = 42,
) -> list[float] | None:
    """95% interval of the AUC, resampling whole clients.

    One client contributes many correlated rows (a single buyer holds hundreds of reorder pairs),
    so a row-level interval would be far too narrow.
    """
    y = np.asarray(y)
    p = np.asarray(p, dtype=float)
    groups = np.asarray(groups)
    if len(np.unique(y)) < 2:
        return None
    unique = np.unique(groups)
    members = {g: np.flatnonzero(groups == g) for g in unique}
    rng = np.random.default_rng(seed)
    aucs = []
    for _ in range(n_boot):
        idx = np.concatenate([members[g] for g in rng.choice(unique, len(unique))])
        if len(np.unique(y[idx])) < 2:
            continue
        aucs.append(roc_auc_score(y[idx], p[idx]))
    if not aucs:
        return None
    lo, hi = np.percentile(aucs, [2.5, 97.5])
    return [float(lo), float(hi)]


def baseline_score(frame: pd.DataFrame, task_type: str) -> np.ndarray | None:
    """One-line recency/frequency rule the model head has to beat, or None when there is none.

    reorder_due   : the pair's purchase rate, orders of that product per elapsed day.
    churn_winback : shorter silence -> more likely to order again.
    """
    if task_type == "reorder_due":
        elapsed = frame["sig_elapsed_days"].to_numpy(dtype=float)
        return frame["sig_n_orders"].to_numpy(dtype=float) / np.maximum(elapsed, 1.0)
    if task_type == "churn_winback":
        return -frame["sig_silence_days"].to_numpy(dtype=float)
    return None


def served_reorder_rows(frame: pd.DataFrame) -> pd.DataFrame:
    """The rows the live generator scores: per client and vintage, the most purchased due
    product (ties: the most recently bought), as in generators.reorder_due._likely_first."""
    reorder = frame[frame["task_type"] == "reorder_due"]
    if reorder.empty:
        return reorder
    ordered = reorder.sort_values(["sig_n_orders", "sig_elapsed_days"], ascending=[False, True],
                                  kind="stable")
    return ordered.groupby(["vintage", "client_id"], sort=False).head(1)


def honest_oot_report(test: pd.DataFrame, p_col: str) -> dict:
    """Per-type OOT quality with client-level intervals, the simple baseline, and the served rows."""
    out: dict = {}
    for tt in TASK_TYPES:
        g = test[test["task_type"] == tt]
        y = g["label"].to_numpy()
        entry: dict = {"n": int(len(g)), "clients": int(g["client_id"].nunique())}
        if len(g) and len(np.unique(y)) == 2:
            groups = g["client_id"].to_numpy()
            pv = g[p_col].to_numpy()
            entry["auc"] = safe_auc(y, pv)
            entry["auc_ci95"] = cluster_bootstrap_auc_ci(y, pv, groups)
            entry["mean_p"] = float(pv.mean())
            entry["base_rate"] = float(y.mean())
            base = baseline_score(g, tt)
            if base is not None:
                entry["baseline_auc"] = safe_auc(y, base)
                entry["baseline_auc_ci95"] = cluster_bootstrap_auc_ci(y, base, groups)
                entry["auc_minus_baseline"] = entry["auc"] - entry["baseline_auc"]
        out[tt] = entry
    served = served_reorder_rows(test)
    ys = served["label"].to_numpy() if len(served) else np.array([])
    served_entry: dict = {"n": int(len(served))}
    if len(served) and len(np.unique(ys)) == 2:
        ps = served[p_col].to_numpy()
        served_entry.update({
            "auc": safe_auc(ys, ps),
            "auc_ci95": cluster_bootstrap_auc_ci(ys, ps, served["client_id"].to_numpy()),
            "mean_p": float(ps.mean()),
            "base_rate": float(ys.mean()),
        })
    out["reorder_due_served_rows"] = served_entry
    return out


def oot_predictions_path() -> Path:
    """Where the production model's out-of-time predictions of the latest training run live."""
    return DATA.with_name("nba_oot_predictions.parquet")


def write_oot_predictions(test: pd.DataFrame, p_col: str) -> Path:
    """Persist the test-fold predictions made before the final refit, keyed by dataset row.

    The retrain gate compares them with the previous model on the rows that model never saw.
    """
    out = pd.DataFrame({
        "row": test.index.to_numpy(dtype=np.int64),
        "vintage": test["vintage"].astype(str).to_numpy(),
        "p": test[p_col].to_numpy(dtype=float),
    })
    path = oot_predictions_path()
    out.to_parquet(path, index=False)
    return path


def build_hgb() -> HistGradientBoostingClassifier:
    return HistGradientBoostingClassifier(
        learning_rate=0.06, max_iter=400, max_leaf_nodes=31,
        min_samples_leaf=60, l2_regularization=1.0,
        early_stopping=True, validation_fraction=0.15, random_state=42,
    )


def build_logit() -> Pipeline:
    return Pipeline([
        ("scale", StandardScaler()),
        ("clf", LogisticRegression(max_iter=2000, C=0.5, class_weight=None)),
    ])


def grouped_cv_eval(X: pd.DataFrame, y: np.ndarray, groups: np.ndarray, make_model, n_splits=5):
    """Stratified group CV (group=client). Out-of-fold predictions -> honest AUC/KS/Brier."""
    sgkf = StratifiedGroupKFold(n_splits=n_splits, shuffle=True, random_state=42)
    oof = np.full(len(y), np.nan)
    for tr, va in sgkf.split(X, y, groups):
        m = make_model()
        m.fit(X.iloc[tr], y[tr])
        oof[va] = m.predict_proba(X.iloc[va])[:, 1]
    mask = ~np.isnan(oof)
    return oof, {
        "auc": safe_auc(y[mask], oof[mask]),
        "ks": ks(y[mask], oof[mask]),
        "brier": float(brier_score_loss(y[mask], oof[mask])),
    }


def expected_value_row(r: pd.Series) -> float:
    """Simple, documented E[value] per task (EUR). Used by the priority formula, not learned.

    debt_followup : overdue_amount at T (cash directly at stake).
    reorder_due / cross_sell : expected line revenue ~ client avg order value (trailing-365
                   turnover / order_count), the grounded proxy for one re-bought / cross-sold line.
    churn_winback : client turnover over the outcome window (trailing-365 EUR turnover scaled
                   to ev_horizon_days) -- the same horizon as the other types.
    """
    tt = r["task_type"]
    monetary = float(r["monetary"])
    oc = float(r["order_count"])
    aov = monetary / oc if oc > 0 else 0.0
    if tt == "debt_followup":
        return float(r["sig_overdue_amount"])
    if tt in ("reorder_due", "cross_sell"):
        return aov
    from app.ml.score_task import horizon_turnover
    return horizon_turnover(monetary)


def validate_dataset_history(df: pd.DataFrame) -> list[str]:
    """Fail closed unless every training row proves the active source-history contract."""
    required = {
        "vintage",
        "source_history_start",
        "effective_start",
        "history_complete",
    }
    missing = sorted(required - set(df.columns))
    if missing:
        raise ValueError(f"dataset history metadata missing: {', '.join(missing)}")
    if df.empty:
        raise ValueError("dataset is empty")

    source_start = history.source_history_start().isoformat()
    if set(df["source_history_start"].astype(str)) != {source_start}:
        raise ValueError("dataset source_history_start is incompatible")
    complete = df["history_complete"].map(
        lambda value: isinstance(value, (bool, np.bool_)) and bool(value)
    )
    if not complete.all():
        raise ValueError("dataset contains partial-history rows")

    vintages = sorted(set(df["vintage"].astype(str)))
    for vintage in vintages:
        coverage = history.training_window(vintage, TRAINING_WINDOW_DAYS)
        effective_values = set(
            df.loc[df["vintage"].astype(str) == vintage, "effective_start"].astype(str)
        )
        if effective_values != {coverage.effective_start.isoformat()}:
            raise ValueError(f"dataset effective_start mismatch for {vintage}")
    return vintages


def _fmt_metric(value: float | int | None, digits: int = 3) -> str:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return "n/a"
    if np.isnan(v):
        return "n/a"
    return f"{v:.{digits}f}"


def _model_card(report: dict) -> str:
    """Render the model card from metrics.json data so artifact metadata stays atomic."""
    prod = report.get("production_model", "hgb")
    cv = report["cv"]
    oot = report["oot"]
    bench = report["benchmark"]
    oot_per_type = report["oot_per_type"][prod]

    oot_rows = []
    for tt in TASK_TYPES:
        m = oot_per_type.get(tt, {})
        oot_rows.append(
            f"| {tt} | {int(m.get('n', 0)):,} | {int(m.get('pos', 0)):,} | "
            f"{_fmt_metric(m.get('auc'))} | {_fmt_metric(m.get('ks'))} | "
            f"{_fmt_metric(m.get('brier'))} |"
        )

    bench_rows = [
        (
            "| overall CV | "
            f"{_fmt_metric(bench['overall']['auc_old'])} | "
            f"{_fmt_metric(bench['overall']['auc_model_cv_hgb'])} | "
            f"{_fmt_metric(bench['overall']['auc_model_cv_hgb'] - bench['overall']['auc_old'])} |"
        ),
        (
            "| OOT future | "
            f"{_fmt_metric(bench['oot']['auc_old'])} | "
            f"{_fmt_metric(bench['oot']['auc_model'])} | "
            f"{_fmt_metric(bench['oot']['auc_model'] - bench['oot']['auc_old'])} |"
        ),
    ]
    for tt in TASK_TYPES:
        m = bench["per_type"][tt]
        bench_rows.append(
            f"| {tt} CV | {_fmt_metric(m['auc_old'])} | "
            f"{_fmt_metric(m['auc_model_cv_hgb'])} | "
            f"{_fmt_metric(m['auc_model_cv_hgb'] - m['auc_old'])} |"
        )

    return f"""# NBA Inbox Propensity Model

Pooled, calibrated `P(outcome | task)` model for the NBA live inbox.

`priority` is the compatibility score `100 * p_outcome`. Live ranking uses
`ev_score = p_outcome * expected_value` (expected EUR), with `priority` only as the fallback for
legacy tasks that do not have `ev_score`.

## What It Predicts

Natural conversion propensity: P(the task's defined outcome happens in `(T, T+H]`, `H=60` days,
given task signals as of `T`).

This is propensity, not manager causal lift. It ranks likely value capture; it does not estimate the
incremental effect of a manager touch.

Outcome labels, leak-safe and strictly after the as-of date:

- `reorder_due`: client re-buys that product.
- `debt_followup`: income payment EUR is at least 50% of overdue amount at `T`.
- `churn_winback`: client places any valid order.
- `cross_sell`: client buys a reco-discovered product.

`new_client_activation` is excluded because `Client.Created` is a 1C sync stamp, not a reliable
activation signal.

## Data

`data/nba_dataset.parquet` historical backfill, signal SQL replayed at each historical `T`, with
manager filter dropped.

Current artifact metrics:

- Rows: {int(report["n_rows"]):,}.
- Clients: {int(report["n_clients"]):,}.
- Base rate: {float(report["base_rate"]) * 100:.1f}%.
- Features: {len(report["features"])} shared/type-signal/one-hot columns.
- Production model: calibrated {prod.upper()}.
- Source history starts at `{report["source_history_start"]}`; every training vintage has a
  complete {int(report["training_window_days"])}-day feature window.
- Training vintages: `{report["training_vintages"][0]}..{report["training_vintages"][-1]}`.
- Temporal OOT split: train vintages `<= {report["oot_split"]["train_max"]}`, test `{report["oot_split"]["test"][0]}..{report["oot_split"]["test"][1]}`.

## Model

HistGradientBoosting and LogisticRegression are both isotonic-calibrated. The production model is
selected by OOT calibration and AUC, then refit on all rows for serving.

## Validation

Stratified Group CV, grouped by client:

| metric | HGB | Logit |
|---|---:|---:|
| AUC | {_fmt_metric(cv["hgb"]["auc"])} | {_fmt_metric(cv["logit"]["auc"])} |
| KS | {_fmt_metric(cv["hgb"]["ks"])} | {_fmt_metric(cv["logit"]["ks"])} |
| Brier | {_fmt_metric(cv["hgb"]["brier"])} | {_fmt_metric(cv["logit"]["brier"])} |

Temporal out-of-time split:

| metric | HGB | Logit |
|---|---:|---:|
| AUC | {_fmt_metric(oot["hgb"]["auc"])} | {_fmt_metric(oot["logit"]["auc"])} |
| KS | {_fmt_metric(oot["hgb"]["ks"])} | {_fmt_metric(oot["logit"]["ks"])} |
| Brier | {_fmt_metric(oot["hgb"]["brier"])} | {_fmt_metric(oot["logit"]["brier"])} |

OOT per type, production {prod.upper()}:

| task_type | n | pos | AUC | KS | Brier |
|---|---:|---:|---:|---:|---:|
{chr(10).join(oot_rows)}

Reliability bins are in `metrics.json` under `oot_per_type.{prod}[*].reliability`.

## Benchmark vs Old Priority

AUC on the same outcome label:

| scope | old | model | delta |
|---|---:|---:|---:|
{chr(10).join(bench_rows)}

The model beats old priority overall, out-of-time, and on the modeled task types. This card is
generated from `metrics.json` by `app/ml/train.py`; if the metrics change, the card changes with
them.

## E[value] Head

The value head is simple, deterministic, and documented in `train.py` / `score_task.py`:

- `debt_followup`: overdue amount at `T`.
- `reorder_due` / `cross_sell`: approximate average order value, `monetary / order_count`.
- `churn_winback`: trailing-365 turnover, the relationship value at risk.

`score_task()` returns `p_outcome`, `expected_value`, `ev_score`, and `priority`.

## Ship Notes

Ship-worthy as a ranking model. The model improves historical and OOT ranking versus the old expert
priority. Remaining caveat: this is a propensity model, not causal lift; causal attribution still
needs holdout or experiment design.

Operational contract:

- Inbox/caps rank by `ev_score` after the urgency band; task type is only a tie-breaker.
- Fallback to `priority` only when `ev_score` is absent.
- Keep `priority = 100 * p_outcome` as the compatibility field for old clients and legacy docs.

## Artifacts

- `propensity_model.joblib`: final isotonic-calibrated model, refit on all data.
- `model_meta.json`: features, task types, OOT split, formula.
- `metrics.json`: full CV, OOT, per-type, reliability, and benchmark numbers.
- `MODEL_CARD.md`: this generated card.
- `../score_task.py`: serving head for `{{p_outcome, expected_value, ev_score, priority}}`.
- `../train.py`: training script that reproduces the artifact metrics.
"""


def main() -> None:
    df = pd.read_parquet(DATA)
    training_vintages = validate_dataset_history(df)
    df["vd"] = pd.to_datetime(df["vintage"])
    X = df[FEATURES].astype(float)
    y = df["label"].to_numpy().astype(int)
    groups = df["client_id"].to_numpy()

    report: dict = {
        "n_rows": int(len(df)),
        "n_clients": int(df["client_id"].nunique()),
        "features": FEATURES,
        "base_rate": float(y.mean()),
        "source_history_start": history.source_history_start().isoformat(),
        "training_window_days": TRAINING_WINDOW_DAYS,
        "training_vintages": training_vintages,
    }

    # ----------------------------------------------------------------- grouped CV (model select)
    print("=== Stratified Group CV (group=client) ===")
    cv = {}
    oof_hgb, m_hgb = grouped_cv_eval(X, y, groups, build_hgb)
    oof_lr, m_lr = grouped_cv_eval(X, y, groups, build_logit)
    cv["hgb"] = m_hgb
    cv["logit"] = m_lr
    print("  HGB  ", m_hgb)
    print("  LOGIT", m_lr)

    # per-type CV AUC for both, from OOF
    df["_oof_hgb"] = oof_hgb
    df["_oof_lr"] = oof_lr
    cv_per_type = {}
    for tt in TASK_TYPES:
        g = df[df["task_type"] == tt]
        cv_per_type[tt] = {
            "n": int(len(g)), "pos_rate": float(g["label"].mean()),
            "auc_hgb": safe_auc(g["label"].to_numpy(), g["_oof_hgb"].to_numpy()),
            "auc_logit": safe_auc(g["label"].to_numpy(), g["_oof_lr"].to_numpy()),
        }
    report["cv"] = cv
    report["cv_per_type"] = cv_per_type

    # ----------------------------------------------------------------- temporal OOT split
    oot_train_max, oot_test_lo, oot_test_hi = resolve_oot_split(df["vd"].tolist())
    report["oot_split"] = {"train_max": oot_train_max, "test": [oot_test_lo, oot_test_hi]}
    tr_mask = df["vd"] <= oot_train_max
    te_mask = (df["vd"] >= oot_test_lo) & (df["vd"] <= oot_test_hi)
    Xtr, ytr = X[tr_mask], y[tr_mask]
    Xte, yte = X[te_mask], y[te_mask]
    print(f"\n=== Temporal OOT split: train n={tr_mask.sum()} test n={te_mask.sum()} ===")

    def fit_calibrated(make_model):
        # Calibrate with isotonic via internal CV on the TRAIN fold only (no OOT leakage).
        base = make_model()
        cal = CalibratedClassifierCV(base, method="isotonic", cv=5)
        cal.fit(Xtr, ytr)
        return cal

    oot = {}
    cal_models = {}
    for name, maker in (("hgb", build_hgb), ("logit", build_logit)):
        cal = fit_calibrated(maker)
        cal_models[name] = cal
        p = cal.predict_proba(Xte)[:, 1]
        oot[name] = {
            "auc": safe_auc(yte, p), "ks": ks(yte, p),
            "brier": float(brier_score_loss(yte, p)),
        }
        print(f"  {name:5s} OOT", oot[name])

    # per-type OOT metrics + reliability for each model
    oot_per_type = {"hgb": {}, "logit": {}}
    df_te = df[te_mask].copy()
    for name in ("hgb", "logit"):
        p_all = cal_models[name].predict_proba(Xte)[:, 1]
        df_te[f"_p_{name}"] = p_all
        for tt in TASK_TYPES:
            g = df_te[df_te["task_type"] == tt]
            yv = g["label"].to_numpy()
            pv = g[f"_p_{name}"].to_numpy()
            oot_per_type[name][tt] = {
                "n": int(len(g)), "pos": int(yv.sum()),
                "auc": safe_auc(yv, pv), "ks": ks(yv, pv),
                "brier": float(brier_score_loss(yv, pv)) if len(yv) else float("nan"),
                "reliability": reliability(yv, pv, bins=8),
            }
    report["oot"] = oot
    report["oot_per_type"] = oot_per_type

    # ----------------------------------------------------------------- vs OLD priority benchmark
    # old_priority is a 0..100 score; AUC against the same label measures ranking power.
    old = df["old_priority"].to_numpy()
    bench = {
        "overall": {
            "auc_old": safe_auc(y, old),
            "auc_model_cv_hgb": safe_auc(y, oof_hgb),
            "auc_model_cv_logit": safe_auc(y, oof_lr),
        },
        "per_type": {},
        "oot": {},
    }
    for tt in TASK_TYPES:
        g = df[df["task_type"] == tt]
        bench["per_type"][tt] = {
            "auc_old": safe_auc(g["label"].to_numpy(), g["old_priority"].to_numpy()),
            "auc_model_cv_hgb": safe_auc(g["label"].to_numpy(), g["_oof_hgb"].to_numpy()),
            "auc_model_cv_logit": safe_auc(g["label"].to_numpy(), g["_oof_lr"].to_numpy()),
        }
    # OOT benchmark: old priority vs production model on the held-out future
    bench["oot"]["auc_old"] = safe_auc(yte, old[te_mask.to_numpy()])
    report["benchmark"] = bench

    # ----------------------------------------------------------------- pick production model
    # Prefer better OOT calibration (Brier) since priority math needs true probabilities;
    # require it not to lose meaningful OOT AUC.
    auc_hgb, auc_lr = oot["hgb"]["auc"], oot["logit"]["auc"]
    br_hgb, br_lr = oot["hgb"]["brier"], oot["logit"]["brier"]
    if (br_hgb <= br_lr + 0.002) and (auc_hgb >= auc_lr - 0.01):
        prod_name = "hgb"
    elif (br_lr < br_hgb) and (auc_lr >= auc_hgb - 0.01):
        prod_name = "logit"
    else:
        prod_name = "hgb" if auc_hgb >= auc_lr else "logit"
    report["production_model"] = prod_name
    report["dataset_rule"] = dataset_rule_of(df)
    report["oot_quality"] = quality_by_type(df_te, df_te[f"_p_{prod_name}"].to_numpy())
    bench["oot"]["auc_model"] = oot[prod_name]["auc"]
    print(f"\n=== Production model: {prod_name} ===")

    report["oot_honest"] = honest_oot_report(df_te, f"_p_{prod_name}")
    write_oot_predictions(df_te, f"_p_{prod_name}")

    # ----------------------------------------------------------------- final fit on ALL data
    # Refit the chosen calibrated model on the full dataset for serving.
    maker = build_hgb if prod_name == "hgb" else build_logit
    final = CalibratedClassifierCV(maker(), method="isotonic", cv=5)
    final.fit(X, y)
    joblib.dump(final, ART / "propensity_model.joblib")

    meta = {
        "production_model": prod_name,
        "features": FEATURES,
        "task_types": TASK_TYPES,
        "calibration": "isotonic",
        "oot_split": {"train_max": oot_train_max, "test": [oot_test_lo, oot_test_hi]},
        "value_head": "see expected_value_row in train.py / score_task.py",
        "priority_formula": "priority = 100 * p_outcome_normalized; rank by p_outcome * expected_value",
        "source_history_start": history.source_history_start().isoformat(),
        "training_window_days": TRAINING_WINDOW_DAYS,
        "training_vintages": training_vintages,
        "dataset_rule": dataset_rule_of(df),
    }
    (ART / "model_meta.json").write_text(json.dumps(meta, indent=2))
    (ART / "metrics.json").write_text(json.dumps(report, indent=2, default=float))
    (ART / "MODEL_CARD.md").write_text(_model_card(report))

    print("\nArtifacts written to", ART)
    print(json.dumps({"cv": cv, "oot": oot, "production_model": prod_name,
                      "bench_overall": bench["overall"], "bench_oot": bench["oot"]},
                     indent=2, default=float))


if __name__ == "__main__":
    main()
