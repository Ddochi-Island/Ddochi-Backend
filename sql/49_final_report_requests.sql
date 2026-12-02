-- 전도팀장 최종보고 뒤 수정 재가 요청 — 완료한 지역의 합재양·결과 수정은 취합방 [재가] 뒤에 실행(2026-12-03)
CREATE TABLE FINAL_REPORT_REQUESTS (
  REQ_ID        VARCHAR2(16 CHAR)  PRIMARY KEY,
  REGION_CODE   VARCHAR2(20 CHAR)  NOT NULL,
  REQUESTER     VARCHAR2(100 CHAR),
  LABEL         VARCHAR2(200 CHAR) NOT NULL,
  KIND          VARCHAR2(10 CHAR)  NOT NULL,
  PAYLOAD       CLOB               NOT NULL,
  STATUS        VARCHAR2(10 CHAR)  DEFAULT 'pending' NOT NULL,
  DECIDED_BY    VARCHAR2(100 CHAR),
  DECIDED_AT    TIMESTAMP,
  CREATED_AT    TIMESTAMP          DEFAULT SYSTIMESTAMP NOT NULL
);

-- 독촉: 21:50~22:30 5분마다 미완료 지역 전도팀장 태그(22:20·22:25는 마감 경고)
INSERT INTO SCHEDULED_JOBS (JOB_ID, CRON_EXPR, ENABLED, DESCRIPTION, HANDLER, PAYLOAD)
VALUES ('sendFinalReportReminder21', '50,55 21 * * *', 1, '전도팀장 최종보고 독촉 — 미완료 지역 전도팀장 태그', 'sendFinalReportReminder', NULL);
INSERT INTO SCHEDULED_JOBS (JOB_ID, CRON_EXPR, ENABLED, DESCRIPTION, HANDLER, PAYLOAD)
VALUES ('sendFinalReportReminder22', '0-30/5 22 * * *', 1, '전도팀장 최종보고 독촉 — 미완료 지역 전도팀장 태그(22:20·22:25 마감 경고)', 'sendFinalReportReminder', NULL);

COMMIT;
