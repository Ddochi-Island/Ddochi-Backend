-- 만남 2시간 지나도 결과 없는 건 전도팀장 취합방 알림 — 10분마다(match_alerts.REMIND_WINDOW_MIN과 같게). 백엔드 배포 뒤 적용(2026-12-26)
INSERT INTO SCHEDULED_JOBS (JOB_ID, CRON_EXPR, ENABLED, DESCRIPTION, HANDLER, PAYLOAD)
VALUES ('sendResultReminders', '*/10 * * * *', 1, '만남 2시간 지나도 결과 없는 건 — 전도팀장 취합방 알림', 'sendResultReminders', NULL);

COMMIT;
