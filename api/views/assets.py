"""assets.js 포팅 대상 — assets 라우트 스텁 (구조만, 로직은 미구현)."""
import datetime
import hashlib
import html
import json
import logging
import random
import re
import uuid
from zoneinfo import ZoneInfo

import requests
from django.conf import settings
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from api.auth.gate import get_author_context, require_jwt, viewer_regions
from api.clients.data_router import DataRouterClient, DataRouterError
from api.telegram.final_report_gate import gated
from api.telegram.habjaeyang import PRIOR_HJ_COLS, _build_text as _build_hj_text, _fetch as _fetch_hj, prior_hj_label, send_habjaeyang_to_telegram
from api.telegram.match_alerts import finish_result_edit, member_name, notify_name_change, notify_result_edit, notify_unreject
from api.telegram.matching_dashboard import refresh_matching_dashboard_for_sarang
from api.telegram.shed_union_dashboards import refresh_shed_sched, refresh_shed_tm, refresh_shed_unified, shed_groups_for_sarang
from api.telegram.team_stats import refresh_team_stats_for_sarang


def _json_body(request):
    try:
        return json.loads(request.body or b'{}')
    except (TypeError, ValueError):
        return {}


def _helper_names_resolver(client, rows, helper_ids_field='helper_member_ids'):
    """조력자는 콤마 구분 MEMBER_ID 목록으로 저장돼서 단순 JOIN으로는 이름을 못 얻음 —
    rows에 등장하는 모든 ID를 한 번에 조회한 뒤, 콤마 목록 문자열 하나를 이름 목록
    문자열로 바꿔주는 함수를 돌려줌."""
    id_set = set()
    for r in rows:
        raw = r.get(helper_ids_field)
        if raw:
            id_set.update(x.strip() for x in raw.split(',') if x.strip())
    name_by_id = {}
    if id_set:
        ids = list(id_set)
        placeholders = ', '.join(f':{i + 1}' for i in range(len(ids)))
        for hr in client.query(f"SELECT MEMBER_ID, NAME FROM MEMBERS WHERE MEMBER_ID IN ({placeholders})", ids):
            name_by_id[hr['member_id']] = hr['name']

    def resolve(raw):
        if not raw:
            return None
        names = [name_by_id.get(x.strip()) for x in raw.split(',') if x.strip()]
        names = [n for n in names if n]
        return ', '.join(names) or None

    return resolve


def _parse_min_label(label):
    """합재양 폼의 '과천/센터까지' select 라벨(예: '1시간 10분', '2시간 이상') → 분(int)."""
    label = str(label or '').strip()
    if not label or label == '미정':
        return None
    if label == '2시간 이상':
        return 120
    m = re.match(r'^(?:(\d+)시간\s*)?(?:(\d+)분)?$', label)
    if not m or not (m.group(1) or m.group(2)):
        return None
    return int(m.group(1) or 0) * 60 + int(m.group(2) or 0)


def _parse_transfer_label(label):
    """'0회'~'3회 이상' → int(count)."""
    label = str(label or '').strip()
    if label == '3회 이상':
        return 3
    m = re.match(r'^(\d+)회$', label)
    return int(m.group(1)) if m else None


def _min_label(n):
    """_parse_min_label의 반대 — 합재양 수정 화면 select 값으로 되돌림."""
    if n is None or n == '':
        return ''
    n = int(n)
    if n >= 120:
        return '2시간 이상'
    h, m = divmod(n, 60)
    return ' '.join(x for x in [f'{h}시간' if h else '', f'{m}분' if m else ''] if x) or '미정'


def _transfer_label(n):
    if n is None or n == '':
        return ''
    n = int(n)
    return '3회 이상' if n >= 3 else f'{n}회'


def _ox(v):
    return 1 if str(v or '').strip().upper() == 'O' else 0


def _trunc(s, max_bytes):
    # 바이트 세맨틱스(CHAR_USED='B') 컬럼용 — SARANG_HAB_JAE_YANG에선 QNA(1000B)만 해당.
    # 한글은 3바이트라 문자수로 자르면 ORA-12899로 저장 자체가 실패함.
    if not s:
        return s
    b = s.encode('utf-8')
    if len(b) <= max_bytes:
        return s
    return b[:max_bytes].decode('utf-8', errors='ignore')


def _trunc_chars(s, max_chars):
    # 문자 세맨틱스(CHAR_USED='C', 'VARCHAR2(n CHAR)') 컬럼용 — 나머지 합재양 필드 전부. 여기에 바이트 기준
    # _trunc를 쓰면 한글이 1/3 길이(100자→33자)로 잘려서 합재양 카드가 중간에 끊겼음(2026-09-29 실측:
    # 9/25 이후 작성분 중 일정 11건, 내적이미지 18건 등이 잘림 — 9/25에 이 컬럼들이 바이트라고 잘못 판단함).
    return s[:max_chars] if s else s


def _guide_region(client, name):
    """합재양에 적힌 인도자 이름 → 지역(최종보고 게이트용). 못 찾으면 None(요청자 지역으로)."""
    mid = _member_id_by_name(client, name)
    row = client.query_one("SELECT REGION_CODE FROM MEMBER_AFFILIATION_HISTORIES WHERE MEMBER_ID = :1 AND IS_CURRENT = 1",
                           [mid]) if mid else None
    return row['region_code'] if row else None


def _member_id_by_name(client, name):
    """이름 → MEMBERS.MEMBER_ID. FK로 강제하는 저장(합재양/가챠)에서 이름 입력을
    안전하게 ID로 바꿀 때 씀 — 못 찾으면 None(호출부가 그 필드만 비우고 나머지는 저장)."""
    name = str(name or '').strip()
    if not name:
        return None
    row = client.query_one(
        "SELECT MEMBER_ID FROM MEMBERS WHERE NAME = :1 AND DELETED_AT IS NULL FETCH FIRST 1 ROWS ONLY",
        [name],
    )
    return row['member_id'] if row else None


# Shed 통화 중·접속자 상태는 tel_router(한 프로세스)가 들고 있음 — 여기(gunicorn 2워커)에 메모리로 두면 워커별로 갈라져서
# 표시가 깜빡였음(2026-11-05 옮김). 상태 규칙(60초/12초 만료)은 tel_router_py/presence.py.
def _tel_calls(op, **kw):
    resp = requests.post(f"{settings.TEL_ROUTER_URL.rstrip('/')}/calls", json={'op': op, **kw},
                         headers={'X-Enqueue-Secret': settings.TEL_ROUTER_ENQUEUE_SECRET}, timeout=5)
    resp.raise_for_status()
    return resp.json()


_APPROVAL_KO = {'pending': '대기', 'approved': '재가', 'rejected': '반려'}
# 결과입력 6옵션의 아이콘 — MatchResultPopup.vue/handleMatchResultPick과 1:1(❌=부정 결과,
# ⭕️=긍정/진행 결과). matchResultDetail 문자열에 그대로 박혀서 프론트 필터/색상 판단에 쓰임.
# MATCH_RESULT_CODES.RESULT_CODE 기준 아이콘 — MatchResultPopup.vue의
# handleMatchResultPick과 1:1(❌=부정 결과, ⭕️=긍정/진행 결과).
_MATCH_RESULT_ICON = {'CANCEL': '❌', 'DELAY': '❌', 'UNFIT': '⭕️', 'DROPOUT': '⭕️', 'SECOND_MEET': '⭕️', 'CONSULT_WIN': '⭕️'}


@csrf_exempt
@require_jwt
def get_assets(request, *args, **kwargs):
    """TM 만남픽스 이후 ~ 매칭 종료까지 다루는 '매칭 절대 지켜!' 화면 데이터.
    services/main/src/routes/assets.js의 GET /get-assets를 새 SARANG 스키마로 재구현.
    프론트(MatchingScreen.vue)는 그대로 두고 예전과 같은 shape(approvalStatus/
    matchResultDetail/habjaeyang/logs/meetings)을 맞춰서 내려줌 — 내 팀(담당자 소속팀)
    것만 보여줌(레거시 assets.js/prospectsRepo.listTeamProspects의 TEAM_ID 스코프 그대로;
    2026-09-25까지 포팅 중 누락돼있었음 — dev DB에 한 팀 데이터만 있을 땐 안 드러났었음).
    기간 윈도우: 최근 30일 이내 생성분만(2026-09-25, 90일→30일로 변경). 한때
    STAGE=상따 등 "결과 난 것"은 오래돼도 예외로 계속 보여줬었는데, 마이그레이션한
    실서버 데이터 중 오래전에 상따까지 간 건들이 수십 건씩 계속 떠서 사용자가
    다시 뺌 — 이제 그냥 기간으로만 자름, 예외 없음."""
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)

    sabun = request.user['sabun']
    client = DataRouterClient()
    ctx = get_author_context(sabun)
    regions = viewer_regions(sabun, ctx['team_id'])
    in_regions = ', '.join(f':{i + 1}' for i in range(len(regions)))

    rows = client.query(
        f"""SELECT s.SARANG_ID, s.STAGE, s.AGE, s.GENDER, s.MBTI, s.CREATED_AT,
                  spi.NAME, spi.PHONE, spi.RESIDENCE_STATION,
                  im.NAME AS MANAGER_NAME,
                  hj.HAB_JAE_YANG_ID, hj.ROUTE, hj.TOOL, {PRIOR_HJ_COLS},
                  TO_CHAR(hj.MATCH_SCHEDULED_AT, 'YYYY-MM-DD') AS MT_DATE,
                  TO_CHAR(hj.MATCH_SCHEDULED_AT, 'HH24:MI') AS MT_TIME,
                  hj.MATCH_LOCATION, hj.SCHOOL_MAJOR_JOB, hj.SCHEDULE, hj.ENVIRONMENT_1Y,
                  hj.APPLICATION_PURPOSE, hj.SELF_IMAGE, hj.DESIRED_IMAGE, hj.CHARACTER_NOTE,
                  hj.ALERT_NOTE, hj.ALERT_PUSH_OUT, hj.DISTANCE_BURDEN, hj.QNA, hj.ETC,
                  hj.GWACHEON_TRAVEL_TIME, hj.GWACHEON_TRANSFER_COUNT, hj.CENTER_TRAVEL_TIME, hj.CENTER_TRANSFER_COUNT,
                  hj.HAS_CENTER_ENV, hj.IS_TAKING_MEDS, hj.HAS_MENTAL_ILLNESS,
                  hj.HAS_REPLIED, hj.IS_WINDOW_OPENED, hj.APPROVAL_STATUS, hj.REJECT_REASON,
                  gm.NAME AS GUIDE_NAME, cm.NAME AS CALLER_NAME,
                  COALESCE(tcm.NAME, hj.TEACHER_NAME_OVERRIDE) AS TEACHER_NAME, hj.TEACHER_MEMBER_ID,
                  sid.SOURCE_LINK,
                  COALESCE(TO_CHAR(mf.CREATED_AT AT TIME ZONE 'Asia/Seoul', 'MM/DD HH24:MI'),
                           TO_CHAR(hj.CREATED_AT AT TIME ZONE 'Asia/Seoul', 'MM/DD HH24:MI')) AS PIX_TS
             FROM SARANG s
             JOIN SARANG_PERSONAL_INFO spi ON spi.PERSONAL_INFO_ID = s.PERSONAL_INFO_ID
             JOIN MEMBERS im ON im.MEMBER_ID = s.INFLOW_MEMBER_ID
             JOIN MEMBER_AFFILIATION_HISTORIES mah ON mah.MEMBER_ID = COALESCE((SELECT g.GUIDE_MEMBER_ID FROM SARANG_HAB_JAE_YANG g WHERE g.SARANG_ID = s.SARANG_ID AND g.IS_ACTIVE = 1 AND ROWNUM = 1), (SELECT x.INTRODUCER_MEMBER_ID FROM SARANG_INFLOW_DETAILS x WHERE x.SARANG_ID = s.SARANG_ID), s.INFLOW_MEMBER_ID) AND mah.IS_CURRENT = 1
             LEFT JOIN SARANG_HAB_JAE_YANG hj ON hj.SARANG_ID = s.SARANG_ID AND hj.IS_ACTIVE = 1
             LEFT JOIN MEMBERS gm  ON gm.MEMBER_ID  = hj.GUIDE_MEMBER_ID
             LEFT JOIN MEMBERS cm  ON cm.MEMBER_ID  = hj.CALLER_MEMBER_ID
             LEFT JOIN MEMBERS tcm ON tcm.MEMBER_ID = hj.TEACHER_MEMBER_ID
             LEFT JOIN SARANG_INFLOW_DETAILS sid ON sid.SARANG_ID = s.SARANG_ID
             LEFT JOIN (
               SELECT SARANG_ID, CREATED_AT,
                      ROW_NUMBER() OVER (PARTITION BY SARANG_ID ORDER BY CREATED_AT DESC) AS RN
                 FROM TM_LOGS WHERE RESULT = 'MEET_FIX'
             ) mf ON mf.SARANG_ID = s.SARANG_ID AND mf.RN = 1
            WHERE mah.REGION_CODE IN ({in_regions})
              AND s.STAGE NOT IN ('유입', '티엠')
              AND s.DELETED_AT IS NULL
              -- 진행 중(결과 전) 매칭이 있으면 30일 넘어도 보임 — 밀려서 30일 넘긴 사람이 사라져서(2026-12-05, 매칭 현황판과 같게)
              AND (s.CREATED_AT >= SYSTIMESTAMP - INTERVAL '30' DAY
                   OR EXISTS (SELECT 1 FROM SARANG_MATCH_HISTORIES mp WHERE mp.SARANG_ID = s.SARANG_ID AND mp.RESULT IS NULL))
              -- 합당한 자 CRM에서 만남 픽스만 누르고 합재양은 홈에서 따로 써서 생긴 빈 쌍둥이 건(같은 번호에
              -- 합재양 있는 건이 따로 있음)은 날짜 미정 🔒으로 계속 남아서 뺌(2026-11-15)
              AND NOT (hj.HAB_JAE_YANG_ID IS NULL AND EXISTS (
                    SELECT 1 FROM SARANG s2
                      JOIN SARANG_PERSONAL_INFO p2 ON p2.PERSONAL_INFO_ID = s2.PERSONAL_INFO_ID
                      JOIN SARANG_HAB_JAE_YANG h2 ON h2.SARANG_ID = s2.SARANG_ID AND h2.IS_ACTIVE = 1
                     WHERE p2.PHONE_NORMALIZED = spi.PHONE_NORMALIZED AND s2.SARANG_ID <> s.SARANG_ID AND s2.DELETED_AT IS NULL))
              -- 재가됐는데 매칭 기록이 없는 건(2026-11-25 시트→또치 전환 때 시트 밖 매칭 기록을 지움)은 뺌 — 재가하면 1차 시도가 바로 생김
              AND NOT (hj.APPROVAL_STATUS = 'approved'
                       AND NOT EXISTS (SELECT 1 FROM SARANG_MATCH_HISTORIES mx WHERE mx.SARANG_ID = s.SARANG_ID))
            ORDER BY s.CREATED_AT DESC
            FETCH FIRST 1000 ROWS ONLY""",
        regions,
    )

    sarang_ids = [r['sarang_id'] for r in rows]
    match_rows, tm_rows, activity_rows = [], [], []
    if sarang_ids:
        placeholders = ', '.join(f':{i + 1}' for i in range(len(sarang_ids)))
        match_rows = client.query(
            f"""SELECT smh.SARANG_ID, smh.MATCH_ID, smh.MATCH_DEGREE, smh.ATTEMPT_COUNT,
                       TO_CHAR(smh.MATCHED_AT, 'YYYY-MM-DD') AS MT_DATE,
                       TO_CHAR(smh.MATCHED_AT, 'HH24:MI') AS MT_TIME,
                       smh.MATCH_LOCATION, smh.STATUS, smh.RESULT,
                       mrc.LABEL AS RESULT_LABEL, msrc.LABEL AS SUB_REASON_LABEL,
                       TO_CHAR(smh.CREATED_AT AT TIME ZONE 'Asia/Seoul', 'YY.MM.DD HH24:MI') AS CREATED_TS,
                       smh.CREATED_AT AS SORT_TS
                  FROM SARANG_MATCH_HISTORIES smh
                  LEFT JOIN MATCH_RESULT_CODES mrc ON mrc.RESULT_CODE = smh.RESULT
                  LEFT JOIN MATCH_SUB_REASON_CODES msrc ON msrc.RESULT_CODE = smh.RESULT AND msrc.SUB_CODE = smh.SUB_REASON
                 WHERE smh.SARANG_ID IN ({placeholders})
                 ORDER BY smh.MATCH_DEGREE, smh.ATTEMPT_COUNT""",
            sarang_ids,
            fetch_limit=50000,  # 기본 한도 1000에서 잘려 일부 기록이 빠졌었음(2026-10-15)
        )
        tm_rows = client.query(
            f"""SELECT tl.SARANG_ID, tl.TM_ID AS LOG_ID, trc.LABEL, tl.SUB_REASON, cm.NAME AS ACTOR_NAME,
                       TO_CHAR(tl.CREATED_AT AT TIME ZONE 'Asia/Seoul', 'YY.MM.DD HH24:MI') AS TS,
                       tl.CREATED_AT AS SORT_TS
                  FROM TM_LOGS tl
                  JOIN MEMBERS cm ON cm.MEMBER_ID = tl.CALLER_MEMBER_ID
                  JOIN TM_RESULT_CODES trc ON trc.RESULT_CODE = tl.RESULT
                 WHERE tl.SARANG_ID IN ({placeholders})""",
            sarang_ids,
            fetch_limit=50000,  # 기본 한도 1000에서 잘려 일부 기록이 빠졌었음(2026-10-15)
        )
        activity_rows = client.query(
            f"""SELECT al.SARANG_ID, al.ACTIVITY_ID AS LOG_ID, al.EVENT_TYPE, am.NAME AS ACTOR_NAME,
                       TO_CHAR(al.CREATED_AT AT TIME ZONE 'Asia/Seoul', 'YY.MM.DD HH24:MI') AS TS,
                       al.CREATED_AT AS SORT_TS
                  FROM SARANG_ACTIVITY_LOGS al JOIN MEMBERS am ON am.MEMBER_ID = al.ACTOR_MEMBER_ID
                 WHERE al.SARANG_ID IN ({placeholders})""",
            sarang_ids,
            fetch_limit=50000,  # 기본 한도 1000에서 잘려 일부 기록이 빠졌었음(2026-10-15)
        )

    # MatchingScreen.vue의 formatLogs()가 기대하는 "날짜 | 종류 | 내용 | 작성자" 파이프
    # 3~4단 문자열 포맷 — 구조화된 필드 대신 레거시 그대로 문자열로 합성.
    logs_by_id = {}
    for r in tm_rows:
        content = r['sub_reason'] or r['label']
        line = f"{r['ts']} | {r['label']} | {content} | {r['actor_name']}"
        logs_by_id.setdefault(r['sarang_id'], []).append({'id': r['log_id'], 'source': 'tm', 'text': line, 'sort_ts': r['sort_ts']})
    for r in activity_rows:
        line = f"{r['ts']} | {r['event_type']} | {r['event_type']} | {r['actor_name']}"
        logs_by_id.setdefault(r['sarang_id'], []).append({'id': r['log_id'], 'source': 'activity', 'text': line, 'sort_ts': r['sort_ts']})

    match_by_id = {}
    for r in match_rows:
        match_by_id.setdefault(r['sarang_id'], []).append(r)

    # 밀림/2차만남 로그는 "다음엔 언제로 잡혔는지"를 오른쪽에 같이 보여줌(미정이면
    # 미정으로) — 같은 SARANG_ID 안에서 바로 다음 차수 행의 날짜를 봐야 해서
    # match_by_id가 다 채워진 뒤 2패스로 돎.
    for sid, hist_rows in match_by_id.items():
        for i, r in enumerate(hist_rows):
            if not r['result']:
                continue
            detail = _outcome_text(r, with_delay_reason=True)
            if r['result'] in ('DELAY', 'SECOND_MEET'):
                nxt = hist_rows[i + 1] if i + 1 < len(hist_rows) else None
                if nxt:
                    detail += f" ({nxt['mt_date'] or '미정'})"
            # 결과 시각 = 시도 행 생성과 만남 시각 중 늦은 쪽 — 결과 입력 시각 컬럼이 없어서 생성 시각만 쓰면
            # 며칠 전에 잡힌 매칭은 결과 넣자마자 화면의 '48시간 지난 결과 숨김'에 걸려 사라졌음(2026-11-25)
            met_ts = f"{r['mt_date'][2:].replace('-', '.')} {r['mt_time']}" if r['mt_date'] else ''
            line = f"{max(r['created_ts'], met_ts)} | 매칭결과 | {detail} | "
            logs_by_id.setdefault(sid, []).append({'id': r['match_id'], 'source': 'match', 'text': line, 'sort_ts': r['sort_ts']})
    for sid in logs_by_id:
        logs_by_id[sid].sort(key=lambda x: x['sort_ts'], reverse=True)

    list_ = []
    for r in rows:
        sid = r['sarang_id']
        hist = match_by_id.get(sid) or []
        latest = hist[-1] if hist else None
        match_result_detail = ''
        if latest and latest['result']:
            match_result_detail = _outcome_text(latest)

        meetings = [{
            'meetingId': m['match_id'],
            'date': m['mt_date'] or '미정',
            'time': m['mt_time'] or '',
            'place': m['match_location'] or '',
            'outcome': _outcome_text(m) if m['result'] else None,
            'attended': None,
            # 직전 시도가 2차만남으로 넘어간 결과였으면 이 만남이 바로 그 2차만남 자리.
            'isSecondMeet': bool(i > 0 and hist[i - 1]['result'] == 'SECOND_MEET'),
        } for i, m in enumerate(hist)]
        is_latest_second_meet = bool(len(hist) >= 2 and hist[-2]['result'] == 'SECOND_MEET')

        entries = logs_by_id.get(sid, [])
        has_hj = bool(r['hab_jae_yang_id'])
        list_.append({
            'id': sid,
            'docId': sid,
            'name': r['name'] or '',
            'phone': r['phone'] or '',
            'age': r['age'] or '',
            'gender': r['gender'] or '',
            'residence': r['residence_station'] or '',
            'manager': r['manager_name'] or '',
            'teacher': r['teacher_name'] or '',
            'teacherSabun': r['teacher_member_id'] or '',
            # isShed 판정용(MatchingScreen.vue가 path.startsWith('shed_')로 체크) 겸
            # 실제 유입 링크 번호 표시 — SOURCE_LINK가 없으면(레거시/shed 아닌 유입) 빈 값.
            'path': f"shed_{r['source_link']}" if r['source_link'] else '',
            'tmResultDetail': '만남픽스',
            'matchResultDetail': match_result_detail,
            'approvalStatus': _APPROVAL_KO.get(r['approval_status'], '') if has_hj else '',
            'habjaeyang': {
                'id': r['hab_jae_yang_id'],
                'subName': r['name'] or '',
                'guide': r['guide_name'] or '',
                'tmName': r['caller_name'] or '',
                'route': r['route'] or '',
                'tool': r['tool'] or '',
                'gender': r['gender'] or '',
                # 재가 이후엔 SARANG_MATCH_HISTORIES의 최신 시도(밀림/2차만남으로 갱신된
                # 최신 일정)가 있으면 그걸 우선 — 없으면(재가 전) 합재양 최초 일정.
                'mtDate': (latest['mt_date'] or '미정') if latest else (r['mt_date'] or ''),
                'mtTime': (latest['mt_time'] or '') if latest else (r['mt_time'] or ''),
                'mtPlace': (latest['match_location'] or '') if latest else (r['match_location'] or ''),
                'isSecondMeet': is_latest_second_meet if latest else False,
                'mbti': r['mbti'] or '',
                'nearSt': r['residence_station'] or '',
                'job': r['school_major_job'] or '',
                'schedule': r['schedule'] or '',
                'sch': r['schedule'] or '',
                'plan': r['environment_1y'] or '',
                'purpose': r['application_purpose'] or '',
                'selfImage': r['self_image'] or '',
                'trouble': r['desired_image'] or '',
                'att': r['character_note'] or '',
                'wary': r['alert_note'] or '',
                'waryPush': {'1': 'O', '0': 'X'}.get(r['alert_push_out'], ''),
                'dupLabel': prior_hj_label(r),  # 🔁 중섭 표시(같은 번호로 먼저 쓴 합재양)
                # 수정 화면에서 다시 채우는 값 — 빠져 있으면 수정 저장 때 비어서 덮어써짐
                'gwacheonMin': _min_label(r['gwacheon_travel_time']), 'gwacheonTransfer': _transfer_label(r['gwacheon_transfer_count']),
                'centerMin': _min_label(r['center_travel_time']), 'centerTransfer': _transfer_label(r['center_transfer_count']),
                'centerEnv': {'1': 'O', '0': 'X'}.get(r['has_center_env'], ''),
                'drug': {'1': 'O', '0': 'X'}.get(r['is_taking_meds'], ''),
                'mental': {'1': 'O', '0': 'X'}.get(r['has_mental_illness'], ''),
                'dist': r['distance_burden'] or '',
                'qna': r['qna'] or '',
                'etc': r['etc'] or '',
                'pixTs': r['pix_ts'] or '',
                'replied': r['has_replied'] == '1',
                'windowOpened': r['is_window_opened'] == '1',
            } if has_hj else {},
            'logs': '\n'.join(x['text'] for x in entries),
            'logEntries': [{'id': x['id'], 'source': x['source'], 'text': x['text']} for x in entries],
            'lastLogTime': entries[0]['text'].split('|')[0].strip() if entries else '',
            'meetings': meetings,
            'finalResult': '',
            'note': {'nextCallDate': '', 'schedule': None},
        })

    return JsonResponse({'success': True, 'list': list_})


@csrf_exempt
@require_jwt
def get_matching_history(request, *args, **kwargs):
    """매칭 절대 지켜!의 "📋 히스토리" 화면 — 날짜 범위로 매칭 시도(SARANG_MATCH_HISTORIES)를
    조회. get_assets와 마찬가지로 내 팀(담당자 소속팀) 것만(레거시 정합)."""
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)

    body = _json_body(request)
    start_date = str(body.get('startDate') or '').strip()
    end_date = str(body.get('endDate') or '').strip()
    if not start_date or not end_date:
        return JsonResponse({'success': False, 'meetings': [], 'message': '날짜 범위 필요'}, status=400)

    sabun = request.user['sabun']
    client = DataRouterClient()
    ctx = get_author_context(sabun)
    regions = viewer_regions(sabun, ctx['team_id'])
    n = len(regions)

    rows = client.query(
        f"""SELECT smh.MATCH_ID, s.SARANG_ID,
                  TO_CHAR(smh.MATCHED_AT, 'YYYY-MM-DD') AS MT_DATE,
                  TO_CHAR(smh.MATCHED_AT, 'HH24:MI') AS MT_TIME,
                  smh.MATCH_LOCATION, smh.RESULT, mrc.LABEL AS RESULT_LABEL, msrc.LABEL AS SUB_REASON_LABEL,
                  spi.NAME, im.NAME AS MANAGER_NAME, gm.NAME AS GUIDE_NAME,
                  COALESCE(tcm.NAME, hj.TEACHER_NAME_OVERRIDE) AS TEACHER_NAME,
                  hj.APPROVAL_STATUS,
                  CASE WHEN LAG(smh.RESULT) OVER (
                         PARTITION BY smh.SARANG_ID ORDER BY smh.MATCH_DEGREE, smh.ATTEMPT_COUNT
                       ) = 'SECOND_MEET' THEN 1 ELSE 0 END AS IS_SECOND_MEET
             FROM SARANG_MATCH_HISTORIES smh
             JOIN SARANG s ON s.SARANG_ID = smh.SARANG_ID
             JOIN SARANG_PERSONAL_INFO spi ON spi.PERSONAL_INFO_ID = s.PERSONAL_INFO_ID
             JOIN MEMBERS im ON im.MEMBER_ID = s.INFLOW_MEMBER_ID
             JOIN MEMBER_AFFILIATION_HISTORIES mah ON mah.MEMBER_ID = COALESCE((SELECT g.GUIDE_MEMBER_ID FROM SARANG_HAB_JAE_YANG g WHERE g.SARANG_ID = s.SARANG_ID AND g.IS_ACTIVE = 1 AND ROWNUM = 1), (SELECT x.INTRODUCER_MEMBER_ID FROM SARANG_INFLOW_DETAILS x WHERE x.SARANG_ID = s.SARANG_ID), s.INFLOW_MEMBER_ID) AND mah.IS_CURRENT = 1
             LEFT JOIN SARANG_HAB_JAE_YANG hj ON hj.SARANG_ID = s.SARANG_ID AND hj.IS_ACTIVE = 1
             LEFT JOIN MEMBERS gm  ON gm.MEMBER_ID  = hj.GUIDE_MEMBER_ID
             LEFT JOIN MEMBERS tcm ON tcm.MEMBER_ID = hj.TEACHER_MEMBER_ID
             LEFT JOIN MATCH_RESULT_CODES mrc ON mrc.RESULT_CODE = smh.RESULT
             LEFT JOIN MATCH_SUB_REASON_CODES msrc ON msrc.RESULT_CODE = smh.RESULT AND msrc.SUB_CODE = smh.SUB_REASON
            WHERE mah.REGION_CODE IN ({', '.join(f':{i + 1}' for i in range(n))})
              -- LAG()는 팀/날짜로 좁히기 전, 그 사람의 전체 매칭 이력을 봐야 정확함
              -- (직전 시도가 조회 범위 밖 날짜일 수 있어서) — 그래서 WHERE가 아니라
              -- 윈도우 함수 자체는 전체를 보고, 결과 필터링만 날짜로 함.
              AND smh.SARANG_ID IN (
                SELECT SARANG_ID FROM SARANG_MATCH_HISTORIES
                 WHERE MATCHED_AT >= TO_DATE(:{n + 1}, 'YYYY-MM-DD') AND MATCHED_AT < TO_DATE(:{n + 2}, 'YYYY-MM-DD') + 1
              )
            ORDER BY s.SARANG_ID, smh.MATCH_DEGREE, smh.ATTEMPT_COUNT""",
        [*regions, start_date, end_date],
    )
    # 위 서브쿼리는 "이 사람이 이 기간에 매칭 이력이 있는지"만 걸러서 SARANG_ID
    # 단위로 전체 이력을 가져옴 — LAG()가 정확해지는 대신, 화면에 낼 땐 실제
    # 날짜 범위 안에 있는 행만 다시 걸러야 함.
    rows = [r for r in rows if r['mt_date'] and start_date <= r['mt_date'] <= end_date]

    meetings = []
    for r in rows:
        outcome = ''
        if r['result']:
            outcome = _outcome_text(r)
        meetings.append({
            'meetingId': r['match_id'],
            'date': r['mt_date'] or '',
            'time': r['mt_time'] or '',
            # ✌️는 프론트가 표시할 때만 앞에 붙임 — time 자체를 건드리면 화면의
            # 시간순 정렬(localeCompare)이 이모지 때문에 깨짐.
            'isSecondMeet': r['is_second_meet'] == '1',
            'outcome': outcome,
            'place': r['match_location'] or '',
            'docId': r['sarang_id'],
            'name': r['name'] or '',
            'manager': r['manager_name'] or '',
            'guide': r['guide_name'] or '',
            'teacher': r['teacher_name'] or '',
            'approvalStatus': _APPROVAL_KO.get(r['approval_status'], ''),
        })
    # 재가 전에 반려된 합재양은 매칭 일정이 없어서 위에서 안 잡힘 — 합재양 만남 예정일로 같이 보여줌(반려 취소용, 2026-12-29)
    for r in client.query(
        f"""SELECT hj.HAB_JAE_YANG_ID, s.SARANG_ID, TO_CHAR(hj.MATCH_SCHEDULED_AT, 'YYYY-MM-DD') AS MT_DATE,
                  TO_CHAR(hj.MATCH_SCHEDULED_AT, 'HH24:MI') AS MT_TIME, hj.MATCH_LOCATION, hj.REJECT_REASON,
                  spi.NAME, im.NAME AS MANAGER_NAME, gm.NAME AS GUIDE_NAME, COALESCE(tcm.NAME, hj.TEACHER_NAME_OVERRIDE) AS TEACHER_NAME
             FROM SARANG_HAB_JAE_YANG hj
             JOIN SARANG s ON s.SARANG_ID = hj.SARANG_ID AND s.DELETED_AT IS NULL
             JOIN SARANG_PERSONAL_INFO spi ON spi.PERSONAL_INFO_ID = s.PERSONAL_INFO_ID
             JOIN MEMBERS im ON im.MEMBER_ID = s.INFLOW_MEMBER_ID
             JOIN MEMBER_AFFILIATION_HISTORIES mah ON mah.MEMBER_ID = COALESCE(hj.GUIDE_MEMBER_ID, (SELECT x.INTRODUCER_MEMBER_ID FROM SARANG_INFLOW_DETAILS x WHERE x.SARANG_ID = s.SARANG_ID), s.INFLOW_MEMBER_ID) AND mah.IS_CURRENT = 1
             LEFT JOIN MEMBERS gm  ON gm.MEMBER_ID  = hj.GUIDE_MEMBER_ID
             LEFT JOIN MEMBERS tcm ON tcm.MEMBER_ID = hj.TEACHER_MEMBER_ID
            WHERE hj.IS_ACTIVE = 1 AND hj.APPROVAL_STATUS = 'rejected'
              AND mah.REGION_CODE IN ({', '.join(f':{i + 1}' for i in range(n))})
              AND hj.MATCH_SCHEDULED_AT >= TO_DATE(:{n + 1}, 'YYYY-MM-DD') AND hj.MATCH_SCHEDULED_AT < TO_DATE(:{n + 2}, 'YYYY-MM-DD') + 1
              AND NOT EXISTS (SELECT 1 FROM SARANG_MATCH_HISTORIES x WHERE x.SARANG_ID = hj.SARANG_ID)""",
        [*regions, start_date, end_date],
    ):
        meetings.append({
            'meetingId': f"hj-{r['hab_jae_yang_id']}", 'date': r['mt_date'] or '', 'time': r['mt_time'] or '',
            'isSecondMeet': False, 'outcome': '', 'place': r['match_location'] or '', 'docId': r['sarang_id'],
            'name': r['name'] or '', 'manager': r['manager_name'] or '', 'guide': r['guide_name'] or '',
            'teacher': r['teacher_name'] or '', 'approvalStatus': '반려', 'rejectReason': r['reject_reason'] or '',
        })
    return JsonResponse({'success': True, 'meetings': meetings})


@csrf_exempt
def update_manager(request, *args, **kwargs):
    # TODO: services/main/src/routes/assets.js 의 POST /update-manager 포팅
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    return JsonResponse({"error": "not_implemented", "source": "services/main/src/routes/assets.js"}, status=501)


@csrf_exempt
def update_prospect_info(request, *args, **kwargs):
    # TODO: services/main/src/routes/assets.js 의 POST /update-prospect-info 포팅
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    return JsonResponse({"error": "not_implemented", "source": "services/main/src/routes/assets.js"}, status=501)


@csrf_exempt
def search_prospects(request, *args, **kwargs):
    # TODO: services/main/src/routes/assets.js 의 POST /search-prospects 포팅
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    return JsonResponse({"error": "not_implemented", "source": "services/main/src/routes/assets.js"}, status=501)


def _outcome_text(r, with_delay_reason=False):
    """매칭 결과 표시 문구 — 사유가 있으면 사유(❌경계취소). 밀림은 화면이 '❌밀림' 문구로 카드를 나누니(MatchingScreen
    POSTPONE_MARKERS) 그대로 두고, 로그 줄에서만 사유를 괄호로(❌밀림(교사못구함)) — 2026-11-20 밀림 사유 추가."""
    icon = _MATCH_RESULT_ICON.get(r['result'], '')
    if r['result'] in ('DELAY', 'SECOND_MEET'):  # 2차만남(단기/장기)도 '⭕️2차만남' 문구 유지 — 카드 나누는 마커
        sub = r.get('sub_reason_label')
        return f"{icon}{r['result_label']}" + (f'({sub})' if with_delay_reason and sub else '')
    return f"{icon}{r['sub_reason_label'] or r['result_label']}"


# 프론트가 보내는 한글 세부사유(reasonType) → (MATCH_RESULT_CODES.RESULT_CODE,
# MATCH_SUB_REASON_CODES.SUB_CODE). sql/11_match_result_codes.sql의 LABEL과 1:1.
_RESULT_SUB_REASON_MAP = {
    '경계취소': ('CANCEL', 'BOUNDARY_CANCEL'), '갈부취소': ('CANCEL', 'CONFLICT_CANCEL'),
    '환경취소': ('CANCEL', 'ENV_CANCEL'), '연두취소': ('CANCEL', 'CONTACT_LOST_CANCEL'),
    '환경비합': ('UNFIT', 'ENV_UNFIT'), '인성비합': ('UNFIT', 'PERSONALITY_UNFIT'),
    '정신질환': ('UNFIT', 'MENTAL_HEALTH'), '건강비합': ('UNFIT', 'HEALTH_UNFIT'),
    '경계탈락': ('DROPOUT', 'BOUNDARY_DROPOUT'), '갈부탈락': ('DROPOUT', 'CONFLICT_DROPOUT'),
    # 2026-11-25 결과 13개 목록 — 취소/탈락 구분 없이 사유가 곧 결과(새 사유는 CANCEL 아래). 위 옛 문구는 열려 있던 화면 호환
    '연락두절': ('CANCEL', 'CONTACT_LOST'), '갈급부족': ('DROPOUT', 'LACK_OF_THIRST'), '경계심': ('CANCEL', 'WARINESS'),
    '중복섭외': ('CANCEL', 'DUPLICATE_RECRUIT'), '병가': ('CANCEL', 'SICK_LEAVE'),
}
# 만났는지 물어보는 결과(2026-11-25) — 만났으면 ⭕️(탈락·비합), 안 만났으면 ❌(취소). 같은 사유 코드를 결과만 바꿔 저장
MET_ASK = {'갈급부족': ('DROPOUT', 'LACK_OF_THIRST'), '경계심': ('DROPOUT', 'WARINESS'), '중복섭외': ('DROPOUT', 'DUPLICATE_RECRUIT'),
           '정신질환': ('UNFIT', 'MENTAL_HEALTH'), '인성비합': ('UNFIT', 'PERSONALITY_UNFIT')}


def met_result(label, met):
    """환경비합은 미만남일 때 환경취소로 저장. 만남 여부가 없으면 기존 분류를 사용."""
    if label == '환경비합' and met is False:
        return ('CANCEL', 'ENV_CANCEL')
    if label not in MET_ASK or met is None:
        return _RESULT_SUB_REASON_MAP.get(label)
    return MET_ASK[label] if met else ('CANCEL', MET_ASK[label][1])


# 밀림 사유(2026-11-20) — 화면 문구 → MATCH_SUB_REASON_CODES.SUB_CODE(RESULT_CODE='DELAY'). 텔레그램 /r도 같은 순서
DELAY_REASONS = {'섭외자미룸': 'DELAY_RECRUIT_POSTPONE', '교사못구함': 'DELAY_NO_TEACHER'}
# 2차만남 단기/장기 — 입력한 사람이 고른 값(2026-11-25). 옛 기록은 날짜 간격으로 계산
SECOND_TERMS = {'단기': 'SECOND_SHORT', '장기': 'SECOND_LONG'}


@csrf_exempt
@require_jwt
@gated(lambda b: {'status': '매칭 결과 입력', 'habjaeyang': '합재양 내용 수정'}.get(str(b.get('type') or '')))
def update_match(request, *args, **kwargs):
    """매칭 화면의 다목적 업데이트 — type='status'는 결과입력(취소/비합/탈락/상담따기,
    MatchResultPopup 6옵션 중 밀림/2차만남은 /api/postpone-meeting으로 따로 감),
    type='habjaeyang'은 합재양 보기 팝업의 인라인 필드 편집(editHjField). 따기보고
    (type='ttagi')는 저장할 테이블이 아직 없어 미구현."""
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)

    body = _json_body(request)
    sarang_id = str(body.get('rowIndex') or '').strip()
    edit_type = str(body.get('type') or '')
    data = body.get('data') or {}
    if not sarang_id:
        return JsonResponse({'success': False, 'message': 'rowIndex 필요'}, status=400)

    client = DataRouterClient()

    if edit_type == 'habjaeyang':
        hj = client.query_one(
            "SELECT HAB_JAE_YANG_ID FROM SARANG_HAB_JAE_YANG WHERE SARANG_ID = :1 AND IS_ACTIVE = 1",
            [sarang_id],
        )
        if not hj:
            return JsonResponse({'success': False, 'message': '활성 합재양이 없어요'}, status=404)

        guide_name = str(data.get('guide') or '').strip()
        guide_id = None
        if guide_name:
            guide_id = _member_id_by_name(client, guide_name)
            if not guide_id:
                return JsonResponse({'success': False, 'message': f'인도자 [{guide_name}]이(가) 명단에 없어!'})
        tm_name = str(data.get('tmName') or '').strip()
        caller_id = None
        if tm_name:
            caller_id = _member_id_by_name(client, tm_name)
            if not caller_id:
                return JsonResponse({'success': False, 'message': f'티엠자 [{tm_name}]이(가) 명단에 없어!'})

        client.exec(
            """UPDATE SARANG_HAB_JAE_YANG
                 SET GUIDE_MEMBER_ID = COALESCE(:1, GUIDE_MEMBER_ID), CALLER_MEMBER_ID = COALESCE(:2, CALLER_MEMBER_ID),
                     SCHOOL_MAJOR_JOB = :3, SCHEDULE = :4, ENVIRONMENT_1Y = :5, APPLICATION_PURPOSE = :6,
                     DESIRED_IMAGE = :7, CHARACTER_NOTE = :8, ALERT_NOTE = :9, DISTANCE_BURDEN = :10,
                     QNA = :11, ETC = :12
               WHERE HAB_JAE_YANG_ID = :13""",
            [guide_id, caller_id,
             str(data.get('job') or '').strip() or None, str(data.get('schedule') or data.get('sch') or '').strip() or None,
             str(data.get('plan') or '').strip() or None, str(data.get('purpose') or '').strip() or None,
             str(data.get('trouble') or '').strip() or None, str(data.get('att') or '').strip() or None,
             str(data.get('wary') or '').strip() or None, str(data.get('dist') or '').strip() or None,
             str(data.get('qna') or '').strip() or None, str(data.get('etc') or '').strip() or None,
             hj['hab_jae_yang_id']],
        )
        if 'selfImage' in data:  # 나의 이미지 — 수정 팝업에 새로 생김. 안 보낸 구버전 화면이 비우지 않게 키가 있을 때만
            client.exec(
                "UPDATE SARANG_HAB_JAE_YANG SET SELF_IMAGE = :1 WHERE HAB_JAE_YANG_ID = :2",
                [str(data.get('selfImage') or '').strip() or None, hj['hab_jae_yang_id']],
            )
        mbti = str(data.get('mbti') or '').strip()
        if mbti:
            client.exec("UPDATE SARANG SET MBTI = :1 WHERE SARANG_ID = :2", [mbti, sarang_id])
        send_habjaeyang_to_telegram(client, sarang_id)  # 텔레그램 카드도 수정 내용으로 갱신(기존 메시지 edit)
        return JsonResponse({'success': True, 'message': '반영 완료!'})

    if edit_type != 'status':
        return JsonResponse({'success': False, 'message': f'지원 안 되는 type: {edit_type}'}, status=400)

    match_result = str(data.get('matchResult') or '').strip()
    detail = match_result
    for icon in ('❌', '⭕️', '⭕'):
        if detail.startswith(icon):
            detail = detail[len(icon):]
            break
    if detail in ('상담연결', '상담따기'):  # 상담따기는 옛 이름(10/14 상담연결로 변경) — 열려 있던 화면 호환
        result_val, sub_reason = 'CONSULT_WIN', None
    else:
        met = data.get('met')
        pair = met_result(detail, None if met is None else bool(met))
        result_val, sub_reason = pair if pair else (None, None)
    if not result_val:
        return JsonResponse({'success': False, 'message': f'알 수 없는 결과: {match_result}'}, status=400)

    try:
        ok = record_match_result(client, sarang_id, result_val, sub_reason)
    except TeacherRequired as e:
        return JsonResponse({'success': False, 'message': str(e)}, status=400)
    if not ok:
        return JsonResponse({'success': False, 'message': '진행 중인 매칭 일정이 없어요'}, status=404)
    _set_guide_leaf_from_body(client, sarang_id, result_val, data)
    return JsonResponse({'success': True, 'message': '결과가 입력됐어!'})


@csrf_exempt
@require_jwt
@gated(lambda b: '합재양 제출' if (b.get('data') or {}).get('logType') == '합재양작성' else None,
       sarang_of=lambda b: (b.get('data') or {}).get('rowIndex'))
def submit_result(request, *args, **kwargs):
    """TM 통화/진행 결과 기록. 통화 결과는 TM_LOGS(RESULT), 통화가 아닌 이벤트(문자 발송)는
    SARANG_ACTIVITY_LOGS(EVENT_TYPE)에 남김 — 두 테이블의 CHECK 제약과 1:1로 맞춘 매핑.
    logType='만남픽스'는 SARANG.STAGE 전환(합재양 작성 플로우)까지 얽혀 있어 아직 미구현."""
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)

    body = _json_body(request)
    data = body.get('data') or {}
    sarang_id = str(data.get('rowIndex') or '').strip()
    log_type = data.get('logType')
    log_content = str(data.get('logContent') or '').strip() or None
    if not sarang_id:
        return JsonResponse({'success': False, 'message': 'rowIndex 필요'}, status=400)

    sabun = request.user['sabun']
    client = DataRouterClient()

    # logContent는 이제 한글 사유 텍스트가 아니라 TM_SUB_REASON_CODES.SUB_CODE(예:
    # PERSONALITY_UNFIT)를 프론트에서 그대로 보냄 — RESULT처럼 CHECK 대신 FK로 검증됨.
    TM_RESULT = {'안받음': 'NO_ANSWER', '비합처리': 'UNFIT', '거절처리': 'REJECT', '무효처리': 'INVALID'}
    ACTIVITY_EVENT = {'선문자': '선문자발송', '안받문': '부재중문자발송'}

    if log_type in TM_RESULT:
        client.exec(
            "INSERT INTO TM_LOGS (TM_ID, SARANG_ID, CALLER_MEMBER_ID, RESULT, SUB_REASON) VALUES (:1, :2, :3, :4, :5)",
            [uuid.uuid4().hex.upper(), sarang_id, sabun, TM_RESULT[log_type], log_content],
        )
    elif log_type == '티엠예약':
        next_date = str((data.get('tmNote') or {}).get('nextCallDate') or '').strip() or None
        client.exec(
            """INSERT INTO TM_LOGS (TM_ID, SARANG_ID, CALLER_MEMBER_ID, RESULT, RESERVED_TM_AT)
               VALUES (:1, :2, :3, 'RESERVED_TM',
                       CASE WHEN :4 IS NOT NULL THEN TO_TIMESTAMP(:4, 'YYYY-MM-DD"T"HH24:MI') END)""",
            [uuid.uuid4().hex.upper(), sarang_id, sabun, next_date],
        )
    elif log_type in ACTIVITY_EVENT:
        client.exec(
            "INSERT INTO SARANG_ACTIVITY_LOGS (ACTIVITY_ID, SARANG_ID, ACTOR_MEMBER_ID, EVENT_TYPE) VALUES (:1, :2, :3, :4)",
            [uuid.uuid4().hex.upper(), sarang_id, sabun, ACTIVITY_EVENT[log_type]],
        )
    elif log_type == '만남픽스':
        client.tx([
            {'sql': "INSERT INTO TM_LOGS (TM_ID, SARANG_ID, CALLER_MEMBER_ID, RESULT) VALUES (:1, :2, :3, 'MEET_FIX')",
             'args': [uuid.uuid4().hex.upper(), sarang_id, sabun]},
            {'sql': "UPDATE SARANG SET STAGE = '만픽' WHERE SARANG_ID = :1", 'args': [sarang_id]},
        ])
    elif log_type == '합재양작성':
        hj = data.get('habjaeyang') or {}
        # guide(인도자)는 shed 경로에선 아직 안 정해짐(가챠가 나중에 결정) — 비어있으면 그냥 NULL.
        guide_id = _member_id_by_name(client, hj.get('guide'))
        caller_id = _member_id_by_name(client, hj.get('tmName'))
        mt_date = str(hj.get('mtDate') or '').strip()
        mt_time = str(hj.get('mtTime') or '').strip()
        mt_datetime = f'{mt_date}T{mt_time}' if mt_date and mt_time else None

        hj_args_common = [
            guide_id, caller_id,
            _trunc_chars(str(hj.get('path') or '').strip() or None, 50), _trunc_chars(str(hj.get('tool') or '').strip() or None, 50),
            _ox(hj.get('verbalManFix')),
            mt_datetime, mt_datetime, _trunc_chars(str(hj.get('mtPlace') or '').strip() or None, 100),
            _parse_min_label(hj.get('gwacheonMin')), _parse_transfer_label(hj.get('gwacheonTransfer')),
            _parse_min_label(hj.get('centerMin')), _parse_transfer_label(hj.get('centerTransfer')),
            _trunc_chars(str(hj.get('job') or '').strip() or None, 300), _trunc_chars(str(hj.get('sch') or '').strip() or None, 300),
            _trunc_chars(str(hj.get('plan') or '').strip() or None, 1000), _trunc_chars(str(hj.get('purpose') or '').strip() or None, 1000),
            _trunc_chars(str(hj.get('selfImage') or '').strip() or None, 1000), _trunc_chars(str(hj.get('trouble') or '').strip() or None, 1000),
            _trunc_chars(str(hj.get('att') or '').strip() or None, 1000), _trunc_chars(str(hj.get('wary') or '').strip() or None, 1000),
            _trunc_chars(str(hj.get('dist') or '').strip() or None, 1000),
            _trunc(str(hj.get('qna') or '').strip() or None, 1000), _trunc_chars(str(hj.get('etc') or '').strip() or None, 1000),
            _ox(hj.get('centerEnv')), _ox(hj.get('drug')), _ox(hj.get('mental')),
            _ox(hj.get('waryPush')) if hj.get('waryPush') else None,
        ]

        existing = client.query_one(
            "SELECT HAB_JAE_YANG_ID FROM SARANG_HAB_JAE_YANG WHERE SARANG_ID = :1 AND IS_ACTIVE = 1",
            [sarang_id],
        )
        if existing:
            hj_stmt = {
                'sql': """UPDATE SARANG_HAB_JAE_YANG
                             SET GUIDE_MEMBER_ID = :1, CALLER_MEMBER_ID = :2, ROUTE = :3, TOOL = :4, IS_VERBAL_MEET = :5,
                                 MATCH_SCHEDULED_AT = CASE WHEN :6 IS NOT NULL THEN TO_TIMESTAMP(:7, 'YYYY-MM-DD"T"HH24:MI') END,
                                 MATCH_LOCATION = :8,
                                 GWACHEON_TRAVEL_TIME = :9, GWACHEON_TRANSFER_COUNT = :10,
                                 CENTER_TRAVEL_TIME = :11, CENTER_TRANSFER_COUNT = :12,
                                 SCHOOL_MAJOR_JOB = :13, SCHEDULE = :14, ENVIRONMENT_1Y = :15, APPLICATION_PURPOSE = :16,
                                 SELF_IMAGE = :17, DESIRED_IMAGE = :18, CHARACTER_NOTE = :19, ALERT_NOTE = :20, DISTANCE_BURDEN = :21,
                                 QNA = :22, ETC = :23,
                                 HAS_CENTER_ENV = :24, IS_TAKING_MEDS = :25, HAS_MENTAL_ILLNESS = :26, ALERT_PUSH_OUT = :27,
                                 IS_HIGH3_STREET = GREATEST(IS_HIGH3_STREET, :29)
                           WHERE HAB_JAE_YANG_ID = :28""",
                # 고3 노방은 켜기만 — 작성 화면이 예전 값을 안 불러와서 다시 제출할 때 꺼지지 않게(2026-11-29)
                'args': hj_args_common + [existing['hab_jae_yang_id'], _ox(hj.get('high3Street'))],
            }
        else:
            hj_stmt = {
                'sql': """INSERT INTO SARANG_HAB_JAE_YANG
                            (HAB_JAE_YANG_ID, SARANG_ID, GUIDE_MEMBER_ID, CALLER_MEMBER_ID, ROUTE, TOOL, IS_VERBAL_MEET,
                             MATCH_SCHEDULED_AT, MATCH_LOCATION,
                             GWACHEON_TRAVEL_TIME, GWACHEON_TRANSFER_COUNT, CENTER_TRAVEL_TIME, CENTER_TRANSFER_COUNT,
                             SCHOOL_MAJOR_JOB, SCHEDULE, ENVIRONMENT_1Y, APPLICATION_PURPOSE,
                             SELF_IMAGE, DESIRED_IMAGE, CHARACTER_NOTE, ALERT_NOTE, DISTANCE_BURDEN,
                             QNA, ETC,
                             HAS_CENTER_ENV, IS_TAKING_MEDS, HAS_MENTAL_ILLNESS, ALERT_PUSH_OUT, IS_HIGH3_STREET)
                          VALUES (:1, :2, :3, :4, :5, :6, :7,
                                  CASE WHEN :8 IS NOT NULL THEN TO_TIMESTAMP(:9, 'YYYY-MM-DD"T"HH24:MI') END, :10,
                                  :11, :12, :13, :14,
                                  :15, :16, :17, :18,
                                  :19, :20, :21, :22, :23,
                                  :24, :25, :26, :27, :28, :29, :30)""",
                'args': [uuid.uuid4().hex.upper(), sarang_id] + hj_args_common + [_ox(hj.get('high3Street'))],
            }

        stmts = [
            hj_stmt,
            {'sql': "INSERT INTO SARANG_ACTIVITY_LOGS (ACTIVITY_ID, SARANG_ID, ACTOR_MEMBER_ID, EVENT_TYPE) VALUES (:1, :2, :3, '합재양작성')",
             'args': [uuid.uuid4().hex.upper(), sarang_id, sabun]},
            {'sql': "UPDATE SARANG SET STAGE = '합재양' WHERE SARANG_ID = :1", 'args': [sarang_id]},
        ]
        mbti = str(hj.get('mbti') or '').strip()
        if mbti:
            stmts.append({'sql': "UPDATE SARANG SET MBTI = :1 WHERE SARANG_ID = :2", 'args': [mbti, sarang_id]})
        gender = str(hj.get('gender') or '').strip()
        if gender:
            stmts.append({'sql': "UPDATE SARANG SET GENDER = :1 WHERE SARANG_ID = :2", 'args': [gender, sarang_id]})
        near_st = str(hj.get('nearSt') or '').strip()
        if near_st:
            stmts.append({
                'sql': """UPDATE SARANG_PERSONAL_INFO SET RESIDENCE_STATION = :1
                           WHERE PERSONAL_INFO_ID = (SELECT PERSONAL_INFO_ID FROM SARANG WHERE SARANG_ID = :2)""",
                'args': [near_st, sarang_id],
            })
        client.tx(stmts)
        try:
            send_habjaeyang_to_telegram(client, sarang_id)
        except Exception:
            logging.getLogger('api.views.assets').warning('[submit_result] telegram send failed', exc_info=True)
    else:
        return JsonResponse({'success': False, 'message': f'아직 지원 안 되는 처리예요: {log_type}'}, status=400)

    if log_type in TM_RESULT or log_type == '티엠예약':
        for group in shed_groups_for_sarang(client, sarang_id):
            try:
                refresh_shed_tm(client, group)
                refresh_shed_sched(client, group)
            except Exception:
                logging.getLogger('api.views.assets').warning('[submit_result] shed dashboard refresh failed', exc_info=True)

    return JsonResponse({'success': True})


@csrf_exempt
@require_jwt
@gated(lambda b: '매칭 결과 삭제' if b.get('source') == 'match' else None)
def delete_log(request, *args, **kwargs):
    """TM 로그 한 줄 삭제("되돌리기"/개별 로그 × 버튼 공용). 만남픽스(RESULT='MEET_FIX')
    로그를 지우면 SARANG.STAGE도 그 이전 단계('티엠')로 되돌림 — 안 그러면 로그는
    없어졌는데 STAGE만 '만픽'에 남아서 화면엔 계속 "종료" 처리된 채로 보이게 됨."""
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)

    body = _json_body(request)
    sarang_id = str(body.get('rowIndex') or '').strip()
    log_id = str(body.get('id') or '').strip()
    source = body.get('source') or 'tm'
    if not sarang_id or not log_id:
        return JsonResponse({'success': False, 'message': 'rowIndex/id 필요'}, status=400)

    client = DataRouterClient()
    if source == 'tm':
        row = client.query_one("SELECT RESULT FROM TM_LOGS WHERE TM_ID = :1 AND SARANG_ID = :2", [log_id, sarang_id])
        if not row:
            return JsonResponse({'success': False, 'message': '로그를 찾을 수 없어요'}, status=404)
        stmts = [{'sql': "DELETE FROM TM_LOGS WHERE TM_ID = :1", 'args': [log_id]}]
        if row['result'] == 'MEET_FIX':
            stmts.append({'sql': "UPDATE SARANG SET STAGE = '티엠' WHERE SARANG_ID = :1", 'args': [sarang_id]})
        client.tx(stmts)
        for group in shed_groups_for_sarang(client, sarang_id):
            try:
                refresh_shed_tm(client, group)
                refresh_shed_sched(client, group)
            except Exception:
                logging.getLogger('api.views.assets').warning('[delete_log] shed dashboard refresh failed', exc_info=True)
    elif source == 'match':
        # 매칭결과 로그는 SARANG_MATCH_HISTORIES 행 자체(만남 일정) 삭제가 아니라
        # 입력된 결과만 되돌림 — 그 행은 날짜/장소/교사 정보도 같이 들고 있음.
        # 그 결과로 생긴 다음 시도(결과 전)도 같이 지움 — 안 지우면 열린 시도가 2개가 됨(홍성준 건, 2026-12-01).
        row = client.query_one(
            """SELECT MATCH_ID, MATCH_DEGREE D, ATTEMPT_COUNT N,
                      (SELECT COUNT(*) FROM SARANG_MATCH_HISTORIES x WHERE x.SARANG_ID = smh.SARANG_ID AND x.RESULT IS NOT NULL
                          AND (x.MATCH_DEGREE > smh.MATCH_DEGREE OR (x.MATCH_DEGREE = smh.MATCH_DEGREE AND x.ATTEMPT_COUNT > smh.ATTEMPT_COUNT))) AS LATER
                 FROM SARANG_MATCH_HISTORIES smh WHERE MATCH_ID = :1 AND SARANG_ID = :2 AND RESULT IS NOT NULL""",
            [log_id, sarang_id],
        )
        if not row:
            return JsonResponse({'success': False, 'message': '로그를 찾을 수 없어요'}, status=404)
        if row['later'] != '0':
            return JsonResponse({'success': False, 'message': '뒤에 입력된 결과가 있어요. 가장 최근 결과부터 지워주세요'}, status=409)
        _reopen_match(client, sarang_id, row, member_name(client, request.user['sabun']))
    else:
        affected = client.exec(
            "DELETE FROM SARANG_ACTIVITY_LOGS WHERE ACTIVITY_ID = :1 AND SARANG_ID = :2", [log_id, sarang_id]
        )
        if not affected:
            return JsonResponse({'success': False, 'message': '로그를 찾을 수 없어요'}, status=404)
        for group in shed_groups_for_sarang(client, sarang_id):
            try:
                refresh_shed_unified(client, group)
                refresh_shed_tm(client, group)
            except Exception:
                logging.getLogger('api.views.assets').warning('[delete_log] shed dashboard refresh failed', exc_info=True)

    return JsonResponse({'success': True})


@csrf_exempt
@require_jwt
def toggle_hj_status(request, *args, **kwargs):
    """합재양 답장/창개설 토글 — 매칭 절대 지켜! 카드의 💬/🚪 버튼."""
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)

    body = _json_body(request)
    sarang_id = str(body.get('docId') or '').strip()
    field = str(body.get('field') or '')
    if not sarang_id or field not in ('replied', 'windowOpened'):
        return JsonResponse({'success': False, 'message': 'invalid request'}, status=400)

    client = DataRouterClient()
    new_val = _toggle_hj_field(client, sarang_id, 'HAS_REPLIED' if field == 'replied' else 'IS_WINDOW_OPENED')
    if new_val is None:
        return JsonResponse({'success': False, 'message': '활성 합재양 없음'}, status=404)

    try:
        send_habjaeyang_to_telegram(client, sarang_id)
    except Exception:
        logging.getLogger('api.views.assets').warning('[toggle_hj_status] telegram refresh failed', exc_info=True)

    return JsonResponse({'success': True, 'value': bool(new_val)})


def _toggle_hj_field(client, sarang_id, col):
    """toggle_hj_status(앱 UI)와 텔레그램 인라인 버튼(💬 답장/🚪 창개설)이 공유하는 토글 본체.
    반환: 활성 합재양이 없으면 None, 있으면 새 값(0/1)."""
    cur = client.query_one(
        f"SELECT {col} AS V FROM SARANG_HAB_JAE_YANG WHERE SARANG_ID = :1 AND IS_ACTIVE = 1",
        [sarang_id],
    )
    if not cur:
        return None
    new_val = 0 if cur['v'] == '1' else 1
    client.exec(
        f"UPDATE SARANG_HAB_JAE_YANG SET {col} = :1 WHERE SARANG_ID = :2 AND IS_ACTIVE = 1",
        [new_val, sarang_id],
    )
    return new_val


_HJ_SELECT_COLS = {
    'gwacheonMin': ('GWACHEON_TRAVEL_TIME', _parse_min_label), 'gwacheonTransfer': ('GWACHEON_TRANSFER_COUNT', _parse_transfer_label),
    'centerMin': ('CENTER_TRAVEL_TIME', _parse_min_label), 'centerTransfer': ('CENTER_TRANSFER_COUNT', _parse_transfer_label),
    'waryPush': ('ALERT_PUSH_OUT', lambda v: _ox(v) if v else None),
}


@csrf_exempt
@require_jwt
@gated(lambda b: '매칭 날짜 수정' if b.get('type') == 'date' else None)
def edit_match(request, *args, **kwargs):
    """매칭 절대 지켜! 카드의 날짜수정/섭외자·인도자수정/교사입력 액션. type별 분기는
    MatchingScreen.vue의 editMatchAction/editSubName/editGuideName/handleTeacherSubmit과 1:1."""
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)

    body = _json_body(request)
    sarang_id = str(body.get('rowIndex') or '').strip()
    edit_type = str(body.get('type') or '')
    value = body.get('value')
    if not sarang_id or not edit_type:
        return JsonResponse({'success': False, 'message': 'rowIndex/type 필요'}, status=400)

    client = DataRouterClient()
    hj = client.query_one(
        "SELECT HAB_JAE_YANG_ID FROM SARANG_HAB_JAE_YANG WHERE SARANG_ID = :1 AND IS_ACTIVE = 1",
        [sarang_id],
    )
    if not hj:
        return JsonResponse({'success': False, 'message': '활성 합재양이 없어요'}, status=404)
    hj_id = hj['hab_jae_yang_id']

    if edit_type == 'teacher':
        raw = str(value or '').strip()
        is_other_region = raw.endswith('(타지역)')
        teacher_name = raw[:-5].strip() if is_other_region else raw.split('(')[0].strip()
        teacher_id, override = None, None
        if teacher_name and teacher_name != '-':
            if is_other_region:
                override = raw
            else:
                teacher_id = _member_id_by_name(client, teacher_name)
                if not teacher_id:
                    return JsonResponse({'success': False, 'message': f'사용자 [{teacher_name}] 명단에 없어!'})
        client.exec(
            "UPDATE SARANG_HAB_JAE_YANG SET TEACHER_MEMBER_ID = :1, TEACHER_NAME_OVERRIDE = :2 WHERE HAB_JAE_YANG_ID = :3",
            [teacher_id, override, hj_id],
        )
    elif edit_type == 'date':
        # get-assets는 재가 이후(SARANG_MATCH_HISTORIES 행이 생긴 뒤)엔 표시 날짜를
        # 그 최신 시도 행에서 가져옴 — SARANG_HAB_JAE_YANG.MATCH_SCHEDULED_AT만 고치면
        # 화면엔 반영 안 됨. 열린(RESULT IS NULL) 시도가 있으면 그걸, 없으면(재가 전)
        # 합재양의 최초 일정을 고침.
        dt = str(value or '').replace('T', ' ')[:16]
        open_match = client.query_one(
            """SELECT MATCH_ID FROM SARANG_MATCH_HISTORIES WHERE SARANG_ID = :1 AND RESULT IS NULL
                ORDER BY MATCH_DEGREE DESC, ATTEMPT_COUNT DESC FETCH FIRST 1 ROWS ONLY""",
            [sarang_id],
        )
        if open_match:
            client.exec(
                "UPDATE SARANG_MATCH_HISTORIES SET MATCHED_AT = TO_TIMESTAMP(:1, 'YYYY-MM-DD HH24:MI') WHERE MATCH_ID = :2",
                [dt, open_match['match_id']],
            )
        else:
            client.exec(
                "UPDATE SARANG_HAB_JAE_YANG SET MATCH_SCHEDULED_AT = TO_TIMESTAMP(:1, 'YYYY-MM-DD HH24:MI') WHERE HAB_JAE_YANG_ID = :2",
                [dt, hj_id],
            )
    elif edit_type == 'subGuide':
        parts = str(value or '').split(',')
        sub_name = parts[0].strip() if parts else ''
        guide_name = parts[1].strip() if len(parts) > 1 else ''
        if sub_name:
            old = client.query_one(
                """SELECT spi.NAME FROM SARANG s JOIN SARANG_PERSONAL_INFO spi ON spi.PERSONAL_INFO_ID = s.PERSONAL_INFO_ID
                    WHERE s.SARANG_ID = :1""", [sarang_id],
            )
            client.exec(
                """UPDATE SARANG_PERSONAL_INFO SET NAME = :1
                    WHERE PERSONAL_INFO_ID = (SELECT PERSONAL_INFO_ID FROM SARANG WHERE SARANG_ID = :2)""",
                [sub_name, sarang_id],
            )
            # 전도팀장 취합방에 알림(2026-12-26)
            notify_name_change(client, sarang_id, old and old['name'], sub_name, member_name(client, request.user['sabun']))
        elif guide_name:
            guide_id = _member_id_by_name(client, guide_name)
            if not guide_id:
                return JsonResponse({'success': False, 'message': f'사용자 [{guide_name}] 명단에 없어!'})
            client.exec(
                "UPDATE SARANG_HAB_JAE_YANG SET GUIDE_MEMBER_ID = :1 WHERE HAB_JAE_YANG_ID = :2",
                [guide_id, hj_id],
            )
    elif edit_type == 'gender':
        client.exec("UPDATE SARANG SET GENDER = :1 WHERE SARANG_ID = :2", [str(value or '').strip() or None, sarang_id])
    elif edit_type == 'age':
        client.exec("UPDATE SARANG SET AGE = :1 WHERE SARANG_ID = :2", [str(value or '').strip() or None, sarang_id])
    elif edit_type == 'residence':
        client.exec(
            """UPDATE SARANG_PERSONAL_INFO SET RESIDENCE_STATION = :1
                WHERE PERSONAL_INFO_ID = (SELECT PERSONAL_INFO_ID FROM SARANG WHERE SARANG_ID = :2)""",
            [str(value or '').strip() or None, sarang_id],
        )
    elif edit_type == 'phone':
        phone = str(value or '').strip()
        phone_digits = re.sub(r'\D', '', phone)
        client.exec(
            """UPDATE SARANG_PERSONAL_INFO SET PHONE = :1, PHONE_NORMALIZED = :2
                WHERE PERSONAL_INFO_ID = (SELECT PERSONAL_INFO_ID FROM SARANG WHERE SARANG_ID = :3)""",
            [phone, phone_digits, sarang_id],
        )
    elif edit_type in ('path', 'tool'):
        # 합재양의 섭외경로/섭외도구 — 수정 화면의 select(작성 폼과 같은 선택지)
        client.exec(
            f"UPDATE SARANG_HAB_JAE_YANG SET {'ROUTE' if edit_type == 'path' else 'TOOL'} = :1 WHERE SARANG_ID = :2 AND IS_ACTIVE = 1",
            [_trunc_chars(str(value or '').strip() or None, 50), sarang_id],
        )
    elif edit_type in _HJ_SELECT_COLS:
        # 합재양 보기의 과천·센터 시간/환승, 경계 밀어내기 O/X select — 작성 폼과 같은 라벨로 받음
        col, parse = _HJ_SELECT_COLS[edit_type]
        client.exec(f"UPDATE SARANG_HAB_JAE_YANG SET {col} = :1 WHERE HAB_JAE_YANG_ID = :2", [parse(value), hj_id])
    else:
        return JsonResponse({'success': False, 'message': f'지원 안 되는 type: {edit_type}'})

    if edit_type in ('teacher', 'date', 'subGuide'):
        try:
            refresh_matching_dashboard_for_sarang(client, sarang_id)
        except Exception:
            logging.getLogger('api.views.assets').warning('[edit_match] matching dashboard refresh failed', exc_info=True)

    if edit_type in ('date', 'subGuide', 'gender', 'age', 'residence', 'phone', 'path', 'tool', *_HJ_SELECT_COLS):
        # 이 필드들은 찾기현황판 채팅방에 올라간 개별 합재양 카드 본문에도 그대로
        # 나오는데(이름/성별/나이/연락처/거주지/매칭일시), 여기서 갱신 안 하면 카드는
        # 수정 전 값으로 영영 고정되고 찾기현황판 목록(항상 최신 DB에서 다시 그림)만
        # 최신값을 보여줘서 목록의 링크를 눌러도 옛날 카드가 뜨는 불일치가 생김
        # (teacher는 카드 본문에 없는 필드라 제외 — 매칭현황판만 갱신하면 충분).
        try:
            send_habjaeyang_to_telegram(client, sarang_id, refresh_dashboard=False)
        except Exception:
            logging.getLogger('api.views.assets').warning('[edit_match] habjaeyang card refresh failed', exc_info=True)

    return JsonResponse({'success': True, 'message': '반영 완료!'})


def _set_habjaeyang_approval(client, sarang_id, sabun, enum_val, reason=None):
    """합재양 재가/반려 처리 본체 — update_approval(앱 UI)과 텔레그램 인라인 버튼(🛡️ 재가)이 공유.
    반환: hj row가 없으면 None, 처리했으면 {'habJaeYangId': ...}."""
    hj = client.query_one(
        "SELECT HAB_JAE_YANG_ID, HAS_REPLIED, IS_WINDOW_OPENED, GUIDE_MEMBER_ID, ROUTE, TOOL "
        "FROM SARANG_HAB_JAE_YANG WHERE SARANG_ID = :1 AND IS_ACTIVE = 1",
        [sarang_id],
    )
    if not hj:
        return None
    if enum_val == 'approved' and (hj['has_replied'] != '1' or hj['is_window_opened'] != '1'):
        return {'blocked': 'reply_or_window_missing'}

    event_type = '재가처리' if enum_val == 'approved' else '반려처리'
    stmts = [
        {'sql': "UPDATE SARANG_HAB_JAE_YANG SET APPROVAL_STATUS = :1, REJECT_REASON = :2 WHERE HAB_JAE_YANG_ID = :3",
         'args': [enum_val, reason or None, hj['hab_jae_yang_id']]},
        {'sql': "INSERT INTO SARANG_ACTIVITY_LOGS (ACTIVITY_ID, SARANG_ID, ACTOR_MEMBER_ID, EVENT_TYPE, CONTENT) VALUES (:1, :2, :3, :4, :5)",
         'args': [uuid.uuid4().hex.upper(), sarang_id, sabun, event_type, reason or None]},
    ]
    if enum_val == 'approved':
        stmts.append({'sql': "UPDATE SARANG SET STAGE = '재가' WHERE SARANG_ID = :1", 'args': [sarang_id]})
        # 재가 시점에 1차 매칭 시도 행을 만들어둠(합재양에 적힌 만남 일정을 그대로 시드) —
        # 결과입력/날짜수정/교사배정이 여기부터 이 행을 갱신하며 진행됨.
        existing_match = client.query_one(
            "SELECT MATCH_ID FROM SARANG_MATCH_HISTORIES WHERE SARANG_ID = :1", [sarang_id]
        )
        if not existing_match:
            # MATCH_SCHEDULED_AT은 TIMESTAMP라 go-ora로 조회한 문자열을 그대로 다시
            # 바인딩하면 ORA-01843이 남 — INSERT...SELECT로 DB 안에서 직접 복사.
            stmts.append({
                'sql': """INSERT INTO SARANG_MATCH_HISTORIES
                            (MATCH_ID, SARANG_ID, MATCH_DEGREE, ATTEMPT_COUNT, MATCHED_AT, MATCH_LOCATION, STATUS)
                          SELECT :1, SARANG_ID, 1, 1, COALESCE(MATCH_SCHEDULED_AT, SYSTIMESTAMP), MATCH_LOCATION, 'SCHEDULED'
                            FROM SARANG_HAB_JAE_YANG WHERE HAB_JAE_YANG_ID = :2""",
                'args': [uuid.uuid4().hex.upper(), hj['hab_jae_yang_id']],
            })
    client.tx(stmts)
    return {'habJaeYangId': hj['hab_jae_yang_id']}


def _cancel_habjaeyang_rejection(client, sarang_id, sabun):
    """반려 취소(2026-12-29) — 재가 전(대기)으로 되돌려 다시 재가/반려할 수 있게. 반려 이력(반려처리 로그)은 남김.
    막히면 안내 문구, 되면 None."""
    hj = client.query_one(
        "SELECT HAB_JAE_YANG_ID, APPROVAL_STATUS, REJECT_REASON FROM SARANG_HAB_JAE_YANG WHERE SARANG_ID = :1 AND IS_ACTIVE = 1", [sarang_id],
    )
    if not hj or hj['approval_status'] != 'rejected':
        return '반려된 합재양이 아니에요'
    client.exec("UPDATE SARANG_HAB_JAE_YANG SET APPROVAL_STATUS = 'pending', REJECT_REASON = NULL WHERE HAB_JAE_YANG_ID = :1",
                [hj['hab_jae_yang_id']])
    notify_unreject(client, sarang_id, hj['reject_reason'], member_name(client, sabun))
    return None


def _cancel_habjaeyang_approval(client, sarang_id, sabun):
    """재가 취소(잘못 눌렀을 때, 2026-12-01) — 재가 전(대기)으로 되돌리고 재가 때 만든 매칭 시도도 지움.
    매칭 결과가 하나라도 들어갔으면 막음(이미 진행된 건). 막히면 안내 문구, 되면 None."""
    hj = client.query_one(
        "SELECT HAB_JAE_YANG_ID, APPROVAL_STATUS FROM SARANG_HAB_JAE_YANG WHERE SARANG_ID = :1 AND IS_ACTIVE = 1", [sarang_id],
    )
    if not hj or hj['approval_status'] != 'approved':
        return '재가된 합재양이 아니에요'
    done = client.query_one(
        "SELECT COUNT(*) AS N FROM SARANG_MATCH_HISTORIES WHERE SARANG_ID = :1 AND RESULT IS NOT NULL", [sarang_id],
    )
    if done and done['n'] != '0':
        return '이미 매칭 결과가 입력된 건이라 재가 취소할 수 없어요'
    client.tx([
        {'sql': "UPDATE SARANG_HAB_JAE_YANG SET APPROVAL_STATUS = 'pending', REJECT_REASON = NULL WHERE HAB_JAE_YANG_ID = :1",
         'args': [hj['hab_jae_yang_id']]},
        {'sql': "DELETE FROM SARANG_MATCH_HISTORIES WHERE SARANG_ID = :1 AND RESULT IS NULL", 'args': [sarang_id]},
        {'sql': "UPDATE SARANG SET STAGE = '합재양' WHERE SARANG_ID = :1 AND STAGE = '재가'", 'args': [sarang_id]},
        # 재가 집계(일일보고·현황판·ERP)가 이 로그로 세므로 남기면 재가로 계속 잡힘
        {'sql': "DELETE FROM SARANG_ACTIVITY_LOGS WHERE SARANG_ID = :1 AND EVENT_TYPE = '재가처리'", 'args': [sarang_id]},
    ])
    logging.getLogger('api.views.assets').info('[approval] 재가 취소 sarang=%s by=%s', sarang_id, sabun)
    return None


@csrf_exempt
@require_jwt
@gated(lambda b: {'재가': '합재양 재가', '반려': '합재양 반려', '재가취소': '합재양 재가 취소', '반려취소': '합재양 반려 취소'}.get(str(b.get('status') or '').strip()))
def update_approval(request, *args, **kwargs):
    """합재양 재가/반려 처리 — 매칭 절대 지켜! 🔒 버튼 뒤의 결정 팝업(showApprDecisionPopup)."""
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)

    body = _json_body(request)
    sarang_id = str(body.get('rowIndex') or '').strip()
    status_ko = str(body.get('status') or '').strip()
    reason = str(body.get('reason') or '').strip()[:500]
    status_map = {'재가': 'approved', '반려': 'rejected', '재가취소': 'pending', '반려취소': 'unreject'}
    enum_val = status_map.get(status_ko)
    if not sarang_id or not enum_val:
        return JsonResponse({'success': False, 'message': 'rowIndex, status 필요'}, status=400)

    sabun = request.user['sabun']
    client = DataRouterClient()
    if enum_val == 'unreject':  # 반려 취소(2026-12-29) — 재가 대기로
        msg = _cancel_habjaeyang_rejection(client, sarang_id, sabun)
        if msg:
            return JsonResponse({'success': False, 'message': msg}, status=400)
        refresh_telegram_after_approval(client, sarang_id, True)
        return JsonResponse({'success': True, 'message': '반려 취소 완료! 재가 대기로 돌아갔어요'})
    if enum_val == 'pending':
        msg = _cancel_habjaeyang_approval(client, sarang_id, sabun)
        if msg:
            return JsonResponse({'success': False, 'message': msg}, status=400)
        refresh_telegram_after_approval(client, sarang_id, True)  # 매칭 현황판 등에서도 빠져야 해서 재가 때처럼 전부 갱신
        return JsonResponse({'success': True, 'message': '재가 취소 완료! 다시 재가할 수 있어요'})
    result = _set_habjaeyang_approval(client, sarang_id, sabun, enum_val, reason)
    if result is None:
        return JsonResponse({'success': False, 'message': '활성 합재양이 없어요'}, status=404)
    if result.get('blocked'):
        return JsonResponse({
            'success': False,
            'message': result.get('message') or '답장과 전봇대 등록을 먼저 완료해야 재가할 수 있어요',
        }, status=400)

    refresh_telegram_after_approval(client, sarang_id, enum_val == 'approved')
    return JsonResponse({'success': True, 'message': f'{status_ko} 처리 완료!'})


def refresh_telegram_after_approval(client, sarang_id, approved):
    """재가/반려 뒤 텔레그램 갱신 — 합재양 카드 + (재가면) 매칭 현황판·일일보고 추수·shed 현황판.
    update_approval과 ERP '텔레그램 다시 올리기'(DB는 이미 처리된 건)가 공유. 실패해도 다음 것은 계속."""
    log = logging.getLogger('api.views.assets')
    try:
        send_habjaeyang_to_telegram(client, sarang_id)
    except Exception:
        log.warning('[approval] telegram refresh failed', exc_info=True)
    if not approved:
        return
    try:
        refresh_matching_dashboard_for_sarang(client, sarang_id)
    except Exception:
        log.warning('[approval] matching dashboard refresh failed', exc_info=True)
    try:
        refresh_team_stats_for_sarang(client, sarang_id)
    except Exception:
        log.warning('[approval] team stats refresh failed', exc_info=True)
    for group in shed_groups_for_sarang(client, sarang_id):
        try:
            refresh_shed_unified(client, group)
            refresh_shed_tm(client, group)
        except Exception:
            log.warning('[approval] shed dashboard refresh failed', exc_info=True)


# 매칭 결과 → SARANG.STAGE 진행. 실제로 만난 결과(비합/탈락/2차만남)는 '매칭', 상담따기는 '상따'.
# 취소/밀림은 안 만난 거라 그대로. 이미 더 뒤 단계면 안 내림(재가 이전 단계에서만 올림)
_MATCH_STAGE = {'UNFIT': '매칭', 'DROPOUT': '매칭', 'SECOND_MEET': '매칭', 'CONSULT_WIN': '상따'}
_STAGES_BEFORE = {'매칭': ('유입', '티엠', '만픽', '합재양', '재가'), '상따': ('유입', '티엠', '만픽', '합재양', '재가', '매칭')}


def _match_stage_stmt(sarang_id, result_code):
    stage = _MATCH_STAGE.get(result_code)
    if not stage:
        return None
    before = _STAGES_BEFORE[stage]
    marks = ', '.join(f':{i + 3}' for i in range(len(before)))
    return {'sql': f"UPDATE SARANG SET STAGE = :1 WHERE SARANG_ID = :2 AND STAGE IN ({marks})",
            'args': [stage, sarang_id, *before]}


class TeacherRequired(Exception):
    """만남(⭕️) 결과인데 교사가 안 들어간 건 — 교사 먼저 입력하게(2026-12-02, 결과 먼저 넣으면 /t가 열린 매칭을 못 찾음)."""


class PastDelayDate(Exception):
    """밀림인데 밀린 날짜가 오늘보다 과거 — 반영 안 함(2026-12-26)."""


PAST_DELAY_MSG = '밀린 날짜가 지난 날짜예요. 오늘 이후 날짜로 입력해주세요'


def check_delay_date(log_type, new_date):
    """밀림 날짜(YYYY-MM-DD…)가 오늘(한국)보다 앞이면 PastDelayDate. 미정·2차만남은 그대로."""
    day = (new_date or '').replace('T', ' ')[:10]
    if log_type == '밀림처리' and len(day) == 10 and day < timezone.localdate().isoformat():
        raise PastDelayDate(PAST_DELAY_MSG)


_MET_RESULTS = ('UNFIT', 'DROPOUT', 'SECOND_MEET', 'CONSULT_WIN')
TEACHER_REQUIRED_MSG = '교사가 아직 입력 안 됐어요. 교사를 먼저 입력하고 결과를 넣어주세요'


def _require_teacher(client, sarang_id, result_val):
    if result_val not in _MET_RESULTS:
        return
    row = client.query_one(
        """SELECT CASE WHEN hj.TEACHER_MEMBER_ID IS NOT NULL OR hj.TEACHER_NAME_OVERRIDE IS NOT NULL
                         OR EXISTS (SELECT 1 FROM SARANG_MATCH_HISTORIES x WHERE x.SARANG_ID = hj.SARANG_ID
                                     AND x.RESULT IS NULL AND x.TEACHER_MEMBER_ID IS NOT NULL) THEN 1 ELSE 0 END AS OK
             FROM SARANG_HAB_JAE_YANG hj WHERE hj.SARANG_ID = :1 AND hj.IS_ACTIVE = 1""",
        [sarang_id],
    )
    if row and row['ok'] != '1':
        raise TeacherRequired(TEACHER_REQUIRED_MSG)


def record_match_result(client, sarang_id, result_val, sub_reason):
    """열린(RESULT IS NULL) 매칭 시도에 최종 결과(취소/비합/탈락/상담따기)를 기록 — 웹 결과입력과 텔레그램(/r_)이 공유.
    열린 시도가 없으면 False."""
    cur = client.query_one(
        """SELECT MATCH_ID FROM SARANG_MATCH_HISTORIES WHERE SARANG_ID = :1 AND RESULT IS NULL
            ORDER BY MATCH_DEGREE DESC, ATTEMPT_COUNT DESC FETCH FIRST 1 ROWS ONLY""",
        [sarang_id],
    )
    if not cur:
        return False
    _require_teacher(client, sarang_id, result_val)
    stmts = [{'sql': "UPDATE SARANG_MATCH_HISTORIES SET RESULT = :1, SUB_REASON = :2, STATUS = 'FINISHED' WHERE MATCH_ID = :3",
              'args': [result_val, sub_reason, cur['match_id']]}]
    stage_stmt = _match_stage_stmt(sarang_id, result_val)
    if stage_stmt:
        stmts.append(stage_stmt)
    client.tx(stmts)
    finish_result_edit(client, cur['match_id'])  # 결과 수정 중이던 건이면 취합방 알림을 '이전 → 새 결과'로
    try:
        refresh_matching_dashboard_for_sarang(client, sarang_id)
    except Exception:
        logging.getLogger('api.views.assets').warning(
            '[record_match_result] matching dashboard refresh failed', exc_info=True,
        )
    return True


def set_guide_leaf(client, sarang_id, joined):
    """인도잎 투입 O/X(2026-12-22) — 가장 최근에 결과가 들어간 만남(⭕️) 시도에 기록. 웹 결과입력과 텔레그램 /r이 공유.
    만남 결과가 없으면 False."""
    row = client.query_one(
        f"""SELECT MATCH_ID FROM SARANG_MATCH_HISTORIES WHERE SARANG_ID = :1 AND RESULT IN {_MET_RESULTS!r}
             ORDER BY MATCH_DEGREE DESC, ATTEMPT_COUNT DESC FETCH FIRST 1 ROWS ONLY""",
        [sarang_id],
    )
    if not row:
        return False
    client.exec("UPDATE SARANG_MATCH_HISTORIES SET GUIDE_LEAF_JOINED = :1 WHERE MATCH_ID = :2", [1 if joined else 0, row['match_id']])
    return True


def _set_guide_leaf_from_body(client, sarang_id, result_code, body):
    """웹 결과입력이 guideLeaf(true/false)를 보냈고 만남 결과면 저장 — 안 보낸 옛 화면은 그대로."""
    leaf = body.get('guideLeaf')
    if leaf is not None and result_code in _MET_RESULTS:
        set_guide_leaf(client, sarang_id, bool(leaf))


def _reopen_match(client, sarang_id, row, actor=None):
    """결과가 들어간 시도(row: match_id·d·n)를 결과 전으로 되돌리고, 그 결과로 생긴 다음 시도(결과 전)는 지움
    — 밀림이면 같은 차수 다음 시도, 2차만남이면 다음 차수. /r 결과 수정과 웹 로그 삭제가 공유."""
    d, n = int(row['d']), int(row['n'])
    notify_result_edit(client, sarang_id, row['match_id'], actor)  # 전도팀장 취합방 알림(2026-12-26) — 지우기 전에 라벨을 읽음
    client.tx([
        {'sql': """DELETE FROM SARANG_MATCH_HISTORIES WHERE SARANG_ID = :1 AND RESULT IS NULL
                      AND (MATCH_DEGREE > :2 OR (MATCH_DEGREE = :3 AND ATTEMPT_COUNT > :4))""", 'args': [sarang_id, d, d, n]},
        {'sql': "UPDATE SARANG_MATCH_HISTORIES SET RESULT = NULL, SUB_REASON = NULL, STATUS = 'SCHEDULED' WHERE MATCH_ID = :1",
         'args': [row['match_id']]},
    ])


def reopen_last_result(client, sarang_id, actor=None):
    """가장 최근에 입력된 결과를 되돌림(텔레그램 /r 결과 수정, 2026-11-27) — 그 결과로 생긴 다음 시도(밀림·2차만남, 아직 결과 전)는 지우고
    그 시도를 결과 전으로. 되돌린 결과 라벨, 결과가 없으면 None. 단계(매칭·상따)는 되돌리지 않음."""
    last = client.query_one(
        """SELECT smh.MATCH_ID, smh.MATCH_DEGREE D, smh.ATTEMPT_COUNT N, smh.RESULT, COALESCE(msrc.LABEL, mrc.LABEL) AS LABEL
             FROM SARANG_MATCH_HISTORIES smh
             LEFT JOIN MATCH_RESULT_CODES mrc ON mrc.RESULT_CODE = smh.RESULT
             LEFT JOIN MATCH_SUB_REASON_CODES msrc ON msrc.RESULT_CODE = smh.RESULT AND msrc.SUB_CODE = smh.SUB_REASON
            WHERE smh.SARANG_ID = :1 AND smh.RESULT IS NOT NULL
            ORDER BY smh.MATCH_DEGREE DESC, smh.ATTEMPT_COUNT DESC FETCH FIRST 1 ROWS ONLY""",
        [sarang_id],
    )
    if not last:
        return None
    _reopen_match(client, sarang_id, last, actor)
    try:
        refresh_matching_dashboard_for_sarang(client, sarang_id)
    except Exception:
        logging.getLogger('api.views.assets').warning('[reopen_last_result] matching dashboard refresh failed', exc_info=True)
    return last['label'] or last['result']


def record_postpone(client, sarang_id, log_type, new_date, sabun, reason='', sub_reason=None):
    """밀림처리/2차만남 — 열린 시도를 마무리하고 다음 시도 행 추가(new_date 'YYYY-MM-DD HH:MM' 또는 미정/빈값).
    웹(postpone_meeting)과 텔레그램(/r_)이 공유. 열린 시도가 없으면 False.
    밀림인데 같은 날 시간만 바뀐 거면 밀림으로 안 남기고 그 시도의 시간만 고치고 'time' 반환(2026-12-02 사용자 결정).
    sub_reason은 밀림 사유(DELAY_REASONS 값) 또는 2차만남 단기/장기(SECOND_TERMS 값)."""
    result_code = 'DELAY' if log_type == '밀림처리' else 'SECOND_MEET'
    cur = client.query_one(
        """SELECT MATCH_ID, MATCH_DEGREE, ATTEMPT_COUNT, TEACHER_MEMBER_ID, MATCH_LOCATION, TO_CHAR(MATCHED_AT, 'YYYY-MM-DD') AS MT_DAY
             FROM SARANG_MATCH_HISTORIES WHERE SARANG_ID = :1 AND RESULT IS NULL
            ORDER BY MATCH_DEGREE DESC, ATTEMPT_COUNT DESC FETCH FIRST 1 ROWS ONLY""",
        [sarang_id],
    )
    if not cur:
        return False
    check_delay_date(log_type, new_date)
    dt = (new_date or '').replace('T', ' ')[:16]
    if log_type == '밀림처리' and cur.get('mt_day') and dt[:10] == cur['mt_day'] and len(dt) == 16:
        client.exec("UPDATE SARANG_MATCH_HISTORIES SET MATCHED_AT = TO_TIMESTAMP(:1, 'YYYY-MM-DD HH24:MI') WHERE MATCH_ID = :2",
                    [dt, cur['match_id']])
        try:
            refresh_matching_dashboard_for_sarang(client, sarang_id)
        except Exception:
            logging.getLogger('api.views.assets').warning('[postpone_meeting] matching dashboard refresh failed', exc_info=True)
        return 'time'
    _require_teacher(client, sarang_id, result_code)

    if log_type == '밀림처리':
        next_degree, next_attempt = int(cur['match_degree']), int(cur['attempt_count']) + 1
    else:
        next_degree, next_attempt = int(cur['match_degree']) + 1, 1

    stmts = [
        {'sql': "UPDATE SARANG_MATCH_HISTORIES SET RESULT = :1, SUB_REASON = :2, STATUS = 'FINISHED' WHERE MATCH_ID = :3",
         'args': [result_code, sub_reason, cur['match_id']]},
        {'sql': "INSERT INTO SARANG_ACTIVITY_LOGS (ACTIVITY_ID, SARANG_ID, ACTOR_MEMBER_ID, EVENT_TYPE, CONTENT) VALUES (:1, :2, :3, :4, :5)",
         'args': [uuid.uuid4().hex.upper(), sarang_id, sabun, log_type, reason or None]},
    ]
    if new_date and new_date != '미정':
        dt = new_date.replace('T', ' ')[:16]
        stmts.append({
            'sql': """INSERT INTO SARANG_MATCH_HISTORIES
                        (MATCH_ID, SARANG_ID, MATCH_DEGREE, ATTEMPT_COUNT, MATCHED_AT, MATCH_LOCATION, TEACHER_MEMBER_ID, STATUS)
                      VALUES (:1, :2, :3, :4, TO_TIMESTAMP(:5, 'YYYY-MM-DD HH24:MI'), :6, :7, 'SCHEDULED')""",
            'args': [uuid.uuid4().hex.upper(), sarang_id, next_degree, next_attempt, dt, cur['match_location'], cur['teacher_member_id']],
        })
    else:
        stmts.append({
            'sql': """INSERT INTO SARANG_MATCH_HISTORIES
                        (MATCH_ID, SARANG_ID, MATCH_DEGREE, ATTEMPT_COUNT, MATCHED_AT, MATCH_LOCATION, TEACHER_MEMBER_ID, STATUS)
                      VALUES (:1, :2, :3, :4, NULL, :5, :6, 'SCHEDULED')""",
            'args': [uuid.uuid4().hex.upper(), sarang_id, next_degree, next_attempt, cur['match_location'], cur['teacher_member_id']],
        })
    stage_stmt = _match_stage_stmt(sarang_id, result_code)
    if stage_stmt:
        stmts.append(stage_stmt)
    client.tx(stmts)
    finish_result_edit(client, cur['match_id'])

    try:
        refresh_matching_dashboard_for_sarang(client, sarang_id)
    except Exception:
        logging.getLogger('api.views.assets').warning('[postpone_meeting] matching dashboard refresh failed', exc_info=True)
    return True


@csrf_exempt
@require_jwt
@gated(lambda b: {'밀림처리': '밀림·시간 수정', '2차만남': '2차만남 입력'}.get(str(b.get('logType') or '')))
def postpone_meeting(request, *args, **kwargs):
    """결과입력의 밀림/2차만남 처리 — 현재 열린(RESULT IS NULL) 매칭 시도를 마무리하고
    새 시도 행을 추가. SARANG_MATCH_HISTORIES는 append-only라 밀림은 같은 차수 안에서
    ATTEMPT_COUNT+1, 2차만남은 새 차수(MATCH_DEGREE+1)로 넘어감(테이블 자체 설계).
    날짜를 아직 안 정했으면('미정' 체크) MATCHED_AT을 NULL로 둬서 프론트가 '미정'
    그룹으로 묶게 함."""
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)

    body = _json_body(request)
    sarang_id = str(body.get('rowIndex') or '').strip()
    log_type = str(body.get('logType') or '')
    new_date = str(body.get('newDate') or '').strip()
    reason = str(body.get('logContent') or '').strip()
    if not sarang_id or log_type not in ('밀림처리', '2차만남'):
        return JsonResponse({'success': False, 'message': 'rowIndex/logType 필요'}, status=400)

    sabun = request.user['sabun']
    client = DataRouterClient()

    # 밀림 사유 / 2차만남 단기·장기(없으면 옛 화면 — 사유 없이). delayReason은 옛 화면 키
    picked = str(body.get('subReason') or body.get('delayReason') or '').strip()
    sub = (DELAY_REASONS if log_type == '밀림처리' else SECOND_TERMS).get(picked)
    try:
        ok = record_postpone(client, sarang_id, log_type, new_date, sabun, reason, sub)
    except (TeacherRequired, PastDelayDate) as e:
        return JsonResponse({'success': False, 'message': str(e)}, status=400)
    if not ok:
        return JsonResponse({'success': False, 'message': '진행 중인 매칭 일정이 없어요'}, status=404)
    if ok is True:
        _set_guide_leaf_from_body(client, sarang_id, 'SECOND_MEET' if log_type == '2차만남' else 'DELAY', body)
    if ok == 'time':
        return JsonResponse({'success': True, 'message': '같은 날이라 밀림이 아니라 시간만 수정했어!'})

    return JsonResponse({'success': True, 'message': f'{log_type} 처리 완료!'})


@csrf_exempt
def clone_row(request, *args, **kwargs):
    # TODO: services/main/src/routes/assets.js 의 POST /clone-row 포팅
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    return JsonResponse({"error": "not_implemented", "source": "services/main/src/routes/assets.js"}, status=501)


@csrf_exempt
def get_center_assets(request, *args, **kwargs):
    # TODO: services/main/src/routes/assets.js 의 POST /get-center-assets 포팅
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    return JsonResponse({"error": "not_implemented", "source": "services/main/src/routes/assets.js"}, status=501)


@csrf_exempt
@require_jwt
@gated(lambda b: '합재양 제출', sarang_of=lambda b: None,
       region_of=lambda c, b: _guide_region(c, ((b.get('data') or {}).get('habjaeyang') or {}).get('guide')))
def submit_habjaeyang_new(request, *args, **kwargs):
    """기존 TM 리드 없이 합재양 작성 화면에서 바로 새 사랑이(SARANG)를 만드는 경로.
    submit_result의 '합재양작성' 분기(기존 SARANG_ID가 있는 경우)와 짝을 이룸 —
    컬럼 매핑은 그쪽과 동일하게 맞춤. ponytail: 레거시에 있던 동일 전화번호
    중복섭외 감지/팝업(habjaeyang-dup-resolve)은 이 스키마엔 PROSPECTS.IS_DROPPED가
    없어서(get_shed_prospects 주석 참고) 표현 방식부터 다시 설계해야 함 — 일단 항상
    새로 등록만 하고, 필요해지면 추가."""
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)

    body = _json_body(request)
    hj = (body.get('data') or {}).get('habjaeyang') or {}

    name = str(hj.get('subName') or '').strip()
    phone_raw = str(hj.get('contact') or '').strip()
    phone_normalized = re.sub(r'[^0-9]', '', phone_raw)
    if not name:
        return JsonResponse({'success': False, 'message': '이름을 입력해줘!'}, status=400)
    if len(phone_normalized) < 10:
        return JsonResponse({'success': False, 'message': '연락처를 올바르게 입력해줘!'}, status=400)

    sabun = request.user['sabun']
    client = DataRouterClient()

    guide_id = _member_id_by_name(client, hj.get('guide'))
    caller_id = _member_id_by_name(client, hj.get('tmName'))
    inflow_member_id = guide_id or sabun

    path_val = str(hj.get('path') or '').strip() or None
    tool_val = str(hj.get('tool') or '').strip() or None
    recruitment_type = 'ONLINE'
    if path_val:
        path_cfg = client.query_one(
            "SELECT ON_OFF FROM PATH_CONFIGS WHERE NAME = :1 AND DELETED_AT IS NULL FETCH FIRST 1 ROWS ONLY",
            [path_val],
        )
        if path_cfg:
            recruitment_type = path_cfg['on_off'].upper()

    mt_date = str(hj.get('mtDate') or '').strip()
    mt_time = str(hj.get('mtTime') or '').strip()
    mt_datetime = f'{mt_date}T{mt_time}' if mt_date and mt_time else None

    age_raw = str(hj.get('age') or '').strip()
    age_num = int(age_raw) if age_raw.isdigit() else None
    gender = str(hj.get('gender') or '').strip()
    gender = gender if gender in ('남', '여') else None
    mbti = str(hj.get('mbti') or '').strip() or None

    personal_info_id = hashlib.sha256(f'{name}|{phone_normalized}'.encode('utf-8')).hexdigest()
    sarang_id = uuid.uuid4().hex.upper()

    stmts = []
    existing_pi = client.query_one(
        "SELECT PERSONAL_INFO_ID FROM SARANG_PERSONAL_INFO WHERE PERSONAL_INFO_ID = :1", [personal_info_id]
    )
    if not existing_pi:
        stmts.append({
            'sql': """INSERT INTO SARANG_PERSONAL_INFO (PERSONAL_INFO_ID, NAME, PHONE, PHONE_NORMALIZED, RESIDENCE_STATION)
                      VALUES (:1, :2, :3, :4, :5)""",
            'args': [personal_info_id, name, phone_raw, phone_normalized, str(hj.get('nearSt') or '').strip() or None],
        })

    stmts.append({
        'sql': """INSERT INTO SARANG
                    (SARANG_ID, PERSONAL_INFO_ID, INFLOW_MEMBER_ID, AGE, GENDER, MBTI, STAGE,
                     RECRUITMENT_TYPE, INFLOW_DATE, CURRENT_PROCESS, CREATED_BY, UPDATED_BY)
                  VALUES (:1, :2, :3, :4, :5, :6, '합재양', :7, SYSTIMESTAMP, '합재양', :8, :8)""",
        'args': [sarang_id, personal_info_id, inflow_member_id, age_num, gender, mbti, recruitment_type, sabun],
    })

    stmts.append({
        'sql': """INSERT INTO SARANG_HAB_JAE_YANG
                    (HAB_JAE_YANG_ID, SARANG_ID, GUIDE_MEMBER_ID, CALLER_MEMBER_ID, ROUTE, TOOL, IS_VERBAL_MEET,
                     MATCH_SCHEDULED_AT, MATCH_LOCATION,
                     GWACHEON_TRAVEL_TIME, GWACHEON_TRANSFER_COUNT, CENTER_TRAVEL_TIME, CENTER_TRANSFER_COUNT,
                     SCHOOL_MAJOR_JOB, SCHEDULE, ENVIRONMENT_1Y, APPLICATION_PURPOSE,
                     SELF_IMAGE, DESIRED_IMAGE, CHARACTER_NOTE, ALERT_NOTE, DISTANCE_BURDEN,
                     QNA, ETC,
                     HAS_CENTER_ENV, IS_TAKING_MEDS, HAS_MENTAL_ILLNESS, ALERT_PUSH_OUT, IS_HIGH3_STREET)
                  VALUES (:1, :2, :3, :4, :5, :6, :7,
                          CASE WHEN :8 IS NOT NULL THEN TO_TIMESTAMP(:9, 'YYYY-MM-DD"T"HH24:MI') END, :10,
                          :11, :12, :13, :14,
                          :15, :16, :17, :18,
                          :19, :20, :21, :22, :23,
                          :24, :25, :26, :27, :28, :29, :30)""",
        'args': [
            uuid.uuid4().hex.upper(), sarang_id, guide_id, caller_id, _trunc_chars(path_val, 50), _trunc_chars(tool_val, 50), _ox(hj.get('verbalManFix')),
            mt_datetime, mt_datetime, _trunc_chars(str(hj.get('mtPlace') or '').strip() or None, 100),
            _parse_min_label(hj.get('gwacheonMin')), _parse_transfer_label(hj.get('gwacheonTransfer')),
            _parse_min_label(hj.get('centerMin')), _parse_transfer_label(hj.get('centerTransfer')),
            _trunc_chars(str(hj.get('job') or '').strip() or None, 300), _trunc_chars(str(hj.get('sch') or '').strip() or None, 300),
            _trunc_chars(str(hj.get('plan') or '').strip() or None, 1000), _trunc_chars(str(hj.get('purpose') or '').strip() or None, 1000),
            _trunc_chars(str(hj.get('selfImage') or '').strip() or None, 1000), _trunc_chars(str(hj.get('trouble') or '').strip() or None, 1000),
            _trunc_chars(str(hj.get('att') or '').strip() or None, 1000), _trunc_chars(str(hj.get('wary') or '').strip() or None, 1000),
            _trunc_chars(str(hj.get('dist') or '').strip() or None, 1000),
            _trunc(str(hj.get('qna') or '').strip() or None, 1000), _trunc_chars(str(hj.get('etc') or '').strip() or None, 1000),
            _ox(hj.get('centerEnv')), _ox(hj.get('drug')), _ox(hj.get('mental')),
            _ox(hj.get('waryPush')) if hj.get('waryPush') else None,
            _ox(hj.get('high3Street')),
        ],
    })

    stmts.append({
        'sql': "INSERT INTO SARANG_ACTIVITY_LOGS (ACTIVITY_ID, SARANG_ID, ACTOR_MEMBER_ID, EVENT_TYPE) VALUES (:1, :2, :3, '합재양작성')",
        'args': [uuid.uuid4().hex.upper(), sarang_id, sabun],
    })

    try:
        client.tx(stmts)
    except DataRouterError as e:
        logging.getLogger('api.views.assets').warning('[submit_habjaeyang_new] tx failed: %s', e)
        return JsonResponse({'success': False, 'message': f'저장 실패: {e}'}, status=500)

    try:
        send_habjaeyang_to_telegram(client, sarang_id)
    except Exception:
        logging.getLogger('api.views.assets').warning('[submit_habjaeyang_new] telegram send failed', exc_info=True)

    return JsonResponse({'success': True, 'message': '✅ 저장 완료!', 'prospectId': sarang_id})


@csrf_exempt
def habjaeyang_dup_resolve(request, *args, **kwargs):
    # TODO: services/main/src/routes/assets.js 의 POST /habjaeyang-dup-resolve 포팅
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    return JsonResponse({"error": "not_implemented", "source": "services/main/src/routes/assets.js"}, status=501)


@csrf_exempt
@require_jwt
def shed_call_status(request, *args, **kwargs):
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    body = _json_body(request)
    calling_pid = str((body.get('data') or {}).get('callingProspectId') or '').strip().upper()
    try:
        r = _tel_calls('status', sabun=request.user.get('sabun'), name=request.user.get('name'), callingProspectId=calling_pid or None)
    except Exception:
        logging.getLogger('api.views.assets').warning('[shed_call_status] tel_router failed', exc_info=True)
        return JsonResponse({'success': False, 'message': '통화 상태를 못 불러왔어'}, status=502)
    return JsonResponse({'success': True, 'calls': r['calls'], 'presence': r['presence']})


@csrf_exempt
@require_jwt
def shed_presence_leave(request, *args, **kwargs):
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    try:
        _tel_calls('leave', sabun=request.user.get('sabun'))
    except Exception:
        pass  # 못 지워도 12초 뒤 자동으로 빠짐
    return JsonResponse({'success': True})


@csrf_exempt
@require_jwt
def shed_call_start(request, *args, **kwargs):
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    body = _json_body(request)
    prospect_id = str((body.get('data') or {}).get('prospectId') or '').strip().upper()
    if not prospect_id:
        return JsonResponse({'success': False, 'message': 'prospectId 필요'}, status=400)
    ctx = get_author_context(request.user['sabun'])
    try:
        _tel_calls('start', sabun=ctx['sabun'], name=ctx['name'], prospectId=prospect_id)
    except Exception:
        logging.getLogger('api.views.assets').warning('[shed_call_start] tel_router failed', exc_info=True)
        return JsonResponse({'success': False, 'message': '통화 시작 표시를 못 남겼어. 다시 눌러줘'}, status=502)
    return JsonResponse({'success': True})


@csrf_exempt
@require_jwt
def shed_call_end(request, *args, **kwargs):
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    body = _json_body(request)
    prospect_id = str((body.get('data') or {}).get('prospectId') or '').strip().upper()
    try:
        _tel_calls('end', prospectId=prospect_id)
    except Exception:
        logging.getLogger('api.views.assets').warning('[shed_call_end] tel_router failed', exc_info=True)  # 60초 뒤 자동 해제
    return JsonResponse({'success': True})


@csrf_exempt
def shed_note_save(request, *args, **kwargs):
    # TODO: services/main/src/routes/assets.js 의 POST /shed-note-save 포팅
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    return JsonResponse({"error": "not_implemented", "source": "services/main/src/routes/assets.js"}, status=501)


def _can_manage_memos(client, sabun):
    """남의 메모도 고치고 지울 수 있나 — 전역·지역 직책과 지역장. 전도팀장 이하는 자기 것만(2026-11-04 사용자 결정)."""
    return bool(client.query_one(
        """SELECT 1 AS OK FROM MEMBER_POSITION_MAPPINGS mpm JOIN POSITION_CODES pc ON pc.POSITION_CODE = mpm.POSITION_CODE
            WHERE mpm.MEMBER_ID = :1 AND (pc.SCOPE IN ('global', 'region') OR pc.POSITION_CODE = 'team_lead')""",
        [sabun],
    ))


def _memo_rows(client, sarang_id=None):
    where, args = ('AND mo.SARANG_ID = :1', [sarang_id]) if sarang_id else ('', [])
    return client.query(
        f"""SELECT mo.MEMO_ID, mo.SARANG_ID, mo.AUTHOR_MEMBER_ID, m.NAME AS AUTHOR_NAME, mo.CONTENT, mo.CREATED_AT, mo.UPDATED_AT
              FROM SARANG_TM_MEMOS mo JOIN MEMBERS m ON m.MEMBER_ID = mo.AUTHOR_MEMBER_ID
             WHERE mo.DELETED_AT IS NULL {where}
             ORDER BY mo.CREATED_AT""",
        args, fetch_limit=50000,
    )


def _memo_json(r):
    return {'id': r['memo_id'], 'authorId': r['author_member_id'], 'authorName': r['author_name'],
            'content': r['content'], 'createdAt': r['created_at'], 'updatedAt': r['updated_at']}


@csrf_exempt
@require_jwt
def shed_memo(request, *args, **kwargs):
    """합당한자 통화 메모(댓글) — action: add / edit / delete. 응답에 그 사람의 메모 전체를 다시 실어줌."""
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    body = _json_body(request)
    sabun = request.user['sabun']
    action = body.get('action')
    sarang_id = str(body.get('sarangId') or '').strip().upper()
    content = str(body.get('content') or '').strip()
    client = DataRouterClient()

    if action == 'add':
        if not sarang_id or not content:
            return JsonResponse({'success': False, 'message': '메모 내용을 써줘'}, status=400)
        client.exec(
            "INSERT INTO SARANG_TM_MEMOS (MEMO_ID, SARANG_ID, AUTHOR_MEMBER_ID, CONTENT) VALUES (:1, :2, :3, :4)",
            [uuid.uuid4().hex.upper(), sarang_id, sabun, _trunc_chars(content, 2000)],
        )
    elif action in ('edit', 'delete'):
        memo = client.query_one(
            "SELECT SARANG_ID, AUTHOR_MEMBER_ID FROM SARANG_TM_MEMOS WHERE MEMO_ID = :1 AND DELETED_AT IS NULL",
            [str(body.get('memoId') or '')],
        )
        if not memo:
            return JsonResponse({'success': False, 'message': '없는 메모야'}, status=404)
        if memo['author_member_id'] != sabun and not _can_manage_memos(client, sabun):
            return JsonResponse({'success': False, 'message': '내가 쓴 메모만 고칠 수 있어'}, status=403)
        sarang_id = memo['sarang_id']
        if action == 'edit':
            if not content:
                return JsonResponse({'success': False, 'message': '메모 내용을 써줘'}, status=400)
            client.exec("UPDATE SARANG_TM_MEMOS SET CONTENT = :1, UPDATED_AT = SYSTIMESTAMP WHERE MEMO_ID = :2",
                        [_trunc_chars(content, 2000), body['memoId']])
        else:
            client.exec("UPDATE SARANG_TM_MEMOS SET DELETED_AT = SYSTIMESTAMP WHERE MEMO_ID = :1", [body['memoId']])
    else:
        return JsonResponse({'success': False, 'message': 'action은 add/edit/delete'}, status=400)

    return JsonResponse({'success': True, 'memos': [_memo_json(r) for r in _memo_rows(client, sarang_id)]})


@csrf_exempt
@require_jwt
def get_tm_script(request, *args, **kwargs):
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    body = _json_body(request)
    script_type = str(body.get('scriptType') or 'tm')
    row = DataRouterClient().query_one(
        'SELECT SCRIPT_MODE, SCRIPT_TEXT FROM USER_TM_SCRIPTS WHERE SABUN = :1 AND SCRIPT_TYPE = :2',
        [request.user['sabun'], script_type],
    )
    if not row:
        return JsonResponse({'success': True, 'mode': 'default', 'text': ''})
    return JsonResponse({'success': True, 'mode': row.get('script_mode') or 'default', 'text': row.get('script_text') or ''})


@csrf_exempt
@require_jwt
def save_tm_script(request, *args, **kwargs):
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    body = _json_body(request)
    data = body.get('data') or {}
    sabun = request.user['sabun']
    script_type = str(data.get('scriptType') or 'tm')
    mode = str(data.get('mode') or 'default')
    text = str(data.get('text') or '')

    # 원본은 MERGE 한 방(8개 distinct bind — go-ora MERGE 버그 패턴과는 다르지만,
    # api/auth/passkey.py 의 set_hash()에서 이미 검증된 update-then-insert로 통일).
    client = DataRouterClient()
    affected = client.exec(
        'UPDATE USER_TM_SCRIPTS SET SCRIPT_MODE = :1, SCRIPT_TEXT = :2, UPDATED_AT = SYSTIMESTAMP '
        'WHERE SABUN = :3 AND SCRIPT_TYPE = :4',
        [mode, text, sabun, script_type],
    )
    if not affected:
        client.exec(
            'INSERT INTO USER_TM_SCRIPTS (SABUN, SCRIPT_TYPE, SCRIPT_MODE, SCRIPT_TEXT) VALUES (:1, :2, :3, :4)',
            [sabun, script_type, mode, text],
        )
    return JsonResponse({'success': True})


@csrf_exempt
@require_jwt
def shed_register(request, *args, **kwargs):
    """SARANG_INTAKE_QUEUE 수락 처리 — pending 항목을 SARANG_PERSONAL_INFO/
    SARANG/SARANG_INFLOW_DETAILS로 승격. 수락한 담당자가 INFLOW_MEMBER_ID가 됨."""
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)

    body = _json_body(request)
    intake_id = str(body.get('intakeId') or '').strip()
    if not intake_id:
        return JsonResponse({'success': False, 'message': 'intakeId 필요'}, status=400)

    client = DataRouterClient()
    intake = client.query_one(
        "SELECT * FROM SARANG_INTAKE_QUEUE WHERE INTAKE_ID = :1", [intake_id]
    )
    if not intake:
        return JsonResponse({'success': False, 'message': '대기열 항목을 찾을 수 없습니다'}, status=404)
    if intake['status'] != 'submitted':
        return JsonResponse({'success': False, 'message': f"아직 이관 요청되지 않았거나 이미 처리된 항목입니다({intake['status']})"}, status=400)

    sabun = request.user['sabun']
    personal_info_id = hashlib.sha256(f"{intake['name']}|{intake['phone_normalized']}".encode('utf-8')).hexdigest()
    sarang_id = uuid.uuid4().hex.upper()

    stmts = []
    existing_pi = client.query_one(
        "SELECT PERSONAL_INFO_ID FROM SARANG_PERSONAL_INFO WHERE PERSONAL_INFO_ID = :1", [personal_info_id]
    )
    if not existing_pi:
        stmts.append({
            'sql': """INSERT INTO SARANG_PERSONAL_INFO (PERSONAL_INFO_ID, NAME, PHONE, PHONE_NORMALIZED)
                      VALUES (:1, :2, :3, :4)""",
            'args': [personal_info_id, intake['name'], intake['phone'], intake['phone_normalized']],
        })
    stmts.append({
        'sql': """INSERT INTO SARANG
                    (SARANG_ID, PERSONAL_INFO_ID, INFLOW_MEMBER_ID, AGE, MBTI, STAGE,
                     RECRUITMENT_TYPE, INFLOW_DATE, CREATED_BY, UPDATED_BY)
                  VALUES (:1, :2, :3, :4, :5, '유입', 'OFFLINE', SYSTIMESTAMP, :6, :6)""",
        'args': [sarang_id, personal_info_id, sabun, intake['age'], _shed_mbti(intake['mbti'], intake['rest_type']), sabun],
    })
    # TM_RESERVED_AT은 TIMESTAMP 컬럼 — go-ora로 조회한 문자열을 그대로 다시 바인딩하면
    # ORA-01843(not a valid month)이 나서, DB 안에서 직접 복사(INSERT ... SELECT)함.
    stmts.append({
        'sql': """INSERT INTO SARANG_INFLOW_DETAILS
                    (SARANG_ID, REGION_NAME, REACTION, LOCATION, ENV, INTRODUCER_MEMBER_ID, HELPER_MEMBER_IDS, TM_RESERVED_AT, SOURCE_LINK, APPLIED_AT)
                  SELECT :1, REGION_NAME, REACTION, LOCATION, ENV, INTRODUCER_MEMBER_ID, HELPER_MEMBER_IDS, TM_RESERVED_AT, SOURCE_LINK, APPLIED_AT
                    FROM SARANG_INTAKE_QUEUE WHERE INTAKE_ID = :2""",
        'args': [sarang_id, intake_id],
    })
    stmts.append({
        'sql': """UPDATE SARANG_INTAKE_QUEUE SET STATUS = 'accepted', REVIEWED_BY_MEMBER_ID = :1, REVIEWED_AT = SYSTIMESTAMP
                  WHERE INTAKE_ID = :2""",
        'args': [sabun, intake_id],
    })
    client.tx(stmts)
    for group in shed_groups_for_sarang(client, sarang_id):
        try:
            refresh_shed_tm(client, group)
            refresh_shed_sched(client, group)
        except Exception:
            logging.getLogger('api.views.assets').warning('[shed_register] shed dashboard refresh failed', exc_info=True)
    try:
        refresh_team_stats_for_sarang(client, sarang_id)
    except Exception:
        logging.getLogger('api.views.assets').warning('[shed_register] team stats refresh failed', exc_info=True)
    return JsonResponse({'success': True, 'sarangId': sarang_id})


@csrf_exempt
def shed_reject_duplicate(request, *args, **kwargs):
    # TODO: services/main/src/routes/assets.js 의 POST /shed-reject-duplicate 포팅
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    return JsonResponse({"error": "not_implemented", "source": "services/main/src/routes/assets.js"}, status=501)


@csrf_exempt
@require_jwt
def my_tm_log(request, *args, **kwargs):
    """합당한자 화면 '내 티엠 내역' — 로그인한 사람이 그날(KST 달력 날짜) 돌린 통화 기록.
    부재중엔 그날 그 통화 뒤 부재중 문자를 보냈는지, 예약 티엠엔 예약 시각을 같이 줌.
    RESERVED_TM_AT은 입력한 한국 시각이 시간대 변환 없이 저장돼 있어 그대로 'MM/DD HH24:MI'로 꺼냄."""
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    body = json.loads(request.body or b'{}')
    try:
        day = datetime.date.fromisoformat(str(body.get('date') or ''))
    except ValueError:
        day = timezone.localdate()
    client = DataRouterClient()
    # 드롭다운용 — 티엠을 돌린 날(KST)과 그날 건수, 최근 90일
    days = client.query(
        """SELECT TO_CHAR(tl.CREATED_AT AT TIME ZONE 'Asia/Seoul', 'YYYY-MM-DD') AS D, COUNT(*) AS N
             FROM TM_LOGS tl
            WHERE tl.CALLER_MEMBER_ID = :1 AND tl.CREATED_AT >= SYSTIMESTAMP - INTERVAL '90' DAY
            GROUP BY TO_CHAR(tl.CREATED_AT AT TIME ZONE 'Asia/Seoul', 'YYYY-MM-DD')
            ORDER BY D DESC""",
        [request.user['sabun']],
    )
    if not body.get('date') and days:
        day = datetime.date.fromisoformat(days[0]['d'])  # 날짜 안 주면 가장 최근에 돌린 날
    rows = client.query(
        """SELECT spi.NAME, s.RECRUITMENT_TYPE, trc.LABEL AS RESULT_LABEL, tl.RESULT,
                  COALESCE(tsr.LABEL, tl.SUB_REASON) AS SUB_REASON,
                  TO_CHAR(tl.RESERVED_TM_AT, 'MM/DD HH24:MI') AS RESERVED_AT,
                  (SELECT COUNT(*) FROM SARANG_ACTIVITY_LOGS al
                    WHERE al.SARANG_ID = tl.SARANG_ID AND al.EVENT_TYPE = '부재중문자발송' AND al.CREATED_AT >= tl.CREATED_AT
                      AND al.CREATED_AT < FROM_TZ(TO_TIMESTAMP(:1, 'YYYY-MM-DD'), 'Asia/Seoul') + INTERVAL '1' DAY) AS NO_ANSWER_MSG,
                  tl.CREATED_AT
             FROM TM_LOGS tl
             JOIN SARANG s ON s.SARANG_ID = tl.SARANG_ID
             JOIN SARANG_PERSONAL_INFO spi ON spi.PERSONAL_INFO_ID = s.PERSONAL_INFO_ID
             JOIN TM_RESULT_CODES trc ON trc.RESULT_CODE = tl.RESULT
             LEFT JOIN TM_SUB_REASON_CODES tsr ON tsr.RESULT_CODE = tl.RESULT AND tsr.SUB_CODE = tl.SUB_REASON
            WHERE tl.CALLER_MEMBER_ID = :2
              AND tl.CREATED_AT >= FROM_TZ(TO_TIMESTAMP(:3, 'YYYY-MM-DD'), 'Asia/Seoul')
              AND tl.CREATED_AT < FROM_TZ(TO_TIMESTAMP(:4, 'YYYY-MM-DD'), 'Asia/Seoul') + INTERVAL '1' DAY
            ORDER BY tl.CREATED_AT""",
        [day.isoformat(), request.user['sabun'], day.isoformat(), day.isoformat()],
        fetch_limit=500,
    )
    return JsonResponse({'success': True, 'date': day.isoformat(),
                         'days': [{'date': d['d'], 'count': int(d['n'])} for d in days], 'list': [{
        'name': r['name'],
        'type': '온라인' if r['recruitment_type'] == 'ONLINE' else '쉐드',  # 오프라인은 쉐드로 통일(사용자 결정)
        'result': r['result_label'],
        'subReason': r['sub_reason'],
        'reservedAt': r['reserved_at'] if r['result'] == 'RESERVED_TM' else None,
        'noAnswerMsg': r['result'] == 'NO_ANSWER' and int(r['no_answer_msg'] or 0) > 0,
        'at': r['created_at'],
    } for r in rows]})


@csrf_exempt
@require_jwt
def get_shed_prospects(request, *args, **kwargs):
    """schema-spec.md(Sarang Domain) 기준 재구현. 질적 찾기(2/4/6팀)·선한 양치기
    (1/3/5팀)는 프론트에서 inflow_member의 현재 소속팀으로 묶어서 보여주는
    구분이라(같은 화면에 3개 팀이 같이 보임), 서버는 팀으로 좁히지 않고 전체를
    반환하면서 각 항목에 team을 실어준다.
    SARANG_INFLOW_DETAILS를 INNER JOIN — 이 화면은 사쉐 번호찾(shed_register)으로
    들어온 건만 다루는 화면이라, 합재양 작성에서 바로 등록된 건(그 테이블에 행이
    안 생김)은 여기서 아예 빠져야 함."""
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)

    client = DataRouterClient()
    rows = client.query(
        """SELECT s.SARANG_ID, s.STAGE, s.CURRENT_PROCESS, s.AGE, s.MBTI,
                  s.RECRUITMENT_TYPE, s.INFLOW_DATE, s.CREATED_AT,
                  spi.NAME, spi.PHONE, spi.RESIDENCE_STATION,
                  m.NAME AS INFLOW_MEMBER_NAME, mah.REGION_CODE AS TEAM,
                  sid.REGION_NAME, sid.REACTION, sid.LOCATION, sid.ENV,
                  im.NAME AS INTRODUCER_NAME, sid.HELPER_MEMBER_IDS, sid.APPLIED_AT,
                  -- 가장 최근 '티엠예약' 통화 기록의 예약 시각 우선, 없으면 shed 이관 때 잡은 예약 시각
                  COALESCE(rsv.RESERVED_AT, sid.TM_RESERVED_AT) AS TM_RESERVED_AT,
                  shjy.HAB_JAE_YANG_ID,
                  gm.NAME AS GUIDE_NAME, cm.NAME AS CALLER_NAME, tcm.NAME AS TEACHER_NAME
             FROM SARANG s
             JOIN SARANG_PERSONAL_INFO spi ON spi.PERSONAL_INFO_ID = s.PERSONAL_INFO_ID
             JOIN MEMBERS m ON m.MEMBER_ID = s.INFLOW_MEMBER_ID
             JOIN SARANG_INFLOW_DETAILS sid ON sid.SARANG_ID = s.SARANG_ID
             -- 유입자 소속 — 이미 조인한 sid를 바로 씀(행마다 서브쿼리 돌던 게 5초 중 대부분, 2026-10-15)
             JOIN MEMBER_AFFILIATION_HISTORIES mah
               ON mah.MEMBER_ID = COALESCE(sid.INTRODUCER_MEMBER_ID, s.INFLOW_MEMBER_ID) AND mah.IS_CURRENT = 1
             -- 가장 최근 '티엠예약' 통화의 예약 시각 — 사람마다 따로 찾지 않고 한 번에 모아서
             LEFT JOIN (SELECT SARANG_ID, MAX(RESERVED_TM_AT) KEEP (DENSE_RANK LAST ORDER BY CREATED_AT) AS RESERVED_AT
                          FROM TM_LOGS WHERE RESULT = 'RESERVED_TM' AND RESERVED_TM_AT IS NOT NULL
                         GROUP BY SARANG_ID) rsv ON rsv.SARANG_ID = s.SARANG_ID
             LEFT JOIN MEMBERS im ON im.MEMBER_ID = sid.INTRODUCER_MEMBER_ID
             LEFT JOIN SARANG_HAB_JAE_YANG shjy ON shjy.SARANG_ID = s.SARANG_ID AND shjy.IS_ACTIVE = 1
             LEFT JOIN MEMBERS gm  ON gm.MEMBER_ID  = shjy.GUIDE_MEMBER_ID
             LEFT JOIN MEMBERS cm  ON cm.MEMBER_ID  = shjy.CALLER_MEMBER_ID
             LEFT JOIN MEMBERS tcm ON tcm.MEMBER_ID = shjy.TEACHER_MEMBER_ID
            WHERE s.DELETED_AT IS NULL
            ORDER BY s.CREATED_AT DESC""",
        fetch_limit=50000,  # 기본 한도 1000 — 사랑이가 1000명 넘으면 목록이 잘림
    )

    _helper_names = _helper_names_resolver(client, rows)

    sarang_ids = [r['sarang_id'] for r in rows]
    # 타임라인 맨 마지막(가장 오래된 항목)에 유입 자체를 하나의 로그처럼 넣어줌 —
    # "누가 유입했는지"가 통화기록보다 먼저(시간상 가장 앞) 보이도록. INFLOW_MEMBER_NAME은
    # "이관받기"를 클릭한 Ddochi 담당자라 다른 개념 — 실제 유입자(shed에서 찾은 사람)는
    # INTRODUCER_NAME이므로 그걸 우선 쓰고, 없을 때만(레거시 데이터 등) 담당자로 대체.
    timeline_by_id = {
        r['sarang_id']: [{'id': f"{r['sarang_id']}-inflow", 'label': '찾기', 'category': None, 'source': 'inflow',
                           'actorName': r['introducer_name'] or r['inflow_member_name'], 'createdAt': r['inflow_date']}]
        for r in rows
    }
    call_rows = []
    if sarang_ids:
        placeholders = ', '.join(f':{i + 1}' for i in range(len(sarang_ids)))
        call_rows = client.query(
            f"""SELECT tl.SARANG_ID, tl.TM_ID AS LOG_ID, tl.RESULT, trc.LABEL, tl.CREATED_AT, cm.NAME AS ACTOR_NAME
                  FROM TM_LOGS tl
                  JOIN MEMBERS cm ON cm.MEMBER_ID = tl.CALLER_MEMBER_ID
                  JOIN TM_RESULT_CODES trc ON trc.RESULT_CODE = tl.RESULT
                 WHERE tl.SARANG_ID IN ({placeholders})""",
            sarang_ids,
            fetch_limit=50000,  # 기본 한도 1000에서 잘려 일부 기록이 빠졌었음(2026-10-15)
        )
        activity_rows = client.query(
            f"""SELECT al.SARANG_ID, al.ACTIVITY_ID AS LOG_ID, al.EVENT_TYPE AS LABEL, al.CREATED_AT, am.NAME AS ACTOR_NAME
                  FROM SARANG_ACTIVITY_LOGS al JOIN MEMBERS am ON am.MEMBER_ID = al.ACTOR_MEMBER_ID
                 WHERE al.SARANG_ID IN ({placeholders})""",
            sarang_ids,
            fetch_limit=50000,  # 기본 한도 1000에서 잘려 일부 기록이 빠졌었음(2026-10-15)
        )
        # 프론트가 category로 특정 로그 존재 여부를 판단하는 곳(선문자/안받음문자/티엠예약
        # 중복 방지)이 있어 RESULT 코드/EVENT_TYPE 값을 그 값으로 매핑해서 실어줌. TM_LOGS
        # 쪽은 코드화됐지만 SARANG_ACTIVITY_LOGS.EVENT_TYPE은 아직 한글 그대로임(이번 범위 밖).
        LOG_CATEGORY = {'RESERVED_TM': 'tmReserved', '선문자발송': 'welcomeMsg', '부재중문자발송': 'noAnswerMsg'}
        # source: 실제 통화 시도(call)인지, 문자 발송 같은 비통화 이벤트(activity)인지 구분 —
        # 문자만 보낸 건 통화를 시도한 게 아니라서 기존 예약을 무효화하면 안 됨(프론트에서 사용).
        for r in call_rows:
            timeline_by_id[r['sarang_id']].append(
                {'id': r['log_id'], 'label': r['label'], 'category': LOG_CATEGORY.get(r['result']), 'source': 'call',
                 'actorName': r['actor_name'], 'createdAt': r['created_at']}
            )
        for r in activity_rows:
            timeline_by_id[r['sarang_id']].append(
                {'id': r['log_id'], 'label': r['label'], 'category': LOG_CATEGORY.get(r['label']), 'source': 'activity',
                 'actorName': r['actor_name'], 'createdAt': r['created_at']}
            )
        for sid in timeline_by_id:
            timeline_by_id[sid].sort(key=lambda x: x['createdAt'], reverse=True)

    # IS_DROPPED 컬럼을 없애고 tm_logs 기준으로 판단하기로 함 — 별도 상태
    # 저장 없이, 가장 최근 통화 결과가 거절/비합/무효면 중단된 것으로 취급.
    DROPPED_RESULTS = {'REJECT', 'UNFIT', 'INVALID'}
    latest_call_by_id = {}
    no_answer_count_by_id = {}
    for r in call_rows:
        prev = latest_call_by_id.get(r['sarang_id'])
        if not prev or r['created_at'] > prev['created_at']:
            latest_call_by_id[r['sarang_id']] = r
        if r['result'] == 'NO_ANSWER':
            no_answer_count_by_id[r['sarang_id']] = no_answer_count_by_id.get(r['sarang_id'], 0) + 1

    memos_by_id = {}
    for m in _memo_rows(client):
        memos_by_id.setdefault(m['sarang_id'], []).append(_memo_json(m))
    can_manage_memos = _can_manage_memos(client, request.user['sabun'])

    list_ = []
    for r in rows:
        latest_call = latest_call_by_id.get(r['sarang_id'])
        is_dropped = bool(latest_call) and latest_call['result'] in DROPPED_RESULTS
        list_.append({
            'sarangId': r['sarang_id'],
            'name': r['name'],
            'phone': r['phone'],
            'age': r['age'],
            'mbti': r['mbti'],
            'residenceStation': r['residence_station'],
            'stage': r['stage'],
            'currentProcess': r['current_process'],
            'isDropped': is_dropped,
            'droppedReason': latest_call['label'] if is_dropped else None,
            'recruitmentType': r['recruitment_type'],
            'inflowDate': r['inflow_date'],
            'createdAt': r['created_at'],
            'inflowMemberName': r['inflow_member_name'],
            'team': r['team'],
            'noAnswerCount': no_answer_count_by_id.get(r['sarang_id'], 0),
            'inflowDetails': {
                'regionName': r['region_name'],
                'reaction': r['reaction'],
                'location': r['location'],
                'env': r['env'],
                'introducerName': r['introducer_name'],
                'helperNames': _helper_names(r['helper_member_ids']),
                'tmReservedAt': r['tm_reserved_at'],
                'appliedAt': r['applied_at'],  # shed 신청 시각(없으면 None — GAS가 보내기 전 건)
            },
            'habJaeYang': {
                'guideName': r['guide_name'],
                'callerName': r['caller_name'],
                'teacherName': r['teacher_name'],
            } if r['hab_jae_yang_id'] else None,
            'timeline': timeline_by_id.get(r['sarang_id'], []),
            'memos': memos_by_id.get(r['sarang_id'], []),
        })

    return JsonResponse({'success': True, 'list': list_, 'canManageMemos': can_manage_memos})


# 합당한자 전체 공개 기준 — 프론트(SunhanYanghagiScreen openToAll)와 같은 숫자. 합당한자 시작(10/8) 이후 받은 건만 해당
HAPDANG_START_DAY = '2026-10-08'
PUBLIC_AFTER_DAYS = 4
PUBLIC_AFTER_CALLS = 4


def _was_public_in_hapdang(row):
    """만남픽스 시점에 🌏 전체 공개였는지 — 이관받은 날부터 4일 지남 또는 티엠 4회 이상(만남픽스·예약 티엠 기록 제외)."""
    if not row.get('received_day') or row['received_day'] < HAPDANG_START_DAY:
        return False
    days = (timezone.localdate() - datetime.date.fromisoformat(row['received_day'])).days
    return days >= PUBLIC_AFTER_DAYS or int(row.get('calls') or 0) >= PUBLIC_AFTER_CALLS


# 인도권 룰렛을 쓰는 지역과 티엠자 당첨 확률(레거시 Math.random() < 0.6) — 나머지 지역은 유입자
GACHA_REGIONS = ('1', '5')
GACHA_TM_WIN_RATE = 0.6


@csrf_exempt
@require_jwt
def run_shed_gacha(request, *args, **kwargs):
    """만남픽스 후 인도권 정하기 — 합재양 저장 직후 자동 호출. 1·5지역만 레거시와 같은 룰렛(티엠자 60% / 유입자 40%),
    나머지 지역은 룰렛 없이 무조건 유입자(2026-10-09 사용자 결정). 지역은 유입자 소속(다른 판들과 같은 기준).
    전엔 확률 없이 항상 티엠자로 확정하는 최소 버전이었음."""
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)

    body = _json_body(request)
    sarang_id = str(body.get('docId') or '').strip()
    inflow_name = str(body.get('inflowName') or '').strip()
    tm_name = str(body.get('tmName') or '').strip()
    if not sarang_id or not inflow_name or not tm_name:
        return JsonResponse({'success': False, 'message': '필수 값 누락'}, status=400)

    client = DataRouterClient()
    intro = client.query_one(
        """SELECT sid.INTRODUCER_MEMBER_ID, mah.REGION_CODE,
                  TO_CHAR(s.CREATED_AT AT TIME ZONE 'Asia/Seoul', 'YYYY-MM-DD') AS RECEIVED_DAY,
                  (SELECT COUNT(*) FROM TM_LOGS t WHERE t.SARANG_ID = s.SARANG_ID AND t.RESULT NOT IN ('MEET_FIX', 'RESERVED_TM')) AS CALLS
             FROM SARANG s JOIN SARANG_INFLOW_DETAILS sid ON sid.SARANG_ID = s.SARANG_ID
             LEFT JOIN MEMBER_AFFILIATION_HISTORIES mah
               ON mah.MEMBER_ID = COALESCE(sid.INTRODUCER_MEMBER_ID, s.INFLOW_MEMBER_ID) AND mah.IS_CURRENT = 1
            WHERE s.SARANG_ID = :1""",
        [sarang_id],
    ) or {}
    inflow_id = intro.get('introducer_member_id') or _member_id_by_name(client, inflow_name)
    if not inflow_id:
        return JsonResponse({'success': False, 'message': f'유입자 이름[{inflow_name}]이 명단에 없어!'}, status=400)

    public = _was_public_in_hapdang(intro)
    roulette = not public and intro.get('region_code') in GACHA_REGIONS
    tm_id = None
    if public or roulette:
        tm_id = _member_id_by_name(client, tm_name)
        if not tm_id:
            return JsonResponse({'success': False, 'message': f'티엠자 이름[{tm_name}]이 명단에 없어!'}, status=400)
    # 합당한자 🌏 전체 공개 건은 무조건 티엠자(다른 지역이 같이 돌린 건이라 — 2026-10-10 사용자 결정), 그 외 1·5지역은 룰렛
    tm_wins = public or (roulette and random.random() < GACHA_TM_WIN_RATE)
    winner_id = tm_id if tm_wins else inflow_id

    affected = client.exec(
        "UPDATE SARANG_HAB_JAE_YANG SET GUIDE_MEMBER_ID = :1 WHERE SARANG_ID = :2 AND IS_ACTIVE = 1",
        [winner_id, sarang_id],
    )
    if not affected:
        return JsonResponse({'success': False, 'message': '합재양을 먼저 저장해줘'}, status=400)

    try:
        send_habjaeyang_to_telegram(client, sarang_id)
    except Exception:
        logging.getLogger('api.views.assets').warning('[run_shed_gacha] telegram refresh failed', exc_info=True)

    return JsonResponse({
        'success': True, 'roulette': roulette, 'public': public,
        'winner': 'tm' if tm_wins else 'inflow', 'winnerName': tm_name if tm_wins else inflow_name,
        'inflowName': inflow_name, 'tmName': tm_name,
        'currentRound': 1, 'nextProb': int(GACHA_TM_WIN_RATE * 100),
    })


@csrf_exempt
@require_jwt
def cancel_shed_habjaeyang(request, *args, **kwargs):
    """합재양 제출 취소 — services/main/src/routes/assets.js 포팅(텔레그램 메시지 삭제·
    매칭전광판 갱신은 이 프로젝트에 아직 없는 기능이라 제외). 만남픽스 통화 로그와
    합재양작성 활동 로그를 지우고 합재양은 하드 삭제 대신 IS_ACTIVE=0으로 비활성화한 뒤
    STAGE를 '티엠'으로 되돌림 — delete_log가 MEET_FIX 로그 하나 지울 때의 원복 규칙과 동일."""
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)

    body = _json_body(request)
    sarang_id = str(body.get('docId') or '').strip()
    if not sarang_id:
        return JsonResponse({'success': False, 'message': '필수 값 누락'}, status=400)

    client = DataRouterClient()
    hj = client.query_one(
        "SELECT HAB_JAE_YANG_ID FROM SARANG_HAB_JAE_YANG WHERE SARANG_ID = :1 AND IS_ACTIVE = 1",
        [sarang_id],
    )
    if not hj:
        return JsonResponse({'success': False, 'message': '취소할 합재양을 찾을 수 없어요'}, status=404)

    meet_fix_log = client.query_one(
        "SELECT TM_ID FROM TM_LOGS WHERE SARANG_ID = :1 AND RESULT = 'MEET_FIX' ORDER BY CREATED_AT DESC FETCH FIRST 1 ROWS ONLY",
        [sarang_id],
    )
    activity_log = client.query_one(
        "SELECT ACTIVITY_ID FROM SARANG_ACTIVITY_LOGS WHERE SARANG_ID = :1 AND EVENT_TYPE = '합재양작성' ORDER BY CREATED_AT DESC FETCH FIRST 1 ROWS ONLY",
        [sarang_id],
    )

    stmts = [{'sql': "UPDATE SARANG_HAB_JAE_YANG SET IS_ACTIVE = 0 WHERE HAB_JAE_YANG_ID = :1", 'args': [hj['hab_jae_yang_id']]}]
    if meet_fix_log:
        stmts.append({'sql': "DELETE FROM TM_LOGS WHERE TM_ID = :1", 'args': [meet_fix_log['tm_id']]})
    if activity_log:
        stmts.append({'sql': "DELETE FROM SARANG_ACTIVITY_LOGS WHERE ACTIVITY_ID = :1", 'args': [activity_log['activity_id']]})
    stmts.append({'sql': "UPDATE SARANG SET STAGE = '티엠' WHERE SARANG_ID = :1", 'args': [sarang_id]})
    client.tx(stmts)

    return JsonResponse({'success': True})


@csrf_exempt
def shed_reject(request, *args, **kwargs):
    # TODO: services/main/src/routes/assets.js 의 POST /shed-reject 포팅
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    return JsonResponse({"error": "not_implemented", "source": "services/main/src/routes/assets.js"}, status=501)


@csrf_exempt
def shed_revive(request, *args, **kwargs):
    # TODO: services/main/src/routes/assets.js 의 POST /shed-revive 포팅
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    return JsonResponse({"error": "not_implemented", "source": "services/main/src/routes/assets.js"}, status=501)


@csrf_exempt
@require_jwt
def shed_lookup_teams(request, *args, **kwargs):
    """유입자 이름 목록 → 그 사람의 현재 소속팀(REGION_CODE) 맵. shed 링크 번호(SOURCE_LINK)는
    신청 당시 고정값이라, 실제 유입자가 다른 팀 소속이면 그 팀으로 이관되도록 프론트에서
    이 값을 링크 번호보다 우선해서 씀."""
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)

    body = _json_body(request)
    names = [str(n).strip() for n in (body.get('names') or []) if isinstance(n, str) and str(n).strip()][:200]
    if not names:
        return JsonResponse({'ok': True, 'teams': {}})

    placeholders = ', '.join(f':{i + 1}' for i in range(len(names)))
    rows = DataRouterClient().query(
        f"""SELECT m.NAME, mah.REGION_CODE AS TEAM
              FROM MEMBERS m
              JOIN MEMBER_AFFILIATION_HISTORIES mah ON mah.MEMBER_ID = m.MEMBER_ID AND mah.IS_CURRENT = 1
             WHERE m.NAME IN ({placeholders}) AND m.DELETED_AT IS NULL""",
        names,
    )
    teams = {}
    for r in rows:
        if r['team'] and r['name'] not in teams:
            teams[r['name']] = r['team']
    return JsonResponse({'ok': True, 'teams': teams})


@csrf_exempt
@require_jwt
def habjaeyang_prior(request, *args, **kwargs):
    """합재양 작성 중 입력한 번호로 예전에 합재양을 쓴 적 있는 사람인지 — 작성일·인도자·티엠자·재가·마지막 매칭 결과
    (2026-11-16 사용자 요청, 중섭 확인용). 지금 쓰는 건(excludeId)은 뺌. 막지는 않고 화면에 보여주기만.
    card는 그때 합재양 본문(텔레그램 카드와 같은 글) — 화면에서 토글로 펼쳐 봄."""
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    body = _json_body(request)
    phone = re.sub(r'[^0-9]', '', str(body.get('phone') or ''))
    if len(phone) < 10:
        return JsonResponse({'success': True, 'list': []})
    client = DataRouterClient()
    rows = client.query(
        """SELECT s.SARANG_ID, h.IS_ACTIVE, spi.NAME, s.STAGE, h.APPROVAL_STATUS, h.ROUTE, h.TOOL,
                  TO_CHAR(h.CREATED_AT AT TIME ZONE 'Asia/Seoul', 'YYYY-MM-DD') AS HJ_DAY,
                  gm.NAME AS GUIDE_NAME, cm.NAME AS CALLER_NAME,
                  (SELECT NVL(msrc.LABEL, mrc.LABEL) FROM SARANG_MATCH_HISTORIES smh
                     LEFT JOIN MATCH_RESULT_CODES mrc ON mrc.RESULT_CODE = smh.RESULT
                     LEFT JOIN MATCH_SUB_REASON_CODES msrc ON msrc.RESULT_CODE = smh.RESULT AND msrc.SUB_CODE = smh.SUB_REASON
                    WHERE smh.SARANG_ID = s.SARANG_ID AND smh.RESULT IS NOT NULL
                    ORDER BY smh.MATCH_DEGREE DESC, smh.ATTEMPT_COUNT DESC FETCH FIRST 1 ROWS ONLY) AS LAST_MATCH
             FROM SARANG s
             JOIN SARANG_PERSONAL_INFO spi ON spi.PERSONAL_INFO_ID = s.PERSONAL_INFO_ID
             JOIN SARANG_HAB_JAE_YANG h ON h.SARANG_ID = s.SARANG_ID
             LEFT JOIN MEMBERS gm ON gm.MEMBER_ID = h.GUIDE_MEMBER_ID
             LEFT JOIN MEMBERS cm ON cm.MEMBER_ID = h.CALLER_MEMBER_ID
            WHERE spi.PHONE_NORMALIZED = :1 AND s.DELETED_AT IS NULL AND s.SARANG_ID <> :2
            ORDER BY h.CREATED_AT DESC FETCH FIRST 5 ROWS ONLY""",
        [phone, str(body.get('excludeId') or '-')],
    )
    return JsonResponse({'success': True, 'list': [{
        'name': r['name'], 'hjDay': r['hj_day'], 'guide': r['guide_name'], 'tmName': r['caller_name'],
        'approval': _APPROVAL_KO.get(r['approval_status'], ''), 'stage': r['stage'],
        'path': (r['route'] or '') + (f"({r['tool']})" if r['tool'] else ''), 'lastMatch': r['last_match'],
        # 카드 글은 활성 합재양 기준(_fetch) — 비활성(교체된 옛 합재양)이면 본문 없이 요약만
        'card': html.unescape(_build_hj_text(_fetch_hj(client, r['sarang_id']))) if r['is_active'] == '1' else '',
    } for r in rows]})


@csrf_exempt
@require_jwt
def shed_crm_match(request, *args, **kwargs):
    """홈 합재양 작성(도구노방·사쉐)에서 쓰려는 번호가 합당한 자 CRM(shed로 들어온 사랑이, 합재양 아직 없음)에
    있으면 그 사람 정보를 돌려줌 — 프론트가 "이 분 맞으신가요?"로 확인 후 CRM 건으로 이어 쓰게 해서,
    만남 픽스 기록이 빠진 채 새로 등록되는 걸 막음(2026-11-11)."""
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    phone = re.sub(r'[^0-9]', '', str(_json_body(request).get('phone') or ''))
    if len(phone) < 10:
        return JsonResponse({'success': True, 'match': None})
    r = DataRouterClient().query_one(
        """SELECT s.SARANG_ID, s.STAGE, s.AGE, s.MBTI, spi.NAME, spi.PHONE,
                  TO_CHAR(s.CREATED_AT AT TIME ZONE 'Asia/Seoul', 'YYYY-MM-DD') AS RECEIVED_DAY,
                  sid.REGION_NAME, im.NAME AS INTRODUCER_NAME, mah.REGION_CODE AS TEAM,
                  (SELECT trc.LABEL FROM TM_LOGS t JOIN TM_RESULT_CODES trc ON trc.RESULT_CODE = t.RESULT
                    WHERE t.SARANG_ID = s.SARANG_ID ORDER BY t.CREATED_AT DESC FETCH FIRST 1 ROWS ONLY) AS LAST_RESULT
             FROM SARANG s
             JOIN SARANG_PERSONAL_INFO spi ON spi.PERSONAL_INFO_ID = s.PERSONAL_INFO_ID
             JOIN SARANG_INFLOW_DETAILS sid ON sid.SARANG_ID = s.SARANG_ID
             LEFT JOIN MEMBERS im ON im.MEMBER_ID = sid.INTRODUCER_MEMBER_ID
             LEFT JOIN MEMBER_AFFILIATION_HISTORIES mah
               ON mah.MEMBER_ID = COALESCE(sid.INTRODUCER_MEMBER_ID, s.INFLOW_MEMBER_ID) AND mah.IS_CURRENT = 1
            WHERE spi.PHONE_NORMALIZED = :1 AND s.DELETED_AT IS NULL
              AND NOT EXISTS (SELECT 1 FROM SARANG_HAB_JAE_YANG h WHERE h.SARANG_ID = s.SARANG_ID AND h.IS_ACTIVE = 1)
            ORDER BY s.CREATED_AT DESC FETCH FIRST 1 ROWS ONLY""",
        [phone],
    )
    if not r:
        return JsonResponse({'success': True, 'match': None})
    return JsonResponse({'success': True, 'match': {
        'docId': r['sarang_id'], 'name': r['name'], 'phone': r['phone'], 'age': r['age'], 'mbti': r['mbti'],
        'stage': r['stage'], 'receivedDay': r['received_day'], 'regionName': r['region_name'],
        'introducer': r['introducer_name'], 'team': r['team'], 'lastResult': r['last_result'],
    }})


@csrf_exempt
@require_jwt
def shed_pending_reject(request, *args, **kwargs):
    """SARANG_INTAKE_QUEUE 반려 처리 — SARANG 행은 만들지 않고 상태만 rejected로."""
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)

    body = _json_body(request)
    intake_id = str(body.get('intakeId') or '').strip()
    if not intake_id:
        return JsonResponse({'success': False, 'message': 'intakeId 필요'}, status=400)

    client = DataRouterClient()
    intake = client.query_one("SELECT STATUS FROM SARANG_INTAKE_QUEUE WHERE INTAKE_ID = :1", [intake_id])
    if not intake:
        return JsonResponse({'success': False, 'message': '대기열 항목을 찾을 수 없습니다'}, status=404)
    if intake['status'] != 'submitted':
        return JsonResponse({'success': False, 'message': f"아직 이관 요청되지 않았거나 이미 처리된 항목입니다({intake['status']})"}, status=400)

    client.exec(
        """UPDATE SARANG_INTAKE_QUEUE SET STATUS = 'rejected', REVIEWED_BY_MEMBER_ID = :1, REVIEWED_AT = SYSTIMESTAMP
           WHERE INTAKE_ID = :2""",
        [request.user['sabun'], intake_id],
    )
    return JsonResponse({'success': True})


def _intake_people(client, body):
    """shed 이관 페이로드에서 유입자/조력자를 MEMBERS.MEMBER_ID로 변환 → (유입자 ID, 조력자 ID 콤마 문자열).
    이름 텍스트는 저장 안 하고 ID만 저장(표시할 땐 조회 시 MEMBERS 조인). 조력자 = 유입자 추첨(2명 이상
    후보)에서 낙첨된 사람들. shed가 사번을 같이 보내면 그대로 쓰고(신규), 없거나 재이관 시 placeholder인
    'existing'이면 이름으로 MEMBERS를 조회해서 구함(구버전 shed 호환 겸용)."""
    def resolve(sabun, name):
        sabun = str(sabun or '').strip()
        if sabun and sabun != 'existing':
            return sabun
        name = str(name or '').strip()
        if not name:
            return None
        row = client.query_one(
            "SELECT MEMBER_ID FROM MEMBERS WHERE NAME = :1 AND DELETED_AT IS NULL FETCH FIRST 1 ROWS ONLY",
            [name],
        )
        return row['member_id'] if row else None

    introducer_id = resolve(body.get('introducerSabun'), body.get('introducer'))
    helper_names = body.get('helperNames') or []
    helper_sabuns = body.get('helperSabuns') or []
    helper_ids = []
    for i, name in enumerate(helper_names):
        mid = resolve(helper_sabuns[i] if i < len(helper_sabuns) else None, name)
        if mid:
            helper_ids.append(mid)
    return introducer_id, ', '.join(helper_ids) or None


_shed_log = logging.getLogger('api.views.assets')


_MBTI_RE = re.compile(r'^[EI][NS][TF][JP]$')


def _shed_mbti(mbti, rest):
    """shed 신청서는 MBTI를 'rest'(예전 휴식 유형 칸) 키로 보냄 → mbti가 없으면 rest가 MBTI 모양일 때 그걸 씀."""
    for v in (mbti, rest):
        v = str(v or '').strip().upper()
        if _MBTI_RE.match(v):
            return v
    return None


def _shed_applied_at(v):
    """shed 신청 시각(시트 A열, GAS가 ISO로 보냄) → UTC 'YYYY-MM-DD HH:MM:SS'. 시간대 없으면 KST로 봄. 못 읽으면 None."""
    v = str(v or '').strip()
    if not v:
        return None
    try:
        dt = datetime.datetime.fromisoformat(v.replace('Z', '+00:00').replace(' ', 'T'))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo('Asia/Seoul'))
    return dt.astimezone(datetime.timezone.utc).strftime('%Y-%m-%d %H:%M:%S')


def _shed_tm_datetime(v):
    """TO_TIMESTAMP 'YYYY-MM-DD"T"HH24:MI'에 맞춤 — 초/공백 구분('2026-10-03 19:00:00')이 오면 ORA-01830으로 500 났음."""
    v = str(v or '').strip().replace(' ', 'T')
    if v.endswith('Z') or '+' in v[10:]:
        # GAS가 시트 날짜 셀을 다시 읽어 보내면 UTC ISO('...T10:00:00.000Z')로 옴 — KST 벽시계로 바꿔야 9시간 안 밀림
        try:
            dt = datetime.datetime.fromisoformat(v.replace('Z', '+00:00'))
            return dt.astimezone(ZoneInfo('Asia/Seoul')).strftime('%Y-%m-%dT%H:%M')
        except ValueError:
            pass
    if len(v) >= 16 and v[10] == 'T':
        return v[:16]
    return v[:10] or None


@csrf_exempt
def shed_webhook(request, *args, **kwargs):
    try:
        return _shed_webhook(request)
    except Exception:
        _shed_log.exception('[shed_webhook] 500 name=%r', _json_body(request).get('name'))
        return JsonResponse({'ok': False, 'message': 'server error'}, status=500)


def _shed_webhook(request):
    """shed 프로젝트(Google Apps Script 경유)가 호출.
    - 최초 신청(name/phone 포함): SARANG_INTAKE_QUEUE에 pending으로 적재.
    - type 없이 env/introducer까지 동봉(현재 라이브 GAS의 "이관하기" 페이로드): 바로 submitted로 적재.
    - {type:'update', rowNum}: shed 관리자의 "이관하기" — pending을 submitted로
      전환만 함(Ddochi 담당자의 이관받기/반려하기를 건너뛰지 않도록, SARANG은
      아직 안 만듦)."""
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)

    shed_key = settings.SHED_INTERNAL_KEY
    if not shed_key or request.headers.get('X-Shed-Key') != shed_key:
        _shed_log.warning('[shed_webhook] 401 key mismatch')
        return JsonResponse({'ok': False}, status=401)

    body = _json_body(request)

    if body.get('type') == 'update':
        intake_id = str(body.get('rowNum') or '').strip()
        if not intake_id:
            return JsonResponse({'ok': False, 'message': 'rowNum 필요'}, status=400)
        env = str(body.get('env') or '').strip() or None
        reaction = str(body.get('reaction') or '').strip() or None
        tm_location = str(body.get('tmLocation') or '').strip() or None
        tm_datetime = _shed_tm_datetime(body.get('tmDatetime'))

        client = DataRouterClient()
        introducer_id, helper_ids_str = _intake_people(client, body)

        affected = client.exec(
            """UPDATE SARANG_INTAKE_QUEUE
                  SET STATUS = 'submitted', ENV = :1, REACTION = :2, INTRODUCER_MEMBER_ID = :3, LOCATION = :4,
                      HELPER_MEMBER_IDS = :5,
                      TM_RESERVED_AT = CASE WHEN :6 IS NOT NULL THEN TO_TIMESTAMP(:7, 'YYYY-MM-DD"T"HH24:MI') END
                WHERE INTAKE_ID = :8 AND STATUS = 'pending'""",
            [env, reaction, introducer_id, tm_location, helper_ids_str, tm_datetime, tm_datetime, intake_id],
        )
        if not affected:
            _shed_log.warning('[shed_webhook] update target missing rowNum=%s', intake_id)
            return JsonResponse({'ok': False, 'message': '대상을 찾을 수 없거나 이미 처리됨'}, status=400)
        return JsonResponse({'ok': True})

    name = str(body.get('name') or '').strip()
    phone_raw = re.sub(r'\s', '', str(body.get('phone') or ''))
    phone_normalized = re.sub(r'[^0-9]', '', phone_raw)
    age = body.get('age')
    try:
        age = int(age) if age else None
    except (TypeError, ValueError):
        age = None
    event = str(body.get('event') or '').strip()
    region = str(body.get('region') or '').strip() or None
    reaction = str(body.get('reaction') or '').strip() or None
    tm_location = str(body.get('tmLocation') or '').strip() or None
    tm_datetime = _shed_tm_datetime(body.get('tmDatetime'))
    rest_type = str(body.get('rest') or '').strip() or None
    applied_at = _shed_applied_at(body.get('appliedAt'))  # shed 신청 시각 — 합당한자 전 지역 공개 기준
    mbti = _shed_mbti(body.get('mbti'), rest_type)

    if not name or len(phone_normalized) < 10:
        _shed_log.warning('[shed_webhook] 400 name=%r phone_digits=%d', name, len(phone_normalized))
        return JsonResponse({'ok': False, 'message': '이름/전화번호 필요'}, status=400)
    if event not in ['1', '2', '3', '4', '5', '6']:
        _shed_log.warning('[shed_webhook] 400 name=%r event=%r', name, event)
        return JsonResponse({'ok': False, 'message': '링크 번호 오류'}, status=400)

    client = DataRouterClient()
    existing = client.query_one(
        "SELECT INTAKE_ID FROM SARANG_INTAKE_QUEUE WHERE PHONE_NORMALIZED = :1 AND STATUS IN ('pending', 'submitted') "
        "FETCH FIRST 1 ROWS ONLY",
        [phone_normalized],
    )
    if existing:
        _shed_log.warning('[shed_webhook] skipped duplicate phone name=%r existing=%s', name, existing['intake_id'])
        return JsonResponse({'ok': True, 'skipped': True})

    # 현재 라이브 GAS(Code.gs)는 신청 때는 시트에만 저장하고, shed 관리자가 "이관하기"를 누를 때
    # type 없이 env/introducer까지 채운 전체 페이로드를 한 번에 보냄(레거시 shed-webhook과 같은
    # 계약) — 그런 요청은 대기(pending)를 거치지 않고 바로 제출(submitted)로 넣어야 이관받기
    # 목록(shed_pending_list)에 뜸. env/introducer가 없으면 기존처럼 신청 직후의 pending.
    # 거주지(address)는 큐에 담을 컬럼이 없고 이관받기도 안 옮겨서 여기서도 버림.
    env = str(body.get('env') or '').strip() or None
    introducer_name = str(body.get('introducer') or '').strip()
    is_transfer = bool(env or introducer_name)
    introducer_id, helper_ids_str = _intake_people(client, body)

    intake_id = uuid.uuid4().hex.upper()
    client.exec(
        """INSERT INTO SARANG_INTAKE_QUEUE
             (INTAKE_ID, NAME, PHONE, PHONE_NORMALIZED, AGE, MBTI, SOURCE_LINK,
              REGION_NAME, REACTION, LOCATION, REST_TYPE, STATUS, ENV, INTRODUCER_MEMBER_ID, HELPER_MEMBER_IDS,
              TM_RESERVED_AT, APPLIED_AT)
           VALUES (:1, :2, :3, :4, :5, :6, :7, :8, :9, :10, :11, :12, :13, :14, :15,
                   CASE WHEN :16 IS NOT NULL THEN TO_TIMESTAMP(:17, 'YYYY-MM-DD"T"HH24:MI') END,
                   CASE WHEN :18 IS NOT NULL THEN FROM_TZ(TO_TIMESTAMP(:19, 'YYYY-MM-DD HH24:MI:SS'), 'UTC') END)""",
        [intake_id, name, phone_raw, phone_normalized, age, mbti, int(event),
         region, reaction, tm_location, rest_type,
         'submitted' if is_transfer else 'pending', env, introducer_id, helper_ids_str, tm_datetime, tm_datetime,
         applied_at, applied_at],
    )
    return JsonResponse({'ok': True, 'skipped': False, 'intakeId': intake_id})


@csrf_exempt
@require_jwt
def shed_pending_list(request, *args, **kwargs):
    """SARANG_INTAKE_QUEUE의 submitted(shed 관리자가 이관하기 클릭한) 항목 목록 —
    Ddochi 담당자의 이관받기/반려하기 대상."""
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)

    client = DataRouterClient()
    rows = client.query(
        """SELECT q.INTAKE_ID, q.NAME, q.PHONE, q.AGE, q.MBTI, q.SOURCE_LINK, q.REGION_NAME, q.REACTION,
                  q.LOCATION, q.ENV, im.NAME AS INTRODUCER_NAME, imah.REGION_CODE AS INTRODUCER_REGION,
                  q.HELPER_MEMBER_IDS, q.TM_RESERVED_AT, q.CREATED_AT, q.APPLIED_AT
             FROM SARANG_INTAKE_QUEUE q
             LEFT JOIN MEMBERS im ON im.MEMBER_ID = q.INTRODUCER_MEMBER_ID
             LEFT JOIN MEMBER_AFFILIATION_HISTORIES imah ON imah.MEMBER_ID = q.INTRODUCER_MEMBER_ID AND imah.IS_CURRENT = 1
            WHERE q.STATUS = 'submitted'
            ORDER BY q.CREATED_AT ASC"""
    )
    _helper_names = _helper_names_resolver(client, rows)
    list_ = [{
        'intakeId': r['intake_id'], 'name': r['name'], 'phone': r['phone'], 'age': r['age'],
        'mbti': r['mbti'], 'sourceLink': r['source_link'], 'regionName': r['region_name'], 'reaction': r['reaction'],
        'location': r['location'], 'env': r['env'], 'introducerName': r['introducer_name'],
        'introducerRegion': r['introducer_region'],  # 합당한자(지역별) 화면 필터용 — 유입자 소속
        'helperNames': _helper_names(r['helper_member_ids']),
        'tmReservedAt': r['tm_reserved_at'], 'createdAt': r['created_at'], 'appliedAt': r['applied_at'],
    } for r in rows]
    return JsonResponse({'success': True, 'list': list_})


@csrf_exempt
@require_jwt
def shed_pending_rejected_list(request, *args, **kwargs):
    """SARANG_INTAKE_QUEUE의 rejected 항목 목록 — 회생하기(되살리기) 대상."""
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)

    client = DataRouterClient()
    rows = client.query(
        """SELECT q.INTAKE_ID, q.NAME, q.PHONE, q.AGE, q.MBTI, q.SOURCE_LINK, q.REGION_NAME, q.REACTION,
                  q.LOCATION, q.ENV, im.NAME AS INTRODUCER_NAME, imah.REGION_CODE AS INTRODUCER_REGION,
                  q.HELPER_MEMBER_IDS, q.TM_RESERVED_AT, q.CREATED_AT
             FROM SARANG_INTAKE_QUEUE q
             LEFT JOIN MEMBERS im ON im.MEMBER_ID = q.INTRODUCER_MEMBER_ID
             LEFT JOIN MEMBER_AFFILIATION_HISTORIES imah ON imah.MEMBER_ID = q.INTRODUCER_MEMBER_ID AND imah.IS_CURRENT = 1
            WHERE q.STATUS = 'rejected'
            ORDER BY q.REVIEWED_AT DESC"""
    )
    _helper_names = _helper_names_resolver(client, rows)
    list_ = [{
        'intakeId': r['intake_id'], 'name': r['name'], 'phone': r['phone'], 'age': r['age'],
        'mbti': r['mbti'], 'sourceLink': r['source_link'], 'regionName': r['region_name'], 'reaction': r['reaction'],
        'location': r['location'], 'env': r['env'], 'introducerName': r['introducer_name'],
        'introducerRegion': r['introducer_region'],
        'helperNames': _helper_names(r['helper_member_ids']),
        'tmReservedAt': r['tm_reserved_at'], 'createdAt': r['created_at'],
    } for r in rows]
    return JsonResponse({'success': True, 'list': list_})


@csrf_exempt
@require_jwt
def shed_pending_revive(request, *args, **kwargs):
    """반려된(rejected) 큐 항목을 되살려 submitted로 되돌림 — 이관받기 목록에 재등장."""
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)

    body = _json_body(request)
    intake_id = str(body.get('intakeId') or '').strip()
    if not intake_id:
        return JsonResponse({'success': False, 'message': 'intakeId 필요'}, status=400)

    affected = DataRouterClient().exec(
        "UPDATE SARANG_INTAKE_QUEUE SET STATUS = 'submitted' WHERE INTAKE_ID = :1 AND STATUS = 'rejected'",
        [intake_id],
    )
    if not affected:
        return JsonResponse({'success': False, 'message': '반려 상태인 건을 찾을 수 없어요'}, status=400)
    return JsonResponse({'success': True})


if __name__ == '__main__':  # python -m api.views.assets — shed MBTI 자체 점검
    assert _shed_mbti(None, 'ISTP') == 'ISTP'
    assert _shed_mbti('', 'enfj') == 'ENFJ'
    assert _shed_mbti('INFP', 'ISTP') == 'INFP'
    assert _shed_mbti(None, '낮잠') is None
    assert _shed_mbti(None, None) is None
    print('ok')
