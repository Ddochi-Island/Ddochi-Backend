# 합재양 카드 텔레그램 발송/갱신 — services/main/src/telegram/habjaeyang.js 포팅.
# 데이터 출처가 SARANG_* 스키마로 바뀌어서 쿼리/필드는 새로 짰지만, 메시지 포맷(v2)과
# 인라인 버튼(답장/창개설/재가) 구조는 원본 그대로 따라감.
import datetime
import html
import logging

from django.conf import settings

from api.telegram import tel_router_client
from api.telegram.callback_hmac import sign_callback_data
from api.telegram.prospect_dashboard import refresh_prospect_dashboard
from api.telegram.team_config import load_team_config

logger = logging.getLogger('api.telegram.habjaeyang')

HJ_SHORT = {'reply': 'r', 'window': 'w', 'approve': 'a', 'noop': 'n', 'unapprove': 'u', 'unreject': 'v'}

# 웹앱 반려 사유 버튼 그리드(스크린샷)와 동일한 라벨.
# 콜백코드는 'x' + (인덱스+1) 한 글자 — sarang_id(32) 기준 callback_data가 Telegram의
# 64바이트 한도에 거의 다 닿아서(코드 1글자짜리도 이미 63바이트) 여기서 더 늘릴 여유가 없음.
HJ_REJECT_REASONS = ['매칭취소', '환경반려', '인성반려', '중섭반려', '답장안옴', '잘못올림', '약복용']


_WEEK_MS = 7 * 24 * 3600_000
_KST = datetime.timezone(datetime.timedelta(hours=9))

# 중섭 표시 — 같은 번호로 이 합재양보다 먼저 쓴 합재양(다른 사랑이 건) 수와 가장 최근 것 요약(2026-11-16).
# 별칭 s(SARANG)·spi(SARANG_PERSONAL_INFO)·hj(SARANG_HAB_JAE_YANG)가 있는 쿼리에 끼워 씀(get_assets도 같이 씀).
_PRIOR_HJ_FROM = """FROM SARANG s2
                   JOIN SARANG_PERSONAL_INFO p2 ON p2.PERSONAL_INFO_ID = s2.PERSONAL_INFO_ID
                   JOIN SARANG_HAB_JAE_YANG h2 ON h2.SARANG_ID = s2.SARANG_ID
                   LEFT JOIN MEMBERS g2 ON g2.MEMBER_ID = h2.GUIDE_MEMBER_ID
                  WHERE p2.PHONE_NORMALIZED = spi.PHONE_NORMALIZED AND s2.SARANG_ID <> s.SARANG_ID
                    AND s2.DELETED_AT IS NULL AND h2.CREATED_AT < hj.CREATED_AT"""
PRIOR_HJ_COLS = f"""(SELECT COUNT(*) {_PRIOR_HJ_FROM}) AS PRIOR_CNT,
                  (SELECT TO_CHAR(h2.CREATED_AT AT TIME ZONE 'Asia/Seoul', 'MM/DD') || ' · 인도자 ' || NVL(g2.NAME, '-') || ' · '
                          || CASE h2.APPROVAL_STATUS WHEN 'approved' THEN '재가' WHEN 'rejected' THEN '반려' ELSE '대기' END
                     {_PRIOR_HJ_FROM} ORDER BY h2.CREATED_AT DESC FETCH FIRST 1 ROWS ONLY) AS PRIOR_LAST"""


def prior_hj_label(row):
    """'🔁 중섭 · 이전 합재양 N건 (최근 10/20 · 인도자 OOO · 재가)' — 이전 합재양이 없으면 ''."""
    n = int(row.get('prior_cnt') or 0)
    return f"🔁 중섭 · 이전 합재양 {n}건 (최근 {row.get('prior_last') or '-'})" if n else ''


def _hj_sign_ts(match_scheduled_at, now_ms=None):
    """버튼 서명 시각 — 만남 예정일(KST 그날 끝)로 당겨 넣어 '만남 예정일 + 7일'까지 눌리게.
    tel_router가 |now-ts| <= 7일만 허용하므로 지금~지금+7일 사이로 자름 → 최대 카드 그린 날 + 14일."""
    now_ms = int(datetime.datetime.now().timestamp() * 1000) if now_ms is None else now_ms
    try:
        day = datetime.date.fromisoformat(str(match_scheduled_at or '')[:10])
    except ValueError:
        return now_ms
    end = datetime.datetime.combine(day, datetime.time(23, 59, 59), _KST)
    return max(now_ms, min(int(end.timestamp() * 1000), now_ms + _WEEK_MS))


def _hj_cb(secret, chat_id, sarang_id, code, ts=None):
    if secret and chat_id is not None:
        return sign_callback_data(secret, 'hj', f'{sarang_id}.{code}', chat_id, ts)
    return f'hj|{sarang_id}|{code}'


def build_hj_keyboard(sarang_id, secret, chat_id, replied, window_opened, approval_status, match_scheduled_at=None):
    ts = _hj_sign_ts(match_scheduled_at)

    def cb(code):
        return _hj_cb(secret, chat_id, sarang_id, code, ts)

    rows = [[
        {'text': '✅ 답장 💬' if replied else '💬 답장', 'callback_data': cb(HJ_SHORT['reply'])},
        {'text': '✅ 전봇대 등록 🚪' if window_opened else '🚪 전봇대 등록', 'callback_data': cb(HJ_SHORT['window'])},
    ]]

    if approval_status == 'approved':
        rows.append([{'text': '🎉 재가 완료', 'callback_data': cb(HJ_SHORT['noop'])},
                     {'text': '↩️ 재가 취소', 'callback_data': cb(HJ_SHORT['unapprove'])}])
    elif approval_status == 'rejected':
        rows.append([{'text': '🚫 반려됨', 'callback_data': cb(HJ_SHORT['noop'])},
                     {'text': '↩️ 반려 취소', 'callback_data': cb(HJ_SHORT['unreject'])}])  # 반려했다 다시 살리는 일이 잦아서(2026-12-29)
    else:
        action_row = []
        if replied and window_opened:
            action_row.append({'text': '🛡️ 재가', 'callback_data': cb(HJ_SHORT['approve'])})
        action_row.append({'text': '❌ 반려', 'callback_data': cb('x')})
        rows.append(action_row)

    return {'inline_keyboard': rows}


def build_hj_reason_keyboard(sarang_id, secret, chat_id):
    """'❌ 반려' 클릭 직후 — 사유를 고를 수 있는 인라인 버튼(2열 그리드) + 뒤로가기."""
    def cb(code):
        return _hj_cb(secret, chat_id, sarang_id, code)

    buttons = [{'text': r, 'callback_data': cb(f'x{i + 1}')} for i, r in enumerate(HJ_REJECT_REASONS)]
    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    rows.append([{'text': '← 뒤로', 'callback_data': cb('b')}])
    return {'inline_keyboard': rows}


def _fetch(client, sarang_id):
    return client.query_one(
        f"""SELECT s.SARANG_ID, s.AGE, s.GENDER, s.MBTI, s.INFLOW_MEMBER_ID,
                  spi.NAME AS PI_NAME, spi.PHONE AS PI_PHONE, spi.RESIDENCE_STATION,
                  hj.HAB_JAE_YANG_ID, hj.ROUTE, hj.TOOL,
                  hj.MATCH_SCHEDULED_AT, hj.MATCH_LOCATION,
                  hj.GWACHEON_TRAVEL_TIME, hj.GWACHEON_TRANSFER_COUNT,
                  hj.CENTER_TRAVEL_TIME, hj.CENTER_TRANSFER_COUNT,
                  hj.SCHOOL_MAJOR_JOB, hj.SCHEDULE, hj.ENVIRONMENT_1Y, hj.APPLICATION_PURPOSE,
                  hj.SELF_IMAGE, hj.DESIRED_IMAGE, hj.CHARACTER_NOTE, hj.ALERT_NOTE, hj.ALERT_PUSH_OUT, hj.DISTANCE_BURDEN, hj.ETC,
                  hj.HAS_CENTER_ENV, hj.IS_TAKING_MEDS, hj.HAS_MENTAL_ILLNESS,
                  hj.HAS_REPLIED, hj.IS_WINDOW_OPENED, hj.APPROVAL_STATUS, hj.TELEGRAM_MSG_ID,
                  gm.NAME AS GUIDE_NAME, cm.NAME AS CALLER_NAME,
                  mah.REGION_CODE AS TEAM_ID,
                  {PRIOR_HJ_COLS}
             FROM SARANG s
             JOIN SARANG_PERSONAL_INFO spi ON spi.PERSONAL_INFO_ID = s.PERSONAL_INFO_ID
             LEFT JOIN SARANG_HAB_JAE_YANG hj ON hj.SARANG_ID = s.SARANG_ID AND hj.IS_ACTIVE = 1
             LEFT JOIN MEMBERS gm ON gm.MEMBER_ID = hj.GUIDE_MEMBER_ID
             LEFT JOIN MEMBERS cm ON cm.MEMBER_ID = hj.CALLER_MEMBER_ID
             LEFT JOIN MEMBER_AFFILIATION_HISTORIES mah
               ON mah.MEMBER_ID = COALESCE((SELECT g.GUIDE_MEMBER_ID FROM SARANG_HAB_JAE_YANG g WHERE g.SARANG_ID = s.SARANG_ID AND g.IS_ACTIVE = 1 AND ROWNUM = 1), (SELECT x.INTRODUCER_MEMBER_ID FROM SARANG_INFLOW_DETAILS x WHERE x.SARANG_ID = s.SARANG_ID), s.INFLOW_MEMBER_ID) AND mah.IS_CURRENT = 1
            WHERE s.SARANG_ID = :1""",
        [sarang_id],
    )


def _ox_label(v):
    return 'O' if str(v) == '1' else ('X' if str(v) == '0' else '-')


def _travel_label(minutes, transfers):
    if minutes is None:
        return '미정'
    transfer_label = f'{transfers}회' if transfers is not None else '미정'
    return f'{minutes}분, 환승 {transfer_label}'


def _build_text(row):
    # parse_mode=HTML이라 입력값의 '<', '&'(예: '동탄 <-> 용인')가 그대로 들어가면 텔레그램이 카드 전체를 거부함
    row = {k: html.escape(v, quote=False) if isinstance(v, str) else v for k, v in row.items()}
    week = ['일', '월', '화', '수', '목', '금', '토']
    mt_date = (row['match_scheduled_at'] or '')[:10] if row['match_scheduled_at'] else ''
    mt_time = (row['match_scheduled_at'] or '')[11:16] if row['match_scheduled_at'] else ''
    day_str = ''
    if mt_date:
        try:
            day_str = week[(datetime.date.fromisoformat(mt_date).weekday() + 1) % 7]
        except ValueError:
            day_str = ''

    path = row['route'] or ''
    tool = row['tool'] or ''
    path_info = path + (f'({tool})' if tool and tool not in path else '')

    gwacheon = _travel_label(row['gwacheon_travel_time'], row['gwacheon_transfer_count'])
    center = _travel_label(row['center_travel_time'], row['center_transfer_count'])

    dup = prior_hj_label(row)
    return (
        (f"{dup}\n\n" if dup else '') +
        f"🐑 대학 {row['team_id'] or '-'}지역의 합재양 🐑\n"
        f"[청년회 통합 Ver.]\n"
        f"- 인도자/티엠자 : {row['guide_name'] or '-'} / {row['caller_name'] or '-'}\n"
        f"- 섭외유형(도구) : {path_info or '-'}\n"
        f"- 매칭 일시/장소 : {mt_date or '-'}({day_str}) {mt_time or ''} {row['match_location'] or ''}\n\n"
        f"▪️ 인적사항\n"
        f"• 이름(성별/나이) : {row['pi_name'] or '-'}({row['gender'] or '-'}/{row['age'] or '-'})\n"
        f"• 연락처 : {row['pi_phone'] or '-'}\n"
        f"• 거주지 : {row['residence_station'] or '-'}\n"
        f"(과천까지 {gwacheon})\n"
        f"(센터까지 {center})\n"
        f"• MBTI : {row['mbti'] or '-'}\n\n"
        f"▪️ 환경\n"
        f"• 학교(전공)/직장 : {row['school_major_job'] or '-'}\n"
        f"• 일정(학원, 동아리, 학생회, 알바 등) : {row['schedule'] or '-'}\n"
        f"• 1년 환경 구체적으로(군입대, 여행, 수술, 본가이동 등) : {row['environment_1y'] or '-'}\n\n"
        f"▪️ 내면\n"
        f"• 신청 목적(메리트) : {row['application_purpose'] or '-'}\n"
        f"• 내가 생각하는 나의 이미지(성격) : {row['self_image'] or '-'}\n"
        f"• 되고 싶은 내적 이미지(or 가장 고민되는 부분) : {row['desired_image'] or '-'}\n\n"
        f"▪️ 기타\n"
        f"• 인성(전화 태도) : {row['character_note'] or '-'}\n"
        f"• 경계 : {row['alert_note'] or '-'}\n"
        f"  : 경계 있을시 밀어내기 진행 여부 {({'1': '⭕️', '0': '❌'}).get(row['alert_push_out'], '-')}\n"
        f"• 거리부담 : {row['distance_burden'] or '-'}\n"
        f"• 특이사항 : {row['etc'] or '-'}\n\n"
        f"▪️ 합자 체크\n"
        f"• 센터 환경 : {_ox_label(row['has_center_env'])}\n"
        f"• 약물복용 : {_ox_label(row['is_taking_meds'])}\n"
        f"• 정신질환 : {_ox_label(row['has_mental_illness'])}"
    )


def send_habjaeyang_to_telegram(client, sarang_id, refresh_dashboard=True):
    """합재양 저장 직후 호출 — 찾기현황판(없으면 매칭현황판) 채팅방에 카드를 올리거나
    (기존 메시지가 있으면) 수정한다. 실패해도 예외를 던지지 않고 조용히 skip — 저장
    자체를 막을 이유가 없는 부가 기능이라 호출부는 try/except로 감쌀 필요 없음.
    refresh_dashboard=False는 prospect_dashboard.py의 누락 카드 백필에서 씀 — 그쪽이
    이 함수를 호출한 직후 스스로 리스트를 다시 그리므로 여기서 또 갱신하면 중복."""
    row = _fetch(client, sarang_id)
    if not row or not row['hab_jae_yang_id']:
        return {'skipped': True, 'reason': 'no_habjaeyang'}
    if not row['team_id']:
        return {'skipped': True, 'reason': 'team_missing'}

    cfg = load_team_config(client, row['team_id'])
    chat_id = cfg.get('prospectChatId') or cfg.get('matchingChatId')
    if not chat_id:
        return {'skipped': True, 'reason': 'no_chat_id'}

    text = _build_text(row)
    if len(text) > 4000:
        # 텔레그램 한도 4096자 — 넘으면 카드가 통째로 거부되니 끝을 자름. 이스케이프 엔티티(&lt; 등) 중간에서 끊기면 그 조각도 버림
        text = text[:3990]
        amp = text.rfind('&')
        if amp != -1 and ';' not in text[amp:]:
            text = text[:amp]
        text += '\n…(길어서 생략, 앱에서 전체 보기)'
    keyboard = build_hj_keyboard(
        sarang_id, settings.TG_CALLBACK_HMAC_SECRET, chat_id,
        row['has_replied'] == '1', row['is_window_opened'] == '1', row['approval_status'] or '',
        row['match_scheduled_at'],
    )

    outcome = None
    previous_msg_id = row['telegram_msg_id']
    if previous_msg_id:
        try:
            result = tel_router_client.enqueue(
                'editMessageText',
                {'chat_id': chat_id, 'message_id': previous_msg_id, 'text': text, 'parse_mode': 'HTML', 'reply_markup': keyboard},
                await_result=True,
            )
            if result.get('ok'):
                outcome = {'sent': True, 'edited': True, 'messageId': previous_msg_id}
            elif 'message is not modified' in str(result.get('description') or ''):
                outcome = {'sent': True, 'edited': False, 'noChange': True}
        except Exception:
            logger.warning('[habjaeyang] editMessageText failed, falling back to sendMessage', exc_info=True)

    if outcome is None:
        try:
            result = tel_router_client.enqueue(
                'sendMessage', {'chat_id': chat_id, 'text': text, 'parse_mode': 'HTML', 'reply_markup': keyboard}, await_result=True,
            )
            if not result.get('ok'):
                logger.warning('[habjaeyang] sendMessage rejected: %s', result.get('description'))
                outcome = {'sent': False}
            else:
                new_msg_id = result.get('result', {}).get('message_id')
                if new_msg_id:
                    client.exec(
                        "UPDATE SARANG_HAB_JAE_YANG SET TELEGRAM_MSG_ID = :1 WHERE HAB_JAE_YANG_ID = :2",
                        [str(new_msg_id), row['hab_jae_yang_id']],
                    )
                outcome = {'sent': True, 'edited': False, 'messageId': new_msg_id}
        except Exception:
            logger.warning('[habjaeyang] sendMessage failed', exc_info=True)
            outcome = {'sent': False}

    if refresh_dashboard:
        try:
            refresh_prospect_dashboard(client, row['team_id'], allow_create=True)
        except Exception:
            logger.warning('[habjaeyang] prospect dashboard refresh failed', exc_info=True)

    return outcome


def refresh_hj_markup(client, sarang_id, chat_id, message_id):
    """텔레그램 버튼(답장/창개설/재가) 탭 직후 — 전체 카드 재전송 없이 버튼만 갱신."""
    row = _fetch(client, sarang_id)
    if not row or not row['hab_jae_yang_id']:
        return
    keyboard = build_hj_keyboard(
        sarang_id, settings.TG_CALLBACK_HMAC_SECRET, chat_id,
        row['has_replied'] == '1', row['is_window_opened'] == '1', row['approval_status'] or '',
        row['match_scheduled_at'],
    )
    try:
        tel_router_client.enqueue(
            'editMessageReplyMarkup', {'chat_id': chat_id, 'message_id': message_id, 'reply_markup': keyboard},
        )
    except Exception:
        logger.warning('[habjaeyang] editMessageReplyMarkup failed', exc_info=True)

    try:
        refresh_prospect_dashboard(client, row['team_id'], allow_create=False)
    except Exception:
        logger.warning('[habjaeyang] prospect dashboard refresh failed', exc_info=True)


def refresh_hj_reason_markup(client, sarang_id, chat_id, message_id):
    """'❌ 반려' 클릭 직후 — 같은 메시지의 버튼만 반려 사유 그리드로 교체."""
    keyboard = build_hj_reason_keyboard(sarang_id, settings.TG_CALLBACK_HMAC_SECRET, chat_id)
    try:
        tel_router_client.enqueue(
            'editMessageReplyMarkup', {'chat_id': chat_id, 'message_id': message_id, 'reply_markup': keyboard},
        )
    except Exception:
        logger.warning('[habjaeyang] editMessageReplyMarkup(reason) failed', exc_info=True)


if __name__ == '__main__':
    # 만남 예정일 기준 서명 시각 자체 점검
    now = int(datetime.datetime(2026, 10, 16, 18, 43, tzinfo=_KST).timestamp() * 1000)
    assert _hj_sign_ts(None, now) == now                     # 예정일 없음 → 지금(7일)
    assert _hj_sign_ts('2026-10-01T10:00:00', now) == now    # 지난 만남 → 지금
    end20 = int(datetime.datetime(2026, 10, 20, 23, 59, 59, tzinfo=_KST).timestamp() * 1000)
    assert _hj_sign_ts('2026-10-20T14:00:00', now) == end20  # 10/20 만남 → 10/27 밤까지
    assert _hj_sign_ts('2026-12-01', now) == now + _WEEK_MS  # 먼 만남 → 최대 14일
    print('ok')
