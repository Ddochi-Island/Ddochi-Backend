-- 전도팀장 최종보고 — 매일 21:30 수지역 finalReportChatId 방에 지역별 완료 현황 + [완료] 버튼(2026-12-02 사용자 결정). 백엔드 배포 뒤 적용
INSERT INTO SCHEDULED_JOBS (JOB_ID, CRON_EXPR, ENABLED, DESCRIPTION, HANDLER, PAYLOAD)
VALUES ('sendFinalReport', '30 21 * * *', 1, '전도팀장 최종보고 — 매일 21:30 지역별 완료(⭕️)·미완료 전도팀장 태그 + 완료 버튼', 'sendFinalReport', NULL);

COMMIT;
