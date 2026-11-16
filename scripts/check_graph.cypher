// scripts/check_graph.cypher — Neo4j 적재 현황 확인 쿼리 모음
// Aura Query 화면에서 문장 하나씩(세미콜론 단위) 실행하세요.
// 기대값은 현재 data/graph/*.csv 기준입니다 (python scripts/load_graph.py --dry-run 출력과 같음).

// ① 노드 라벨별 개수
//    기대: Session 22,920 · Customer 2,000 · Product 180 · Category 12 · ExitEvent 8 · Device 3 (합 25,123)
MATCH (n)
RETURN labels(n)[0] AS label, count(*) AS count
ORDER BY count DESC;

// ② 관계 유형별 개수
//    기대: VIEWED 59,181 · HAS_SESSION/USED_DEVICE/ENDED_AT 각 22,920 · CO_VIEWED_WITH 6,467(상품 6,402 + 카테고리 65) · BELONGS_TO 180 (합 134,588)
MATCH ()-[r]->()
RETURN type(r) AS type, count(*) AS count
ORDER BY count DESC;

// ③ 전체 합계 (노드 25,123 / 관계 134,588)
CALL () { MATCH (n) RETURN count(n) AS nodes }
CALL () { MATCH ()-[r]->() RETURN count(r) AS relationships }
RETURN nodes, relationships;

// ④ CO_VIEWED_WITH를 상품/카테고리로 나눠서 확인 (기대: 상품 6,402 · 카테고리 65)
MATCH (a)-[r:CO_VIEWED_WITH]->(b)
RETURN labels(a)[0] + ' → ' + labels(b)[0] AS kind, count(*) AS count;

// ⑤ 세션 기간 확인 (기대: 2026-06-04 ~ 2026-11-15)
MATCH (s:Session)
RETURN min(s.startTime) AS firstSession, max(s.startTime) AS lastSession, count(*) AS sessions;

// ⑥ 월별 세션 수와 구매 전환 수
MATCH (s:Session)
RETURN s.startTime.year + '-' + right('0' + toString(s.startTime.month), 2) AS month,
       count(*) AS sessions,
       sum(CASE WHEN s.converted THEN 1 ELSE 0 END) AS converted
ORDER BY month;

// ⑦ Customer 월매출 속성 17개월이 모두 올라갔는지 (기대: 2,000 / 2,000)
MATCH (c:Customer)
RETURN count(c) AS customers,
       count(c.revenue_2025_07) AS has_2025_07,
       count(c.revenue_2026_06) AS has_2026_06,
       count(c.revenue_2026_11) AS has_2026_11;

// ⑧ 2026-11 매출이 있는 고객 수와 합계 (구매 데이터 확장 확인; 기대: 약 599명, 약 1.18억 원)
MATCH (c:Customer)
WHERE c.revenue_2026_11 > 0
RETURN count(c) AS buyers_2026_11, sum(c.revenue_2026_11) AS total_2026_11;

// ⑨ 데이터 품질: 세션이 없는 고객 / 이벤트 없는 세션 / 방치된 노드
MATCH (c:Customer) WHERE NOT (c)-[:HAS_SESSION]->() RETURN 'customer without session' AS check, count(*) AS count
UNION
MATCH (s:Session) WHERE NOT (:Customer)-[:HAS_SESSION]->(s) RETURN 'session without customer', count(*)
UNION
MATCH (s:Session) WHERE NOT (s)-[:USED_DEVICE]->() OR NOT (s)-[:ENDED_AT]->() RETURN 'session missing device/exit', count(*)
UNION
MATCH (p:Product) WHERE NOT (p)-[:BELONGS_TO]->() RETURN 'product without category', count(*);

// ⑩ 중복 점검 — 모두 0행이어야 정상 (제약 조건이 있으면 애초에 생기지 않음)
MATCH (s:Session) WITH s.sessionId AS id, count(*) AS c WHERE c > 1 RETURN 'dup session' AS check, id, c LIMIT 5;

// ⑪ 제약 조건 목록 (기대: 6개 — customer_id, session_id, product_id, device_type, exit_type, category_name)
SHOW CONSTRAINTS YIELD name, labelsOrTypes, properties
RETURN name, labelsOrTypes, properties
ORDER BY name;

// ⑫ 샘플: 한 고객의 세션과 본 상품
MATCH (c:Customer {customerId: 'CUST00017'})-[:HAS_SESSION]->(s:Session)-[v:VIEWED]->(p:Product)
RETURN s.sessionId, s.startTime, v.eventType, p.productId, p.name
ORDER BY s.startTime, v.eventTime
LIMIT 25;

// ⑬ 그래프 모양 훑어보기 (시각화용, 소량)
MATCH (c:Customer {customerId: 'CUST00017'})-[h:HAS_SESSION]->(s:Session)-[v:VIEWED]->(p:Product)-[b:BELONGS_TO]->(k:Category)
RETURN c, h, s, v, p, b, k
LIMIT 50;
