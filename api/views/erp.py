# ERP(관리자 분석) API — 구 erp.ddochi.cloud(Node, 구 PROSPECTS 스키마)를 V2 SARANG 기준으로 옮긴 것.
# 섭외이력 조회 · TM 결과 집계 · 전환 퍼널 · 주간 보고서. 기준/용어 매핑은 erp-v2/context-notes.md.
# 집계는 (지역, 구역) 단위 행으로 내려주고, 지역/구역 드릴다운·합계는 프론트에서 묶음.
import datetime

from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt

from api.auth.gate import require_jwt
from api.clients.data_router import DataRouterClient
from api.telegram.matching_dashboard import _MATCH_RESULT_ICON
from api.util.business_date import appr_at_sql
from api.views.daily_report import _json_body

# 사랑이 지역 = 유입자(없으면 이관받은 사람)의 현재 소속 — 다른 화면과 같은 규칙
_INTRO_MAH = """JOIN MEMBER_AFFILIATION_HISTORIES mah
               ON mah.MEMBER_ID = COALESCE((SELECT x.INTRODUCER_MEMBER_ID FROM SARANG_INFLOW_DETAILS x WHERE x.SARANG_ID = s.SARANG_ID), s.INFLOW_MEMBER_ID)
              AND mah.IS_CURRENT = 1"""
# 매칭 결과는 인도자(활성 합재양 GUIDE) 기준 — 매칭 현황판과 같은 규칙
_GUIDE_MAH = """JOIN MEMBER_AFFILIATION_HISTORIES mah
               ON mah.MEMBER_ID = COALESCE((SELECT g.GUIDE_MEMBER_ID FROM SARANG_HAB_JAE_YANG g WHERE g.SARANG_ID = s.SARANG_ID AND g.IS_ACTIVE = 1 AND ROWNUM = 1),
                                           (SELECT x.INTRODUCER_MEMBER_ID FROM SARANG_INFLOW_DETAILS x WHERE x.SARANG_ID = s.SARANG_ID), s.INFLOW_MEMBER_ID)
              AND mah.IS_CURRENT = 1"""
# 실제로 교사와 만난 매칭 결과(취소/밀림/미기입은 안 만난 것)
_MET_RESULTS = "('UNFIT', 'DROPOUT', 'SECOND_MEET', 'CONSULT_WIN')"
_STAGES_FROM = {  # 그 단계 이상(드랍돼도 STAGE는 그대로 남음)
    '만픽': "('만픽','합재양','재가','매칭','상따','성홀','성따','복방','센')",
    '합재양': "('합재양','재가','매칭','상따','성홀','성따','복방','센')",
    '재가': "('재가','매칭','상따','성홀','성따','복방','센')",
    '상따': "('상따','성홀','성따','복방','센')",
}

# 기간 안에 유입된 사람(s)이 지금까지 각 단계에 도달했나 — 전환 퍼널·찾기 분석 공용 SELECT 조각
_REACH_SUMS = f"""COUNT(*) AS REG,
               SUM(CASE WHEN s.STAGE IN {_STAGES_FROM['만픽']} OR EXISTS (SELECT 1 FROM TM_LOGS t WHERE t.SARANG_ID = s.SARANG_ID AND t.RESULT = 'MEET_FIX')
                        THEN 1 ELSE 0 END) AS MEET_FIX,
               SUM(CASE WHEN s.STAGE IN {_STAGES_FROM['합재양']} OR EXISTS (SELECT 1 FROM SARANG_HAB_JAE_YANG h WHERE h.SARANG_ID = s.SARANG_ID)
                        THEN 1 ELSE 0 END) AS HJY,
               SUM(CASE WHEN s.STAGE IN {_STAGES_FROM['재가']}
                          OR EXISTS (SELECT 1 FROM SARANG_ACTIVITY_LOGS al WHERE al.SARANG_ID = s.SARANG_ID AND al.EVENT_TYPE = '재가처리')
                          OR EXISTS (SELECT 1 FROM SARANG_HAB_JAE_YANG h WHERE h.SARANG_ID = s.SARANG_ID AND h.APPROVAL_STATUS = 'approved')
                        THEN 1 ELSE 0 END) AS JAEGA,
               SUM(CASE WHEN s.STAGE IN {_STAGES_FROM['상따']}
                          OR EXISTS (SELECT 1 FROM SARANG_MATCH_HISTORIES mh WHERE mh.SARANG_ID = s.SARANG_ID AND mh.RESULT IN {_MET_RESULTS})
                        THEN 1 ELSE 0 END) AS MET,
               SUM(CASE WHEN s.STAGE IN {_STAGES_FROM['상따']}
                          OR EXISTS (SELECT 1 FROM SARANG_MATCH_HISTORIES mh WHERE mh.SARANG_ID = s.SARANG_ID AND mh.RESULT = 'CONSULT_WIN')
                        THEN 1 ELSE 0 END) AS CONSULT"""


def _in_range(col):
    """KST 달력 날짜 [from, to] — 바인드 2개(from, to 문자열 'YYYY-MM-DD')를 차례로 받음."""
    return (f"{col} >= FROM_TZ(TO_TIMESTAMP(?, 'YYYY-MM-DD'), 'Asia/Seoul') "
            f"AND {col} < FROM_TZ(TO_TIMESTAMP(?, 'YYYY-MM-DD'), 'Asia/Seoul') + INTERVAL '1' DAY")


def _numbered(sql):
    """? 자리표시를 :1, :2 … 로 — data_router는 같은 번호를 두 번 못 씀(ORA-01008)이라 매번 새 번호."""
    out, n = [], 0
    for ch in sql:
        if ch == '?':
            n += 1
            out.append(f':{n}')
        else:
            out.append(ch)
    return ''.join(out)


def _q(client, sql, args, **opts):
    return client.query(_numbered(sql), args, **opts)


# ERP를 비번 없이 쓰는 직책(2026-12-02 사용자 결정) — 관리자·수지역장, 지역전도서기·지역부전서,
# 수부전도서기(이어진)·전도교관(손건하). 청년회 직책은 뺌(비번 입력하면 들어감)
_ERP_POSITIONS = ('admin', 'executive', 'region_mission_clerk', 'team_mission_clerk',
                  'disp_sub_region_mission_clerk', 'region_lead')


def _is_admin(request, client):
    # 홈 ERP 버튼 비번(adminUnlocked) 또는 _ERP_POSITIONS 직책(비번 없이 바로)
    marks = ', '.join(f"'{c}'" for c in _ERP_POSITIONS)
    return request.user.get('adminUnlocked') or client.query_one(
        f"""SELECT 1 AS OK FROM MEMBER_POSITION_MAPPINGS mpm
             WHERE mpm.MEMBER_ID = :1 AND mpm.POSITION_CODE IN ({marks})
             FETCH FIRST 1 ROWS ONLY""",
        [request.user['sabun']],
    )


def _admin_view(fn):
    """POST + JWT + 관리자 확인 후 fn(client, body) 결과를 JSON으로."""
    @csrf_exempt
    @require_jwt
    def view(request, *args, **kwargs):
        if request.method != 'POST':
            return JsonResponse({'error': 'method_not_allowed'}, status=405)
        client = DataRouterClient()
        if not _is_admin(request, client):
            return JsonResponse({'success': False, 'message': '관리자만 볼 수 있어'}, status=403)
        body = _json_body(request)
        body['_sabun'] = request.user['sabun']  # 저장 API가 누가 바꿨는지 남길 때 씀
        try:
            return JsonResponse({'success': True, **fn(client, body)})
        except ValueError as e:
            return JsonResponse({'success': False, 'message': str(e)}, status=400)
    view.__name__ = fn.__name__
    return view


def _dates(body):
    try:
        frm = datetime.date.fromisoformat(str(body.get('from') or ''))
        to = datetime.date.fromisoformat(str(body.get('to') or ''))
    except ValueError:
        raise ValueError('기간(from/to)을 YYYY-MM-DD로 보내줘')
    if to < frm or (to - frm).days > 400:
        raise ValueError('기간이 이상해 (시작 ≤ 끝, 최대 400일)')
    return frm, to


# ── 섭외이력 조회 ──────────────────────────────────────────────

@_admin_view
def erp_access(client, body):
    """ERP 들어갈 수 있는지만 — 관리자급 직책이면 비번 없이 바로(2026-12-02, 전서 요청)."""
    return {}


@_admin_view
def erp_search(client, body):
    q = str(body.get('q') or '').strip()
    if not q:
        raise ValueError('이름이나 전화번호를 넣어줘')
    digits = ''.join(ch for ch in q if ch.isdigit())
    cond, arg = ('spi.PHONE_NORMALIZED LIKE ?', f'%{digits}%') if len(digits) >= 4 else ('spi.NAME LIKE ?', f'%{q}%')
    rows = _q(client, f"""
        SELECT s.SARANG_ID, spi.NAME, spi.PHONE, s.STAGE, s.INFLOW_DATE, mah.REGION_CODE, mah.DISTRICT_CODE,
               COALESCE(im.NAME, m.NAME) AS INTRODUCER_NAME, gm.NAME AS GUIDE_NAME
          FROM SARANG s
          JOIN SARANG_PERSONAL_INFO spi ON spi.PERSONAL_INFO_ID = s.PERSONAL_INFO_ID
          JOIN MEMBERS m ON m.MEMBER_ID = s.INFLOW_MEMBER_ID
          {_INTRO_MAH}
          LEFT JOIN SARANG_INFLOW_DETAILS sid ON sid.SARANG_ID = s.SARANG_ID
          LEFT JOIN MEMBERS im ON im.MEMBER_ID = sid.INTRODUCER_MEMBER_ID
          LEFT JOIN SARANG_HAB_JAE_YANG h ON h.SARANG_ID = s.SARANG_ID AND h.IS_ACTIVE = 1
          LEFT JOIN MEMBERS gm ON gm.MEMBER_ID = h.GUIDE_MEMBER_ID
         WHERE s.DELETED_AT IS NULL AND {cond}
         ORDER BY s.INFLOW_DATE DESC""", [arg], fetch_limit=100)
    return {'list': rows}


def _match_label(r):
    """"N차 만남 · 결과" — 2차만남(SECOND_MEET) 결과는 다음 만남을 잡았다는 뜻이라 "N+1차 만남 잡음"으로."""
    deg = int(r['match_degree'] or 1)
    attempt = int(r['attempt_count'] or 1)
    head = f"{deg}차 만남" + (f" ({attempt}번째 일정)" if attempt > 1 else '')
    result = f"{deg + 1}차 만남 잡음" if r['result_label'] == '2차만남' else r['result_label']
    return f"{head} · {result}"


@_admin_view
def erp_sarang_detail(client, body):
    sid = str(body.get('sarangId') or '')
    info = client.query_one(
        f"""SELECT s.SARANG_ID, spi.NAME, spi.PHONE, spi.RESIDENCE_STATION, s.AGE, s.GENDER, s.MBTI, s.STAGE,
                   s.CURRENT_PROCESS, s.RECRUITMENT_TYPE, s.INFLOW_DATE, mah.REGION_CODE, mah.DISTRICT_CODE,
                   COALESCE(im.NAME, m.NAME) AS INTRODUCER_NAME, sid.REACTION, sid.LOCATION, sid.ENV, sid.SOURCE_LINK, sid.HELPER_MEMBER_IDS,
                   -- 합재양 전 shed 유입은 도구노방 · 사쉐 (찾기 분석과 같은 규칙)
                   COALESCE(h.ROUTE, CASE WHEN h.SARANG_ID IS NULL AND sid.SOURCE_LINK IS NOT NULL THEN '도구노방' END) AS ROUTE,
                   COALESCE(h.TOOL, CASE WHEN h.SARANG_ID IS NULL AND sid.SOURCE_LINK IS NOT NULL THEN '사쉐' END) AS TOOL,
                   h.APPROVAL_STATUS, h.MATCH_SCHEDULED_AT,
                   gm.NAME AS GUIDE_NAME, cm.NAME AS CALLER_NAME, COALESCE(tm.NAME, h.TEACHER_NAME_OVERRIDE) AS TEACHER_NAME
              FROM SARANG s
              JOIN SARANG_PERSONAL_INFO spi ON spi.PERSONAL_INFO_ID = s.PERSONAL_INFO_ID
              JOIN MEMBERS m ON m.MEMBER_ID = s.INFLOW_MEMBER_ID
              {_INTRO_MAH}
              LEFT JOIN SARANG_INFLOW_DETAILS sid ON sid.SARANG_ID = s.SARANG_ID
              LEFT JOIN MEMBERS im ON im.MEMBER_ID = sid.INTRODUCER_MEMBER_ID
              LEFT JOIN SARANG_HAB_JAE_YANG h ON h.SARANG_ID = s.SARANG_ID AND h.IS_ACTIVE = 1
              LEFT JOIN MEMBERS gm ON gm.MEMBER_ID = h.GUIDE_MEMBER_ID
              LEFT JOIN MEMBERS cm ON cm.MEMBER_ID = h.CALLER_MEMBER_ID
              LEFT JOIN MEMBERS tm ON tm.MEMBER_ID = h.TEACHER_MEMBER_ID
             WHERE s.SARANG_ID = :1 AND s.DELETED_AT IS NULL""", [sid])
    if not info:
        raise ValueError('없는 사랑이야')
    calls = client.query(
        """SELECT tl.CREATED_AT AS AT, trc.LABEL, COALESCE(tsr.LABEL, tl.SUB_REASON) AS DETAIL, m.NAME AS ACTOR
             FROM TM_LOGS tl JOIN TM_RESULT_CODES trc ON trc.RESULT_CODE = tl.RESULT
             LEFT JOIN TM_SUB_REASON_CODES tsr ON tsr.RESULT_CODE = tl.RESULT AND tsr.SUB_CODE = tl.SUB_REASON
             JOIN MEMBERS m ON m.MEMBER_ID = tl.CALLER_MEMBER_ID
            WHERE tl.SARANG_ID = :1""", [sid])
    acts = client.query(
        """SELECT al.CREATED_AT AS AT, al.EVENT_TYPE AS LABEL, m.NAME AS ACTOR
             FROM SARANG_ACTIVITY_LOGS al JOIN MEMBERS m ON m.MEMBER_ID = al.ACTOR_MEMBER_ID
            WHERE al.SARANG_ID = :1""", [sid])
    # 매칭 이력엔 교사가 안 채워짐(교사는 합재양에만 저장) → 활성 합재양 교사로 보충. 세부사유는 코드 → 라벨
    matches = client.query(
        """SELECT COALESCE(mh.MATCHED_AT, mh.CREATED_AT) AS AT, mh.MATCH_DEGREE, mh.ATTEMPT_COUNT,
                  COALESCE(mrc.LABEL, '진행 예정') AS RESULT_LABEL, COALESCE(msr.LABEL, mh.SUB_REASON) AS SUB_REASON, mh.MATCH_LOCATION,
                  COALESCE(m.NAME, h.TEACHER_NAME_OVERRIDE) AS TEACHER
             FROM SARANG_MATCH_HISTORIES mh
             LEFT JOIN MATCH_RESULT_CODES mrc ON mrc.RESULT_CODE = mh.RESULT
             LEFT JOIN MATCH_SUB_REASON_CODES msr ON msr.RESULT_CODE = mh.RESULT AND msr.SUB_CODE = mh.SUB_REASON
             LEFT JOIN SARANG_HAB_JAE_YANG h ON h.SARANG_ID = mh.SARANG_ID AND h.IS_ACTIVE = 1
             LEFT JOIN MEMBERS m ON m.MEMBER_ID = COALESCE(mh.TEACHER_MEMBER_ID, h.TEACHER_MEMBER_ID)
            WHERE mh.SARANG_ID = :1""", [sid])
    timeline = (
        [{'at': info['inflow_date'], 'kind': 'inflow', 'label': '찾기', 'actor': info['introducer_name']}]
        + [{'at': r['at'], 'kind': 'call', 'label': r['label'], 'detail': r['detail'], 'actor': r['actor']} for r in calls]
        + [{'at': r['at'], 'kind': 'activity', 'label': r['label'], 'actor': r['actor']} for r in acts]
        + [{'at': r['at'], 'kind': 'match', 'label': _match_label(r),
            'detail': ' / '.join(x for x in (r['sub_reason'], r['match_location']) if x), 'actor': r['teacher']}
           for r in matches]
    )
    timeline.sort(key=lambda x: x['at'] or '', reverse=True)
    # 조력자 — shed 이관 때 같이 저장된 MEMBER_ID 목록(콤마 구분) → 이름
    from api.views.assets import _helper_names_resolver
    info['helper_names'] = _helper_names_resolver(client, [info])(info.get('helper_member_ids'))
    return {'info': info, 'timeline': timeline}


# ── TM 결과 집계 ──────────────────────────────────────────────

@_admin_view
def erp_tm_stats(client, body):
    """통화한 사람(현재 소속)별 결과 건수 + 재가(그 사랑이의 마지막 만남픽스를 잡은 사람에게 귀속)."""
    frm, to = _dates(body)
    calls = _q(client, f"""
        SELECT tl.CALLER_MEMBER_ID AS MEMBER_ID, m.NAME, mah.REGION_CODE, mah.DISTRICT_CODE, tl.RESULT, COUNT(*) AS N
          FROM TM_LOGS tl
          JOIN MEMBERS m ON m.MEMBER_ID = tl.CALLER_MEMBER_ID
          LEFT JOIN MEMBER_AFFILIATION_HISTORIES mah ON mah.MEMBER_ID = tl.CALLER_MEMBER_ID AND mah.IS_CURRENT = 1
         WHERE {_in_range('tl.CREATED_AT')}
         GROUP BY tl.CALLER_MEMBER_ID, m.NAME, mah.REGION_CODE, mah.DISTRICT_CODE, tl.RESULT""",
        [frm.isoformat(), to.isoformat()], fetch_limit=20000)
    jaega = _q(client, f"""
        SELECT mf.CALLER_MEMBER_ID AS MEMBER_ID, m.NAME, mah.REGION_CODE, mah.DISTRICT_CODE, COUNT(DISTINCT al.SARANG_ID) AS N
          FROM SARANG_ACTIVITY_LOGS al
          JOIN (SELECT SARANG_ID, MAX(CALLER_MEMBER_ID) KEEP (DENSE_RANK LAST ORDER BY CREATED_AT) AS CALLER_MEMBER_ID
                  FROM TM_LOGS WHERE RESULT = 'MEET_FIX' GROUP BY SARANG_ID) mf ON mf.SARANG_ID = al.SARANG_ID
          JOIN MEMBERS m ON m.MEMBER_ID = mf.CALLER_MEMBER_ID
          LEFT JOIN MEMBER_AFFILIATION_HISTORIES mah ON mah.MEMBER_ID = mf.CALLER_MEMBER_ID AND mah.IS_CURRENT = 1
         WHERE al.EVENT_TYPE = '재가처리' AND {_in_range(appr_at_sql('al.CREATED_AT'))}
         GROUP BY mf.CALLER_MEMBER_ID, m.NAME, mah.REGION_CODE, mah.DISTRICT_CODE""",
        [frm.isoformat(), to.isoformat()], fetch_limit=5000)

    people = {}

    def person(r):
        return people.setdefault(r['member_id'], {
            'memberId': r['member_id'], 'name': r['name'], 'region': r['region_code'], 'district': r['district_code'],
            'total': 0, 'NO_ANSWER': 0, 'RESERVED_TM': 0, 'MEET_FIX': 0, 'UNFIT': 0, 'REJECT': 0, 'INVALID': 0, 'jaega': 0,
        })
    for r in calls:
        p = person(r)
        p[r['result']] = p.get(r['result'], 0) + int(r['n'])
        p['total'] += int(r['n'])
    for r in jaega:
        person(r)['jaega'] += int(r['n'])
    return {'rows': list(people.values())}


# ── 기간 지표 (주간 보고서 · 퍼널 기간 내 발생) ───────────────────

def _period_metrics(client, frm, to):
    """(지역, 구역)별 기간 내 발생 건수. 사랑이 단위 지표는 사람당 한 번만 셈."""
    a = [frm.isoformat(), to.isoformat()]
    out = {}

    def add(rows, key=None):
        for r in rows:
            k = (r['region_code'], r['district_code'])
            m = out.setdefault(k, {})
            name = key or r['k']
            m[name] = m.get(name, 0) + int(r['n'] or 0)

    add(_q(client, f"""
        SELECT mah.REGION_CODE, mah.DISTRICT_CODE, CASE s.RECRUITMENT_TYPE WHEN 'ONLINE' THEN 'inflowOn' ELSE 'inflowOff' END AS K, COUNT(*) AS N
          FROM SARANG s {_INTRO_MAH}
         WHERE s.DELETED_AT IS NULL AND {_in_range('s.INFLOW_DATE')}
         GROUP BY mah.REGION_CODE, mah.DISTRICT_CODE, s.RECRUITMENT_TYPE""", a))
    # 만남픽스 — 티엠 '만남 픽스' 기록. 합재양에서 바로 등록돼 티엠 기록이 아예 없는 건은 합재양 작성 시점을 만남픽스로 봄
    add(_q(client, f"""
        SELECT mah.REGION_CODE, mah.DISTRICT_CODE, COUNT(DISTINCT s.SARANG_ID) AS N
          FROM (SELECT SARANG_ID FROM TM_LOGS tl WHERE tl.RESULT = 'MEET_FIX' AND {_in_range('tl.CREATED_AT')}
                UNION
                SELECT al.SARANG_ID FROM SARANG_ACTIVITY_LOGS al
                 WHERE al.EVENT_TYPE = '합재양작성' AND {_in_range('al.CREATED_AT')}
                   AND NOT EXISTS (SELECT 1 FROM TM_LOGS t WHERE t.SARANG_ID = al.SARANG_ID AND t.RESULT = 'MEET_FIX')) e
          JOIN SARANG s ON s.SARANG_ID = e.SARANG_ID AND s.DELETED_AT IS NULL {_INTRO_MAH}
         GROUP BY mah.REGION_CODE, mah.DISTRICT_CODE""", a + a), 'meetFix')
    for event, key, at in (('합재양작성', 'hjy', 'al.CREATED_AT'), ('재가처리', 'jaega', appr_at_sql('al.CREATED_AT'))):
        add(_q(client, f"""
            SELECT mah.REGION_CODE, mah.DISTRICT_CODE, COUNT(DISTINCT s.SARANG_ID) AS N
              FROM SARANG_ACTIVITY_LOGS al JOIN SARANG s ON s.SARANG_ID = al.SARANG_ID AND s.DELETED_AT IS NULL {_INTRO_MAH}
             WHERE al.EVENT_TYPE = ? AND {_in_range(at)}
             GROUP BY mah.REGION_CODE, mah.DISTRICT_CODE""", [event, *a]), key)
    # 매칭 결과 — 만남 예정일 기준, 결과 미기입은 PENDING(진행 예정)
    add(_q(client, f"""
        SELECT mah.REGION_CODE, mah.DISTRICT_CODE, 'match_' || NVL(mh.RESULT, 'PENDING') AS K, COUNT(*) AS N
          FROM SARANG_MATCH_HISTORIES mh JOIN SARANG s ON s.SARANG_ID = mh.SARANG_ID AND s.DELETED_AT IS NULL {_GUIDE_MAH}
         WHERE {_in_range('mh.MATCHED_AT')}
         GROUP BY mah.REGION_CODE, mah.DISTRICT_CODE, mh.RESULT""", a))
    add(_q(client, f"""
        SELECT mah.REGION_CODE, mah.DISTRICT_CODE, COUNT(DISTINCT s.SARANG_ID) AS N
          FROM SARANG_MATCH_HISTORIES mh JOIN SARANG s ON s.SARANG_ID = mh.SARANG_ID AND s.DELETED_AT IS NULL {_GUIDE_MAH}
         WHERE mh.RESULT IN {_MET_RESULTS} AND {_in_range('mh.MATCHED_AT')}
         GROUP BY mah.REGION_CODE, mah.DISTRICT_CODE""", a), 'met')
    # 일일보고 — 제출 시점 소속 스냅샷, REPORT_DATE는 이미 영업일(22시 롤오버)
    for r in client.query(
        """SELECT SNAP_REGION_CODE AS REGION_CODE, SNAP_DISTRICT_CODE AS DISTRICT_CODE,
                  SUM(TALK_COUNT) AS TALK, SUM(DM_COUNT) AS DM, SUM(QR_COUNT) AS QR, SUM(ONLINE_INTAKE_COUNT) AS ONLINE_INTAKE,
                  COUNT(*) AS REPORTS
             FROM DAILY_REPORTS
            WHERE DELETED_AT IS NULL AND REPORT_DATE BETWEEN TO_DATE(:1, 'YYYY-MM-DD') AND TO_DATE(:2, 'YYYY-MM-DD')
            GROUP BY SNAP_REGION_CODE, SNAP_DISTRICT_CODE""", a):
        m = out.setdefault((r['region_code'], r['district_code']), {})
        for k in ('talk', 'dm', 'qr', 'online_intake', 'reports'):
            m[k] = m.get(k, 0) + int(r[k] or 0)

    return [{'region': k[0], 'district': k[1], **v} for k, v in out.items()]


@_admin_view
def erp_weekly(client, body):
    frm, to = _dates(body)
    prev_frm, prev_to = frm - datetime.timedelta(days=7), to - datetime.timedelta(days=7)
    a = [frm.isoformat(), to.isoformat()]
    jaega = _q(client, f"""
        SELECT * FROM (
          SELECT spi.NAME, COALESCE(im.NAME, m.NAME) AS INTRODUCER_NAME, gm.NAME AS GUIDE_NAME, mah.REGION_CODE, mah.DISTRICT_CODE,
                 al.CREATED_AT AS AT, ROW_NUMBER() OVER (PARTITION BY s.SARANG_ID ORDER BY al.CREATED_AT DESC) AS RN
            FROM SARANG_ACTIVITY_LOGS al
            JOIN SARANG s ON s.SARANG_ID = al.SARANG_ID AND s.DELETED_AT IS NULL
            JOIN SARANG_PERSONAL_INFO spi ON spi.PERSONAL_INFO_ID = s.PERSONAL_INFO_ID
            JOIN MEMBERS m ON m.MEMBER_ID = s.INFLOW_MEMBER_ID
            {_INTRO_MAH}
            LEFT JOIN SARANG_INFLOW_DETAILS sid ON sid.SARANG_ID = s.SARANG_ID
            LEFT JOIN MEMBERS im ON im.MEMBER_ID = sid.INTRODUCER_MEMBER_ID
            LEFT JOIN SARANG_HAB_JAE_YANG h ON h.SARANG_ID = s.SARANG_ID AND h.IS_ACTIVE = 1
            LEFT JOIN MEMBERS gm ON gm.MEMBER_ID = h.GUIDE_MEMBER_ID
           WHERE al.EVENT_TYPE = '재가처리' AND {_in_range(appr_at_sql('al.CREATED_AT'))}
        ) WHERE RN = 1 ORDER BY AT""", a, fetch_limit=2000)
    matches = _q(client, f"""
        SELECT spi.NAME, gm.NAME AS GUIDE_NAME, COALESCE(tm.NAME, h.TEACHER_NAME_OVERRIDE) AS TEACHER_NAME, h.TOOL,
               COALESCE(mrc.LABEL, '진행 예정') AS RESULT_LABEL, mh.MATCH_DEGREE, mh.MATCHED_AT AS AT, mah.REGION_CODE, mah.DISTRICT_CODE
          FROM SARANG_MATCH_HISTORIES mh
          JOIN SARANG s ON s.SARANG_ID = mh.SARANG_ID AND s.DELETED_AT IS NULL
          JOIN SARANG_PERSONAL_INFO spi ON spi.PERSONAL_INFO_ID = s.PERSONAL_INFO_ID
          {_GUIDE_MAH}
          LEFT JOIN MATCH_RESULT_CODES mrc ON mrc.RESULT_CODE = mh.RESULT
          LEFT JOIN SARANG_HAB_JAE_YANG h ON h.SARANG_ID = s.SARANG_ID AND h.IS_ACTIVE = 1
          LEFT JOIN MEMBERS gm ON gm.MEMBER_ID = h.GUIDE_MEMBER_ID
          LEFT JOIN MEMBERS tm ON tm.MEMBER_ID = COALESCE(mh.TEACHER_MEMBER_ID, h.TEACHER_MEMBER_ID)
         WHERE {_in_range('mh.MATCHED_AT')}
         ORDER BY mh.MATCHED_AT""", a, fetch_limit=2000)
    return {
        'range': {'from': frm.isoformat(), 'to': to.isoformat()},
        'prevRange': {'from': prev_frm.isoformat(), 'to': prev_to.isoformat()},
        'cur': _period_metrics(client, frm, to),
        'prev': _period_metrics(client, prev_frm, prev_to),
        'jaegaDetails': jaega,
        'matchDetails': matches,
    }


# ── 전환 퍼널 ────────────────────────────────────────────────

@_admin_view
def erp_funnel(client, body):
    """cohort = 기간 안에 유입된 사람들이 지금까지 어디까지 갔나 / event = 기간 안에 각 단계가 몇 건 일어났나."""
    frm, to = _dates(body)
    cohort = _q(client, f"""
        SELECT mah.REGION_CODE, mah.DISTRICT_CODE, s.RECRUITMENT_TYPE,
               {_REACH_SUMS}
          FROM SARANG s {_INTRO_MAH}
         WHERE s.DELETED_AT IS NULL AND {_in_range('s.INFLOW_DATE')}
         GROUP BY mah.REGION_CODE, mah.DISTRICT_CODE, s.RECRUITMENT_TYPE""", [frm.isoformat(), to.isoformat()])
    return {
        'cohort': [{'region': r['region_code'], 'district': r['district_code'], 'type': r['recruitment_type'],
                    **{k: int(r[k] or 0) for k in ('reg', 'meet_fix', 'hjy', 'jaega', 'met', 'consult')}} for r in cohort],
        'event': _period_metrics(client, frm, to),
    }


# ── 찾기 분석 ────
_OFFLINE_ROUTES = ('도구노방', '생노', '바따장', '노방', '오프찾')  # 프론트 ErpFind.vue OFFLINE_ROUTES와 같게

# 찾기장소·홍보 학교 이름 묶기 — 같은 곳이 "범계/범계역/범계 로데오", "가천대/가천대학교"처럼 여러 이름으로 적혀서.
# 첫 단어만 쓰고 끝의 역·역사(내)·학교·앞·입구를 뗀 뒤 줄임말을 맞춤. ponytail: 규칙+짧은 별칭표, 새 표기가 쌓이면 별칭표에 추가
_PLACE_ALIAS = {'성대': '성균관대', '중대': '중앙대', '한대앞': '한양대', '한대': '한양대', '마로니에': '혜화', '외대': '한국외대'}
_PLACE_SUFFIXES = ('역사내', '역사', '학교', '입구', '정문', '후문', '역', '앞')


def _norm_place(text):
    name = (text or '').strip().split(' ')[0] if (text or '').strip() else ''
    for _ in range(2):  # "연성대학교앞"처럼 두 번 붙은 것까지
        for suf in _PLACE_SUFFIXES:
            if name.endswith(suf) and len(name) > len(suf) + 1:
                name = name[:-len(suf)]
                break
    return _PLACE_ALIAS.get(name, name) or '(미기록)'


def _alias_map(client, kind):
    """ERP '이름 정리'에서 지정한 원래 표기 → 표준 이름 (NAME_ALIASES)."""
    return {r['raw_name']: r['canonical'] for r in client.query(
        "SELECT RAW_NAME, CANONICAL FROM NAME_ALIASES WHERE KIND = :1", [kind], fetch_limit=20000)}


def _canon(raw, aliases):
    """지정한 별칭이 먼저, 없으면 자동 규칙(_norm_place)."""
    raw = (raw or '').strip()
    return aliases.get(raw) or _norm_place(raw)

@_admin_view
def erp_find(client, body):
    """기간 안에 찾은 사람을 찾기 경로·도구별로 — 그 뒤 만픽·합재양·재가·만남·상연까지 간 수.
    경로·도구는 합재양 작성 때 저장됨. 합재양 전인 shed 유입(오프)은 도구노방(사쉐)으로 봄."""
    frm, to = _dates(body)
    rows = _q(client, f"""
        SELECT mah.REGION_CODE, mah.DISTRICT_CODE, s.RECRUITMENT_TYPE,
               COALESCE(hj.ROUTE, CASE WHEN sid.SOURCE_LINK IS NOT NULL THEN '도구노방' END) AS ROUTE,
               COALESCE(hj.TOOL, CASE WHEN hj.SARANG_ID IS NULL AND sid.SOURCE_LINK IS NOT NULL THEN '사쉐' END) AS TOOL,
               {_REACH_SUMS}
          FROM SARANG s {_INTRO_MAH}
          LEFT JOIN SARANG_INFLOW_DETAILS sid ON sid.SARANG_ID = s.SARANG_ID
          LEFT JOIN SARANG_HAB_JAE_YANG hj ON hj.SARANG_ID = s.SARANG_ID AND hj.IS_ACTIVE = 1
         WHERE s.DELETED_AT IS NULL AND {_in_range('s.INFLOW_DATE')}
         GROUP BY mah.REGION_CODE, mah.DISTRICT_CODE, s.RECRUITMENT_TYPE,
                  COALESCE(hj.ROUTE, CASE WHEN sid.SOURCE_LINK IS NOT NULL THEN '도구노방' END),
                  COALESCE(hj.TOOL, CASE WHEN hj.SARANG_ID IS NULL AND sid.SOURCE_LINK IS NOT NULL THEN '사쉐' END)""",
        [frm.isoformat(), to.isoformat()], fetch_limit=20000)
    # 온라인은 합재양 때 처음 등록돼 사람 단위 찾기 기록이 없음 → 일일보고 숫자를 씀(2026-10-16 사용자 결정).
    # ONLINE_INTAKE = 온라인 찾기 수, DM = 디엠 보낸 수, QR = 큐알 붙인 수(활동량). 제출 당시 소속 기준
    daily = client.query(
        """SELECT SNAP_REGION_CODE AS REGION_CODE, SNAP_DISTRICT_CODE AS DISTRICT_CODE,
                  SUM(ONLINE_INTAKE_COUNT) AS ONLINE_FOUND, SUM(DM_COUNT) AS DM, SUM(QR_COUNT) AS QR, SUM(TALK_COUNT) AS TALK,
                  -- 홍보 = 그날 적은 홍보 학교 수("학교/경로(도구), 학교…" 쉼표 구분)
                  SUM(CASE WHEN PROMO_LIST IS NULL OR DBMS_LOB.GETLENGTH(PROMO_LIST) = 0 THEN 0 ELSE REGEXP_COUNT(PROMO_LIST, ',') + 1 END) AS PROMO
             FROM DAILY_REPORTS
            WHERE DELETED_AT IS NULL AND REPORT_DATE BETWEEN TO_DATE(:1, 'YYYY-MM-DD') AND TO_DATE(:2, 'YYYY-MM-DD')
            GROUP BY SNAP_REGION_CODE, SNAP_DISTRICT_CODE""",
        [frm.isoformat(), to.isoformat()], fetch_limit=5000)
    # 사람별 — 구역을 펼치면 보여줌. 활동량·온라인 찾기는 일일보고 낸 사람(제출 당시 소속), 오프 찾기는 유입자(현재 소속)
    members = {}

    def member(mid, name, region, district):
        return members.setdefault((mid, region, district), {
            'memberId': mid, 'name': name, 'region': region, 'district': district,
            'talk': 0, 'dm': 0, 'qr': 0, 'promo': 0, 'onlineFound': 0, 'toolStreet': 0, 'offEtc': 0})
    for r in client.query(
        """SELECT dr.MEMBER_ID, m.NAME, dr.SNAP_REGION_CODE AS REGION_CODE, dr.SNAP_DISTRICT_CODE AS DISTRICT_CODE,
                  SUM(dr.ONLINE_INTAKE_COUNT) AS ONLINE_FOUND, SUM(dr.DM_COUNT) AS DM, SUM(dr.QR_COUNT) AS QR, SUM(dr.TALK_COUNT) AS TALK,
                  SUM(CASE WHEN dr.PROMO_LIST IS NULL OR DBMS_LOB.GETLENGTH(dr.PROMO_LIST) = 0 THEN 0 ELSE REGEXP_COUNT(dr.PROMO_LIST, ',') + 1 END) AS PROMO
             FROM DAILY_REPORTS dr JOIN MEMBERS m ON m.MEMBER_ID = dr.MEMBER_ID
            WHERE dr.DELETED_AT IS NULL AND dr.REPORT_DATE BETWEEN TO_DATE(:1, 'YYYY-MM-DD') AND TO_DATE(:2, 'YYYY-MM-DD')
            GROUP BY dr.MEMBER_ID, m.NAME, dr.SNAP_REGION_CODE, dr.SNAP_DISTRICT_CODE""",
            [frm.isoformat(), to.isoformat()], fetch_limit=20000):
        m = member(r['member_id'], r['name'], r['region_code'], r['district_code'])
        for k, col in (('talk', 'talk'), ('dm', 'dm'), ('qr', 'qr'), ('promo', 'promo'), ('onlineFound', 'online_found')):
            m[k] += int(r[col] or 0)
    for r in _q(client, f"""
        SELECT im.MEMBER_ID, im.NAME, mah.REGION_CODE, mah.DISTRICT_CODE,
               COALESCE(hj.ROUTE, CASE WHEN sid.SOURCE_LINK IS NOT NULL THEN '도구노방' END) AS ROUTE, COUNT(*) AS N
          FROM SARANG s {_INTRO_MAH}
          JOIN MEMBERS im ON im.MEMBER_ID = mah.MEMBER_ID
          LEFT JOIN SARANG_INFLOW_DETAILS sid ON sid.SARANG_ID = s.SARANG_ID
          LEFT JOIN SARANG_HAB_JAE_YANG hj ON hj.SARANG_ID = s.SARANG_ID AND hj.IS_ACTIVE = 1
         WHERE s.DELETED_AT IS NULL AND {_in_range('s.INFLOW_DATE')}
         GROUP BY im.MEMBER_ID, im.NAME, mah.REGION_CODE, mah.DISTRICT_CODE, COALESCE(hj.ROUTE, CASE WHEN sid.SOURCE_LINK IS NOT NULL THEN '도구노방' END)""",
            [frm.isoformat(), to.isoformat()], fetch_limit=20000):
        if r['route'] in _OFFLINE_ROUTES:
            m = member(r['member_id'], r['name'], r['region_code'], r['district_code'])
            if r['route'] == '도구노방':
                m['toolStreet'] += int(r['n'])
            else:  # 기타 오프 — 프론트에서 열을 펼치면 경로별(off:생노 등)로 보여줌
                m['offEtc'] += int(r['n'])
                m['off:' + r['route']] = m.get('off:' + r['route'], 0) + int(r['n'])

    # 찾기장소별(shed 유입) — 찾기 수와 그 뒤 만픽·재가까지 간 수
    place_alias = _alias_map(client, 'place')
    places = {}
    for r in _q(client, f"""
        SELECT sid.LOCATION, mah.REGION_CODE, mah.DISTRICT_CODE, {_REACH_SUMS}
          FROM SARANG s {_INTRO_MAH}
          JOIN SARANG_INFLOW_DETAILS sid ON sid.SARANG_ID = s.SARANG_ID
         WHERE s.DELETED_AT IS NULL AND sid.SOURCE_LINK IS NOT NULL AND {_in_range('s.INFLOW_DATE')}
         GROUP BY sid.LOCATION, mah.REGION_CODE, mah.DISTRICT_CODE""", [frm.isoformat(), to.isoformat()], fetch_limit=20000):
        key = (_canon(r['location'], place_alias), r['region_code'], r['district_code'])
        p = places.setdefault(key, {'place': key[0], 'region': key[1], 'district': key[2], 'reg': 0, 'meetFix': 0, 'jaega': 0})
        p['reg'] += int(r['reg'] or 0); p['meetFix'] += int(r['meet_fix'] or 0); p['jaega'] += int(r['jaega'] or 0)
    # 홍보 학교별 — 일일보고 홍보 학교 목록(홍보는 에브리타임). 횟수(보고에 적힌 횟수), 마지막 날
    from api.views.daily_report import _parse_promo_list
    school_alias = _alias_map(client, 'school')
    schools = {}
    for r in client.query(
        """SELECT dr.SNAP_REGION_CODE AS REGION_CODE, dr.SNAP_DISTRICT_CODE AS DISTRICT_CODE,
                  TO_CHAR(dr.REPORT_DATE, 'YYYY-MM-DD') AS D, DBMS_LOB.SUBSTR(dr.PROMO_LIST, 4000, 1) AS PROMO
             FROM DAILY_REPORTS dr
            WHERE dr.DELETED_AT IS NULL AND dr.PROMO_LIST IS NOT NULL AND DBMS_LOB.GETLENGTH(dr.PROMO_LIST) > 0
              AND dr.REPORT_DATE BETWEEN TO_DATE(:1, 'YYYY-MM-DD') AND TO_DATE(:2, 'YYYY-MM-DD')""",
            [frm.isoformat(), to.isoformat()], fetch_limit=20000):
        for item in _parse_promo_list(r['promo']):
            if not item['school']:
                continue
            key = (_canon(item['school'], school_alias), r['region_code'], r['district_code'])
            sc = schools.setdefault(key, {'school': key[0], 'region': key[1], 'district': key[2], 'visits': 0, 'last': ''})
            sc['visits'] += 1
            sc['last'] = max(sc['last'], r['d'])

    return {'places': list(places.values()),
            'schools': list(schools.values()),
            'members': list(members.values()),
            'rows': [{'region': r['region_code'], 'district': r['district_code'], 'type': r['recruitment_type'],
                      'route': r['route'], 'tool': r['tool'],
                      **{k: int(r[k] or 0) for k in ('reg', 'meet_fix', 'hjy', 'jaega', 'met', 'consult')}} for r in rows],
            'daily': [{'region': r['region_code'], 'district': r['district_code'],
                       'onlineFound': int(r['online_found'] or 0), 'dm': int(r['dm'] or 0), 'qr': int(r['qr'] or 0),
                       'talk': int(r['talk'] or 0), 'promo': int(r['promo'] or 0)} for r in daily]}


# ── 이름 정리(찾기장소·홍보 학교) ─────────────────────────────

def _raw_name_counts(client, kind):
    """원래 표기별 건수 — 장소는 shed 유입 전체, 학교는 최근 1년 일일보고 홍보 학교."""
    if kind == 'place':
        return {(r['raw_text'] or ''): int(r['n']) for r in client.query(
            """SELECT TRIM(sid.LOCATION) AS RAW_TEXT, COUNT(*) AS N
                 FROM SARANG_INFLOW_DETAILS sid JOIN SARANG s ON s.SARANG_ID = sid.SARANG_ID AND s.DELETED_AT IS NULL
                WHERE sid.SOURCE_LINK IS NOT NULL
                GROUP BY TRIM(sid.LOCATION)""", fetch_limit=20000)}
    from api.views.daily_report import _parse_promo_list
    counts = {}
    for r in client.query(
        """SELECT DBMS_LOB.SUBSTR(PROMO_LIST, 4000, 1) AS PROMO FROM DAILY_REPORTS
            WHERE DELETED_AT IS NULL AND PROMO_LIST IS NOT NULL AND DBMS_LOB.GETLENGTH(PROMO_LIST) > 0
              AND REPORT_DATE >= ADD_MONTHS(TRUNC(SYSDATE), -12)""", fetch_limit=50000):
        for item in _parse_promo_list(r['promo']):
            if item['school']:
                counts[item['school']] = counts.get(item['school'], 0) + 1
    return counts


def _kind(body):
    kind = str(body.get('kind') or '')
    if kind not in ('place', 'school'):
        raise ValueError('kind는 place 또는 school')
    return kind


@_admin_view
def erp_names(client, body):
    kind = _kind(body)
    aliases = _alias_map(client, kind)
    rows = [{'raw': raw, 'count': n, 'auto': _norm_place(raw), 'canonical': _canon(raw, aliases), 'aliased': raw.strip() in aliases}
            for raw, n in _raw_name_counts(client, kind).items()]
    return {'rows': rows}


@_admin_view
def erp_names_set(client, body):
    """원래 표기 하나의 표준 이름 지정. canonical을 비우면 지정 해제(자동 규칙으로 돌아감)."""
    kind = _kind(body)
    raw = str(body.get('raw') or '').strip()
    canonical = str(body.get('canonical') or '').strip()[:100]
    if not raw:
        raise ValueError('원래 표기가 비었어')
    if not canonical:
        client.exec("DELETE FROM NAME_ALIASES WHERE KIND = :1 AND RAW_NAME = :2", [kind, raw])
        return {}
    client.exec(
        """MERGE INTO NAME_ALIASES a USING (SELECT :1 AS KIND, :2 AS RAW_NAME FROM dual) s
              ON (a.KIND = s.KIND AND a.RAW_NAME = s.RAW_NAME)
           WHEN MATCHED THEN UPDATE SET CANONICAL = :3, UPDATED_BY = :4, UPDATED_AT = SYSTIMESTAMP
           WHEN NOT MATCHED THEN INSERT (KIND, RAW_NAME, CANONICAL, UPDATED_BY) VALUES (:5, :6, :7, :8)""",
        [kind, raw, canonical, body['_sabun'], kind, raw, canonical, body['_sabun']])
    return {}


# ── 주간 찾기 명단(shed) ─────────────────────────────────────

@_admin_view
def erp_find_list(client, body):
    """shed로 들어와 아직 찾기 단계(STAGE '유입')인 사람 — 이관받은 날(SARANG 생성 시각, KST) 기준 기간 안.
    섭외자·유입자·조력자·소속·찾기장소. 티엠 이후로 넘어간 사람은 빠짐(사용자 결정 10/19)."""
    frm, to = _dates(body)
    rows = _q(client, f"""
        SELECT s.SARANG_ID, spi.NAME, s.STAGE, s.CREATED_AT AS ACCEPTED_AT, sid.APPLIED_AT, sid.LOCATION, sid.HELPER_MEMBER_IDS,
               COALESCE(im.NAME, m.NAME) AS INTRODUCER_NAME, mah.REGION_CODE, mah.DISTRICT_CODE
          FROM SARANG s
          JOIN SARANG_PERSONAL_INFO spi ON spi.PERSONAL_INFO_ID = s.PERSONAL_INFO_ID
          JOIN SARANG_INFLOW_DETAILS sid ON sid.SARANG_ID = s.SARANG_ID AND sid.SOURCE_LINK IS NOT NULL
          JOIN MEMBERS m ON m.MEMBER_ID = s.INFLOW_MEMBER_ID
          {_INTRO_MAH}
          LEFT JOIN MEMBERS im ON im.MEMBER_ID = sid.INTRODUCER_MEMBER_ID
         WHERE s.DELETED_AT IS NULL AND s.STAGE = '유입' AND {_in_range('s.CREATED_AT')}
         ORDER BY s.CREATED_AT""", [frm.isoformat(), to.isoformat()], fetch_limit=5000)
    from api.views.assets import _helper_names_resolver
    helper_names = _helper_names_resolver(client, rows)  # 조력자 ID 목록 → 이름 (한 번에 조회)
    for r in rows:
        r['helper_names'] = helper_names(r.pop('helper_member_ids'))
    return {'rows': rows}


# ── 매칭 명단(관리자) ──────────────────────────────

_SHORT_DAYS = 3  # 다음 만남까지 이 일수 이하면 단기, 넘으면 장기 — 2차만남·밀림 공통(2026-11-20 사용자 결정, 화면에서 날짜 색으로)


def _md(at):
    """MATCHED_AT → M/D. 입력한 벽시계 시각이 Z 붙은 채 저장돼 있어 시간대 변환 없이 날짜만 씀(프론트 day()와 같은 규칙)."""
    return f'{int(at[5:7])}/{int(at[8:10])}'


def _term(frm, to):
    """두 MATCHED_AT 사이가 _SHORT_DAYS 이하면 '단기', 넘으면 '장기'. 날짜가 하나라도 없으면 ''."""
    if not frm or not to:
        return ''
    gap = (datetime.date.fromisoformat(to[:10]) - datetime.date.fromisoformat(frm[:10])).days
    return '단기' if gap <= _SHORT_DAYS else '장기'


def _with_second_date(res, first, second):
    """최초 결과가 2차만남이면 2차 만남 날짜를 괄호로(예: 2차만남(11/24), 날짜가 아직 없으면 2차만남(미정)).
    단기/장기(1차 만남 날 → 2차 만남 날)는 글자 대신 term으로 — 화면이 날짜 색으로 구분. res = (글자, term)."""
    if not first or first.get('result') != 'SECOND_MEET':
        return res
    at = (second or {}).get('matched_at')
    # 단기/장기는 입력 때 고른 값(2026-11-25), 옛 기록은 날짜 간격으로
    term = first.get('sub_reason_label') if first.get('sub_reason_label') in ('단기', '장기') else _term(first.get('matched_at'), at)
    return (f"{res[0]}({_md(at) if at else '미정'})", term)


def _match_summary(matches, scheduled_at):
    """한 사람의 매칭 이력(MATCH_DEGREE·ATTEMPT_COUNT·MATCHED_AT·RESULT 라벨) → 시트 열.
    최초만남 = 1차의 마지막 시도(밀림이면 다음 시도로 넘어감), 이후만남 = 가장 높은 차수(2차 이상)의 마지막 시도.
    마지막 시도가 아직 결과 전인데 그 차수에서 밀린 적이 있으면 마지막 밀림(사유)을 보여줌.
    결과마다 *_term(단기/장기, 밀림·2차만남만)을 같이 줌 — 화면이 괄호 속 날짜 색으로 구분.
    매칭 이력이 아직 없으면 합재양의 만남 예정일."""
    def last(rows):
        return max(rows, key=lambda r: int(r['attempt_count'] or 0)) if rows else None

    def degree(d):
        return [r for r in matches if int(r['match_degree'] or 0) == d]
    first = last(degree(1))
    top = max((int(r['match_degree'] or 0) for r in matches), default=0)
    later = last(degree(top)) if top > 1 else None
    consult = [r['matched_at'] for r in matches if r['result'] == 'CONSULT_WIN' and r['matched_at']]
    # 최종 만남일 — 지금 시점의 다음(마지막) 만남 날: 날짜가 잡힌 시도 중 가장 높은 차수·가장 늦은 시도(2026-11-24 사용자 결정).
    # 2차·밀림 날짜가 아직 미정이면 그 전에 잡힌 날짜, 매칭 이력이 없으면 합재양 만남 예정일
    dated = [r for r in matches if r['matched_at']]
    last_dated = max(dated, key=lambda r: (int(r['match_degree'] or 0), int(r['attempt_count'] or 0))) if dated else None

    def label(r):
        """결과 라벨과 term — 취소·비합·탈락은 세부 사유를, 밀림은 사유와 밀린 날짜를 괄호로
        (예: 취소(경계취소), 밀림(교사못구함 - 11/24), 2026-11-20 사용자 결정). 밀림 term은 밀린 만남 날 → 다음 날."""
        if not r:
            return '', ''
        base = r.get('result_label') or ''
        sub = r.get('sub_reason_label')
        if r.get('result') == 'CANCEL' and sub == '환경취소':
            sub = '환경비합'
        if r.get('result') == 'DELAY':  # 밀림은 언제로 밀렸는지(같은 차수 다음 시도 날짜)도, 날짜 없으면 미정
            nxt = next((x for x in matches if x['match_degree'] == r['match_degree']
                        and int(x['attempt_count'] or 0) == int(r['attempt_count'] or 0) + 1), None)
            at = (nxt or {}).get('matched_at')
            return f"{base}({sub + ' - ' if sub else ''}{_md(at) if at else '미정'})", _term(r.get('matched_at'), at)
        # 취소·비합·탈락은 사유만(2026-11-25 취소/탈락 구분 없앰 — 경계심, 환경비합, 옛 기록은 경계취소처럼)
        return (sub if sub and r.get('result') in ('CANCEL', 'UNFIT', 'DROPOUT') else base), ''

    def or_delay(r, d):
        """결과 전인 시도면 같은 차수의 마지막 밀림을 대신 — 밀린 채 다음 날짜를 기다리는 중임을 보여줌"""
        if r and r.get('result'):
            return label(r)
        return label(last([x for x in degree(d) if x['result'] == 'DELAY']))
    first_res = _with_second_date(or_delay(first, 1), first, last(degree(2)))
    later_res = or_delay(later, top) if later else ('', '')  # 2차 이상이 없으면 비움(1차 밀림이 이후 결과에 또 나오던 것 수정)

    def meet_res(r):
        """만남 한 번의 결과 — 2차만남은 다음 차수 날짜를 괄호로, 결과 전이면 진행 예정"""
        if not r.get('result'):
            return '진행 예정', ''
        nxt = next((x for x in matches if int(x['match_degree'] or 0) == int(r['match_degree'] or 0) + 1
                    and int(x['attempt_count'] or 0) == 1), None)
        return _with_second_date(label(r), r, nxt)
    # 만남마다 한 줄(2026-11-26 사용자 요청 — 현황판처럼 1차·2차·밀림 다음 시도를 각각), 차수·시도 순
    # icon: 매칭 현황판처럼 만났으면 ⭕️, 취소·밀림이면 ❌, 결과 전이면 없음(2026-12-01)
    meets = [{'stage': f"{r['match_degree']}차", 'at': r['matched_at'], 'result': res, 'term': term,
              'icon': _MATCH_RESULT_ICON.get(r['result'], ''),
              'guide_leaf_joined': r.get('guide_leaf_joined')}
             for r in sorted(matches, key=lambda x: (int(x['match_degree'] or 0), int(x['attempt_count'] or 0)))
             for res, term in [meet_res(r)]]
    return {
        'meets': meets or [{'stage': '1차', 'at': scheduled_at, 'result': '진행 예정', 'term': ''}],
        # 최초만남일은 실제로 만난 날 — 1차가 만남 결과(비합·탈락·2차만남·상담연결)로 끝났을 때만, 결과 전·취소·밀림은 비움(2026-12-01 사용자 결정)
        'first_at': first['matched_at'] if first and first['result'] in ('UNFIT', 'DROPOUT', 'SECOND_MEET', 'CONSULT_WIN') else None,
        # 최초 만남일 예정 — 1차 마지막 시도 날짜(결과가 나도 그대로 남김), 매칭 이력이 없으면 합재양 만남 예정일(2026-12-01)
        'first_plan_at': (first or {}).get('matched_at') or scheduled_at,
        'first_result': first_res[0], 'first_term': first_res[1],
        'later_result': later_res[0] or ('진행 예정' if later else ''), 'later_term': later_res[1],
        'consult_at': min(consult) if consult else None,
        'last_at': (last_dated or {}).get('matched_at') or scheduled_at,
        # 지금 만남 단계 — 가장 높은 차수(2차만남으로 넘어가면 2차). 매칭 이력이 아직 없으면 1차(만남 예정)
        'meet_stage': f'{max(top, 1)}차',
    }


def _hap_date(hap_at):
    """합당한자 날짜(YYYY-MM-DD) — 재가한 날(KST). HAP_AT이 이미 appr_at_sql로 미룬 값이라 23시 이후 재가는 다음날(2026-12-02)."""
    return (datetime.datetime.fromisoformat(hap_at.replace('Z', '+00:00')) + datetime.timedelta(hours=9)).date().isoformat()


# 청년회장·청년회전도부장·청년회총무·수전총(수지역장·전도교관·지역총무)이 교사인 건은 교사 소속(지역/구역/반)을 인도자 소속으로
# 셈 — 실적이 인도자 쪽에 잡히게. 이름은 그대로(2026-12-01 사용자 결정, 11/20의 인도·교사 이름 맞바꾸기는 뺌)
_TEACHER_AS_GUIDE_CODES = ('youth_chair', 'youth_mission_head', 'youth_general_secretary', 'executive', 'region_lead',
                           'region_general_secretary', 'disp_special_forces_lead')
_TEACHER_AS_GUIDE_SQL = ', '.join(f"'{c}'" for c in _TEACHER_AS_GUIDE_CODES)


# 최초만남 기준 조회 때 합당한자 날짜를 얼마나 앞까지 넓혀 볼지 — 재가 뒤 최초만남이 이만큼 늦어지는 건 거의 없음
_FIRST_MEET_LOOKBACK_DAYS = 180


@_admin_view
def erp_match_list(client, body):
    """재가된 사람 — 합당한자 날짜(_hap_date: 재가한 날) 기준 기간 안. basis='first'면 최초만남 날짜(first_at) 기준
    (2026-11-20 사용자 요청) — 최초만남은 매칭 이력에서 계산하는 값이라, 합당한자 날짜를 앞뒤로 넉넉히 넓혀 가져온 뒤 걸러냄.
    구 매칭 시트처럼 인도·교사 소속(지역/반/구역), 섭외자·인도자·교사, 경로·도구·온오프, 최초/이후 만남 결과, 상담연결 날."""
    frm, to = _dates(body)
    # basis: 'hap' 합당한자 날짜 / 'first' 최초만남 / 'last' 최종 만남일(2026-11-24) — 만남 날짜 기준은 매칭 이력에서 계산하는 값이라
    # 합당한자 날짜를 앞뒤로 넉넉히 넓혀 가져온 뒤 걸러냄
    # 'meet'(2026-11-26): 만남마다 한 줄인 화면에서 그 만남일이 기간 안인 줄만 — 날짜 미정 줄은 같은 사람의 다른 만남이 기간 안이면 같이
    meet_key = {'first': 'first_at', 'last': 'last_at', 'meet': 'meets'}.get(body.get('basis'))
    # ERP '고3 노방' 탭 — 합재양에 고3 노방 체크한 사람만(2026-11-29)
    high3_sql = 'AND h.IS_HIGH3_STREET = 1' if body.get('high3') else ''
    q_frm, q_to = (frm - datetime.timedelta(days=_FIRST_MEET_LOOKBACK_DAYS), to + datetime.timedelta(days=30)) if meet_key else (frm, to)
    # 처음 재가한 날. 6~8월 옮겨 온 데이터는 재가 기록이 없어 예전 기준(마지막 만남 픽스 날, 없으면 합재양 작성일)으로 대신함
    # 재가 시각은 appr_at_sql로 1시간 미룬 값 — 23시 이후 재가가 다음날 합당한자로(2026-12-02)
    hap_at = f"""COALESCE((SELECT {appr_at_sql('MIN(a.CREATED_AT)')} FROM SARANG_ACTIVITY_LOGS a WHERE a.SARANG_ID = s.SARANG_ID AND a.EVENT_TYPE = '재가처리'),
                      (SELECT MAX(t.CREATED_AT) FROM TM_LOGS t WHERE t.SARANG_ID = s.SARANG_ID AND t.RESULT = 'MEET_FIX'), h.CREATED_AT)"""
    rows = _q(client, f"""
        SELECT s.SARANG_ID, spi.NAME, s.STAGE, s.RECRUITMENT_TYPE, {hap_at} AS HAP_AT,
               h.ROUTE, h.TOOL, h.MATCH_SCHEDULED_AT,
               gm.NAME AS GUIDE_NAME, gmah.REGION_CODE AS GUIDE_REGION, gmah.DISTRICT_CODE AS GUIDE_DISTRICT,
               COALESCE(tm.NAME, h.TEACHER_NAME_OVERRIDE) AS TEACHER_NAME, tmah.REGION_CODE AS TEACHER_REGION, tmah.DISTRICT_CODE AS TEACHER_DISTRICT,
               CASE WHEN EXISTS (SELECT 1 FROM MEMBER_POSITION_MAPPINGS tp WHERE tp.MEMBER_ID = h.TEACHER_MEMBER_ID
                                  AND tp.POSITION_CODE IN ({_TEACHER_AS_GUIDE_SQL})) THEN 1 ELSE 0 END AS TEACHER_AS_GUIDE
          FROM SARANG s
          JOIN SARANG_PERSONAL_INFO spi ON spi.PERSONAL_INFO_ID = s.PERSONAL_INFO_ID
          JOIN SARANG_HAB_JAE_YANG h ON h.SARANG_ID = s.SARANG_ID AND h.IS_ACTIVE = 1
          LEFT JOIN MEMBERS gm ON gm.MEMBER_ID = h.GUIDE_MEMBER_ID
          LEFT JOIN MEMBER_AFFILIATION_HISTORIES gmah ON gmah.MEMBER_ID = h.GUIDE_MEMBER_ID AND gmah.IS_CURRENT = 1
          LEFT JOIN MEMBERS tm ON tm.MEMBER_ID = h.TEACHER_MEMBER_ID
          LEFT JOIN MEMBER_AFFILIATION_HISTORIES tmah ON tmah.MEMBER_ID = h.TEACHER_MEMBER_ID AND tmah.IS_CURRENT = 1
         WHERE s.DELETED_AT IS NULL AND h.APPROVAL_STATUS = 'approved' AND {_in_range(hap_at)}
           -- 매칭 기록이 있는 사람만(2026-11-25 시트→또치 전환 때 시트 밖 매칭 기록을 지움 — 재가하면 1차 시도가 바로 생김)
           AND EXISTS (SELECT 1 FROM SARANG_MATCH_HISTORIES mx WHERE mx.SARANG_ID = s.SARANG_ID)
           {high3_sql}
         ORDER BY HAP_AT""", [q_frm.isoformat(), q_to.isoformat()], fetch_limit=20000)
    matches = {}
    ids = [r['sarang_id'] for r in rows]
    for i in range(0, len(ids), 500):  # IN 목록 1000개 한도
        chunk = ids[i:i + 500]
        for m in client.query(
            f"""SELECT mh.SARANG_ID, mh.MATCH_DEGREE, mh.ATTEMPT_COUNT, mh.MATCHED_AT, mh.RESULT, mrc.LABEL AS RESULT_LABEL,
                       msrc.LABEL AS SUB_REASON_LABEL,
                       mh.GUIDE_LEAF_JOINED
                  FROM SARANG_MATCH_HISTORIES mh LEFT JOIN MATCH_RESULT_CODES mrc ON mrc.RESULT_CODE = mh.RESULT
                  LEFT JOIN MATCH_SUB_REASON_CODES msrc ON msrc.RESULT_CODE = mh.RESULT AND msrc.SUB_CODE = mh.SUB_REASON
                 WHERE mh.SARANG_ID IN ({', '.join(f':{j + 1}' for j in range(len(chunk)))})""",
                chunk, fetch_limit=50000):
            matches.setdefault(m['sarang_id'], []).append(m)
    # 반 = 같은 지역 구역 3~4개 묶음(DISTRICT_GROUPS.DISTRICT_CODES '3,4,5')
    groups = {}
    for g in client.query("SELECT REGION_CODE, GROUP_NAME, DISTRICT_CODES FROM DISTRICT_GROUPS WHERE DELETED_AT IS NULL"):
        for d in (g['district_codes'] or '').split(','):
            groups[(g['region_code'], d.strip())] = g['group_name']
    for r in rows:
        r.update(_match_summary(matches.get(r['sarang_id'], []), r.pop('match_scheduled_at')))
        if r.pop('teacher_as_guide') == '1':  # 윗선 사명자가 교사면 교사 소속을 인도자 소속으로(이름은 그대로)
            r['teacher_region'], r['teacher_district'] = r['guide_region'], r['guide_district']
        r['guide_group'] = groups.get((r['guide_region'], r['guide_district']))
        r['teacher_group'] = groups.get((r['teacher_region'], r['teacher_district']))
        r['hap_date'] = _hap_date(r['hap_at'])
    in_range = lambda at: bool(at) and frm.isoformat() <= at[:10] <= to.isoformat()  # 만남 날짜는 벽시계 시각이 Z 붙은 채라 날짜 부분만
    if meet_key == 'meets':
        for r in rows:
            r['meets'] = [m for m in r['meets'] if in_range(m['at']) or not m['at']] if any(in_range(m['at']) for m in r['meets']) else []
        rows = [r for r in rows if r['meets']]
    elif meet_key:
        rows = [r for r in rows if in_range(r[meet_key])]
    return {'rows': rows}


# ── 텔레그램 다시 올리기(관리자) ──────────────────────────────

@_admin_view
def erp_activity_roster(client, body):
    """일일보고 활동자 명단 — 날짜마다 활동 단계(대면/전단지/비대면/대체/미활동)별 이름. 소속은 보고 당시(SNAP_*).
    옛 값은 2026-11-22 기준 환산대로 — 오프찾·전단지 → 대면 A(offline), 비대면 → 대체."""
    frm, to = _dates(body)
    rows = client.query(
        """SELECT TO_CHAR(dr.REPORT_DATE, 'YYYY-MM-DD') AS DAY, m.NAME,
                  DECODE(dr.ACTIVITY, 'offlineSearch', 'offline', 'flyer', 'offline', 'online', 'substitute', dr.ACTIVITY) AS ACTIVITY,
                  dr.SNAP_REGION_CODE AS REGION, dr.SNAP_DISTRICT_CODE AS DISTRICT
             FROM DAILY_REPORTS dr JOIN MEMBERS m ON m.MEMBER_ID = dr.MEMBER_ID
            WHERE dr.REPORT_DATE BETWEEN TO_DATE(:1, 'YYYY-MM-DD') AND TO_DATE(:2, 'YYYY-MM-DD')
            ORDER BY dr.REPORT_DATE DESC, dr.SNAP_REGION_CODE, dr.SNAP_DISTRICT_CODE, m.NAME""",
        [frm.isoformat(), to.isoformat()],
        fetch_limit=20000,
    )
    return {'rows': [{'day': r['day'], 'name': r['name'], 'activity': r['activity'], 'region': r['region'], 'district': r['district']}
                     for r in rows]}


@_admin_view
def erp_telegram_refresh(client, body):
    """DB에서 이미 재가/반려된 건의 텔레그램 카드·현황판만 다시 올림(처리는 다시 안 함).
    텔레그램 갱신이 실패했던 건(봇이 방에 못 닿던 경우 등)을 맞출 때."""
    from api.views.assets import refresh_telegram_after_approval
    ids = [str(x).strip() for x in (body.get('sarangIds') or []) if str(x).strip()][:50]
    if not ids:
        raise ValueError('sarangIds가 비었어')
    done = []
    for sid in ids:
        hj = client.query_one(
            "SELECT APPROVAL_STATUS FROM SARANG_HAB_JAE_YANG WHERE SARANG_ID = :1 AND IS_ACTIVE = 1", [sid])
        if not hj:
            continue
        refresh_telegram_after_approval(client, sid, hj['approval_status'] == 'approved')
        done.append(sid)
    return {'refreshed': done}


if __name__ == '__main__':  # 이름 묶기 확인: python -m api.views.erp
    for raw, want in [('범계역', '범계'), ('범계 로데오', '범계'), ('신촌역사내', '신촌'), ('성대 수원', '성균관대'), ('한대앞역', '한양대'),
                      ('연성대학교 앞', '연성대'), ('가천대학교', '가천대'), ('혜화역 4출', '혜화'), ('성대후문', '성균관대'), ('', '(미기록)'), ('한양대에리카', '한양대에리카')]:
        assert _norm_place(raw) == want, (raw, _norm_place(raw), want)
    m = lambda d, a, at, res, lab: {'match_degree': str(d), 'attempt_count': str(a), 'matched_at': at, 'result': res, 'result_label': lab}
    assert _match_summary([], '2026-10-20T14:00') == {'first_at': '2026-10-20T14:00', 'first_result': '', 'later_result': '', 'consult_at': None}
    hist = [m(1, 1, '10-01', 'DELAY', '밀림'), m(1, 2, '10-03', 'SECOND_MEET', '2차만남'), m(2, 1, '10-07', 'CONSULT_WIN', '상담연결')]
    assert _match_summary(hist, None) == {'first_at': '10-03', 'first_result': '2차만남', 'later_result': '상담연결', 'consult_at': '10-07'}
    assert _match_summary([m(1, 1, '10-01', 'SECOND_MEET', '2차만남'), m(2, 1, None, None, None)], None)['later_result'] == '진행 예정'
    assert _hap_date('2026-10-20T03:00:00Z') == '2026-10-20'
    assert _hap_date('2026-10-20T16:00:00Z') == '2026-10-21'  # KST로 넘어가는 시각
    print('ok')
