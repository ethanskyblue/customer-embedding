"""
scripts/load_graph.py — data/graph/*.csv 를 Neo4j(Aura)에 적재하는 스크립트.

scripts/import_to_neo4j.cypher 와 같은 일을 하지만, Aura Query 화면에 붙여넣는 대신
Python 드라이버로 실행합니다. GitHub Actions(.github/workflows/load-graph.yml)에서
버튼 한 번으로 돌릴 수 있고, 로컬에서도 같은 명령으로 실행할 수 있습니다.

차이점
  - CSV를 GitHub raw URL에서 읽지 않고 저장소의 로컬 파일을 직접 읽어 UNWIND $rows 로 보냅니다.
    (CSV를 먼저 push 하지 않아도 되고, 저장소를 비공개로 바꿔도 동작합니다.)
  - 적재 후 CSV 행 수로 계산한 기대 개수와 DB의 실제 개수를 비교해 다르면 실패 처리합니다.

Cypher 문장(MERGE 기준)은 import_to_neo4j.cypher 와 동일하게 유지합니다.
특히 VIEWED 는 eventType/eventTime 을 MERGE 패턴에 넣어 같은 세션의 반복 조회가 합쳐지지 않게 합니다.
여러 번 실행해도 MERGE 라 중복이 생기지 않습니다.

환경변수 (GitHub Secrets 또는 로컬 환경변수)
  NEO4J_URI        예: neo4j+s://xxxxxxxx.databases.neo4j.io
  NEO4J_USER       보통 neo4j
  NEO4J_PASSWORD   인스턴스 생성 때 한 번만 보여주는 비밀번호
  NEO4J_DATABASE   (선택) 기본값 neo4j

사용법
  python scripts/load_graph.py              # 적재 + 검증
  python scripts/load_graph.py --dry-run    # 접속 없이 CSV와 기대 개수만 확인
  python scripts/load_graph.py --no-verify  # 적재만 하고 개수 검증은 생략
"""

import argparse
import csv
import os
import sys
import time
from collections import OrderedDict

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(SCRIPT_DIR)
GRAPH_DIR = os.path.join(REPO_ROOT, "data", "graph")
BATCH_SIZE = 1000

CONSTRAINTS = [
    "CREATE CONSTRAINT customer_id IF NOT EXISTS FOR (c:Customer) REQUIRE c.customerId IS UNIQUE",
    "CREATE CONSTRAINT session_id IF NOT EXISTS FOR (s:Session) REQUIRE s.sessionId IS UNIQUE",
    "CREATE CONSTRAINT product_id IF NOT EXISTS FOR (p:Product) REQUIRE p.productId IS UNIQUE",
    "CREATE CONSTRAINT device_type IF NOT EXISTS FOR (d:Device) REQUIRE d.deviceType IS UNIQUE",
    "CREATE CONSTRAINT exit_type IF NOT EXISTS FOR (e:ExitEvent) REQUIRE e.exitEventType IS UNIQUE",
    "CREATE CONSTRAINT category_name IF NOT EXISTS FOR (k:Category) REQUIRE k.category IS UNIQUE",
]

def _customer_cypher():
    """nodes_customers.csv 헤더의 revenue_YYYY_MM 컬럼을 그대로 Customer 속성으로 올립니다(월이 늘어나도 자동 반영)."""
    path = os.path.join(GRAPH_DIR, "nodes_customers.csv")
    if not os.path.exists(path):
        sys.exit(f"CSV 파일이 없습니다: {path}\n먼저 python scripts/export_graph_csvs.py 를 실행하세요.")
    with open(path, encoding="utf-8-sig", newline="") as f:
        header = next(csv.reader(f))
    revenue_cols = [h for h in header if h.startswith("revenue_")]
    sets = ",\n      ".join(f"c.{h} = toInteger(row.{h})" for h in revenue_cols)
    return f"""
UNWIND $rows AS row
MERGE (c:Customer {{customerId: row.customerId}})
SET c.totalAmount12m = toInteger(row.totalAmount12m),
      c.salesGrowthPct = toFloat(row.salesGrowthPct),
      {sets}
"""


# (이름, CSV 파일, Cypher) — 순서가 중요합니다: 노드를 먼저, 관계를 나중에.
STEPS = [
    ("Customer", "nodes_customers.csv", _customer_cypher()),
    ("Session", "nodes_sessions.csv", """
UNWIND $rows AS row
MERGE (s:Session {sessionId: row.sessionId})
SET s.startTime = datetime(replace(row.startTime, ' ', 'T')),
    s.endTime = datetime(replace(row.endTime, ' ', 'T')),
    s.totalEvents = toInteger(row.totalEvents),
    s.converted = (row.converted = 'True')
"""),
    ("Device", "nodes_devices.csv", """
UNWIND $rows AS row
MERGE (d:Device {deviceType: row.deviceType})
"""),
    ("ExitEvent", "nodes_exitevents.csv", """
UNWIND $rows AS row
MERGE (e:ExitEvent {exitEventType: row.exitEventType})
"""),
    ("Product", "nodes_products.csv", """
UNWIND $rows AS row
MERGE (p:Product {productId: row.productId})
SET p.name = row.name, p.brand = row.brand, p.price = toInteger(row.price)
"""),
    ("Category", "nodes_categories.csv", """
UNWIND $rows AS row
MERGE (k:Category {category: row.category})
"""),
    ("HAS_SESSION", "rel_has_session.csv", """
UNWIND $rows AS row
MATCH (c:Customer {customerId: row.customerId})
MATCH (s:Session {sessionId: row.sessionId})
MERGE (c)-[:HAS_SESSION]->(s)
"""),
    ("USED_DEVICE", "rel_used_device.csv", """
UNWIND $rows AS row
MATCH (s:Session {sessionId: row.sessionId})
MATCH (d:Device {deviceType: row.deviceType})
MERGE (s)-[:USED_DEVICE]->(d)
"""),
    ("ENDED_AT", "rel_ended_at.csv", """
UNWIND $rows AS row
MATCH (s:Session {sessionId: row.sessionId})
MATCH (e:ExitEvent {exitEventType: row.exitEventType})
MERGE (s)-[:ENDED_AT]->(e)
"""),
    ("VIEWED", "rel_viewed.csv", """
UNWIND $rows AS row
MATCH (s:Session {sessionId: row.sessionId})
MATCH (p:Product {productId: row.productId})
MERGE (s)-[:VIEWED {eventType: row.eventType, eventTime: datetime(replace(row.eventTime, ' ', 'T'))}]->(p)
"""),
    ("BELONGS_TO", "rel_belongs_to.csv", """
UNWIND $rows AS row
MATCH (p:Product {productId: row.productId})
MATCH (k:Category {category: row.category})
MERGE (p)-[:BELONGS_TO]->(k)
"""),
    ("CO_VIEWED_WITH(category)", "rel_category_cooccurrence.csv", """
UNWIND $rows AS row
MATCH (a:Category {category: row.categoryA})
MATCH (b:Category {category: row.categoryB})
MERGE (a)-[r:CO_VIEWED_WITH]->(b)
SET r.count = toInteger(row.count)
"""),
    ("CO_VIEWED_WITH(product)", "rel_product_cooccurrence.csv", """
UNWIND $rows AS row
MATCH (a:Product {productId: row.productIdA})
MATCH (b:Product {productId: row.productIdB})
MERGE (a)-[r:CO_VIEWED_WITH]->(b)
SET r.count = toInteger(row.count)
"""),
]

# 검증용: 어떤 단계가 어떤 라벨/관계 타입의 개수에 기여하는가
NODE_STEPS = {"Customer": "Customer", "Session": "Session", "Device": "Device",
              "ExitEvent": "ExitEvent", "Product": "Product", "Category": "Category"}
REL_STEPS = {"HAS_SESSION": "HAS_SESSION", "USED_DEVICE": "USED_DEVICE", "ENDED_AT": "ENDED_AT",
             "VIEWED": "VIEWED", "BELONGS_TO": "BELONGS_TO",
             "CO_VIEWED_WITH(category)": "CO_VIEWED_WITH", "CO_VIEWED_WITH(product)": "CO_VIEWED_WITH"}


def read_csv(filename):
    path = os.path.join(GRAPH_DIR, filename)
    if not os.path.exists(path):
        sys.exit(f"CSV 파일이 없습니다: {path}\n먼저 python scripts/export_graph_csvs.py 를 실행하세요.")
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def expected_counts(data):
    nodes, rels = OrderedDict(), OrderedDict()
    for name, rows in data.items():
        if name in NODE_STEPS:
            nodes[NODE_STEPS[name]] = nodes.get(NODE_STEPS[name], 0) + len(rows)
        elif name in REL_STEPS:
            rels[REL_STEPS[name]] = rels.get(REL_STEPS[name], 0) + len(rows)
    return nodes, rels


def connect():
    uri = os.environ.get("NEO4J_URI")
    user = os.environ.get("NEO4J_USER")
    password = os.environ.get("NEO4J_PASSWORD")
    missing = [k for k, v in (("NEO4J_URI", uri), ("NEO4J_USER", user), ("NEO4J_PASSWORD", password)) if not v]
    if missing:
        sys.exit("환경변수가 설정되지 않았습니다: " + ", ".join(missing))
    try:
        from neo4j import GraphDatabase
    except ImportError:
        sys.exit("neo4j 패키지가 필요합니다: pip install neo4j")
    driver = GraphDatabase.driver(uri, auth=(user, password))
    try:
        driver.verify_connectivity()
    except Exception as e:  # 비밀번호 등 민감 정보는 출력하지 않습니다
        driver.close()
        sys.exit(f"Neo4j 연결에 실패했습니다 ({type(e).__name__}). URI/사용자/비밀번호와 인스턴스 상태(일시정지 여부)를 확인하세요.")
    return driver


def run_batches(session, cypher, rows):
    for i in range(0, len(rows), BATCH_SIZE):
        chunk = rows[i:i + BATCH_SIZE]
        session.execute_write(lambda tx, c=chunk: tx.run(cypher, rows=c).consume())


def count_db(session):
    nodes = {r["label"]: r["n"] for r in session.run(
        "MATCH (n) RETURN labels(n)[0] AS label, count(*) AS n")}
    rels = {r["t"]: r["n"] for r in session.run(
        "MATCH ()-[r]->() RETURN type(r) AS t, count(*) AS n")}
    return nodes, rels


def main():
    ap = argparse.ArgumentParser(description="data/graph/*.csv 를 Neo4j에 적재합니다.")
    ap.add_argument("--dry-run", action="store_true", help="접속하지 않고 CSV 행 수와 기대 개수만 출력")
    ap.add_argument("--no-verify", action="store_true", help="적재 후 개수 검증을 생략")
    args = ap.parse_args()

    data = OrderedDict((name, read_csv(fname)) for name, fname, _ in STEPS)
    exp_nodes, exp_rels = expected_counts(data)

    print("CSV 행 수 (기대 개수의 근거):")
    for name, rows in data.items():
        print(f"  {name:<26}{len(rows):>8,}")
    print(f"기대 노드 {sum(exp_nodes.values()):,}개, 기대 관계 {sum(exp_rels.values()):,}개")

    if args.dry_run:
        print("--dry-run: 접속 없이 종료합니다.")
        return

    driver = connect()
    database = os.environ.get("NEO4J_DATABASE") or "neo4j"
    started = time.time()
    try:
        with driver.session(database=database) as session:
            print("\n제약조건 생성...")
            for stmt in CONSTRAINTS:
                session.run(stmt).consume()
            for name, _fname, cypher in STEPS:
                rows = data[name]
                t0 = time.time()
                run_batches(session, cypher, rows)
                print(f"  {name:<26}{len(rows):>8,}행  ({time.time() - t0:.1f}s)")

            if args.no_verify:
                print("\n--no-verify: 개수 검증을 생략합니다.")
                return

            nodes, rels = count_db(session)
    finally:
        driver.close()

    print("\n검증 (기대 / 실제):")
    ok = True
    for label, exp in exp_nodes.items():
        act = nodes.get(label, 0)
        ok &= act == exp
        print(f"  노드 {label:<12}{exp:>8,} / {act:>8,}  {'OK' if act == exp else '불일치'}")
    for rtype, exp in exp_rels.items():
        act = rels.get(rtype, 0)
        ok &= act == exp
        print(f"  관계 {rtype:<14}{exp:>8,} / {act:>8,}  {'OK' if act == exp else '불일치'}")
    print(f"소요 시간 {time.time() - started:.1f}s")
    if not ok:
        sys.exit("개수가 일치하지 않습니다. 이 DB에 다른 데이터가 섞여 있거나 적재가 불완전할 수 있습니다.")
    print("적재가 완료되었고 개수가 일치합니다.")


if __name__ == "__main__":
    main()
