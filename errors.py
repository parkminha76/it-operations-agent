"""Safe diagnostics: never include remote response bodies, URLs or credentials."""
import json
import socket
import ssl
import urllib.error


class ServiceError(RuntimeError):
    def __init__(self, service, code, detail, status=None):
        self.code, self.status = code, status
        super().__init__(f'{service}' + (f' HTTP {status}' if status else '') + f' [{code}]: {detail}')


def service_error(exc, service, authenticated=False):
    if isinstance(exc, urllib.error.HTTPError):
        status, headers = exc.code, exc.headers or {}
        if status == 401:
            code, detail = 'authentication', '인증이 거부됐습니다. 설정에서 키·토큰의 누락, 오입력, 만료·폐기 여부를 확인하세요.'
        elif status == 429 or (status == 403 and (headers.get('X-RateLimit-Remaining') == '0' or headers.get('Retry-After'))):
            code, detail = 'rate_limit', '요청 또는 사용량 한도에 도달했습니다. 잠시 후 재시도하고 서비스의 사용량·결제 한도를 확인하세요.'
        elif status == 403:
            code, detail = 'permission', '접근이 거부됐습니다. 토큰의 저장소·기능별 읽기/쓰기 권한, 조직 승인·SSO 및 접근 정책을 확인하세요.'
            if service == 'OpenAI':
                detail = '접근이 거부됐습니다. API 키의 프로젝트·모델 사용 권한과 조직·지역 접근 정책을 확인하세요.'
            elif service == 'GitHub 로그 저장소':
                detail = '로그 다운로드 주소의 접근이 거부됐습니다. 서명 주소 만료 또는 저장소 접근 정책 문제일 수 있으므로 로그 조회를 다시 시도하세요.'
        elif status == 404 and service == 'GitHub 로그 저장소':
            code, detail = 'not_found', '다운로드할 로그를 찾을 수 없습니다. 로그 보관 기간·삭제 여부를 확인하고 로그 조회를 다시 시도하세요.'
        elif status == 404 and service == 'GitHub':
            code = 'not_found_or_private'
            detail = '저장소·파일·브랜치·실행 ID 주소가 없거나 접근할 수 없습니다. 비공개 저장소도 404를 반환하므로 주소 오류로 단정할 수 없습니다. '
            detail += ('토큰의 대상 저장소 권한과 조직 승인을 확인하세요.' if authenticated else '비공개 저장소라면 GitHub 토큰을 설정하세요.')
        elif status == 404:
            code, detail = 'not_found', '요청한 모델 또는 API 대상을 찾을 수 없습니다. 설정의 모델 이름과 해당 프로젝트의 모델 접근 권한을 확인하세요.'
        elif status in (400, 422):
            code, detail = 'invalid_request', '요청 형식이 거부됐습니다. 모델 이름·지원 기능 또는 저장소 조회 조건을 확인하세요.'
            if service=='GitHub':
                detail='요청 값이 거부됐습니다. 대상 번호·제목·본문·라벨·담당자·조회 조건·실행 상태를 확인하세요.'
        elif status == 410:
            code, detail = 'gone', '대상이 삭제되었거나 로그 보관 기간이 지났습니다. 실행 기록과 로그 보관 상태를 확인하세요.'
        elif status >= 500:
            code, detail = 'service_unavailable', '외부 서비스에 오류가 발생했습니다. 잠시 후 재시도하세요.'
        else:
            code, detail = 'http_error', '외부 요청이 거부됐습니다. HTTP 상태와 대상 서비스의 접근 설정을 확인하세요.'
        return ServiceError(service, code, detail, status)
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    if isinstance(reason, (TimeoutError, socket.timeout)):
        code, detail = 'timeout', '연결 또는 응답 시간이 초과됐습니다. 네트워크·프록시 상태를 확인하고 재시도하세요.'
    elif isinstance(reason, socket.gaierror):
        code, detail = 'dns', '서버 주소를 DNS에서 찾지 못했습니다. 인터넷 연결·DNS·VPN 설정을 확인하세요.'
    elif isinstance(reason, ssl.SSLError):
        code, detail = 'tls', '보안 연결 또는 인증서 확인에 실패했습니다. 시스템 시간·회사 프록시·신뢰 인증서 설정을 확인하세요.'
    elif isinstance(reason, ConnectionRefusedError):
        code, detail = 'connection_refused', '서버 연결이 거부됐습니다. 프록시·방화벽·네트워크 정책을 확인하세요.'
    elif isinstance(exc, (json.JSONDecodeError, UnicodeError)):
        code, detail = 'invalid_response', '서버가 올바른 JSON 응답을 보내지 않았습니다. 서비스 또는 프록시 응답을 확인하세요.'
    else:
        code, detail = 'network', '서버에 연결하지 못했습니다. 인터넷·VPN·프록시·방화벽 상태를 확인하세요. 인증 실패 여부는 확인되지 않았습니다.'
    return ServiceError(service, code, detail)
