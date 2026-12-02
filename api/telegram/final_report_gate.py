# 전도팀장 최종보고 뒤 수정 재가 — 오늘 완료한 지역의 합재양·결과 수정은 저장 대신 취합방에 재가 요청, [재가]면 그때 실행(2026-12-03)
import contextvars
import functools
import html
import json
import logging
import uuid

from django.conf import settings
from django.http import HttpRequest, JsonResponse
from django.utils import timezone

from api.telegram import tel_router_client
from api.telegram.callback_hmac import sign_callback_data
from api.telegram.team_config import load_team_config

logger = logging.getLogger('api.telegram.final_report_gate')

TEAM_ID = '수지역'
ACTION = 'fa'
PENDING_MSG = '전도팀장 최종보고가 끝난 지역이라 바로 반영하지 않고 취합방에 재가 요청을 올렸어요. 재가되면 반영돼요'
_replaying = contextvars.ContextVar('final_report_replaying', default=False)
WEB_VIEWS = {}  # 뷰 이름 → 게이트 안쪽 원래 뷰


class ApprovalPending(Exception):
    pass


def _fns():
    from api.views import assets  # 순환 import 회피
    return {f: getattr(assets, f) for f in ('record_match_result', 'reopen_last_result', 'record_postpone',
                                             '_set_habjaeyang_approval', '_cancel_habjaeyang_approval')}


def _josa(word):
    last = word[-1:]
    return '을' if '가' <= last <= '힣' and (ord(last) - 0xAC00) % 28 else '를'


def _locked_chat(client, region):
    """오늘 최종보고를 끝낸 지역이면 취합방 chat_id, 아니면 None."""
    if _replaying.get():
        return None
    cfg = load_team_config(client, TEAM_ID)
    state = cfg.get('finalReport') or {}
    done_today = state.get('date') == timezone.localdate().isoformat() and str(region) in (state.get('done') or {})
    if not (done_today or _after_close()):
        return None
    return cfg.get('finalReportChatId')


ALL_LOCK_HOUR = 23  # 23시~자정은 완료 여부와 상관없이 모든 지역 재가 요청(2026-12-03 사용자 결정)


def _after_close():
    return timezone.localtime().hour >= ALL_LOCK_HOUR


def _any_locked(client):
    """오늘 완료한 지역이 하나라도 있나 — 없으면 지역·요청자 조회 없이 바로 통과."""
    if _replaying.get():
        return False
    if _after_close():
        return True
    state = load_team_config(client, TEAM_ID).get('finalReport') or {}
    return state.get('date') == timezone.localdate().isoformat() and bool(state.get('done'))


def _member(client, where, val):
    return client.query_one(
        f"""SELECT m.NAME, mah.REGION_CODE AS REGION FROM MEMBERS m
              LEFT JOIN MEMBER_AFFILIATION_HISTORIES mah ON mah.MEMBER_ID = m.MEMBER_ID AND mah.IS_CURRENT = 1
             WHERE m.{where} = :1 AND m.DELETED_AT IS NULL FETCH FIRST 1 ROWS ONLY""", [val]) if val else None


def _sarang_name(client, sarang_id):
    row = client.query_one(
        """SELECT spi.NAME FROM SARANG s JOIN SARANG_PERSONAL_INFO spi ON spi.PERSONAL_INFO_ID = s.PERSONAL_INFO_ID
            WHERE s.SARANG_ID = :1""", [sarang_id]) if sarang_id else None
    return row['name'] if row else None


def _markup(chat_id, rid):
    secret = settings.TG_CALLBACK_HMAC_SECRET
    btn = lambda text, code: {'text': text, 'callback_data': (sign_callback_data(secret, ACTION, f'{rid}.{code}', chat_id)
                                                              if secret else f'{ACTION}|{rid}.{code}')}
    return {'inline_keyboard': [[btn('✅ 재가', 'a'), btn('🚫 반려', 'r')]]}


def _request_text(region, requester, target, label):
    who = f'[{html.escape(target)}] ' if target else ''
    return (f'📝 {region}지역 {html.escape(requester or "누군가")}님이 {who}{label}{_josa(label)} 요청하셨습니다.\n'
            '재가하시겠습니까?')


def hold(client, region, requester, sarang_id, label, kind, payload):
    """잠긴 지역이면 요청을 저장·취합방에 올리고 ApprovalPending, 아니면 그냥 돌아감(호출부가 원래대로 실행)."""
    chat_id = _locked_chat(client, region)
    if not chat_id:
        return
    rid = uuid.uuid4().hex[:12].upper()
    client.exec(
        """INSERT INTO FINAL_REPORT_REQUESTS (REQ_ID, REGION_CODE, REQUESTER, LABEL, KIND, PAYLOAD)
           VALUES (:1, :2, :3, :4, :5, :6)""",
        [rid, str(region or '?'), requester, label, kind, json.dumps({**payload, 'sarangId': sarang_id}, ensure_ascii=False)])
    tel_router_client.enqueue('sendMessage', {
        'chat_id': chat_id, 'text': _request_text(region, requester, _sarang_name(client, sarang_id), label),
        'parse_mode': 'HTML', 'reply_markup': _markup(chat_id, rid)})
    raise ApprovalPending(PENDING_MSG)


def hold_fn(client, sarang_id, telegram_id, label, fn, args):
    """텔레그램 경로 — 최종 저장 함수 호출 직전에. 재가되면 fn(client, *args)를 그대로 실행."""
    if not _any_locked(client):
        return
    from api.telegram.matching_dashboard import team_for_sarang
    me = _member(client, 'TELEGRAM_ID', telegram_id) or {}
    hold(client, team_for_sarang(client, sarang_id), me.get('name'), sarang_id, label, 'fn', {'fn': fn, 'args': args})


def gated(label_of, sarang_of=lambda b: b.get('rowIndex'), region_of=None):
    """웹 뷰 데코레이터(@require_jwt 아래) — label_of(body)가 라벨을 주면 게이트 대상. 재가되면 같은 body·user로 뷰를 다시 실행."""
    def deco(view):
        WEB_VIEWS[view.__name__] = view

        @functools.wraps(view)
        def wrapper(request, *args, **kwargs):
            if request.method == 'POST' and not _replaying.get():
                try:
                    body = json.loads(request.body or b'{}')
                except (TypeError, ValueError):
                    body = {}
                label = label_of(body)
                from api.clients.data_router import DataRouterClient
                client = DataRouterClient() if label else None
                if label and _any_locked(client):
                    from api.telegram.matching_dashboard import team_for_sarang
                    sarang_id = str(sarang_of(body) or '').strip() or None
                    me = _member(client, 'MEMBER_ID', request.user.get('sabun')) or {}
                    region = (region_of and region_of(client, body)) or (sarang_id and team_for_sarang(client, sarang_id)) or me.get('region')
                    try:
                        hold(client, region, me.get('name'), sarang_id, label, 'web',
                             {'view': view.__name__, 'body': body, 'user': dict(request.user)})
                    except ApprovalPending as e:
                        return JsonResponse({'success': False, 'pending': True, 'message': str(e)})
            return view(request, *args, **kwargs)
        return wrapper
    return deco


def _replay(client, kind, payload):
    """저장한 요청 실행 → (성공 여부, 실패 문구)."""
    token = _replaying.set(True)
    try:
        if kind == 'web':
            req = HttpRequest()
            req.method = 'POST'
            req._body = json.dumps(payload['body']).encode()
            req.user = payload['user']
            resp = WEB_VIEWS[payload['view']](req)
            data = json.loads(resp.content or b'{}')
            ok = resp.status_code < 400 and data.get('success') is not False
            return ok, None if ok else (data.get('message') or '반영 실패')
        fn = payload['fn']
        res = _fns()[fn](client, *payload['args'])
        if fn == '_cancel_habjaeyang_approval':
            return not res, res
        if res is None or res is False or (isinstance(res, dict) and res.get('blocked')):
            return False, '이미 처리됐거나 지금 상태에선 반영할 수 없어요'
        sarang_id = payload.get('sarangId')
        if sarang_id:
            from api.views.assets import refresh_telegram_after_approval
            refresh_telegram_after_approval(client, sarang_id, True)
        return True, None
    except Exception as e:
        logger.warning('[final_report_gate] replay failed', exc_info=True)
        return False, str(e) or type(e).__name__
    finally:
        _replaying.reset(token)


def handle_callback(client, args, chat_id, message_id, telegram_id):
    """취합방 [재가]/[반려] — 방 안 누구나. 재가면 저장한 요청을 실행."""
    rid, _, code = str(args or '').partition('.')
    req = client.query_one("SELECT * FROM FINAL_REPORT_REQUESTS WHERE REQ_ID = :1", [rid])
    if not req or code not in ('a', 'r'):
        return {'toast': '⚠️ 요청을 찾을 수 없어'}
    if req['status'] != 'pending':
        return {'toast': '이미 처리된 요청이야'}
    # 두 사람이 동시에 눌러도 한 번만 — pending일 때만 잡음
    if not int(client.exec("UPDATE FINAL_REPORT_REQUESTS SET STATUS = 'running' WHERE REQ_ID = :1 AND STATUS = 'pending'", [rid]) or 0):
        return {'toast': '이미 처리된 요청이야'}
    decider = (_member(client, 'TELEGRAM_ID', telegram_id) or {}).get('name') or '누군가'
    if code == 'a':
        ok, err = _replay(client, req['kind'], json.loads(req['payload']))
        status, tail = ('approved', f'✅ {decider}님이 재가 — 반영 완료') if ok else ('failed', f'⚠️ 재가했지만 반영 실패: {err}')
    else:
        status, tail = 'rejected', f'🚫 {decider}님이 반려'
    client.exec("UPDATE FINAL_REPORT_REQUESTS SET STATUS = :1, DECIDED_BY = :2, DECIDED_AT = SYSTIMESTAMP WHERE REQ_ID = :3",
                [status, decider, rid])
    payload = json.loads(req['payload'])
    text = _request_text(req['region_code'], req['requester'], _sarang_name(client, payload.get('sarangId')), req['label'])
    try:
        tel_router_client.enqueue('editMessageText', {'chat_id': chat_id, 'message_id': message_id, 'parse_mode': 'HTML',
                                                      'text': text.rsplit('\n', 1)[0] + '\n' + html.escape(tail)})
    except Exception:
        logger.warning('[final_report_gate] edit failed', exc_info=True)
    return {'toast': tail[:190]}
