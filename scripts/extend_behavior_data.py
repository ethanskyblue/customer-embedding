"""
scripts/extend_behavior_data.py — 세션·이벤트·SNS 데이터를 구매 데이터와 같은 2026-11-15까지 확장.

배경
  extend_purchase_data.py로 '구매이력'은 2026-11-15까지 늘렸지만, 세션_마스터/이벤트_로그는
  2026-06-04 ~ 2026-07-03(30일)까지만 있었습니다. 이 스크립트는 그 뒤(2026-07-03 이후 ~ 2026-11-15)를
  기존 데이터의 분포를 그대로 따라 생성해 **덧붙입니다**(기존 행은 수정하지 않음).

생성 규칙 (모두 SEED 고정 → 재현 가능)
  세션_마스터 / 이벤트_로그
    - 구매한 달(월매출>0, 또는 최근_구매시점이 그 달)에는 구매 전환 세션을 1개 이상 만들고,
      최근_구매시점이 그 달이면 그 날짜에 전환 세션을 둡니다. (구매이력 ↔ 세션 일관성)
    - 구매하지 않은 달에는 탐색 세션만, 활동량을 줄여서(0.6배) 생성합니다.
    - 고객별 탐색 세션 수는 기존 6월 세션 수를 바탕으로 포아송 분포에서 뽑습니다.
    - 이벤트 순서는 기존 로그의 실제 시퀀스(홈_피드_클릭>…>구매완료 등)를 그대로 템플릿으로 재사용합니다.
    - 카테고리 선호는 고객별 기존 이벤트 분포(80%) + 전체 분포(20%), 디바이스는 고객별 기존 값을 유지합니다.
    - 체류시간·스크롤 깊이는 이벤트 유형별 기존 평균/표준편차, 이벤트 간격은 기존과 같이 15~179초 균등.
    - 세션_종료시각 = 마지막 이벤트 시각 (기존 데이터와 동일 규칙).
  상품_동시조회_TOP쌍 / 카테고리_동시조회_매트릭스
    - 기존 시트를 재현하는 규칙(같은 세션에 함께 나온 상품/카테고리 쌍 횟수)으로 전체 세션에서 다시 집계합니다.
  SNS광고반응
    - 날짜 칼럼이 없는 고객별 집계라서, "가장 최근 30일(2026-10-17~11-15) 기준 값"으로 다시 뽑습니다.
      기존 값을 평균으로 하는 포아송 분포이고, 최근 3개월(2026-08~10) 구매가 없는 고객은 0.7배입니다.
      채널·시간대·광고카피 등 범주형 값은 고객 고유 성향이라 그대로 둡니다.
  데이터_명세 : 세션_시작시각 설명을 새 기간으로 갱신.

실행
    python scripts/extend_behavior_data.py

실행 전 원본을 data/...xlsx.pre_behavior.bak 으로 백업합니다(.gitignore 대상).
이미 확장된 데이터(2026-07-03 이후 세션 존재)에서는 아무것도 하지 않고 종료합니다.
"""

import itertools
import os
import shutil
from collections import Counter
from datetime import datetime, timedelta

import numpy as np
import pandas as pd

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(SCRIPT_DIR)
XLSX_PATH = os.path.join(REPO_ROOT, "data", "customer_embedding_training_data_2000_segmented.xlsx")

SEED = 20261115
OLD_END = datetime(2026, 7, 4)              # 기존 세션은 이 시각 이전
END = datetime(2026, 11, 16)                # 2026-11-15 23:59:59까지 (배타적 상한)
INACTIVE_FACTOR = 0.6                       # 구매 없는 달의 탐색 세션 활동량
SNS_INACTIVE_FACTOR = 0.7
SNS_COUNT_COLS = ["댓글_작성수", "저장_코멘트_수", "룩북_이미지_조회수", "숏폼_광고_시청수", "인플루언서_콘텐츠_반응수",
                  "좋아요_수", "저장_수", "공유_수", "클릭_수", "3초이상_체류_횟수", "즉시이탈_횟수"]

# 이벤트 유형별로 값이 존재하는 필드 (기존 데이터에서 확인한 규칙)
HAS_CATEGORY = {"카테고리_이동", "상품_상세조회", "찜하기", "장바구니_담기", "구매완료"}
HAS_PRODUCT = {"상품_상세조회", "찜하기", "장바구니_담기", "구매완료"}
HAS_SCROLL = {"카테고리_이동", "상품_상세조회", "찜하기", "장바구니_담기", "구매완료"}


def month_ranges():
    """(월 문자열, 시작, 끝(배타)) — 7월은 07-04부터, 11월은 15일까지."""
    out = []
    for m in ["2026-07", "2026-08", "2026-09", "2026-10", "2026-11"]:
        y, mo = map(int, m.split("-"))
        start = datetime(y, mo, 1)
        end = datetime(y + (mo == 12), mo % 12 + 1, 1)
        start = max(start, OLD_END)
        end = min(end, END)
        out.append((m, start, end))
    return out


def rand_time(rng, start, end, hours_p, hours):
    """[start,end) 안의 날짜를 균등하게 고르고, 시각은 기존 시간대 분포에서 뽑는다."""
    days = (end - start).days
    d = start + timedelta(days=int(rng.integers(0, max(days, 1))))
    h = int(rng.choice(hours, p=hours_p))
    return d.replace(hour=h, minute=int(rng.integers(0, 60)), second=0)


def main():
    sheets = pd.read_excel(XLSX_PATH, sheet_name=None)
    ses, ev = sheets["세션_마스터"], sheets["이벤트_로그"]
    pur, sns, pm = sheets["구매이력"], sheets["SNS광고반응"], sheets["상품_마스터"]

    ses["_t"] = pd.to_datetime(ses["세션_시작시각"])
    if ses["_t"].max() >= OLD_END:
        print("이미 2026-07-03 이후 세션이 있는 데이터입니다. 중복 확장을 막기 위해 종료합니다.")
        return
    if "월매출_2026-11_원" not in pur.columns:
        raise SystemExit("먼저 scripts/extend_purchase_data.py 로 구매이력을 2026-11-15까지 확장하세요.")

    backup = XLSX_PATH + ".pre_behavior.bak"
    if not os.path.exists(backup):
        shutil.copy(XLSX_PATH, backup)
        print("백업:", os.path.basename(backup))

    rng = np.random.default_rng(SEED)
    cust = pur["고객ID"].tolist()
    ev["_t"] = pd.to_datetime(ev["이벤트_시각"])

    # ---------- 기존 분포 학습 ----------
    hours = np.arange(24)
    hp = ses["_t"].dt.hour.value_counts().reindex(hours, fill_value=0).values.astype(float)
    hp = hp / hp.sum()

    cats = sorted(pm["카테고리"].unique())
    cat_products = {c: pm.loc[pm["카테고리"] == c, "상품ID"].tolist() for c in cats}
    glob_cat = ev["카테고리"].dropna().value_counts().reindex(cats, fill_value=0).values.astype(float)
    glob_cat /= glob_cat.sum()
    cust_cat = {}
    for cid, grp in ev.dropna(subset=["카테고리"]).groupby("고객ID"):
        v = grp["카테고리"].value_counts().reindex(cats, fill_value=0).values.astype(float)
        cust_cat[cid] = 0.8 * v / v.sum() + 0.2 * glob_cat
    cust_prods = {cid: g["상품ID"].tolist() for cid, g in ev.dropna(subset=["상품ID"]).groupby("고객ID")}

    device = ses.groupby("고객ID")["디바이스_유형"].agg(lambda s: s.mode().iat[0]).to_dict()
    dev_glob = ses["디바이스_유형"].value_counts(normalize=True)

    # 시퀀스 템플릿 (전환 / 비전환)
    seqs = ev.sort_values(["세션ID", "이벤트_순번"]).groupby("세션ID")["이벤트_유형"].apply(tuple)
    conv_ids = set(ses.loc[ses["구매_전환_여부"], "세션ID"])
    def tmpl(mask_ids, keep):
        c = seqs[[i for i in seqs.index if (i in conv_ids) == keep]].value_counts()
        return list(c.index), (c / c.sum()).values
    conv_t, conv_p = tmpl(conv_ids, True)
    non_t, non_p = tmpl(conv_ids, False)

    stat = ev.groupby("이벤트_유형")["체류_시간_초"].agg(["mean", "std", "min", "max"])
    sstat = ev.groupby("이벤트_유형")["스크롤_깊이_pct"].agg(["mean", "std"])

    june_n = ses.groupby("고객ID").size().reindex(cust).fillna(0)
    june_conv = ses[ses["구매_전환_여부"]].groupby("고객ID").size().reindex(cust).fillna(0)
    base_non = (june_n - june_conv).values
    mean_non = base_non.mean()
    lam_non = 0.6 * base_non + 0.4 * mean_non

    # ---------- 세션 생성 ----------
    new_sessions, new_events = [], []
    month_cols = {m: f"월매출_{m}_원" for m, _, _ in month_ranges()}
    last_buy = pd.to_datetime(pur["최근_구매시점"])

    def build(cid, start, converting):
        pref = cust_cat.get(cid, glob_cat)
        tpl = conv_t[rng.choice(len(conv_t), p=conv_p)] if converting else non_t[rng.choice(len(non_t), p=non_p)]
        t = start + timedelta(seconds=int(rng.integers(15, 180)))
        cur_cat, last_prod, rows = None, None, []
        prev = None
        for i, et in enumerate(tpl, 1):
            cat = prod = term = None
            if et == "카테고리_이동":
                cur_cat = rng.choice(cats, p=pref); cat = cur_cat
            elif et == "검색":
                cur_cat = rng.choice(cats, p=pref); term = cur_cat
            elif et == "상품_상세조회":
                if cur_cat is None:
                    cur_cat = rng.choice(cats, p=pref)
                cat = cur_cat
                own = [p for p in cust_prods.get(cid, []) if p in cat_products[cat]]
                prod = rng.choice(own) if own and rng.random() < 0.5 else rng.choice(cat_products[cat])
                last_prod = prod
            elif et in ("찜하기", "장바구니_담기", "구매완료"):
                if cur_cat is None:
                    cur_cat = rng.choice(cats, p=pref)
                cat = cur_cat
                prod = last_prod if last_prod else rng.choice(cat_products[cat])
                last_prod = prod
            mu, sd, lo, hi = stat.loc[et, ["mean", "std", "min", "max"]]
            dwell = round(float(np.clip(rng.normal(mu, sd), lo, hi)), 1)
            scroll = None
            if et in HAS_SCROLL:
                m_, s_ = sstat.loc[et, ["mean", "std"]]
                scroll = round(float(np.clip(rng.normal(m_, s_), 0, 100)), 1)
            if i > 1:
                t = t + timedelta(seconds=int(rng.integers(15, 180)))
            rows.append({"고객ID": cid, "이벤트_순번": i, "이벤트_시각": t.strftime("%Y-%m-%d %H:%M:%S"),
                         "이벤트_유형": et, "카테고리": cat, "상품ID": prod, "검색어": term,
                         "체류_시간_초": dwell, "스크롤_깊이_pct": scroll, "이전_이벤트_유형": prev})
            prev = et
        if cid not in device:   # 기존 세션이 없던 고객은 처음 한 번만 뽑아 계속 같은 디바이스를 쓰게 함
            device[cid] = rng.choice(dev_glob.index, p=dev_glob.values)
        d = device[cid]
        return {"고객ID": cid, "_start": start, "_end": t, "디바이스_유형": d, "총_이벤트수": len(tpl),
                "최종_이벤트_유형": tpl[-1], "구매_전환_여부": converting}, rows

    pending = []   # (session dict, event rows)
    for m, ms, me in month_ranges():
        span = (me - ms).days / 30.0
        col = month_cols[m]
        revenue = pur[col].values
        for idx, cid in enumerate(cust):
            lb = last_buy.iat[idx]
            bought = revenue[idx] > 0 or (pd.notna(lb) and ms <= lb < me + timedelta(0) and lb.strftime("%Y-%m") == m)
            # 전환 세션
            if bought:
                n_conv = 1 + min(int(rng.poisson(0.4)), 2)
                for k in range(n_conv):
                    in_last = pd.notna(lb) and lb.strftime("%Y-%m") == m
                    if in_last and k == 0:       # 최근_구매시점 당일에 전환 세션
                        st = lb.to_pydatetime().replace(hour=int(rng.choice(hours, p=hp)),
                                                        minute=int(rng.integers(0, 60)), second=0)
                    elif in_last:                # 마지막 구매월의 추가 전환은 최근_구매시점 이전 날짜로
                        if lb.to_pydatetime() < ms:   # 최근_구매시점이 기존 세션 구간(07-03 이하)이면 추가 없음
                            continue
                        st = rand_time(rng, ms, max(lb.to_pydatetime() + timedelta(days=1), ms + timedelta(days=1)),
                                       hp, hours)
                    else:
                        st = rand_time(rng, ms, me, hp, hours)
                    pending.append(build(cid, st, True))
            # 탐색 세션
            lam = lam_non[idx] * span * (1.0 if bought else INACTIVE_FACTOR)
            for _ in range(int(rng.poisson(lam))):
                pending.append(build(cid, rand_time(rng, ms, me, hp, hours), False))

    # 11-15 심야에 시작한 세션이 11-16으로 넘어가지 않도록 세션 전체를 앞으로 당긴다
    fmt = "%Y-%m-%d %H:%M:%S"
    for sess, rows in pending:
        if sess["_end"] >= END:
            shift = sess["_end"] - END + timedelta(seconds=60)
            sess["_start"] -= shift
            sess["_end"] -= shift
            for r in rows:
                r["이벤트_시각"] = (datetime.strptime(r["이벤트_시각"], fmt) - shift).strftime(fmt)
    pending.sort(key=lambda x: x[0]["_start"])
    next_id = int(ses["세션ID"].str[4:].astype(int).max()) + 1
    s_rows, e_rows = [], []
    for i, (s, rows) in enumerate(pending):
        sid = f"SESS{next_id + i:07d}"
        s_rows.append({"세션ID": sid, "고객ID": s["고객ID"],
                       "세션_시작시각": s["_start"].strftime("%Y-%m-%d %H:%M:%S"),
                       "세션_종료시각": s["_end"].strftime("%Y-%m-%d %H:%M:%S"),
                       "디바이스_유형": s["디바이스_유형"], "총_이벤트수": s["총_이벤트수"],
                       "최종_이벤트_유형": s["최종_이벤트_유형"], "구매_전환_여부": s["구매_전환_여부"]})
        for r in rows:
            e_rows.append({"세션ID": sid, **r})

    ses_cols = [c for c in sheets["세션_마스터"].columns if not c.startswith("_")]
    ev_cols = [c for c in sheets["이벤트_로그"].columns if not c.startswith("_")]
    ses_new = pd.concat([ses[ses_cols], pd.DataFrame(s_rows)[ses_cols]], ignore_index=True)
    ev_new = pd.concat([ev[ev_cols], pd.DataFrame(e_rows)[ev_cols]], ignore_index=True)
    sheets["세션_마스터"], sheets["이벤트_로그"] = ses_new, ev_new

    # ---------- 동시조회 시트 재집계 (기존 시트를 정확히 재현하는 규칙) ----------
    prod_sets = ev_new.dropna(subset=["상품ID"]).groupby("세션ID")["상품ID"].apply(lambda a: sorted(set(a)))
    pc = Counter()
    for L in prod_sets:
        pc.update(itertools.combinations(L, 2))
    cat_of = dict(zip(pm["상품ID"], pm["카테고리"]))
    top = pd.DataFrame([(a, b, n, cat_of[a], cat_of[b]) for (a, b), n in pc.items()],
                       columns=["상품ID_A", "상품ID_B", "동시조회_횟수", "카테고리_A", "카테고리_B"])
    top = top.sort_values(["동시조회_횟수", "상품ID_A", "상품ID_B"], ascending=[False, True, True]).reset_index(drop=True)
    sheets["상품_동시조회_TOP쌍"] = top

    cat_sets = ev_new.dropna(subset=["카테고리"]).groupby("세션ID")["카테고리"].apply(lambda a: sorted(set(a)))
    cc = Counter()
    for L in cat_sets:
        cc.update(itertools.combinations(L, 2))
    old_cm = sheets["카테고리_동시조회_매트릭스"]
    order = old_cm["카테고리"].tolist()
    mat = pd.DataFrame(0, index=order, columns=order)
    for (a, b), n in cc.items():
        mat.loc[a, b] = n
        mat.loc[b, a] = n
    sheets["카테고리_동시조회_매트릭스"] = mat.reset_index().rename(columns={"index": "카테고리"})
    sheets["카테고리_동시조회_매트릭스"].columns = old_cm.columns

    # ---------- SNS: 최근 30일 기준 값으로 재생성 ----------
    recent = pur[["월매출_2026-08_원", "월매출_2026-09_원", "월매출_2026-10_원"]].sum(axis=1) > 0
    sns = sns.set_index("고객ID")
    f = np.where(recent.reindex(range(len(pur))).values, 1.0, SNS_INACTIVE_FACTOR)
    f = pd.Series(f, index=pur["고객ID"]).reindex(sns.index).values
    for c in SNS_COUNT_COLS:
        sns[c] = rng.poisson(sns[c].values * f).astype(int)
    sheets["SNS광고반응"] = sns.reset_index()[sheets["SNS광고반응"].columns.tolist()] if "고객ID" in sns.columns else sns.reset_index()

    # ---------- 데이터_명세 ----------
    spec = sheets["데이터_명세"]
    mask = (spec["테이블"] == "세션_마스터") & (spec["칼럼명"] == "세션_시작시각")
    spec.loc[mask, spec.columns[3]] = "세션 시작 타임스탬프 (2026-06-04 ~ 2026-11-15, 약 165일. 클러스터링은 기준일 직전 30일만 사용)"
    mask = spec["테이블"].astype(str).str.contains("SNS") & (spec["칼럼명"] == "댓글_작성수")
    spec.loc[mask, spec.columns[3]] = "광고 게시물 댓글 작성 수 (SNS 시트는 날짜 없는 집계 — 2026-10-17~11-15 최근 30일 기준)"

    with pd.ExcelWriter(XLSX_PATH, engine="openpyxl") as writer:
        for name, df in sheets.items():
            df.to_excel(writer, sheet_name=name, index=False)

    # ---------- 요약 ----------
    s = ses_new.assign(t=pd.to_datetime(ses_new["세션_시작시각"]))
    print(f"세션 {len(ses):,} → {len(ses_new):,}건 (신규 {len(s_rows):,}), 이벤트 {len(ev):,} → {len(ev_new):,}행")
    print(f"세션 기간 {s['t'].min()} ~ {s['t'].max()}")
    print(s.groupby(s["t"].dt.to_period("M")).agg(세션=("세션ID", "size"), 전환=("구매_전환_여부", "sum"),
                                                고객=("고객ID", "nunique")).to_string())
    print(f"동시조회 상품쌍 {len(top):,}개, 카테고리 매트릭스 합 {int(mat.values.sum() // 2):,}")


if __name__ == "__main__":
    main()
