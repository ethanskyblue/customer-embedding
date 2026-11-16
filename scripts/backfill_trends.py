"""
scripts/backfill_trends.py — 실제 월별 스냅샷이 쌓이기 전까지, '구매이력' 시트의
과거 12개월 매출 데이터(월매출_YYYY-MM_원)를 이용해 세그먼트 추이를 근사로 채우는 스크립트.

한계 (반드시 읽어주세요):
  세그먼트는 세션·이벤트·SNS·인구통계 4개 데이터를 합쳐 클러스터링한 결과입니다.
  과거 시점의 세션·이벤트·SNS 로그는 데이터 자체가 없어서, 과거 세그먼트를
  "정확히" 재현하는 건 불가능합니다. 이 스크립트는 매출 증감률만으로
  "그 시점에 어느 세그먼트에 가까웠는지"를 근사할 뿐입니다.

방법:
  1) run_clustering.py가 만든 실제 스냅샷(data/segment_snapshots/*.json, 데이터 확장 이후 것만)에서
     각 고객의 세그먼트를 분류기 학습의 정답으로 삼는다.
  2) 월매출로 6개월 이동 윈도우(최근3개월 평균 vs 이전3개월 평균)를 만들어
     각 고객의 과거 시점별 매출 피처(증감률·최근 매출·구매 여부)를 계산한다 (월매출이 17개월이면
     계산 가능한 구간은 12개월: 2025-12 ~ 2026-11).
  3) 기준 스냅샷의 달에서 "매출 피처 → 실제 세그먼트" 분류기를 학습하고, 과거 각 달에 적용해 근사 배정한다.
  4) data/segment_trends_backfill.json 에 저장 (run_clustering.py가 이 파일을 읽어서
     실제 스냅샷 이전 구간을 채우는 데 사용함)

실행: python scripts/backfill_trends.py
"""

import json
import os

import numpy as np
import pandas as pd

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(SCRIPT_DIR)
DATA_DIR = os.path.join(REPO_ROOT, "data")
XLSX_PATH = os.path.join(DATA_DIR, "customer_embedding_training_data_2000_segmented.xlsx")
SNAPSHOT_DIR = os.path.join(DATA_DIR, "segment_snapshots")
BACKFILL_PATH = os.path.join(DATA_DIR, "segment_trends_backfill.json")


# 이 달 이전에 만들어진 스냅샷은 '2026-07-03까지의 옛 데이터'로 계산된 값이라(세션·구매가 2026-11-15까지
# 확장되기 전) 같은 기준으로 비교할 수 없습니다. 추이에서는 이 달 이전 스냅샷을 쓰지 않고 근사 추이로 대체합니다.
SNAPSHOT_VALID_FROM = "2026-11"


def load_snapshots(snapshot_dir=SNAPSHOT_DIR):
    """(월, {고객ID: 세그먼트}) 목록을 오래된 순으로. 데이터 확장 이전 스냅샷은 제외."""
    files = sorted(f for f in os.listdir(snapshot_dir) if f.endswith(".json"))
    valid = [f for f in files if f[:-5] >= SNAPSHOT_VALID_FROM] or files
    out = []
    for f in valid:
        with open(os.path.join(snapshot_dir, f), encoding="utf-8") as fh:
            out.append((f[:-5], json.load(fh)))
    return out


def _month_features(rev, i):
    """i번째 달 기준으로 계산하는 매출 피처 (그 달까지의 매출만 사용 → 과거 시점에도 같은 방식으로 계산 가능)."""
    r3 = rev.iloc[:, i - 2: i + 1].mean(axis=1)          # 최근 3개월 평균
    p3 = rev.iloc[:, i - 5: i - 2].mean(axis=1)          # 그 이전 3개월 평균
    g = ((r3 - p3) / p3.replace(0, np.nan) * 100).fillna(0).clip(-100, 300)
    return pd.DataFrame({
        "growth_pct": g,
        "log_recent3": np.log1p(r3),
        "log_prior3": np.log1p(p3),
        "bought_this_month": (rev.iloc[:, i] > 0).astype(int),
        "bought_months_of_2": (rev.iloc[:, i - 1: i + 1] > 0).sum(axis=1),
    })


def build_backfill(df, real_map, anchor_month=None):
    """구매이력 DataFrame(고객ID, 월매출_YYYY-MM_원)과 기준 스냅샷으로 근사 추이를 만든다.

    방법: 기준 스냅샷의 달(anchor_month, 없으면 마지막 달)에서 "매출 피처 → 실제 세그먼트" 분류기
    (로지스틱 회귀)를 학습하고, 같은 피처를 과거 각 달 기준으로 계산해 그 달의 세그먼트를 예측한다.
    세그먼트 비율을 고정하던 이전 방식과 달리, 매출 흐름이 바뀌면 세그먼트 규모도 달마다 달라진다.

    반환: (trends, assignments, accuracy)  — assignments는 {월: Series(고객ID -> 세그먼트)}.
    """
    from sklearn.linear_model import LogisticRegression
    from sklearn.model_selection import cross_val_score
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler

    df = df.copy()
    month_cols = sorted(c for c in df.columns if c.startswith("월매출_"))
    months = [c.replace("월매출_", "").replace("_원", "") for c in month_cols]  # "2025-07" 형태
    revenue = df.set_index("고객ID")[month_cols]
    revenue.columns = months

    y = pd.Series(real_map).reindex(revenue.index)
    anchor_idx = months.index(anchor_month) if anchor_month in months else len(months) - 1
    X_anchor = _month_features(revenue, anchor_idx)
    model = make_pipeline(StandardScaler(), LogisticRegression(max_iter=2000))
    accuracy = float(cross_val_score(model, X_anchor, y, cv=5).mean())
    model.fit(X_anchor, y)

    seg_counts = y.value_counts()
    seg_ids = sorted(seg_counts.index,
                     key=lambda sid: -df.set_index("고객ID").loc[y.index[y == sid], "매출_증감률_pct"].mean())

    # 6개월 이동 윈도우로 계산 가능한 구간: index 5 ~ 마지막 달 (월매출이 N개월이면 N-5개월)
    trends = {"months": [], **{sid: [] for sid in seg_ids}, "new_entrants": []}
    assignments = {}
    prev_assignment = None

    for i, month in enumerate(months[5:]):
        idx = 5 + i
        assignment = pd.Series(model.predict(_month_features(revenue, idx)), index=revenue.index)

        trends["months"].append(month)
        for sid in seg_ids:
            trends[sid].append(int((assignment == sid).sum()))
        if prev_assignment is None:
            trends["new_entrants"].append(None)  # 첫 달은 비교할 전월이 없음 (화면에는 '–'로 표시)
        else:
            trends["new_entrants"].append(int((assignment.values != prev_assignment.reindex(assignment.index).values).sum()))
        prev_assignment = assignment
        assignments[month] = assignment

    trends["approximate"] = True
    trends["approximate_note"] = (
        "이 구간은 구매이력(월별 매출)만으로 근사 추정한 값입니다. 실제 세그먼트와 같은 달의 매출 지표"
        f"(증감률·최근 매출·구매 여부)로 학습한 분류기를 과거 달에 적용했고, 실제 세그먼트와의 일치도는 약 {accuracy:.0%}입니다 "
        "(세션·SNS·인구통계는 과거 시점 데이터가 없어 재클러스터링 불가). 실제 배치가 쌓이면 해당 월부터 "
        "정확한 값으로 자동 대체됩니다."
    )
    return trends, assignments, accuracy


def main():
    snaps = load_snapshots()
    if not snaps:
        raise SystemExit("실제 스냅샷이 하나도 없습니다. 먼저 run_clustering.py를 한 번 실행해주세요.")
    ref_month, ref_map = snaps[0]   # 데이터 확장 이후 첫 스냅샷을 기준(비율)으로 고정
    print(f"기준 스냅샷: {ref_month} ({len(ref_map)}명)")

    df = pd.read_excel(XLSX_PATH, sheet_name="구매이력")
    trends, _, acc = build_backfill(df, ref_map, ref_month)
    print(f"분류기 교차검증 일치도: {acc:.1%}")
    with open(BACKFILL_PATH, "w", encoding="utf-8") as f:
        json.dump(trends, f, ensure_ascii=False, indent=2)

    seg_ids = [k for k in trends if k not in ("months", "new_entrants", "approximate", "approximate_note")]
    print(f"근사 추이 {len(trends['months'])}개월치 저장 완료 -> {BACKFILL_PATH}")
    print("월별 세그먼트 규모:")
    for i, m in enumerate(trends["months"]):
        print(" ", m, {sid: trends[sid][i] for sid in seg_ids}, "편입", trends["new_entrants"][i])


if __name__ == "__main__":
    main()
