# middleware.js(apiAuth) 포팅 — Bearer JWT 검증 후 request.user 세팅.
import functools

from django.http import JsonResponse

from api.auth import jwt as auth_jwt
from api.clients.data_router import DataRouterClient

# 쿼리 파라미터/쿠키 폴백은 <img>/<a download> 대응용인데 이번 포팅 범위 endpoint는
# 전부 fetch(JSON) 호출이라 Authorization 헤더만 지원. 필요해지면 추가.
def _read_bearer(request):
    auth = request.META.get('HTTP_AUTHORIZATION', '')
    if auth.startswith('Bearer '):
        return auth[len('Bearer '):].strip()
    return ''


def require_jwt(view_func):
    @functools.wraps(view_func)
    def wrapper(request, *args, **kwargs):
        token = _read_bearer(request)
        if not token:
            return JsonResponse({'error': 'missing_token'}, status=401)
        try:
            decoded = auth_jwt.verify(token, expected_typ='access')
        except Exception as e:
            return JsonResponse({'error': 'invalid_token', 'code': type(e).__name__}, status=401)
        request.user = decoded
        return view_func(request, *args, **kwargs)

    return wrapper


# 다른 지역을 겸직해서 그 지역도 매칭 화면·일일보고에서 같이 보는 사람(당분간) — 2026-12-10 김호현(1지역 지역부전서)이 3지역 겸직
EXTRA_REGIONS = {'00401228-01278': ('3',)}


def viewer_regions(sabun, own):
    return [own, *EXTRA_REGIONS.get(sabun, ())]


def get_author_context(sabun):
    """assets.js:681 getAuthorContext 포팅 — 없으면 sabun/'0'/'0' 폴백.
    members 재설계 후: TEAM_ID/AREA_ID는 MEMBER_AFFILIATION_HISTORIES.IS_CURRENT=1 에서 조회."""
    u = DataRouterClient().query_one(
        """SELECT m.NAME, mah.REGION_CODE AS TEAM_ID, mah.DISTRICT_CODE AS AREA_ID
             FROM MEMBERS m
             LEFT JOIN MEMBER_AFFILIATION_HISTORIES mah
               ON mah.MEMBER_ID = m.MEMBER_ID AND mah.IS_CURRENT = 1
            WHERE m.MEMBER_ID = :1""",
        [sabun],
    )
    return {
        'sabun': sabun,
        'name': (u or {}).get('name') or sabun,
        'team_id': (u or {}).get('team_id') or '0',
        'area_id': (u or {}).get('area_id') or '0',
    }
