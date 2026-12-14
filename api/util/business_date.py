# KST 영업일 헬퍼 — services/main/src/util/businessDate.js 포팅.
# 22시(KST) 경계: 22시 이후 활동은 다음 영업일로 집계된다. 일일보고 등에서 씀.
# 배포 컨테이너 OS 시간대가 UTC라(TZ 환경변수 미설정) datetime.datetime.now()는
# KST가 아니라 UTC를 돌려줌 — settings.TIME_ZONE='Asia/Seoul'을 실제로 반영하는
# django.utils.timezone 경유로 가져와야 함(2026-09-27 수정, 예전 주석의
# "datetime.now()가 이미 KST" 설명은 틀렸었음).
import datetime

from django.utils import timezone

BUSINESS_DAY_BOUNDARY_HOUR = 22  # KST

# 재가 날 — 23시(KST)부터는 다음날 재가로 셈(2026-12-02 사용자 결정, 11/24엔 자정). 현황판·팀 통계·ERP 공통
APPROVAL_DAY_END_HOUR = 23


# 한국 날짜 자정(DB 세션은 UTC라 TRUNC(SYSDATE)는 09시에야 바뀜). 만남 시각(MATCHED_AT)은 한국 시각이 +00:00으로 저장돼 있어 이 값과 바로 비교함(2026-12-15)
KST_TODAY_SQL = "TRUNC(CAST(SYSTIMESTAMP AT TIME ZONE 'Asia/Seoul' AS DATE))"


def appr_at_sql(col):
    """재가 시각 컬럼을 (24-23)시간 미룬 식 — 이 값의 KST 날짜가 '재가 날'. 23:30 재가 → 다음날."""
    return f"({col} + INTERVAL '{24 - APPROVAL_DAY_END_HOUR}' HOUR)"


def get_business_date(at=None):
    at = at or timezone.localtime()
    if at.hour >= BUSINESS_DAY_BOUNDARY_HOUR:
        at = at + datetime.timedelta(days=1)
    return at.date().isoformat()


def get_dashboard_biz_date(cur_hour, at=None):
    """대시보드 "일일 박제" 스냅샷 날짜 — 22시 정각 스냅샷만 예외적으로 "방금
    끝난 오늘"(자정 기준)로 찍는다. get_business_date()는 22시부터 이미 다음날로
    넘어가버려서, 22시 정각 스냅샷에 그대로 쓰면 "내일" 걸로 잘못 찍히기 때문."""
    at = at or timezone.localtime()
    if cur_hour == BUSINESS_DAY_BOUNDARY_HOUR:
        return at.date().isoformat()
    return get_business_date(at)
