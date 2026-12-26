"""cronInternal.js 포팅 대상 — cron_internal 라우트 스텁 (구조만, 로직은 미구현)."""
import json
import logging
import threading

from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt

from api.clients.data_router import DataRouterClient
from api.telegram.internal_auth import check_internal_auth
from api.telegram.matching_dashboard import send_fresh_matching_dashboard
from api.telegram.prospect_dashboard import send_fresh_prospect_dashboard
from api.telegram.sprout_board import send_sprout_board
from api.telegram.team_config import load_all_team_configs
from api.telegram.shed_union_dashboards import send_fresh_shed_sched, send_fresh_shed_tm, send_fresh_shed_unified
from api.telegram.team_config import cron_job_enabled, list_prospect_chat_team_ids, list_stats_chat_team_ids, load_team_config
from api.telegram.team_stats import send_fresh_team_stats

logger = logging.getLogger('api.views.cron_internal')


def _send_shed_job(send_fn, group, handler):
    client = DataRouterClient()
    if not cron_job_enabled(load_team_config(client, f'{group} 연합'), handler):
        return {'sent': False, 'skipped': 'disabled'}
    return send_fn(client, group)


@csrf_exempt
def broadcast_status(request, *args, **kwargs):
    # TODO: services/main/src/routes/cronInternal.js 의 GET /broadcast-status 포팅
    if request.method not in ['GET']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    return JsonResponse({"error": "not_implemented", "source": "services/main/src/routes/cronInternal.js"}, status=501)


@csrf_exempt
def send_prayer(request, *args, **kwargs):
    # TODO: services/main/src/routes/cronInternal.js 의 POST /send-prayer 포팅
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    return JsonResponse({"error": "not_implemented", "source": "services/main/src/routes/cronInternal.js"}, status=501)


@csrf_exempt
def send_stats(request, *args, **kwargs):
    """정각 크론 — 일일보고 연결된 팀마다 새 메시지를 보내고 직전 메시지를 지운다."""
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    if not check_internal_auth(request):
        return JsonResponse({'error': 'unauthorized'}, status=401)

    client = DataRouterClient()
    results = {}
    for team_id in list_stats_chat_team_ids(client, 'sendStats'):
        try:
            results[team_id] = send_fresh_team_stats(client, team_id)
        except Exception as e:
            results[team_id] = {'sent': False, 'error': str(e)}
    return JsonResponse({'success': True, 'results': results})


@csrf_exempt
def update_stats(request, *args, **kwargs):
    # TODO: services/main/src/routes/cronInternal.js 의 POST /update-stats 포팅
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    return JsonResponse({"error": "not_implemented", "source": "services/main/src/routes/cronInternal.js"}, status=501)


@csrf_exempt
def send_checkin(request, *args, **kwargs):
    # TODO: services/main/src/routes/cronInternal.js 의 POST /send-checkin 포팅
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    return JsonResponse({"error": "not_implemented", "source": "services/main/src/routes/cronInternal.js"}, status=501)


@csrf_exempt
def send_activity_coord(request, *args, **kwargs):
    # TODO: services/main/src/routes/cronInternal.js 의 POST /send-activity-coord 포팅
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    return JsonResponse({"error": "not_implemented", "source": "services/main/src/routes/cronInternal.js"}, status=501)


@csrf_exempt
def send_morning_briefing(request, *args, **kwargs):
    # TODO: services/main/src/routes/cronInternal.js 의 POST /send-morning-briefing 포팅
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    return JsonResponse({"error": "not_implemented", "source": "services/main/src/routes/cronInternal.js"}, status=501)


@csrf_exempt
def send_current_schedule(request, *args, **kwargs):
    # TODO: services/main/src/routes/cronInternal.js 의 POST /send-current-schedule 포팅
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    return JsonResponse({"error": "not_implemented", "source": "services/main/src/routes/cronInternal.js"}, status=501)


@csrf_exempt
def send_activity_report(request, *args, **kwargs):
    # TODO: services/main/src/routes/cronInternal.js 의 POST /send-activity-report 포팅
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    return JsonResponse({"error": "not_implemented", "source": "services/main/src/routes/cronInternal.js"}, status=501)


@csrf_exempt
def send_weekly_report(request, *args, **kwargs):
    # TODO: services/main/src/routes/cronInternal.js 의 POST /send-weekly-report 포팅
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    return JsonResponse({"error": "not_implemented", "source": "services/main/src/routes/cronInternal.js"}, status=501)


@csrf_exempt
def send_prospect_dashboard(request, *args, **kwargs):
    """정각 크론(외부 cron-router가 매시 호출) — 찾기현황판 연결된 팀마다 새 메시지를
    보내고 직전 메시지를 지운다. 이벤트(제출/재가/버튼)로 인한 edit-in-place 갱신과
    별개 — 그건 api/telegram/prospect_dashboard.py의 refresh_prospect_dashboard."""
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    if not check_internal_auth(request):
        return JsonResponse({'error': 'unauthorized'}, status=401)

    client = DataRouterClient()
    results = {}
    for team_id in list_prospect_chat_team_ids(client, 'sendProspectDashboard'):
        try:
            results[team_id] = send_fresh_prospect_dashboard(client, team_id)
        except Exception as e:
            results[team_id] = {'sent': False, 'error': str(e)}
    return JsonResponse({'success': True, 'results': results})


@csrf_exempt
def update_prospect_dashboard(request, *args, **kwargs):
    # TODO: services/main/src/routes/cronInternal.js 의 POST /update-prospect-dashboard 포팅
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    return JsonResponse({"error": "not_implemented", "source": "services/main/src/routes/cronInternal.js"}, status=501)


@csrf_exempt
def send_feedback_dashboard(request, *args, **kwargs):
    # TODO: services/main/src/routes/cronInternal.js 의 POST /send-feedback-dashboard 포팅
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    return JsonResponse({"error": "not_implemented", "source": "services/main/src/routes/cronInternal.js"}, status=501)


@csrf_exempt
def send_matching_dashboard(request, *args, **kwargs):
    """정각 크론 — 매칭현황판 연결된 팀마다 새 메시지를 보내고 직전 메시지를 지운다.
    send_prospect_dashboard와 동일 패턴."""
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    if not check_internal_auth(request):
        return JsonResponse({'error': 'unauthorized'}, status=401)

    # 잡 payload로 대상 방을 나눔 — 지역판은 매시간, 수지역판은 3시간마다(2026-11-25 사용자 요청)
    try:
        body = json.loads(request.body or b'{}') or {}
    except ValueError:
        body = {}
    only, exclude = body.get('only'), body.get('exclude') or []
    client = DataRouterClient()
    results = {}
    for team_id in list_prospect_chat_team_ids(client, 'sendMatchingDashboard'):
        if (only and team_id not in only) or team_id in exclude:
            continue
        try:
            results[team_id] = send_fresh_matching_dashboard(client, team_id)
        except Exception as e:
            results[team_id] = {'sent': False, 'error': str(e)}
    return JsonResponse({'success': True, 'results': results})


@csrf_exempt
def update_matching_dashboard(request, *args, **kwargs):
    # TODO: services/main/src/routes/cronInternal.js 의 POST /update-matching-dashboard 포팅
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    return JsonResponse({"error": "not_implemented", "source": "services/main/src/routes/cronInternal.js"}, status=501)


@csrf_exempt
def send_return_home(request, *args, **kwargs):
    # TODO: services/main/src/routes/cronInternal.js 의 POST /send-return-home 포팅
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    return JsonResponse({"error": "not_implemented", "source": "services/main/src/routes/cronInternal.js"}, status=501)


@csrf_exempt
def sync_pii_hash(request, *args, **kwargs):
    # TODO: services/main/src/routes/cronInternal.js 의 POST /sync-pii-hash 포팅
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    return JsonResponse({"error": "not_implemented", "source": "services/main/src/routes/cronInternal.js"}, status=501)


@csrf_exempt
def ttl_pii_hash(request, *args, **kwargs):
    # TODO: services/main/src/routes/cronInternal.js 의 POST /ttl-pii-hash 포팅
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    return JsonResponse({"error": "not_implemented", "source": "services/main/src/routes/cronInternal.js"}, status=501)


@csrf_exempt
def update_sheet_dashboard(request, *args, **kwargs):
    # TODO: services/main/src/routes/cronInternal.js 의 POST /update-sheet-dashboard 포팅
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    return JsonResponse({"error": "not_implemented", "source": "services/main/src/routes/cronInternal.js"}, status=501)


@csrf_exempt
def send_sheet_dashboard(request, *args, **kwargs):
    # TODO: services/main/src/routes/cronInternal.js 의 POST /send-sheet-dashboard 포팅
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    return JsonResponse({"error": "not_implemented", "source": "services/main/src/routes/cronInternal.js"}, status=501)


@csrf_exempt
def update_talk_dashboard(request, *args, **kwargs):
    # TODO: services/main/src/routes/cronInternal.js 의 POST /update-talk-dashboard 포팅
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    return JsonResponse({"error": "not_implemented", "source": "services/main/src/routes/cronInternal.js"}, status=501)


@csrf_exempt
def send_talk_dashboard(request, *args, **kwargs):
    # TODO: services/main/src/routes/cronInternal.js 의 POST /send-talk-dashboard 포팅
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    return JsonResponse({"error": "not_implemented", "source": "services/main/src/routes/cronInternal.js"}, status=501)


@csrf_exempt
def sync_intake(request, *args, **kwargs):
    # TODO: services/main/src/routes/cronInternal.js 의 POST /sync-intake 포팅
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    return JsonResponse({"error": "not_implemented", "source": "services/main/src/routes/cronInternal.js"}, status=501)


@csrf_exempt
def logs(request, *args, **kwargs):
    # TODO: services/main/src/routes/cronInternal.js 의 GET /logs 포팅
    if request.method not in ['GET']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    return JsonResponse({"error": "not_implemented", "source": "services/main/src/routes/cronInternal.js"}, status=501)


@csrf_exempt
def send_shed_unified_dashboard(request, *args, **kwargs):
    """135 연합(선한양치기) 통합현황판 정각 크론."""
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    if not check_internal_auth(request):
        return JsonResponse({'error': 'unauthorized'}, status=401)
    result = _send_shed_job(send_fresh_shed_unified, '135', 'sendShedUnifiedDashboard')
    return JsonResponse({'success': True, 'result': result})


@csrf_exempt
def update_shed_unified_dashboard(request, *args, **kwargs):
    # TODO: services/main/src/routes/cronInternal.js 의 POST /update-shed-unified-dashboard 포팅
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    return JsonResponse({"error": "not_implemented", "source": "services/main/src/routes/cronInternal.js"}, status=501)


@csrf_exempt
def send_shed_tm_dashboard(request, *args, **kwargs):
    """135 연합(선한양치기) TM현황 정각 크론."""
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    if not check_internal_auth(request):
        return JsonResponse({'error': 'unauthorized'}, status=401)
    result = _send_shed_job(send_fresh_shed_tm, '135', 'sendShedTmDashboard')
    return JsonResponse({'success': True, 'result': result})


@csrf_exempt
def update_shed_tm_dashboard(request, *args, **kwargs):
    # TODO: services/main/src/routes/cronInternal.js 의 POST /update-shed-tm-dashboard 포팅
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    return JsonResponse({"error": "not_implemented", "source": "services/main/src/routes/cronInternal.js"}, status=501)


@csrf_exempt
def send_shed_sched_dashboard(request, *args, **kwargs):
    """135 연합(선한양치기) 예약타임테이블 정각 크론."""
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    if not check_internal_auth(request):
        return JsonResponse({'error': 'unauthorized'}, status=401)
    result = _send_shed_job(send_fresh_shed_sched, '135', 'sendShedSchedDashboard')
    return JsonResponse({'success': True, 'result': result})


@csrf_exempt
def update_shed_sched_dashboard(request, *args, **kwargs):
    # TODO: services/main/src/routes/cronInternal.js 의 POST /update-shed-sched-dashboard 포팅
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    return JsonResponse({"error": "not_implemented", "source": "services/main/src/routes/cronInternal.js"}, status=501)


@csrf_exempt
def send_shed_246_dashboard(request, *args, **kwargs):
    """246 연합(질적찾기) 통합현황판 정각 크론."""
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    if not check_internal_auth(request):
        return JsonResponse({'error': 'unauthorized'}, status=401)
    result = _send_shed_job(send_fresh_shed_unified, '246', 'sendShed246Dashboard')
    return JsonResponse({'success': True, 'result': result})


@csrf_exempt
def update_shed_246_dashboard(request, *args, **kwargs):
    # TODO: services/main/src/routes/cronInternal.js 의 POST /update-shed-246-dashboard 포팅
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    return JsonResponse({"error": "not_implemented", "source": "services/main/src/routes/cronInternal.js"}, status=501)


@csrf_exempt
def send_shed_246_tm_dashboard(request, *args, **kwargs):
    """246 연합(질적찾기) TM현황 정각 크론."""
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    if not check_internal_auth(request):
        return JsonResponse({'error': 'unauthorized'}, status=401)
    result = _send_shed_job(send_fresh_shed_tm, '246', 'sendShed246TmDashboard')
    return JsonResponse({'success': True, 'result': result})


@csrf_exempt
def update_shed_246_tm_dashboard(request, *args, **kwargs):
    # TODO: services/main/src/routes/cronInternal.js 의 POST /update-shed-246-tm-dashboard 포팅
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    return JsonResponse({"error": "not_implemented", "source": "services/main/src/routes/cronInternal.js"}, status=501)


@csrf_exempt
def send_shed_246_sched_dashboard(request, *args, **kwargs):
    """246 연합(질적찾기) 예약타임테이블 정각 크론."""
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    if not check_internal_auth(request):
        return JsonResponse({'error': 'unauthorized'}, status=401)
    result = _send_shed_job(send_fresh_shed_sched, '246', 'sendShed246SchedDashboard')
    return JsonResponse({'success': True, 'result': result})


@csrf_exempt
def update_shed_246_sched_dashboard(request, *args, **kwargs):
    # TODO: services/main/src/routes/cronInternal.js 의 POST /update-shed-246-sched-dashboard 포팅
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    return JsonResponse({"error": "not_implemented", "source": "services/main/src/routes/cronInternal.js"}, status=501)



@csrf_exempt
def send_teacher_urgent_view(request, *args, **kwargs):
    """09·13·18시 — 교사 급구(수지역 teacherUrgentChatId 방)."""
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    if not check_internal_auth(request):
        return JsonResponse({'error': 'unauthorized'}, status=401)
    from api.telegram.teacher_urgent import send_teacher_urgent

    # 카드를 3초 간격으로 보내 오래 걸림(처음엔 수십 장) — gunicorn 30초·크론 45초 제한에 안 걸리게 뒤에서 돌림
    def run():
        try:
            send_teacher_urgent(DataRouterClient())
        except Exception:
            logger.exception('[teacher_urgent] failed')

    threading.Thread(target=run, daemon=True).start()
    return JsonResponse({'success': True, 'result': {'started': True}})


@csrf_exempt
def send_final_report_view(request, *args, **kwargs):
    """매일 21:30 — 최종보고 취합(전도팀장 finalReportChatId 방, 지역장 regionReportChatId 방)."""
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    if not check_internal_auth(request):
        return JsonResponse({'error': 'unauthorized'}, status=401)
    from api.telegram.final_report import for_each_kind, send_final_report
    return JsonResponse({'success': True, 'result': for_each_kind(DataRouterClient(), send_final_report)})


@csrf_exempt
def send_sprout_board_view(request, *args, **kwargs):
    """매일 22시 — 수지역 떡잎 전광판("[대학] 전도시스템" 방)."""
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    if not check_internal_auth(request):
        return JsonResponse({'error': 'unauthorized'}, status=401)
    try:
        sample = bool(json.loads(request.body or b'{}').get('sample'))  # 모양 확인용 1회 발송(가짜 떡잎)
    except (TypeError, ValueError, AttributeError):
        sample = False
    return JsonResponse({'success': True, 'result': send_sprout_board(DataRouterClient(), sample)})


# 지역별 shed 현황판 3종(2026-10-08 지역별 운영) — 연합 판과 같은 코드를 지역 코드로 호출. 텔레그램 설정 지역 탭에서
# 방을 연결한 판만, 지역 탭 발송 잡 토글(cronJobs)로 끌 수 있음.
_REGION_SHED_BOARDS = (
    ('shedUnifiedChatId', 'sendRegionShedUnified', send_fresh_shed_unified),
    ('tmDashChatId', 'sendRegionShedTm', send_fresh_shed_tm),
    ('schedDashChatId', 'sendRegionShedSched', send_fresh_shed_sched),
)


@csrf_exempt
def send_region_shed_dashboards(request, *args, **kwargs):
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    if not check_internal_auth(request):
        return JsonResponse({'error': 'unauthorized'}, status=401)
    client = DataRouterClient()
    regions = [str(n) for n in range(1, 7)]
    configs = load_all_team_configs(client, regions)
    results = {}
    for region in regions:
        cfg = configs.get(region) or {}
        for field, handler, send in _REGION_SHED_BOARDS:
            if not cfg.get(field) or not cron_job_enabled(cfg, handler):
                continue
            try:
                results[f'{region}:{handler}'] = send(client, region)
            except Exception as e:
                results[f'{region}:{handler}'] = {'sent': False, 'error': str(e)}
    return JsonResponse({'success': True, 'results': results})


@csrf_exempt
def send_final_report_reminder_view(request, *args, **kwargs):
    """21:50~22:30 5분마다 — 최종보고 취합(전도팀장·지역장) 미완료 지역 독촉."""
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    if not check_internal_auth(request):
        return JsonResponse({'error': 'unauthorized'}, status=401)
    from api.telegram.final_report import for_each_kind, send_final_report_reminder
    return JsonResponse({'success': True, 'result': for_each_kind(DataRouterClient(), send_final_report_reminder)})


@csrf_exempt
def resend_deferred_requests_view(request, *args, **kwargs):
    """00시 — 전도팀장 취합방에서 [미루기] 누른 재가 요청 다시 올림."""
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    if not check_internal_auth(request):
        return JsonResponse({'error': 'unauthorized'}, status=401)
    from api.telegram.final_report_gate import resend_deferred
    return JsonResponse({'success': True, 'result': resend_deferred(DataRouterClient())})


@csrf_exempt
def send_result_reminders_view(request, *args, **kwargs):
    """10분마다 — 만남 2시간 지나도 결과 없는 건을 전도팀장 취합방에(2026-12-26)."""
    if request.method not in ['POST']:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    if not check_internal_auth(request):
        return JsonResponse({'error': 'unauthorized'}, status=401)
    from api.telegram.match_alerts import send_result_reminders
    return JsonResponse({'success': True, 'result': send_result_reminders(DataRouterClient())})
