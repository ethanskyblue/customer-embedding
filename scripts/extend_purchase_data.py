"""
scripts/extend_purchase_data.py — '구매이력' 시트의 월매출을 2026-11-15까지 이어서 생성하는 1회성 확장 스크립트.

현재 구매이력의 월매출 컬럼은 2026-06까지입니다. 이 스크립트는 2026-07 ~ 2026-11(11월은 1~15일분)
다섯 개 컬럼을 추가하고, 그에 맞춰 아래 컬럼을 다시 계산합니다.

  - 최근_구매시점          : 새로 생성한 매출이 있는 마지막 달 안의 날짜로 갱신 (11월은 11-15 이하)
  - 구매_금액_총합_원      : 최근 12개월 = 2025-12 ~ 2026-11 월매출의 합 (11월은 15일치)
  - 최근3개월_평균매출_원  : 완결된 달만 사용 = 2026-08 ~ 2026-10
  - 이전3개월_평균매출_원  : 2026-05 ~ 2026-07
  - 매출_증감률_pct        : (최근3개월 - 이전3개월) / 이전3개월 * 100
  - 데이터_명세 시트의 해당 설명

11월은 반달치라서 최근3개월/이전3개월 비교에는 넣지 않습니다(넣으면 증감률이 인위적으로 낮아집니다).

생성 규칙 (합성 데이터이며 실제 구매가 아닙니다)
  - 고객별로 직전 달까지의 흐름을 이어 갑니다: 활동 중인 고객은 최근 3개월 평균 수준에서 출발해
    기존 매출 증감률 방향으로 완만하게 변하고 약간의 무작위 변동을 더합니다.
  - 활동 중인 고객은 매달 이탈할 확률이 있고(기존 증감률이 낮을수록 높음), 이미 멈춘 고객은 매달
    소수만 복귀합니다. 한 번 멈춘 고객의 이후 달은 0원입니다(fix_purchase_consistency.py와 같은 원칙).
  - 난수 시드를 고정해서 같은 입력이면 같은 결과가 나옵니다.

이 스크립트는 한 번만 실행합니다. 이미 2026-07 컬럼이 있으면 아무것도 하지 않고 종료합니다.
실행 전 원본을 data/...xlsx.bak 으로 백업합니다(.gitignore 대상).

실행: python scripts/extend_purchase_data.py
"""

import os
import shutil
from datetime import date

import numpy as np
import pandas as pd

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(SCRIPT_DIR)
DATA_DIR = os.path.join(REPO_ROOT, "data")
XLSX_PATH = os.path.join(DATA_DIR, "customer_embedding_training_data_2000_segmented.xlsx")

SEED = 20261115
END_DATE = date(2026, 11, 15)
NEW_MONTHS = ["2026-07", "2026-08", "2026-09", "2026-10", "2026-11"]
PARTIAL_MONTH = "2026-11"
PARTIAL_FRACTION = 15 / 30  # 11월 1~15일


def col(m):
    return f"월매출_{m}_원"


def churn_prob(growth_pct):
    if growth_pct <= -30:
        return 0.20
    if growth_pct < 0:
        return 0.08
    if growth_pct < 20:
        return 0.04
    return 0.02


def round_1000(x):
    return int(round(x / 1000.0)) * 1000


def last_day_of(month_str):
    y, m = map(int, month_str.split("-"))
    if m == 12:
        return 31
    return (date(y + (m // 12), (m % 12) + 1, 1) - date(y, m, 1)).days


def main():
    sheets = pd.read_excel(XLSX_PATH, sheet_name=None)
    df = sheets["구매이력"].copy()

    if col(NEW_MONTHS[0]) in df.columns:
        print(f"{col(NEW_MONTHS[0])} 컬럼이 이미 있어 아무것도 하지 않고 종료합니다.")
        return

    backup_path = XLSX_PATH + ".bak"
    if not os.path.exists(backup_path):
        shutil.copy(XLSX_PATH, backup_path)
        print(f"원본 백업 저장: {backup_path}")

    rng = np.random.default_rng(SEED)
    old_cols = sorted(c for c in df.columns if c.startswith("월매출_"))
    assert old_cols[-1] == col("2026-06"), f"마지막 월매출 컬럼이 2026-06이 아닙니다: {old_cols[-1]}"

    hist = df[old_cols].to_numpy(dtype=float)
    old_growth = df["매출_증감률_pct"].to_numpy(dtype=float)
    old_last = pd.to_datetime(df["최근_구매시점"])
    n = len(df)

    new_vals = np.zeros((n, len(NEW_MONTHS)))
    last_active = np.full(n, -1)  # NEW_MONTHS 기준 인덱스, -1이면 새 달에는 구매 없음

    for i in range(n):
        history = hist[i]
        nonzero = history[history > 0]
        active = history[-1] > 0                     # 6월에 구매가 있으면 활동 중
        forced_july = old_last.iloc[i].strftime("%Y-%m") == "2026-07"  # 7월 1~3일에 이미 구매한 고객
        if forced_july:
            active = True
        level = float(nonzero[-3:].mean()) if len(nonzero) else 0.0
        if level == 0.0:
            level = 0.0
        drift = float(np.clip(old_growth[i] / 100.0 / 3.0, -0.15, 0.10))
        p_churn = churn_prob(old_growth[i])

        for k, month in enumerate(NEW_MONTHS):
            if active:
                if not (k == 0 and forced_july) and rng.random() < p_churn:
                    active = False
                    continue
            else:
                if level > 0 and rng.random() < 0.02:
                    active = True
                    level *= 0.8  # 복귀 직후는 이전 수준보다 낮게 시작
                else:
                    continue
            level = max(level * (1.0 + drift + rng.normal(0, 0.04)), 0.0)
            amount = level * float(rng.lognormal(0, 0.12))
            if month == PARTIAL_MONTH:
                amount *= PARTIAL_FRACTION
            amount = round_1000(amount)
            if amount <= 0:
                amount = 1000
            new_vals[i, k] = amount
            last_active[i] = k

    for k, month in enumerate(NEW_MONTHS):
        df[col(month)] = new_vals[:, k].astype(int)

    # 최근_구매시점 갱신: 새 구간에서 마지막으로 구매한 달의 임의 날짜 (11월은 11-15 이하)
    new_last = []
    for i in range(n):
        old = old_last.iloc[i].date()
        if last_active[i] < 0:
            new_last.append(old.isoformat())
            continue
        month = NEW_MONTHS[last_active[i]]
        y, m = map(int, month.split("-"))
        max_day = END_DATE.day if month == PARTIAL_MONTH else last_day_of(month)
        min_day = old.day if (old.year, old.month) == (y, m) else 1
        day = int(rng.integers(min_day, max_day + 1))
        new_last.append(date(y, m, day).isoformat())
    df["최근_구매시점"] = new_last

    all_cols = sorted(c for c in df.columns if c.startswith("월매출_"))
    last12 = [col(m) for m in ["2025-12", "2026-01", "2026-02", "2026-03", "2026-04", "2026-05", "2026-06"] + NEW_MONTHS]
    recent3 = [col(m) for m in ["2026-08", "2026-09", "2026-10"]]
    prior3 = [col(m) for m in ["2026-05", "2026-06", "2026-07"]]

    df["구매_금액_총합_원"] = df[last12].sum(axis=1).astype(int)
    df["최근3개월_평균매출_원"] = df[recent3].mean(axis=1).round().astype(int)
    df["이전3개월_평균매출_원"] = df[prior3].mean(axis=1).round().astype(int)
    df["매출_증감률_pct"] = (
        (df["최근3개월_평균매출_원"] - df["이전3개월_평균매출_원"])
        / df["이전3개월_평균매출_원"].replace(0, pd.NA) * 100
    ).fillna(0).round(1)

    # 컬럼 순서: 월매출 컬럼들을 기존 위치(구매_금액_총합_원 뒤)에 이어서 배치
    other = [c for c in df.columns if not c.startswith("월매출_")]
    insert_at = other.index("구매_금액_총합_원") + 1
    df = df[other[:insert_at] + all_cols + other[insert_at:]]
    sheets["구매이력"] = df

    spec = sheets["데이터_명세"].copy()
    for idx, row in spec.iterrows():
        name = str(row["칼럼명"])
        if name == "최근_구매시점":
            spec.at[idx, spec.columns[3]] = "가장 최근 구매일 (2026-11-15 이전)"
        elif name == "구매_금액_총합_원":
            spec.at[idx, spec.columns[3]] = "최근 12개월(2025-12~2026-11) 누적 구매 금액. 2026-11은 1~15일분 (월매출 해당 12개 칼럼의 합과 일치)"
        elif name.startswith("월매출_YYYY-MM_원"):
            spec.at[idx, spec.columns[1]] = "월매출_YYYY-MM_원 (17개)"
            spec.at[idx, spec.columns[3]] = (
                "2025-07~2026-11 월별 매출 시계열. 2026-07~2026-11은 추가 생성분이며 2026-11은 1~15일분(반달치). "
                "VIP는 평균 월 +6%, 일반 +1%, 휴면 -5% 성장률(개인 성향에 따라 변동) 추세를 반영"
            )
        elif name == "최근3개월_평균매출_원":
            spec.at[idx, spec.columns[3]] = "2026-08~2026-10 3개월 평균 매출 (완결된 달만 사용)"
        elif name == "이전3개월_평균매출_원":
            spec.at[idx, spec.columns[3]] = "2026-05~2026-07 3개월 평균 매출"
    sheets["데이터_명세"] = spec

    with pd.ExcelWriter(XLSX_PATH, engine="openpyxl") as writer:
        for name, sheet_df in sheets.items():
            sheet_df.to_excel(writer, sheet_name=name, index=False)

    print("\n신규 월별 매출 합계 / 구매 고객 수")
    for m in NEW_MONTHS:
        s = df[col(m)]
        print(f"  {m}: {int(s.sum()):>12,}원, 구매 고객 {int((s > 0).sum()):,}명")
    print(f"최근_구매시점 범위: {df['최근_구매시점'].min()} ~ {df['최근_구매시점'].max()}")
    print(f"매출_증감률_pct 평균 {df['매출_증감률_pct'].mean():.1f}, 중앙값 {df['매출_증감률_pct'].median():.1f}")
    print("xlsx 저장 완료 (구매이력·데이터_명세 시트만 갱신, 나머지 시트는 그대로)")


if __name__ == "__main__":
    main()
