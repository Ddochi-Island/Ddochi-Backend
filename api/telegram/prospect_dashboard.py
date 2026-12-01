# 찾기현황판 팀 전체 요약 리스트 — services/main/src/telegram/generators.js의
# generateProspectDashboardMessage + matchingDashboard.js/cronInternal.js의 refresh 포팅.
# 두 갱신 경로가 있음 — refresh_prospect_dashboard(이벤트: 제출/재가/버튼토글) 는 기존
# 메시지를 계속 edit, send_fresh_prospect_dashboard(정각 크론) 는 매번 새로 보내고
# 이전 메시지를 삭제. ponytail: 레거시의 22시 업무일 롤오버 시 "하루 기록 보존"(그
# 시간대만 이전 메시지 삭제 안 함) 예외는 뺐음 — 매시 동일하게 삭제+재발송.
import datetime
import logging

from django.utils import timezone

from api.telegram import tel_router_client
from api.telegram.dashboard_send import in_broadcast_window, send_fresh_dashboard
from api.telegram.matching_dashboard import _ALL_REGIONS_TEAM_ID
from api.telegram.team_config import load_team_config, patch_team_config
from api.util.business_date import appr_at_sql

logger = logging.getLogger('api.telegram.prospect_dashboard')


def _fetch_rows(client, team_id):
    return client.query(
        f"""SELECT s.SARANG_ID, spi.NAME AS PI_NAME, gm.NAME AS GUIDE_NAME,
                  hj.APPROVAL_STATUS, hj.ROUTE, hj.TOOL, hj.TELEGRAM_MSG_ID,
                  hj.HAS_REPLIED, hj.IS_WINDOW_OPENED,
                  TO_CHAR(hj.MATCH_SCHEDULED_AT, 'YYYY-MM-DD') AS MT_DATE,
                  TO_CHAR(hj.MATCH_SCHEDULED_AT, 'HH24:MI') AS MT_TIME,
                  TO_CHAR(hj.CREATED_AT AT TIME ZONE 'Asia/Seoul', 'YYYY-MM-DD') AS HJ_DATE,
                  (SELECT TO_CHAR(MAX(t.CREATED_AT AT TIME ZONE 'Asia/Seoul'), 'YYYY-MM-DD')
                     FROM TM_LOGS t WHERE t.SARANG_ID = s.SARANG_ID AND t.RESULT = 'MEET_FIX') AS FIX_DATE,
                  (SELECT TO_CHAR(MAX({appr_at_sql('al.CREATED_AT')} AT TIME ZONE 'Asia/Seoul'), 'YYYY-MM-DD')  -- 재가는 23시부터 다음날(2026-12-02)
                     FROM SARANG_ACTIVITY_LOGS al WHERE al.SARANG_ID = s.SARANG_ID AND al.EVENT_TYPE = '재가처리') AS APPR_DATE
             FROM SARANG s
             JOIN SARANG_PERSONAL_INFO spi ON spi.PERSONAL_INFO_ID = s.PERSONAL_INFO_ID
             JOIN SARANG_HAB_JAE_YANG hj   ON hj.SARANG_ID = s.SARANG_ID AND hj.IS_ACTIVE = 1
             LEFT JOIN MEMBERS gm          ON gm.MEMBER_ID = hj.GUIDE_MEMBER_ID
             JOIN MEMBER_AFFILIATION_HISTORIES mah
               ON mah.MEMBER_ID = COALESCE((SELECT g.GUIDE_MEMBER_ID FROM SARANG_HAB_JAE_YANG g WHERE g.SARANG_ID = s.SARANG_ID AND g.IS_ACTIVE = 1 AND ROWNUM = 1), (SELECT x.INTRODUCER_MEMBER_ID FROM SARANG_INFLOW_DETAILS x WHERE x.SARANG_ID = s.SARANG_ID), s.INFLOW_MEMBER_ID) AND mah.IS_CURRENT = 1
            WHERE mah.REGION_CODE = :1
              AND s.STAGE IN ('합재양', '재가')
              AND hj.APPROVAL_STATUS != 'rejected'
              AND s.DELETED_AT IS NULL
              -- 최근 30일 기준 = 만남 픽스한 날(마지막 만남 픽스 통화). 기록이 없으면(합재양에서 바로 등록 등) 합재양 작성일.
              -- 예전엔 찾은 날 기준이라 오래전에 찾고 최근에 만픽한 건이 빠졌음(2026-10-21 사용자 결정)
              AND COALESCE((SELECT MAX(t.CREATED_AT) FROM TM_LOGS t WHERE t.SARANG_ID = s.SARANG_ID AND t.RESULT = 'MEET_FIX'),
                           hj.CREATED_AT) > SYSTIMESTAMP - INTERVAL '30' DAY
            ORDER BY hj.MATCH_SCHEDULED_AT NULLS LAST, s.UPDATED_AT DESC
            FETCH FIRST 200 ROWS ONLY""",
        [team_id],
    )


_WEEK = ['일', '월', '화', '수', '목', '금', '토']


def _fmt_md(date_str):
    if not date_str:
        return '미정'
    d = datetime.date.fromisoformat(date_str)
    return f"{d.month:02d}/{d.day:02d}({_WEEK[(d.weekday() + 1) % 7]})"


def _display_date(r, today):
    """그룹 위치 — 재가 전엔 만남 픽스 날, 재가하면 재가한 날(KST, 2026-11-11 사용자 결정).
    만남 픽스 기록이 없으면(합재양에서 바로 등록) 합재양 작성일. 재가 전 건은 만남 예정일이 3일 넘게 뒤면
    "만남 3일 전"으로 당겨 만남 3일 이내 날짜에 묶음(2026-11-12 사용자 결정)."""
    if r['approval_status'] == 'approved' and r.get('appr_date'):
        return datetime.date.fromisoformat(r['appr_date'])
    base = r.get('fix_date') or r.get('hj_date')
    base = datetime.date.fromisoformat(base) if base else today
    if r.get('mt_date'):
        mt = datetime.date.fromisoformat(r['mt_date'])
        if (mt - base).days > 3:
            return mt - datetime.timedelta(days=3)
    return base

def _approved_expired(r, display_date, two_days_ago):
    """재가된 건 제거 시점 — 재가한 날로부터 2일(2026-09-28 사용자 결정: 찾기 날짜로 묶되, 재가 직후 판에서
    바로 사라지지 않게). 재가 로그가 없는 건(마이그레이션 데이터)은 레거시처럼 찾기 날짜 기준."""
    if r['approval_status'] != 'approved':
        return False
    appr = datetime.date.fromisoformat(r['appr_date']) if r.get('appr_date') else display_date
    return appr < two_days_ago


def _build_text(team_id, rows, chat_id):
    now = timezone.localtime()
    today = now.date()
    two_days_ago = today - datetime.timedelta(days=2)

    groups = {}
    for r in rows:
        display_date = _display_date(r, today)
        # 재가된 건은 묶음 날짜(재가한 날)가 오늘보다 이전이면 숨김 — 만남 일정은 매칭 현황판에서 봄.
        # 재가 대기 건은 날짜가 지나도 남김 (2026-10-15 사용자 결정)
        if (r['approval_status'] == 'approved' and display_date < today) or _approved_expired(r, display_date, two_days_ago):
            continue
        key = display_date.isoformat()
        g = groups.setdefault(key, {'total': 0, 'approved': 0, 'items': []})
        g['total'] += 1
        if r['approval_status'] == 'approved':
            g['approved'] += 1
        g['items'].append(r)

    # t.me/c/{id}/{msgId} 딥링크는 슈퍼그룹(id가 -100으로 시작)에서만 유효함 — 기본
    # 그룹/DM이면 링크가 아예 안 걸리니(텔레그램 자체 제약) 깨진 링크 대신 텍스트만 표시.
    chat_id_str = str(chat_id) if chat_id else ''
    tg_chat_part = chat_id_str.removeprefix('-100') if chat_id_str.startswith('-100') else None

    lines = [
        '➖➖➖➖➖➖➖➖➖➖', f'📢 {team_id}지역 합당한 자 현황판',
        f"- {_fmt_md(now.date().isoformat())} {now.strftime('%H:%M')} 기준", '',
    ]
    if not groups:
        lines.append('현재 진행 중인 만남픽스가 없어 😶')
    for key in sorted(groups.keys()):
        g = groups[key]
        lines.append(f"◾️{_fmt_md(key)}[{g['approved']}/{g['total']}]")
        for it in g['items']:
            icon = '🌕' if it['approval_status'] == 'approved' else '🌑'
            name_str = f"{it['pi_name'] or '-'}/{it['guide_name'] or '-'}"
            replied = '💬' if it['has_replied'] == '1' else '▫️'
            window = '🚪' if it['is_window_opened'] == '1' else '▫️'
            route = it['route'] or ''
            tool = it['tool'] or ''
            path_label = route + (f'({tool})' if tool and tool not in route else '')
            date_prefix = _fmt_md(it['mt_date'])
            time_prefix = it['mt_time'] or ''
            path_text = f"{date_prefix}{time_prefix}_{path_label}"
            if tg_chat_part and it['telegram_msg_id']:
                path_text = f'<a href="https://t.me/c/{tg_chat_part}/{it["telegram_msg_id"]}">{path_text}</a>'
            lines.append(f"<code>{icon}{name_str} {replied}{window}</code>")
            lines.append(f'   ⤷ {path_text}')
        lines.append('')
    lines.append('➖➖➖➖➖➖➖➖➖➖')
    text = '\n'.join(lines)
    return text[:4000] + ('\n…' if len(text) > 4000 else '')


def _backfill_missing_cards(client, rows):
    """리스트엔 있는데 개별 합재양 카드가 아직 이 채팅방에 없는(TELEGRAM_MSG_ID가 없는)
    건들 — 채팅방 연결 전에 만들어졌거나 한 번 발송에 실패한 경우 — 지금 보내서 채움.
    habjaeyang.py를 여기서 import하는 이유: 그쪽이 이 모듈을 이미 import하고 있어서
    (카드 보낸 뒤 리스트도 갱신) 모듈 최상단에서 맞물리면 순환 import가 생김."""
    from api.telegram.habjaeyang import send_habjaeyang_to_telegram

    missing = [r['sarang_id'] for r in rows if not r['telegram_msg_id']]
    for sarang_id in missing:
        try:
            send_habjaeyang_to_telegram(client, sarang_id, refresh_dashboard=False)
        except Exception:
            logger.warning('[prospect_dashboard] backfill failed sarang_id=%s', sarang_id, exc_info=True)
    return bool(missing)


def _dashboard_reply_markup():
    return {'inline_keyboard': [[
        {'text': '📱 앱에서 열기', 'url': 'https://t.me/logDdochi_Bot/entry?startapp=matching'},
        {'text': '🌐 브라우저', 'url': 'https://page.ddochi.cloud/#/matching'},
    ]]}


def refresh_prospect_dashboard(client, team_id, allow_create=True):
    """찾기현황판 리스트 갱신. allow_create=False면 기존 메시지가 있을 때만 edit하고
    없으면 조용히 skip(버튼 토글처럼 가벼운 이벤트에서 새 메시지를 만들지 않기 위함).
    06~23시 발송 시간대 밖이면 웹 이벤트로 인한 갱신도 건너뜀 — 그 시간대 메시지는
    전날 마감 기록이라 더 이상 안 건드림(정각 크론이 06시에 새로 시작)."""
    if team_id == _ALL_REGIONS_TEAM_ID:
        return {'skipped': True, 'reason': 'all_regions_matching_only'}
    if not in_broadcast_window():
        return {'skipped': True, 'reason': 'outside_broadcast_window'}

    cfg = load_team_config(client, team_id)
    chat_id = cfg.get('prospectChatId') or cfg.get('matchingChatId')
    if not chat_id:
        return {'skipped': True, 'reason': 'no_chat_id'}

    rows = _fetch_rows(client, team_id)
    if _backfill_missing_cards(client, rows):
        rows = _fetch_rows(client, team_id)  # 방금 채운 telegram_msg_id를 반영해 다시 조회
    text = _build_text(team_id, rows, chat_id)
    reply_markup = _dashboard_reply_markup()

    previous_msg_id = cfg.get('lastProspectMsgId')
    if previous_msg_id:
        try:
            result = tel_router_client.enqueue(
                'editMessageText',
                {'chat_id': chat_id, 'message_id': previous_msg_id, 'text': text, 'parse_mode': 'HTML', 'reply_markup': reply_markup},
                await_result=True,
            )
            if result.get('ok'):
                return {'sent': True, 'edited': True}
            if 'message is not modified' in str(result.get('description') or ''):
                return {'sent': True, 'edited': False, 'noChange': True}
        except Exception:
            logger.warning('[prospect_dashboard] editMessageText failed', exc_info=True)

    if not allow_create:
        return {'skipped': True, 'reason': 'no_existing_message'}

    try:
        result = tel_router_client.enqueue(
            'sendMessage', {'chat_id': chat_id, 'text': text, 'parse_mode': 'HTML', 'reply_markup': reply_markup}, await_result=True,
        )
    except Exception:
        logger.warning('[prospect_dashboard] sendMessage failed', exc_info=True)
        return {'sent': False}

    if not result.get('ok'):
        logger.warning('[prospect_dashboard] sendMessage rejected: %s', result.get('description'))
        return {'sent': False}

    new_msg_id = result.get('result', {}).get('message_id')
    if new_msg_id:
        patch_team_config(client, team_id, {'lastProspectMsgId': new_msg_id}, 'system')
    return {'sent': True, 'edited': False}


def send_fresh_prospect_dashboard(client, team_id):
    """정각 크론 전용 — 매번 새 메시지로 발송. 같은 날 안에서는 직전 메시지를
    삭제하지만, 날짜가 바뀐 뒤 첫 발송이면 전날 마지막 메시지는 하루치 기록으로
    남겨두고 지우지 않음(dashboard_send.send_fresh_dashboard).
    (이벤트 훅용 refresh_prospect_dashboard는 같은 메시지를 계속 edit — 이건 매시 갱신용)"""
    if team_id == _ALL_REGIONS_TEAM_ID:
        return {'skipped': True, 'reason': 'all_regions_matching_only'}

    cfg = load_team_config(client, team_id)
    chat_id = cfg.get('prospectChatId') or cfg.get('matchingChatId')
    if not chat_id:
        return {'skipped': True, 'reason': 'no_chat_id'}

    rows = _fetch_rows(client, team_id)
    if _backfill_missing_cards(client, rows):
        rows = _fetch_rows(client, team_id)
    text = _build_text(team_id, rows, chat_id)

    return send_fresh_dashboard(
        client, team_id, chat_id, text, _dashboard_reply_markup(), cfg,
        'lastProspectMsgId', 'lastProspectMsgDate', 'prospect_dashboard',
    )
