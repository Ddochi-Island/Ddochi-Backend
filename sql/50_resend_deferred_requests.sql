-- 전도팀장 취합방 재가 요청 [미루기] — 00시에 [재가] 버튼만 달아 다시 올림(2026-12-07). 백엔드 배포 뒤 적용
INSERT INTO SCHEDULED_JOBS (JOB_ID, CRON_EXPR, ENABLED, DESCRIPTION, HANDLER, PAYLOAD)
VALUES ('resendDeferredRequests', '0 0 * * *', 1, '전도팀장 취합방 — 미뤄둔 재가 요청 00시에 다시 올림', 'resendDeferredRequests', NULL);

COMMIT;
