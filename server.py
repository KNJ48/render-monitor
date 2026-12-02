#!/usr/bin/env python3
"""Experimental URL-entry reverse proxy. Python 3.10+, standard library only.
Not a fully virtualized browser. Use only for non-sensitive browsing.
"""
import base64
from collections import OrderedDict, deque
import gzip
import hashlib
import io
import wave
import html
from html.parser import HTMLParser
import http.client
import http.cookiejar
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import select
from rate_limits import Limiter, RateLimited, client_ip
from upstream_pool import Pool, ByteCache
from concurrent.futures import Future
import cookie_bridge
import access_diagnostics
import http_trace
import socket
import ssl
import threading
import time
import urllib.parse as U
import urllib.request
import zlib

ROOT = Path(__file__).resolve().parent
PORT = int(os.environ.get('PORT', '8081'))
MAX_BODY = 8 * 1024 * 1024
MAX_RESPONSE = 64 * 1024 * 1024
LOCK = threading.RLock()
SESSIONS = OrderedDict()
CACHE = OrderedDict()
CACHE_BYTES = 0
CACHE_LIMIT = 48 * 1024 * 1024
LOG = ROOT / 'loading-log.jsonl'
SERVER_ID = secrets.token_urlsafe(12)
EVENT_SEQ = 0
LIMITER = Limiter()
UPSTREAM_POOL = Pool()
TLS_CONTEXT = ssl.create_default_context()
DNS_CACHE = OrderedDict()
DNS_LOCK = threading.Lock()
DNS_PENDING = {}
ENCODING_CACHE = ByteCache()
TRUST_PROXY = os.environ.get("TRUST_PROXY_HEADERS", os.environ.get("RENDER", "false")).lower() in ("1", "true", "yes")


def decode_link(path):
    path=U.urlsplit(path).path
    token=path[3:] if path.startswith('/b/') else path[1:]
    if not token or not re.fullmatch(r'[A-Za-z0-9_-]{8,8192}={0,2}',token):return None
    try:
        raw=base64.b64decode(token+'='*((-len(token))%4),altchars=b'-_',validate=True).decode('utf-8')
        if not re.match(r'^https?://', raw, re.I):
            if re.match(r'^[A-Za-z][A-Za-z0-9+.-]*:', raw) or raw.startswith(('/', '#', '?')):
                return None
            raw = 'https://' + raw
        return safe_url(raw)
    except (ValueError,UnicodeError):return None


def new_stats():
    return {'started_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
            'http': dict(client_rx=0, client_tx=0, upstream_rx=0, upstream_tx=0, requests=0, suppressed=0),
            'ws': dict(client_rx=0, client_tx=0, upstream_rx=0, upstream_tx=0, connections=0, active=0)}


SERVER_STATS = new_stats()
# Shared by sessions: page reloads/cookie deletion do not reset client totals.
# Bound memory without evicting existing totals; excess keys share an overflow bucket.
CLIENT_STATS = {}
SITE_STATS = {}
BOOT_MONOTONIC = time.monotonic()


def client_stats_for(key):
    with LOCK:
        if key not in CLIENT_STATS and len(CLIENT_STATS) >= 4096:
            key = '__overflow__'
        if key not in CLIENT_STATS:
            CLIENT_STATS[key] = new_stats()
        return CLIENT_STATS[key]



def meter_fingerprint(value):
    return hashlib.blake2s(str(value).encode(), key=SERVER_ID.encode(), digest_size=8).hexdigest()


def meter_identity(peer, forwarded, key):
    chain=[]
    for value in forwarded.split(',')[:16]:
        try:
            normalized=client_ip(str(ipaddress.ip_address(value.strip())))
            chain.append(meter_fingerprint(normalized))
        except ValueError:
            chain.append('[invalid]')
    return {'server':SERVER_ID,'group':meter_fingerprint(key),'scope':'client-ip',
            'version':'browser-local-meter-v1','peer':meter_fingerprint(client_ip(peer)),
            'forwarded_chain':chain,'trust_proxy_headers':TRUST_PROXY,
            'server_uptime_s':round(time.monotonic()-BOOT_MONOTONIC,2)}


def site_origin(value):
    try:
        p=U.urlsplit(value)
        if p.scheme not in ('http','https','ws','wss') or not p.hostname or p.username or p.password:return None
        scheme={'ws':'http','wss':'https'}.get(p.scheme,p.scheme)
        host=p.hostname.lower()
        if ':' in host:host='['+host+']'
        port=p.port
        return scheme+'://'+host+(':'+str(port) if port and port!=(443 if scheme=='https' else 80) else '')
    except ValueError:return None


def site_stats_for(key, origin):
    if not origin:return None
    with LOCK:
        pair=(key,origin)
        if pair not in SITE_STATS:
            if len(SITE_STATS)>=8192:return None
            SITE_STATS[pair]=new_stats()
        return SITE_STATS[pair]


def account(sid, protocol, *, _client_stats=None, _site_stats=None, _site_origin=None, _meter_group=None, **deltas):
    with LOCK:
        state = SESSIONS.get(sid)
        targets = [SERVER_STATS]
        if state:
            targets.append(state['stats'])
        client = _client_stats if _client_stats is not None else (state.get('client_stats') if state else None)
        if client is not None:
            targets.append(client)
        if _site_stats is not None:
            targets.append(_site_stats)
        if state is not None and _site_origin:
            by_site=state.setdefault('site_stats',{})
            if _site_origin in by_site or len(by_site)<256:
                if _site_origin not in by_site:by_site[_site_origin]=new_stats()
                targets.append(by_site[_site_origin])
        if state is not None and _meter_group:
            paths=state.setdefault('meter_paths',{})
            group=_meter_group if _meter_group in paths or len(paths)<32 else '[overflow]'
            row=paths.setdefault(group,{'http_client_bytes':0,'ws_client_bytes':0,'http_requests':0})
            row[protocol+'_client_bytes']+=int(deltas.get('client_rx',0))+int(deltas.get('client_tx',0))
            if protocol=='http':row['http_requests']+=int(deltas.get('requests',0))
        for stats in targets:
            for key, amount in deltas.items():
                stats[protocol][key] += int(amount)


def stats_snapshot(stats):
    result = {'started_at': stats['started_at'], 'http': dict(stats['http']), 'ws': dict(stats['ws'])}
    h, w = result['http'], result['ws']
    result['total'] = {
        'upload': h['client_rx'] + w['client_rx'],
        'download': h['client_tx'] + w['client_tx'],
        'client_total': h['client_rx'] + w['client_rx'] + h['client_tx'] + w['client_tx'],
        'http_total': h['client_rx'] + h['client_tx'],
        'ws_total': w['client_rx'] + w['client_tx'],
        'outbound_reference': h['upstream_tx'] + w['upstream_tx'] + h['client_tx'] + w['client_tx'],
        'all_four_legs': sum(x[k] for x in (h, w) for k in ('client_rx', 'client_tx', 'upstream_rx', 'upstream_tx'))
    }
    return result


class SessionExpired(ValueError):
    pass


def b64encode_url(value):
    return base64.urlsafe_b64encode(value.encode('utf-8')).decode('ascii').rstrip('=')


def b64decode_url(value):
    if not re.fullmatch(r'[A-Za-z0-9_-]*={0,2}',value):raise ValueError('Invalid Base64 path')
    return base64.b64decode(value+'='*((-len(value))%4),altchars=b'-_',validate=True).decode('utf-8')


def encode_transport(path):
    p=U.urlsplit(path)
    m=re.match(r'^/s/([A-Za-z0-9_-]{20,80})/p/(https?)/([^/]+)(/.*)?$',p.path)
    if not m:return path
    origin=m[2]+'://'+m[3]
    target=origin+(m[4] or '/')+('?' + p.query if p.query else '')
    token=base64.urlsafe_b64encode(target.encode('utf-8')).decode('ascii')
    return '/'+b64encode_url(origin)+'/cA/'+m[1]+'/dQ/'+token+('/' if (m[4] or '/').endswith('/') else '')+('#'+p.fragment if p.fragment else '')



def decode_transport(path):
    p=U.urlsplit(path)
    n=re.fullmatch(r'/([A-Za-z0-9_-]+)/bg/([A-Za-z0-9_-]{20,80})',p.path)
    if n:return '/s/'+n[2]+'/__up/navigate/'+n[1]+('?' + p.query if p.query else '')
    m=re.match(r'^/([A-Za-z0-9_-]+)/cA/([A-Za-z0-9_-]{20,80})(/.*)?$',p.path)
    if not m:return path
    origin=b64decode_url(m[1]);o=U.urlsplit(origin)
    if o.scheme not in ('http','https') or not o.netloc or o.path not in ('','/') or o.query or o.fragment or o.username or o.password:raise ValueError('Invalid Base64 origin')
    if (m[3] or '').startswith('/dQ/'):
        parts=m[3][4:].split('/')
        target=b64decode_url(parts.pop(0));t=U.urlsplit(target)
        if U.urlunsplit((t.scheme,t.netloc,'','',''))!=U.urlunsplit((o.scheme,o.netloc,'','','')) or t.username or t.password:raise ValueError('Invalid Base64 target origin')
        if parts and any(parts):
            target=U.urljoin(target,'/'.join(parts));t=U.urlsplit(target)
            if t.scheme!=o.scheme or t.netloc!=o.netloc:raise ValueError('Invalid Base64 target suffix')
        query=t.query+('&' if t.query and p.query else '')+p.query
        return '/s/'+m[2]+'/p/'+t.scheme+'/'+t.netloc+(t.path or '/')+('?' + query if query else '')+('#'+p.fragment if p.fragment else '')
    tail='/'.join(b64decode_url(x) if x else '' for x in (m[3] or '/').split('/'))
    if '?' in tail or '#' in tail or not tail.startswith('/'):raise ValueError('Invalid Base64 path')
    fields=U.parse_qsl(p.query,keep_blank_values=True);encoded=[v for k,v in fields if k=='cQ']
    if len(encoded)>1:raise ValueError('Invalid Base64 query')
    query=b64decode_url(encoded[0]) if encoded else ''
    extra=U.urlencode([(k,v) for k,v in fields if k!='cQ'])
    if extra:query+=('&' if query else '')+extra
    return '/s/'+m[2]+'/p/'+o.scheme+'/'+o.netloc+tail+('?' + query if query else '')+('#'+p.fragment if p.fragment else '')


def websocket_source(path):
    """Read source-origin metadata OUTSIDE the full destination Base64 token.

    Native WebSocket cannot set X-Up-Origin, and browsers send no Referer in
    its handshake. Never strip a similarly named query inside the target URL.
    Preserve unrelated outer query bytes too (signed/repeated parameters).
    """
    p=U.urlsplit(path)
    if not re.fullmatch(r'/[A-Za-z0-9_-]+/cA/[A-Za-z0-9_-]{20,80}/dQ/[A-Za-z0-9_-]+={0,2}/?',p.path):
        return path,None
    fields=p.query.split('&') if p.query else []
    source_fields=[v for v in fields if U.unquote_plus(v.partition('=')[0])=='__sp_ws_source']
    if not source_fields:return path,None
    if len(source_fields)!=1:raise ValueError('Duplicate WebSocket source origin')
    source=b64decode_url(U.unquote_plus(source_fields[0].partition('=')[2]))
    safe_url(source)
    if source!=site_origin(source):raise ValueError('Invalid WebSocket source origin')
    query='&'.join(v for v in fields if v not in source_fields)
    return U.urlunsplit((p.scheme,p.netloc,p.path,query,p.fragment)),source


def scoped(path, sid=''):
    return encode_transport(('/s/' + sid if sid else '') + path)


def strip_scope(path):
    return re.sub(r'^/s/[A-Za-z0-9_-]{20,80}(?=/)', '', decode_transport(path))

HOP = {'connection', 'keep-alive', 'proxy-connection', 'proxy-authorization',
       'proxy-authenticate', 'te', 'trailer', 'transfer-encoding', 'upgrade', 'host'}
# Infrastructure credentials/loop markers belong to the ingress, not the target.
INGRESS_HEADERS = {'forwarded', 'via', 'cdn-loop', 'true-client-ip', 'x-real-ip',
                   'x-client-ip', 'x-request-id', 'x-correlation-id',
                   'x-cloud-trace-context', 'x-amzn-trace-id',
                   'traceparent', 'tracestate', 'baggage', 'b3'}
INGRESS_PREFIXES = ('cf-', 'e2b-', 'x-forwarded-', 'x-envoy-', 'x-b3-',
                    'x-vercel-', 'x-render-', 'x-railway-')
DROP = HOP | {'content-length', 'content-encoding', 'content-security-policy',
              'content-security-policy-report-only', 'x-frame-options', 'etag',
              'last-modified', 'cache-control', 'expires', 'set-cookie',
              'cross-origin-opener-policy', 'cross-origin-embedder-policy',
              'cross-origin-resource-policy', 'clear-site-data', 'service-worker-allowed',
              'access-control-allow-origin', 'access-control-allow-credentials', 'report-to', 'nel',
              'permissions-policy', 'feature-policy'}
TEXT = ('text/html', 'application/xhtml+xml', 'text/css', 'application/javascript',
        'text/javascript', 'application/ecmascript', 'text/ecmascript')
ASSET_RE = re.compile(r'\.(?:png|jpe?g|gif|webp|avif|ico|svg|glb|wasm|ktx2|woff2?|ttf|mp3|ogg)$', re.I)


def accepts_gzip(header):
    values = {}
    for item in (header or '').lower().split(','):
        fields = [part.strip() for part in item.split(';')]
        if not fields[0]: continue
        q = 1.0
        for part in fields[1:]:
            if part.startswith('q='):
                try: q = float(part[2:])
                except ValueError: q = 0
        values[fields[0]] = q
    return values.get('gzip', values.get('*', 0)) > 0


def public_browser_cache(target, ct, cache_control, set_cookie=False, authorized=False):
    """Browser-private cache only; honor upstream no-store/private directives."""
    cc = cache_control.lower()
    path = U.urlsplit(target).path
    static = bool(ASSET_RE.search(path) or re.search(r'\.(?:js|css|mp4|mp3)$', path, re.I))
    if not static or set_cookie or authorized or any(x in cc for x in ('no-store', 'private', 'no-cache')) or ('public' not in cc and U.urlsplit(target).hostname != 'cdn.minefun.io'):
        return 'no-store'
    age = re.search(r'(?:^|[,\s])max-age\s*=\s*(\d+)', cc)
    if not age: return 'no-store'
    if int(age[1]) == 0: return 'private, max-age=0, must-revalidate'
    seconds = min(int(age[1]), 86400)
    hashed = bool(re.search(r'-[A-Za-z0-9_-]{8}\.[A-Za-z0-9]+$', path))
    return 'private, max-age=' + str(seconds) + (', immutable' if hashed else '')


def optional_minefun_media(target, length=None):
    p = U.urlsplit(target)
    if p.hostname != 'minefun.io' or not p.path.startswith('/assets/'): return None
    path = U.unquote(p.path)
    if path.lower().endswith('.mp4'): return 'preview-video'
    if path.lower().endswith('.mp3'):
        if '/homeAmbience-' in path or (length is not None and length >= 256000): return 'background-music'
    return None


def silent_wav():
    out = io.BytesIO()
    with wave.open(out, 'wb') as w:
        w.setnchannels(1);w.setsampwidth(2);w.setframerate(8000);w.writeframes(b'\0\0' * 80)
    return out.getvalue()


SILENCE = silent_wav()


def safe_url(value):
    if not isinstance(value, str) or len(value) > 16000 or re.search(r'[\x00-\x20\x7f\\]', value):
        raise ValueError('Invalid URL')
    p = U.urlsplit(value)
    if p.scheme not in ('http', 'https') or not p.hostname or p.username or p.password:
        raise ValueError('Only HTTP/HTTPS URLs without embedded credentials are supported')
    host = p.hostname.encode('idna').decode('ascii').lower().rstrip('.')
    if host == 'localhost' or host.endswith(('.localhost', '.local', '.internal', '.arpa')):
        raise ValueError('Local and internal addresses are blocked')
    if not re.fullmatch(r'[a-z0-9.:-]+', host):
        raise ValueError('Invalid hostname')
    port = p.port if p.port is not None else (443 if p.scheme == 'https' else 80)
    # Public HTTP(S)/WebSocket services also use application ports (e.g. 7343).
    # Keep privileged services and browser-restricted high ports blocked; DNS
    # validation + pinned public-IP dialing still apply to every connection.
    blocked_high = {1719, 1720, 1723, 2049, 3659, 4045, 4190, 5060, 5061,
                    6000, 6566, 6665, 6666, 6667, 6668, 6669, 6679, 6697, 10080}
    if port not in (80, 443) and (port < 1024 or port in blocked_high):
        raise ValueError('Destination port is blocked: use 80, 443 or an unrestricted application port (1024-65535)')
    authority = ('[' + host + ']') if ':' in host else host
    if port != (443 if p.scheme == 'https' else 80):
        authority += ':' + str(port)
    return U.urlunsplit((p.scheme, authority, U.quote(p.path or '/', safe="/%:@!$&'()*+,;=-._~"), U.quote(p.query, safe="=&?/:;+,%@!$'()*-._~[]"), p.fragment))


def public_ips(host, port):
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    ips = list(dict.fromkeys(info[4][0] for info in infos))
    if not ips or any(not ipaddress.ip_address(ip).is_global or ipaddress.ip_address(ip).is_multicast for ip in ips):
        raise ValueError('Destination resolves to a non-public address')
    return ips


def validated_ips(host, port):
    # Pin only validated public addresses. Share concurrent lookups for the same
    # key, but never serialize unrelated hosts or cache failures/private answers.
    key=(host,port);now=time.monotonic()
    with DNS_LOCK:
        item=DNS_CACHE.get(key)
        if item and now-item[0]<30:
            DNS_CACHE.move_to_end(key);return list(item[1])
        future=DNS_PENDING.get(key);owner=future is None
        if owner:future=DNS_PENDING[key]=Future()
    if not owner:return list(future.result())
    try:
        ips=tuple(public_ips(host,port))
        with DNS_LOCK:
            DNS_CACHE[key]=(time.monotonic(),ips)
            while len(DNS_CACHE)>256:DNS_CACHE.popitem(last=False)
        future.set_result(ips)
        return list(ips)
    except BaseException as exc:
        future.set_exception(exc)
        raise
    finally:
        with DNS_LOCK:DNS_PENDING.pop(key,None)


def dial(ips, port, timeout=25):
    error = None
    for ip in ips:
        try:
            return socket.create_connection((ip, port), timeout=timeout)
        except OSError as e:
            error = e
    raise error or OSError('No public address available')


def connection(url):
    p = U.urlsplit(safe_url(url))
    port = p.port or (443 if p.scheme == 'https' else 80)
    ips = validated_ips(p.hostname, port)
    cls = http.client.HTTPSConnection if p.scheme == 'https' else http.client.HTTPConnection
    c = cls(p.hostname, port, timeout=25, **({'context': TLS_CONTEXT} if p.scheme == 'https' else {}))
    # Connect to the validated address, while HTTPSConnection preserves the original SNI.
    c._create_connection = lambda address, timeout=25, source_address=None, **kw: dial(ips, port, timeout)
    return c


def google_host(host):
    return (host or '').lower() in ('google.com','www.google.com','google.co.jp','www.google.co.jp')


def unwrap_google_link(value):
    p=U.urlsplit(value)
    if google_host(p.hostname) and p.path=='/url':
        fields=U.parse_qs(p.query)
        target=(fields.get('url') or fields.get('q') or [''])[0]
        if target.startswith(('https://','http://')):
            try:return safe_url(target)
            except ValueError:pass
    return value


def poki_source_referrer(target):
    """Recover Poki's existing source context when an ingress strips Referer.

    Only the official wrapper/CDN and their own documented URL fields apply;
    no arbitrary destination, private address, credentials or extra wire fields.
    """
    p=U.urlsplit(target);host=(p.hostname or '').lower()
    field='poki_url' if host=='games.poki.com' else 'url_referrer' if host.endswith('.gdn.poki.com') else None
    if not field:return None
    values=U.parse_qs(p.query).get(field,[])
    if len(values)!=1:return None
    try:
        value=safe_url(values[0]);source=U.urlsplit(value)
        if source.scheme!='https' or source.hostname not in ('poki.com','www.poki.com') or source.port not in (None,443):return None
        if not re.fullmatch(r'/[a-z]{2}(?:-[a-z]{2})?/g/[^/]+/?',source.path):return None
        return U.urlunsplit((source.scheme,source.netloc,source.path,source.query,''))
    except (ValueError,UnicodeError):return None


def proxify(value, base, sid=""):
    if value and decode_transport(value)!=value:return value
    if value and value.startswith(('/p/', '/__up/')):
        return scoped(value, sid)
    if not value or value.startswith(('#', 'data:', 'blob:', 'javascript:', 'mailto:', 'tel:', '/s/')):
        return value
    try:
        url = safe_url(unwrap_google_link(U.urljoin(base, html.unescape(value))))
        p = U.urlsplit(url)
        return scoped('/p/' + p.scheme + '/' + p.netloc + p.path + ('?' + p.query if p.query else '') + ('#' + p.fragment if p.fragment else ''), sid)
    except (ValueError, UnicodeError):
        return value


def unproxy(path):
    path = strip_scope(path)
    if not path.startswith('/p/'):
        return None
    bits = path.split('/', 4)
    if len(bits) < 4:
        raise ValueError('Invalid proxy path')
    scheme, authority = bits[2:4]
    rest = '/' + (bits[4] if len(bits) == 5 else '')
    return safe_url(scheme + '://' + authority + rest)


def clean_url(url):
    url=re.sub(r'/dQ/[A-Za-z0-9_=-]+', '/dQ/[encoded-url]',re.sub(r'/[A-Za-z0-9_-]+/bg/', '/[encoded-url]/bg/',url))
    try:
        p = U.urlsplit(url)
        if re.fullmatch(r'/(?:b/)?[A-Za-z0-9_-]{8,8192}={0,2}', p.path):
            return '[encoded-url]'
        return U.urlunsplit((p.scheme, p.netloc, re.sub(r'/__up/navigate/[A-Za-z0-9_-]+={0,2}', '/__up/navigate/[encoded-url]', re.sub(r'/(cA|bg)/[A-Za-z0-9_-]{20,80}(?=/|$)', r'/\1/[session]', re.sub(r'/s/[A-Za-z0-9_-]{20,80}/', '/s/[session]/', p.path))), '', ''))
    except ValueError:
        return ''


def event(sid, record):
    global EVENT_SEQ
    record = {'time': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), **record}
    with LOCK:
        EVENT_SEQ += 1
        record['id'] = EVENT_SEQ
        record = {k: re.sub(r'/dQ/[A-Za-z0-9_=-]+', '/dQ/[encoded-url]', re.sub(r'/[A-Za-z0-9_-]+/bg/', '/[encoded-url]/bg/',re.sub(r'/(cA|bg)/[A-Za-z0-9_-]{20,80}(?=/|$|[?#])', r'/\1/[session]', re.sub(r'/s/[A-Za-z0-9_-]{20,80}/', '/s/[session]/', v)))) if isinstance(v, str) else v for k, v in record.items()}
        s = SESSIONS.get(sid)
        if s:
            s['events'].append(record)
        if LOG.exists() and LOG.stat().st_size > 4_000_000:
            LOG.replace(ROOT / 'loading-log.previous.jsonl')
        with LOG.open('a', encoding='utf-8') as f:
            f.write(json.dumps(record, ensure_ascii=False) + '\n')


def css_rewrite(text, base, sid="", mapper=None):
    mapper = mapper or proxify
    def sub(m):
        q = m.group(1) or ''
        return 'url(' + q + mapper(m.group(2).strip(), base, sid) + q + ')'
    text = re.sub(r'url\(\s*([\'"]?)([^)\'"\s]+)\1\s*\)', sub, text, flags=re.I)
    return re.sub(r'(@import\s+)([\'"])([^\'"]+)\2', lambda m: m[1] + m[2] + mapper(m[3], base, sid) + m[2], text, flags=re.I)


def srcset_rewrite(value, mapper):
    out=[];i=0
    while i<len(value):
        while i<len(value) and (value[i].isspace() or value[i]==','):i+=1
        start=i
        while i<len(value) and not value[i].isspace():i+=1
        address=value[start:i]
        if not address:break
        descriptor=''
        if address.endswith(','):address=address.rstrip(',')
        else:
            while i<len(value) and value[i].isspace():i+=1
            start=i
            while i<len(value) and value[i]!=',':i+=1
            descriptor=value[start:i].strip();i+=1
        out.append(mapper(address)+(' '+descriptor if descriptor else ''))
    return ', '.join(out)


def classic_context_rewrite(text):
    """Map explicit global member access without enclosing classic script scope.

    Keep global var/functions visible across scripts. Skip strings, comments,
    template literals and regexp bodies; never modify a game's domain lists.
    This is a narrow lexer, not a full JavaScript parser or security boundary.
    """
    aliases={'window':'window.__SITEPORT_PAGE_WINDOW__',
             'self':'(globalThis.__SITEPORT_PAGE_WINDOW__||self)',
             'globalThis':'(globalThis.__SITEPORT_PAGE_WINDOW__||globalThis)',
             'document':'window.__SITEPORT_PAGE_WINDOW__.document',
             'location':'(globalThis.__SITEPORT_PAGE_LOCATION__||location)'}
    # Be conservative with local/shadowed names in classic scripts. Unlike
    # module aliases we cannot introduce a lexical scope without hiding shared
    # game globals. Skip a name for this file if it is bound or assigned here.
    for name in list(aliases):
        patterns=[r'\b(?:var|let|const|class|function)\s+'+name+r'\b',
                  r'(?<![\w$.])'+name+r'\s*=(?!=|>)',
                  r'\bfunction(?:\s+[\w$]+)?\s*\([^)]*\b'+name+r'\b',
                  r'(?<![\w$.])'+name+r'\s*=>',
                  r'\([^()]*\b'+name+r'\b[^()]*\)\s*=>']
        if any(re.search(pattern,text) for pattern in patterns):aliases.pop(name)
    out=[];i=0;last='';n=len(text)
    regex_after={'','(','[','{','=',':',',',';','!','?','&&','||','??','=>','return','throw','case','yield','delete','void','typeof','in','of'}
    while i<n:
        start=i;c=text[i]
        if c.isspace():
            i+=1;out.append(c);continue
        if text.startswith('//',i):
            end=text.find('\n',i);i=n if end<0 else end;out.append(text[start:i]);continue
        if text.startswith('/*',i):
            end=text.find('*/',i+2);i=n if end<0 else end+2;out.append(text[start:i]);continue
        if c in "'\"`":
            quote=c;i+=1
            while i<n:
                if ord(text[i])==92:i+=2;continue
                if text[i]==quote:i+=1;break
                i+=1
            out.append(text[start:i]);last='literal';continue
        if c=='/' and last in regex_after:
            j=i+1;group=False
            while j<n:
                if ord(text[j])==92:j+=2;continue
                if text[j] in '\r\n':break
                if text[j]=='[':group=True
                elif text[j]==']':group=False
                elif text[j]=='/' and not group:
                    j+=1
                    while j<n and text[j].isalpha():j+=1
                    i=j;break
                j+=1
            if i!=start:out.append(text[start:i]);last='literal';continue
        if c.isalpha() or c in '_$':
            i+=1
            while i<n and (text[i].isalnum() or text[i] in '_$'):i+=1
            token=text[start:i];j=i
            while j<n and text[j].isspace():j+=1
            member=j<n and (text[j] in '.[' or text.startswith('?.',j))
            out.append(aliases[token] if token in aliases and last not in ('.','?.','#') and member else token)
            last=token;continue
        operator=next((v for v in ('?.','=>','&&','||','??','==','!=','++','--','+=','-=','*=','/=') if text.startswith(v,i)),c)
        out.append(operator);i+=len(operator);last=operator
    return ''.join(out)


def game_context_host(host):
    host=(host or '').lower()
    return host.endswith('.gdn.poki.com') or host in ('yohoho.io','www.yohoho.io')


def js_rewrite(text, base, sid="", module_mode=False):
    # Module/static path references only. Keep full endpoint URLs intact for SDK parsers.
    def literal(m):
        if '${' in m[2]: return m[0]
        return m[1] + proxify(m[2], base, sid) + m[1]
    # Emscripten pack metadata contains /assets/... virtual FS names, not URLs.
    # On Poki game scripts, network API hooks handle actual resource URLs.
    if not game_context_host(U.urlsplit(base).hostname):
        text = re.sub(r'([\'"`])(/(?:assets|libs|static|_next|build|dist)/[^\s\'"`\\]*)\1', literal, text)
    text = re.sub(r'((?:\bfrom\s*|\bimport\s*\(?\s*))([\'"`])((?:/|\.\.?/)[^\'"`\n]+)\2', lambda m: m[0] if '${' in m[3] else m[1] + json.dumps(proxify(m[3].replace(' ', '%20'), base, sid)), text)
    # Poki's client router must read the destination location, not the
    # encoded transport path. Keep this site-specific and out of Croxy JS.
    if U.urlsplit(base).hostname in ('poki.com','www.poki.com','a.poki-cdn.com'):
        text=text.replace('document.defaultView','window.__SITEPORT_PAGE_WINDOW__')
        for owner in ('window','self','globalThis','document'):
            text=text.replace(owner+'.location','window.__SITEPORT_PAGE_LOCATION__')
            text=text.replace(owner+'?.location','window.__SITEPORT_PAGE_LOCATION__')
        text=re.sub(r'(?<![\w$.])location(?=\s*(?:\.|\?\.))','window.__SITEPORT_PAGE_LOCATION__',text)
    host=(U.urlsplit(base).hostname or '').lower()
    if game_context_host(host) and module_mode:
        # ES modules have their own lexical scope: alias the browser globals
        # there, retaining computed property reads and aliases without touching
        # the game's checks, string tables or function bodies.
        text=text.replace('import.meta.url',json.dumps(base))
        text='const window=globalThis.__SITEPORT_PAGE_WINDOW__||globalThis.window,document=window?window.document:globalThis.document,self=window||globalThis,location=self.location,Function=self.Function;\n'+text
    elif game_context_host(host):
        text=classic_context_rewrite(text)
    elif host=='game-cdn.poki.com' and '/scripts/' in U.urlsplit(base).path and 'poki-sdk' in U.urlsplit(base).path:
        # These SDK bundles are classic self-contained IIFEs; keep exported
        # globals on the real Window through the facade's set trap.
        text=';(function(window,document,self,location,Function){\n'+text+'\n}).call(window,...((w)=>[w,w.document,w,w.location,w.Function])((window.__UP_CONFIG__&&new URL(window.__UP_CONFIG__.url).hostname.endsWith(".gdn.poki.com"))?window.__SITEPORT_PAGE_WINDOW__:window));'
    # Preserve the previously tested MineFun compatibility adjustment.
    if U.urlsplit(base).hostname == 'minefun.io':
        text = text.replace('s_t=Kz===`minefun.io`||Kz.endsWith(`.minefun.io`)', 's_t=!0')
    return text


class Rewriter(HTMLParser):
    URL_ATTR = {'src', 'href', 'action', 'poster', 'data-src', 'data-href', 'formaction', 'background', 'cite'}

    def __init__(self, base, sid=""):
        super().__init__(convert_charrefs=False)
        self.base = base
        self.sid = sid
        self.out = []
        self.mode = None
        self.json_script = False
        self.module_script = False

    def tag(self, tag, attrs, end=False):
        a = dict(attrs)
        if tag == 'meta' and (a.get('http-equiv') or '').lower() in ('content-security-policy', 'content-security-policy-report-only', 'x-frame-options'):
            return
        if tag == 'base':
            if a.get('href'):
                self.base = U.urljoin(self.base, a['href'])
            return
        cleaned = []
        for k, v in attrs:
            if tag == 'iframe' and k in ('sandbox', 'csp', 'credentialless', 'allow', 'allowfullscreen'):
                continue
            if k in ('integrity', 'crossorigin', 'nonce', 'ping'):
                continue
            if v is not None:
                if k == 'target' and v in ('_top', '_parent'):
                    v = '_self'
                elif k in self.URL_ATTR:
                    v = proxify(v, self.base, self.sid)
                elif k in ('srcset', 'imagesrcset') and not v.startswith('data:'):
                    v = srcset_rewrite(v,lambda u:proxify(u,self.base,self.sid))
                elif k == 'style':
                    v = css_rewrite(v, self.base, self.sid)
                elif tag == 'meta' and k == 'content' and (a.get('http-equiv') or '').lower() == 'refresh':
                    v = re.sub(r'(?i)(url\s*=\s*)(.*)', lambda m: m[1] + proxify(m[2].strip('\'"'), self.base, self.sid), v)
            cleaned.append(k if v is None else k + '="' + html.escape(v, quote=True) + '"')
        if tag == 'iframe':
            cleaned.extend(['allow="' + html.escape("fullscreen *; autoplay *; gamepad *; clipboard-write 'self'", quote=True) + '"', 'allowfullscreen'])
        self.out.append('<' + tag + (' ' + ' '.join(cleaned) if cleaned else '') + (' />' if end else '>'))
        if tag in ('script', 'style'):
            self.mode = tag
            self.module_script = tag == 'script' and a.get('type','').strip().lower()=='module'
            self.json_script = tag == 'script' and any(t in (a.get('type') or '') for t in ('json', 'importmap'))

    def handle_starttag(self, tag, attrs): self.tag(tag, attrs)
    def handle_startendtag(self, tag, attrs): self.tag(tag, attrs, True)
    def handle_endtag(self, tag):
        self.out.append('</' + tag + '>')
        if self.mode == tag: self.mode = None
    def handle_data(self, text):
        if self.mode == 'style': text = css_rewrite(text, self.base, self.sid)
        elif self.mode == 'script' and not self.json_script: text = js_rewrite(text, self.base, self.sid, module_mode=self.module_script)
        self.out.append(text)
    def handle_entityref(self, name): self.out.append('&' + name + ';')
    def handle_charref(self, name): self.out.append('&#' + name + ';')
    def handle_comment(self, text): self.out.append('<!--' + text + '-->')
    def handle_decl(self, text): self.out.append('<!' + text + '>')


def croxy_proxify(value, base, sid=''):
    if value and decode_transport(value)!=value:return value
    """Transport-map an already proxied resource without unwrapping Google links."""
    if not value or value.startswith(('#','data:','blob:','javascript:','mailto:','tel:','/s/')):return value
    if value.startswith(('/p/','/__up/')):return scoped(value,sid)
    try:
        gateway=U.urlsplit(base)
        fields=U.parse_qs(gateway.query)
        token=(fields.get('__cpo') or [''])[0]
        address=U.urljoin(base,html.unescape(value))
        if token and token!='1':
            original=base64.b64decode(token+'='*((-len(token))%4),validate=True).decode('ascii')
            op=U.urlsplit(safe_url(original))
            origin=U.urlunsplit((op.scheme,op.netloc,'','',''))
            resource=U.urlsplit(address)
            same_gateway=resource.scheme==gateway.scheme and resource.netloc==gateway.netloc
            control=same_gateway and re.match(r'^/__(?:cpa\.|cpi\.|cp2\.)',resource.path)
            encoded=same_gateway and '__cpo' in U.parse_qs(resource.query)
            if not control and not encoded and resource.scheme in ('http','https'):
                if same_gateway:resource=U.urlsplit(origin+resource.path+('?' + resource.query if resource.query else '')+('#'+resource.fragment if resource.fragment else ''))
                resource_origin=U.urlunsplit((resource.scheme,resource.netloc,'','',''))
                resource_token=base64.b64encode(resource_origin.encode('ascii')).decode('ascii').rstrip('=')
                query=resource.query+('&' if resource.query else '')+U.urlencode({'__cpo':resource_token})
                address=U.urlunsplit((gateway.scheme,gateway.netloc,resource.path,query,resource.fragment))
        p=U.urlsplit(safe_url(address))
        return scoped('/p/'+p.scheme+'/'+p.netloc+(p.path or '/')+('?' + p.query if p.query else '')+('#'+p.fragment if p.fragment else ''),sid)
    except (ValueError,UnicodeError):return value


class CroxyRewriter(HTMLParser):
    """Keep inline programs and tag spelling; change only transport URL values.

    This deliberately does not call the generic site's JavaScript rewriter,
    Google redirect unwrapper, iframe relaxer, or base-tag remover.
    """
    ATTR=re.compile(r'''(?P<name>[^\s/=>]+)(?P<equals>\s*=\s*)(?P<value>"[^"]*"|'[^']*'|[^\s>]+)''')
    def __init__(self,base,sid=''):
        super().__init__(convert_charrefs=False)
        self.base=base;self.gateway_base=base;self.sid=sid;self.out=[];self.mode=None;self.first_script=None
    def map_url(self,value,*_):
        if not value or value.startswith(('#','data:','blob:','javascript:','mailto:','tel:','/s/','/p/','/__up/')):return croxy_proxify(value,self.gateway_base,self.sid)
        return croxy_proxify(U.urljoin(self.base,html.unescape(value)),self.gateway_base,self.sid)
    def handle_starttag(self,tag,attrs):self.tag(tag,attrs)
    def handle_startendtag(self,tag,attrs):self.tag(tag,attrs)
    def tag(self,tag,attrs):
        a=dict(attrs)
        if tag=='meta' and (a.get('http-equiv') or '').lower() in ('content-security-policy','content-security-policy-report-only','x-frame-options'):return
        raw=self.get_starttag_text()
        def replace(m):
            key=m['name'].lower();quoted=m['value'];value=html.unescape(quoted[1:-1] if quoted[:1] in ('"',"'") else quoted)
            if key=='integrity' and tag=='link' and 'stylesheet' in (a.get('rel') or '').lower().split():return ''
            if key in Rewriter.URL_ATTR:
                mapped=self.map_url(value)
            elif key in ('srcset','imagesrcset') and not value.startswith('data:'):
                mapped=srcset_rewrite(value,self.map_url)
            elif key=='style':mapped=css_rewrite(value,self.base,self.sid,mapper=self.map_url)
            elif tag=='meta' and key=='content' and (a.get('http-equiv') or '').lower()=='refresh':
                mapped=re.sub(r'(?i)(url\s*=\s*)(.*)',lambda x:x[1]+self.map_url(x[2].strip('\'"')),value)
            else:return m[0]
            if mapped==value:return m[0]
            return m['name']+m['equals']+'"'+html.escape(mapped,quote=True)+'"'
        if tag=='script' and self.first_script is None:self.first_script=sum(map(len,self.out))
        self.out.append(self.ATTR.sub(replace,raw))
        if tag in ('script','style'):self.mode=tag
        if tag=='base' and a.get('href'):self.base=U.urljoin(self.base,a['href'])
    def handle_endtag(self,tag):
        self.out.append('</'+tag+'>')
        if self.mode==tag:self.mode=None
    def handle_data(self,text):
        self.out.append(css_rewrite(text,self.base,self.sid,mapper=self.map_url) if self.mode=='style' else text)
    def handle_entityref(self,name):self.out.append('&'+name+';')
    def handle_charref(self,name):self.out.append('&#'+name+';')
    def handle_comment(self,text):self.out.append('<!--'+text+'-->')
    def handle_decl(self,text):self.out.append('<!'+text+'>')
    def handle_pi(self,text):self.out.append('<?'+text+'>')


def html_has_markup(data):
    # A text/html response can be an exact-match API sentinel such as "OK".
    # Do not inject scripts into plaintext merely because of the MIME type.
    return bool(re.search(rb'<(?:!doctype\b|/?[A-Za-z][A-Za-z0-9:_-]*(?:\s|/?>))',data[:65536],re.I))


def rewrite(data, ct, base, sid="", economy=True, browser_cookies=None, croxy_bridge=False, module_mode=False):
    kind=ct.lower()
    if 'html' in kind and not html_has_markup(data):return data
    if croxy_bridge and 'html' not in kind and 'css' not in kind:return data
    charset = re.search(r'charset\s*=\s*[\'"]?([^;\s\'"]+)', ct, re.I)
    try:
        text = data.decode(charset[1] if charset else 'utf-8', errors='replace')
    except LookupError:
        text = data.decode('utf-8', errors='replace')
    if 'html' in kind:
        p = (CroxyRewriter if croxy_bridge else Rewriter)(base, sid)
        p.feed(text)
        text = ''.join(p.out)
        config_data={'url':base,'session':sid,'economy':economy}
        if croxy_bridge:config_data.update(croxyBridge=True,croxyTransport='minimal-v1')
        if browser_cookies is not None:config_data.update(cookieBridge=True,browserCookies=browser_cookies)
        config = json.dumps(config_data, ensure_ascii=True).replace('<', '\\u003c')
        injection = '<script>window.__UP_CONFIG__=' + config + ';</script><script src="' + scoped('/__up/runtime.js', sid) + '"></script><script src="' + scoped('/__up/diagnostics.js', sid) + '"></script>'
        if browser_cookies is not None:
            bridge='<script src="'+scoped('/__up/chatgpt-cookies.js',sid)+'"></script>'
            injection=injection.replace('<script src="'+scoped('/__up/runtime.js',sid)+'">',bridge+'<script src="'+scoped('/__up/runtime.js',sid)+'">',1)
        head=re.search(r'<head\b[^>]*>',text,re.I)
        if croxy_bridge and p.first_script is not None and (not head or p.first_script<head.end()):
            # Croxy can prepend bootstraps before the original <head>.
            # Capture native browser transport BEFORE any of those scripts run.
            pos=p.first_script;text=text[:pos]+injection+text[pos:]
        elif head:
            text = text[:head.end()]+injection+text[head.end():]
        else:
            m = re.match(r'\s*<!doctype[^>]*>', text, re.I)
            pos = m.end() if m else 0
            text = text[:pos] + injection + text[pos:]
    elif 'css' in kind:
        text = css_rewrite(text, base, sid, mapper=croxy_proxify if croxy_bridge else None)
    else:
        text = js_rewrite(text, base, sid, module_mode=module_mode)
    return text.encode('utf-8')


class Server(ThreadingHTTPServer):
    request_queue_size = 256
    daemon_threads = True


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    server_version = 'SitePort/0.1'

    def log_message(self, fmt, *args):
        # Do not put query strings, cookies or authorization values in stdout.
        pass

    def reply(self, status, data=b'', ct='text/plain; charset=utf-8', headers=(), cache='no-store'):
        extra = list(headers)
        etag = None
        digest = None
        if status == 200 and cache != 'no-store':
            digest = hashlib.sha256(data).hexdigest()
            etag = 'W/"sp2-' + digest[:24] + '"'
            if etag in [part.strip() for part in self.headers.get('If-None-Match', '').split(',')]:
                status, data = 304, b''
        compressible = ct.lower().startswith(('text/', 'application/javascript', 'application/json', 'application/xml', 'image/svg+xml', 'application/wasm'))
        if status not in (204, 304) and len(data) >= 1024 and compressible and accepts_gzip(self.headers.get('Accept-Encoding')) and not self.headers.get('Range') and status != 206:
            # Reuse only deterministic encodings of already cache-eligible bytes.
            # Content digest isolates session-rewritten JS; never cache no-store
            # (auth/API/HTML) bodies or responses that set cookies.
            factory = lambda: gzip.compress(data, compresslevel=5, mtime=0)
            zipped = ENCODING_CACHE.get((digest,5),factory) if digest is not None and not any(k.lower()=='set-cookie' for k,_ in extra) else factory()
            if len(zipped) < len(data):
                data = zipped
                extra.append(('Content-Encoding', 'gzip'))
        if compressible:
            extra.append(('Vary', 'Accept-Encoding'))
        if etag: extra.append(('ETag', etag))
        if getattr(self, '_meter_response', False):
            if self.command != 'HEAD' and 200 <= status < 300 and ct.lower().startswith(('text/html', 'application/xhtml+xml')) and getattr(self, '_is_page_navigation', False):
                LIMITER.page(self.rate_key)
            LIMITER.reserve(self.rate_key, len(data) if self.command != 'HEAD' else 0)
        self.last_status = status
        self.send_response(status)
        self.send_header('Content-Type', ct)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', cache)
        self.send_header('Connection', 'close')
        self.send_header('X-SitePort-Server-ID', SERVER_ID)
        for k, v in extra: self.send_header(k, v)
        self.end_headers()
        sent = 0
        if self.command != 'HEAD':
            self.wfile.write(data)
            sent = len(data)
            if getattr(self, '_meter_response', False):
                self.account('http', client_tx=sent)
        self.close_connection = True
        return sent

    def suppress(self, target, reason):
        self.account('http', suppressed=1)
        audio = reason == 'background-music'
        sent = self.reply(200 if audio else 204, SILENCE if audio else b'', 'audio/wav' if audio else 'text/plain')
        event(self.sid, {'kind': 'economy-skip', 'url': clean_url(target), 'status': 200 if audio else 204,
                         'bytes': sent, 'message': reason + ' omitted; economy mode ON'})

    def account(self, protocol, **deltas):
        # Capture the request/WS connection's meter, not the session creator's IP.
        account(self.sid, protocol, _client_stats=self.client_meter,
                _site_stats=getattr(self,'site_meter',None), _site_origin=getattr(self,'meter_site_origin',None),
                _meter_group=self.meter_group, **deltas)

    def session(self):
        self.original_path = self.path
        self.websocket_source_origin=None
        if self.headers.get('Upgrade','').lower()=='websocket':
            self.path,self.websocket_source_origin=websocket_source(self.path)
        self.path = decode_transport(self.path)
        match = re.match(r'^/s/([A-Za-z0-9_-]{20,80})(/.*|$)', self.path)
        explicit = match[1] if match else self.headers.get('X-Up-Session')
        if match:
            self.path = match[2] or '/'
        cookie = SimpleCookie()
        try: cookie.load(self.headers.get('Cookie', ''))
        except Exception: pass
        sid = explicit or (cookie['__up_session'].value if '__up_session' in cookie else None)
        # Also correlate root-relative resources if the browser supplies a scoped Referer.
        if not sid:
            refpath=U.urlsplit(self.headers.get('Referer',''));refmatch = re.search(r'/s/([A-Za-z0-9_-]{20,80})/', decode_transport(refpath.path+('?' + refpath.query if refpath.query else '')))
            if refmatch: sid = refmatch[1]
        with LOCK:
            if explicit and sid not in SESSIONS:
                raise SessionExpired('Session expired after a restart. Reload the proxy home page.')
            if sid not in SESSIONS:
                sid = secrets.token_urlsafe(24)
                SESSIONS[sid] = {'jar': http.cookiejar.CookieJar(), 'lock': threading.RLock(),
                                 'events': deque(maxlen=2500), 'last': None, 'stats': new_stats(),
                                 'client_stats': client_stats_for(self.rate_key), 'economy': True}
            SESSIONS.move_to_end(sid)
            while len(SESSIONS) > 128:
                candidate = next((k for k, state in SESSIONS.items() if not state['stats']['ws']['active'] and k != sid), None)
                if candidate is None: break
                del SESSIONS[candidate]
            self.sid, self.state = sid, SESSIONS[sid]
            self.client_meter = client_stats_for(self.rate_key)
            self.meter_group = meter_fingerprint(self.rate_key)

    def target(self):
        target = unproxy(self.path)
        if target: return target
        # Root-relative requests generated by scripts can retain a proxied Referer.
        ref = self.headers.get('Referer', '')
        try: base = unproxy(U.urlsplit(ref).path + ('?' + U.urlsplit(ref).query if U.urlsplit(ref).query else ''))
        except ValueError: base = None
        if not base: raise ValueError('Use the URL bar on the home page')
        return safe_url(U.urljoin(base, self.path))

    def home(self, initial=''):
        text=(ROOT / 'index.html').read_text(encoding='utf-8')
        if initial:
            text=text.replace('<html lang="ja">', '<html lang="ja" class="direct-view">', 1)
        text=text.replace('__SITEPORT_SESSION_JSON__',json.dumps(self.sid)).replace('__SITEPORT_INITIAL_URL_JSON__',json.dumps(initial,ensure_ascii=True).replace('<','\\u003c'))
        self.reply(200,text.encode('utf-8'),'text/html; charset=utf-8',[('Set-Cookie','__up_session='+self.sid+'; Path=/; HttpOnly; SameSite=Lax')])

    def handle_request(self):
        self.rate_key=client_ip(self.client_address[0],self.headers.get('X-Forwarded-For',''),TRUST_PROXY)
        self.session()
        path = U.urlsplit(self.path).path
        if path == '/':
            self.home()
            return
        initial=decode_link(self.path)
        if initial:
            self.home(initial)
            return
        if path == '/siteport-cache-sw.js':
            self.reply(200, (ROOT / 'cache-sw.js').read_bytes(), 'text/javascript; charset=utf-8', [('Service-Worker-Allowed', '/')])
            return
        if path in ('/__up/runtime.js', '/__up/diagnostics.js', '/__up/app.js', '/__up/chatgpt-cookies.js'):
            self.reply(200, (ROOT / path.rsplit('/', 1)[-1]).read_bytes(), 'text/javascript; charset=utf-8')
            return
        if path.startswith('/__up/navigate/'):
            encoded=path[len('/__up/navigate/'):]
            target=decode_link('/'+encoded)
            if not target:raise ValueError('Invalid navigation URL')
            if self.command=='GET' and U.urlsplit(self.path).query:
                p=U.urlsplit(target);target=U.urlunsplit((p.scheme,p.netloc,p.path,U.urlsplit(self.path).query,p.fragment))
            LIMITER.page(self.rate_key)
            with self.state['lock']:
                now=time.monotonic()
                tickets=[(u,t) for u,t in self.state.get('navigation_tickets',[]) if t>now]
                self.state['navigation_tickets']=(tickets+[(target,now+30)])[-32:]
            self.reply(307 if self.command not in ('GET','HEAD') else 302,b'',headers=[('Location',proxify(target,target,self.sid))])
            return
        if path == '/__up/page-open' and self.command == 'POST':
            LIMITER.page(self.rate_key)
            self.reply(204)
            return
        if path == '/__up/events' and self.command == 'POST':
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length <= 262144: raise ValueError('Invalid log size')
            batch = json.loads(self.rfile.read(length))
            if not isinstance(batch, list) or len(batch) > 100: raise ValueError('Invalid log batch')
            allowed = {'time', 'session', 'kind', 'url', 'status', 'ms', 'bytes', 'type', 'method', 'message', 'line', 'column', 'stack', 'tag', 'client_event_id'}
            for e in batch:
                if isinstance(e, dict):
                    e = {k: (v[:2500] if isinstance(v, str) else v) for k, v in e.items() if k in allowed and isinstance(v, (str, int, float, bool, type(None)))}
                    if 'url' in e: e['url'] = clean_url(e['url'])
                    event(self.sid, e)
            self.reply(204)
            return
        if path == '/__up/settings' and self.command == 'POST':
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length <= 1024: raise ValueError('Invalid settings body')
            settings = json.loads(self.rfile.read(length))
            if not isinstance(settings, dict) or not isinstance(settings.get('economy'), bool): raise ValueError('economy must be a boolean')
            self.state['economy'] = settings['economy']
            self.reply(200, json.dumps({'economy': self.state['economy']}).encode(), 'application/json')
            return
        if path == '/__up/state':
            query=U.parse_qs(U.urlsplit(self.path).query)
            since = max(0, int(query.get('since', ['0'])[0]))
            selected_site=site_origin(b64decode_url(query['site64'][0]) if query.get('site64') else query.get('site',[''])[0])
            selected_stats=site_stats_for(self.rate_key,selected_site)
            with LOCK:
                entries = [e for e in self.state['events'] if e['id'] > since][:300]
                cursor = entries[-1]['id'] if entries else since
                payload = {'limits': LIMITER.snapshot(self.rate_key), 'settings': {'economy': self.state.get('economy', True)}, 'server_id': SERVER_ID, 'cursor': cursor, 'events': entries,
                           'stats': stats_snapshot(self.state['stats']), 'client_stats': stats_snapshot(client_stats_for(self.rate_key)),
                           'stats_scope': 'client-ip-since-server-start',
                           'meter_info': meter_identity(self.client_address[0],self.headers.get('X-Forwarded-For',''),self.rate_key),
                           'session_meter_groups': {k:dict(v) for k,v in self.state.get('meter_paths',{}).items()},
                           'site_meter': {'origin':selected_site,'scope':'destination-origin',
                                          'stats':stats_snapshot(selected_stats) if selected_stats is not None else None},
                           'session_site_meter': {'origin':selected_site,'scope':'session-destination-origin',
                               'stats':stats_snapshot(self.state['site_stats'][selected_site]) if selected_site in self.state.get('site_stats',{}) else None},
                           'server_stats': stats_snapshot(SERVER_STATS)}
            self.reply(200, json.dumps(payload, ensure_ascii=False).encode(), 'application/json; charset=utf-8')
            return
        if path == '/__up/logs':
            with LOCK: data = list(self.state['events'])
            self.reply(200, json.dumps(data, ensure_ascii=False).encode(), 'application/json; charset=utf-8')
            return
        if path.startswith('/__up/'):
            self.reply(404, b'Not found')
            return
        self._meter_response = True
        target = unwrap_google_link(self.target())
        self.meter_site_origin = site_origin(target)
        self.site_meter = site_stats_for(self.rate_key,self.meter_site_origin)
        dest=self.headers.get('Sec-Fetch-Dest','')
        refpath=U.urlsplit(self.headers.get('Referer','')).path
        try: ref_is_page=bool(unproxy(refpath))
        except ValueError: ref_is_page=False
        # Iframes are never inferred as user opens: ad frames can suppress their
        # Referer and inherit Sec-Fetch-User from the first click. Management and
        # main-frame user links explicitly record their navigation instead.
        prepaid=False
        if dest in ('document','iframe'):
            with self.state['lock']:
                now=time.monotonic();tickets=[(u,t) for u,t in self.state.get('navigation_tickets',[]) if t>now]
                for i,(url,_) in enumerate(tickets):
                    if url.split('#',1)[0]==target.split('#',1)[0]:
                        tickets.pop(i);prepaid=True;break
                self.state['navigation_tickets']=tickets
        self._is_page_navigation=not prepaid and ((dest=='document' and self.headers.get('Sec-Fetch-User')=='?1') or (not dest and not self.headers.get('Sec-Fetch-Mode')))
        LIMITER.check(self.rate_key)
        if self._is_page_navigation and dest in ('document','iframe'):
            LIMITER.check_page(self.rate_key)
        if U.urlsplit(target).netloc.lower() == self.headers.get('Host', '').lower():
            raise ValueError('Proxy loops are blocked')
        if self.headers.get('Upgrade', '').lower() == 'websocket':
            self._meter_response = False
            self.websocket(target)
            return
        self.proxy(target)

    def browser_cookies(self,target):
        doc=cookie_bridge.document_url(target,self.headers.get('X-Up-Document',''))
        with self.state['lock']:
            return cookie_bridge.readable(self.state['jar'],doc)

    def upstream_headers(self, target):
        headers = {}
        connection_fields = {part.strip().lower() for value in self.headers.get_all('Connection', []) for part in value.split(',')}
        for k, v in self.headers.items():
            lk = k.lower()
            if lk in HOP | INGRESS_HEADERS | connection_fields | {'cookie', 'authorization', 'content-length', 'accept-encoding', 'if-none-match', 'if-modified-since', 'origin', 'referer'} or lk.startswith(INGRESS_PREFIXES + ('x-up-', 'x-siteport-', 'sec-fetch-')):
                continue
            # Header field names are case-insensitive. HTTP/2-facing gateways often
            # deliver lowercase names. Normalize before defaults/cache Vary lookup:
            # otherwise user-agent + User-Agent could both be sent upstream.
            headers[k.title()] = v
        headers['Accept-Encoding'] = 'identity' if self.headers.get('Range') else 'gzip, deflate'
        headers.setdefault('User-Agent', 'Mozilla/5.0')
        # Destination describes WHAT is being loaded and survives URL transport.
        # It is not Sec-Fetch-Site: that field describes the proxy's collapsed
        # browser origin and must not be blindly forwarded as "same-origin".
        # Embed hosts can rely on Dest when an ingress removes Referer.
        dest=self.headers.get('Sec-Fetch-Dest','').lower()
        if dest in {'audio','audioworklet','document','embed','empty','fencedframe',
                    'font','frame','iframe','image','json','manifest','object',
                    'paintworklet','report','script','serviceworker','sharedworker',
                    'style','track','video','webidentity','worker','xslt'}:
            headers['Sec-Fetch-Dest']=dest
        if self.headers.get('X-Up-Authorization'):
            headers['Authorization'] = self.headers['X-Up-Authorization']
        if self.headers.get('Origin'):
            ref = getattr(self,'websocket_source_origin',None) or self.headers.get('X-Up-Origin')
            try:
                ref = safe_url(ref) if ref else None
            except ValueError:
                ref = None
            if not ref:
                # Forms/EventSource do not go through the fetch/XHR origin bridge.
                # Their actual source can differ from the request target.
                try:
                    ref = unproxy(U.urlsplit(self.headers.get('Referer', '')).path)
                except ValueError:
                    ref = None
            if self.headers.get('Origin') == 'null':
                headers['Origin'] = 'null'
            else:
                p = U.urlsplit(ref or target)
                headers['Origin'] = p.scheme + '://' + p.netloc
        try:
            ref = U.urlsplit(self.headers.get('Referer', ''))
            original = unproxy(ref.path)
            if original: headers['Referer'] = original
        except ValueError: pass
        if 'Referer' not in headers:
            source=poki_source_referrer(target)
            if source:headers['Referer']=source
        req = urllib.request.Request(target)
        with self.state['lock']:
            if self.headers.get('X-Up-Cookie-Bridge')=='1':
                doc=cookie_bridge.document_url(target,self.headers.get('X-Up-Document',''))
                cookie_bridge.apply(self.state['jar'],doc,self.headers.get('X-Up-Browser-Cookies',''))
            self.state['jar'].add_cookie_header(req)
        if req.has_header('Cookie'): headers['Cookie'] = req.get_header('Cookie')
        return headers, req

    def proxy(self, target):
        global CACHE_BYTES
        start = time.monotonic()
        self.account('http', requests=1)
        event(self.sid, {'kind': 'proxy-request', 'method': self.command, 'url': clean_url(target), 'status': 'pending'})
        reason = optional_minefun_media(target) if self.command in ('GET', 'HEAD') and self.state.get('economy', True) else None
        if reason:
            self.suppress(target, reason)
            return
        p = U.urlsplit(target)
        with self.state['lock']:
            if p.scheme=='https' and p.hostname in ('www.croxyproxy.com','croxyproxy.com'):
                self.state['croxy_seen']=True
            if self.state.get('croxy_seen') and p.scheme=='https' and p.path=='/__cp2.php':
                origins=self.state.setdefault('croxy_origins',set())
                if len(origins)<32:origins.add(site_origin(target))
            croxy_bridge=(p.scheme=='https' and p.hostname in ('www.croxyproxy.com','croxyproxy.com')) or site_origin(target) in self.state.get('croxy_origins',set())
        headers, cookie_req = self.upstream_headers(target)
        cacheable = self.command == 'GET' and self.headers.get('X-Up-Cookie-Bridge')!='1' and bool(ASSET_RE.search(p.path)) and not any(k.lower() in ('authorization', 'cookie', 'range') for k in headers)
        if cacheable:
            cache_key = (target, headers.get('Accept', ''), headers.get('Accept-Language', ''))
            with LOCK:
                item = CACHE.get(cache_key)
                if item and item[0] < time.time():
                    CACHE_BYTES -= len(CACHE.pop(cache_key)[3])
                    item = None
                if item: CACHE.move_to_end(cache_key)
            if item:
                _, ct, extra, data = item
                sent = self.reply(200, data, ct, extra, cache='private, max-age=600' + (', immutable' if re.search(r'-[A-Za-z0-9_-]{8}\.[A-Za-z0-9]+$', p.path) else ''))
                event(self.sid, {'kind': 'cache-hit', 'url': clean_url(target), 'status': self.last_status, 'bytes': sent})
                return
        length = int(self.headers.get('Content-Length', '0'))
        if length < 0 or length > MAX_BODY: raise ValueError('Request body exceeds 8 MB')
        if self.headers.get('Transfer-Encoding'): raise ValueError('Chunked uploads are not supported')
        body = self.rfile.read(length) if length else None
        self.account('http', client_rx=len(body or b''))
        trace_id = secrets.token_hex(8) if http_trace.enabled(self.command, target) else None
        if trace_id:
            event(self.sid, {'kind': 'http-trace-request', 'url': clean_url(target), 'trace_id': trace_id,
                             'message': '入口通信の受信/送信ヘッダー（秘密値は伏せ字、本文なし）',
                             'meter_info': meter_identity(self.client_address[0],self.headers.get('X-Forwarded-For',''),self.rate_key),
                             **http_trace.request(self.command, target, self.headers.items(), headers, body)})
        pool_key=(self.sid,p.scheme,p.netloc)
        pool_eligible=self.command in ('GET','HEAD') and not body
        c,reused=UPSTREAM_POOL.acquire(pool_key,lambda:connection(target)) if pool_eligible else (connection(target),False)
        reusable=False
        timings={'prepare':round((time.monotonic()-start)*1000)}
        try:
            LIMITER.reserve(self.rate_key, len(body or b''))
            phase=time.monotonic()
            try:
                c.request(self.command, U.urlunsplit(('', '', p.path or '/', p.query, '')), body, headers)
                self.account('http', upstream_tx=len(body or b''))
                r = c.getresponse()
            except (OSError,http.client.HTTPException):
                # Idle keep-alive sockets can have closed remotely. Retry ONLY bodyless
                # idempotent reads, never login/matchmaking POSTs.
                if not reused or self.command not in ('GET','HEAD') or body:raise
                c.close();c=connection(target);reused=False
                c.request(self.command,U.urlunsplit(('', '', p.path or '/', p.query, '')),None,headers)
                r=c.getresponse()
            timings['upstream_headers']=round((time.monotonic()-phase)*1000)
            # CookieJar applies upstream domain/path/expiry rules, per browsing session.
            with self.state['lock']:
                self.state['jar'].extract_cookies(r, cookie_req)
            ct = r.getheader('Content-Type', 'application/octet-stream')
            if google_host(p.hostname) and p.path.startswith('/sorry'):
                event(self.sid,{'kind':'google-challenge','url':clean_url(target),'status':r.status,'message':'Google側の確認画面です。ネットワーク/IPの判定であり、iframe制限の解除だけでは解決しません。確認を自動回避する機能はありません。'})
            if ct.lower().startswith('text/event-stream'):
                stream_encoding=r.getheader('Content-Encoding','').lower()
                if stream_encoding not in ('','identity','gzip','deflate'):raise ValueError('Unsupported stream compression')
                self.send_response(r.status)
                self.send_header('Content-Type', ct)
                if stream_encoding not in ('','identity'):self.send_header('Content-Encoding',stream_encoding)
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Connection', 'close')
                if cookie_bridge.enabled(target) and self.headers.get('X-Up-Cookie-Bridge')=='1':
                    self.send_header('X-SitePort-Browser-Cookies',cookie_bridge.encode(self.browser_cookies(target)))
                self.end_headers()
                self.close_connection = True
                event(self.sid, {'kind': 'sse-open', 'url': clean_url(target), 'status': r.status})
                until = time.monotonic() + 600
                while time.monotonic() < until:
                    chunk = r.read1(8192)
                    if not chunk: break
                    self.account('http', upstream_rx=len(chunk))
                    try: LIMITER.reserve(self.rate_key,len(chunk))
                    except RateLimited: break
                    self.wfile.write(chunk)
                    self.account('http', client_tx=len(chunk))
                    self.wfile.flush()
                return
            content_length = r.getheader('Content-Length')
            reason = optional_minefun_media(target, int(content_length) if content_length else None) if self.command in ('GET', 'HEAD') and self.state.get('economy', True) else None
            if reason:
                self.suppress(target, reason)
                return
            if content_length and int(content_length) > MAX_RESPONSE and self.command != 'HEAD':
                raise ValueError('Response exceeds this trial’s 64 MB per-request limit')
            phase=time.monotonic()
            data = r.read(MAX_RESPONSE + 1)
            reusable=not getattr(r,'will_close',True) and len(data)<=MAX_RESPONSE and getattr(r,'isclosed',lambda:True)()
            timings['read']=round((time.monotonic()-phase)*1000)
            self.account('http', upstream_rx=len(data))
            if len(data) > MAX_RESPONSE: raise ValueError('Response exceeds 64 MB')
            encoding = r.getheader('Content-Encoding', '').lower()
            if encoding in ('gzip', 'deflate'):
                decoder = zlib.decompressobj(16 + zlib.MAX_WBITS if encoding == 'gzip' else zlib.MAX_WBITS)
                data = decoder.decompress(data, MAX_RESPONSE + 1)
            elif encoding not in ('', 'identity'): raise ValueError('Unsupported upstream compression: ' + encoding)
            if len(data) > MAX_RESPONSE: raise ValueError('Decoded response exceeds 64 MB')
            if trace_id:
                event(self.sid, {'kind': 'http-trace-response', 'url': clean_url(target), 'trace_id': trace_id,
                                 'message': '配信元の応答（書換前）。本文抜粋は入口エラーHTMLの表示テキストのみ。',
                                 **http_trace.response(r, data, ct, c)})
            if access_diagnostics.enabled(target):
                denial = access_diagnostics.classify(r.status, r.getheaders(), data, headers)
                if denial:
                    event(self.sid, {'kind': 'upstream-denial', 'url': clean_url(target),
                                     'status': r.status, **denial})
            phase=time.monotonic()
            croxy_script=croxy_bridge and ct.lower().startswith(TEXT) and 'html' not in ct.lower() and 'css' not in ct.lower()
            transformed = ct.lower().startswith(TEXT) and not croxy_script and not ('html' in ct.lower() and not html_has_markup(data))
            if transformed and self.command != 'HEAD':
                data = rewrite(data, ct, target, self.sid, self.state.get('economy', True), self.browser_cookies(target) if cookie_bridge.enabled(target) and 'html' in ct.lower() else None, croxy_bridge=croxy_bridge,module_mode=self.headers.get('Sec-Fetch-Mode')=='cors')
                ct = ct.split(';')[0] + '; charset=utf-8'
            if croxy_script and p.path=='/__cpa.sw.js' and self.command!='HEAD':
                # Keep the proprietary worker program unchanged after our prefix.
                data=("importScripts("+json.dumps(scoped('/__up/runtime.js',self.sid))+");\n").encode()+data
                transformed=True
            timings['rewrite']=round((time.monotonic()-phase)*1000)
            extra = []
            for k, v in r.getheaders():
                if k.lower() in DROP | {'content-type', 'referrer-policy', 'accept-ranges', 'content-md5', 'digest'}: continue
                if k.lower() == 'link':
                    v=re.sub(r'<([^>]+)>',lambda m:'<'+(croxy_proxify if croxy_bridge else proxify)(m[1],target,self.sid)+'>',v)
                if k.lower() == 'refresh':
                    v=re.sub(r'(?i)(url\s*=\s*)(.*)',lambda m:m[1]+(croxy_proxify if croxy_bridge else proxify)(m[2].strip('\'"'),target,self.sid),v)
                if k.lower() == 'location': v = (croxy_proxify if croxy_bridge else proxify)(v, target, self.sid)
                extra.append((k, v))
            extra.append(('Referrer-Policy', 'same-origin'))
            if croxy_bridge and 'html' in ct.lower():
                # Encoded internal paths must never be sent to a virtual gateway
                # by an unhooked about:blank child Location assignment.
                extra.append(('Content-Security-Policy', "frame-src 'self' blob: data:"))
            mirror_cookies=cookie_bridge.enabled(target) and self.headers.get('X-Up-Cookie-Bridge')=='1'
            if mirror_cookies:
                extra.append(('X-SitePort-Browser-Cookies',cookie_bridge.encode(self.browser_cookies(target))))
            cc = r.getheader('Cache-Control', '').lower()
            can_store = public_browser_cache(target, ct, cc, bool(r.getheader('Set-Cookie'))) != 'no-store' and bool(re.search(r'max-age\s*=\s*(?:[6-9]\d{2}|[1-9]\d{3,})', cc)) and not transformed and not croxy_script and cacheable and r.status == 200 and not r.getheader('Set-Cookie') and not any(x in cc for x in ('no-store', 'private', 'no-cache')) and all(x.strip().lower() in ('', 'accept', 'accept-language', 'accept-encoding') for x in r.getheader('Vary', '').split(',')) and len(data) < 4 * 1024 * 1024
            if can_store:
                with LOCK:
                    old = CACHE.pop(cache_key, None)
                    if old: CACHE_BYTES -= len(old[3])
                    CACHE[cache_key] = (time.time() + 600, ct, extra, data)
                    CACHE_BYTES += len(data)
                    while CACHE_BYTES > CACHE_LIMIT:
                        _, old = CACHE.popitem(last=False)
                        CACHE_BYTES -= len(old[3])
            if self.headers.get('Sec-Fetch-Dest') in ('document', 'iframe'):
                self.state['last'] = target
            browser_cache = public_browser_cache(target, ct, cc, bool(r.getheader('Set-Cookie')), any(k.lower() in ('authorization', 'cookie') for k in headers)) if r.status == 200 else 'no-store'
            if mirror_cookies or croxy_script:browser_cache='no-store'
            phase=time.monotonic()
            sent = self.reply(r.status, data, ct, extra, cache=browser_cache)
            timings['encode_send']=round((time.monotonic()-phase)*1000)
            event(self.sid, {'kind': 'proxy-http', 'method': self.command, 'url': clean_url(target), 'status': self.last_status, 'type': ct, 'ms': round((time.monotonic()-start)*1000), 'bytes': sent, 'decoded_bytes': len(data), 'timings_ms': timings, 'upstream_reused': reused, **({'request_profile': access_diagnostics.profile(headers)} if access_diagnostics.enabled(target) else {})})
        finally:
            UPSTREAM_POOL.release(pool_key,c,reusable and pool_eligible)

    def websocket(self, target):
        ws_start=time.monotonic()
        p = U.urlsplit(target)
        port = p.port or (443 if p.scheme == 'https' else 80)
        s = dial(validated_ips(p.hostname, port), port)
        if p.scheme == 'https':
            s = TLS_CONTEXT.wrap_socket(s, server_hostname=p.hostname)
        headers, _ = self.upstream_headers(target)
        for k in list(headers):
            if k.lower().startswith('sec-websocket-'): del headers[k]
        headers.update({'Host': p.netloc, 'Connection': 'Upgrade', 'Upgrade': 'websocket'})
        for k, v in self.headers.items():
            if k.lower().startswith('sec-websocket-'): headers[k] = v
        request = 'GET ' + U.urlunsplit(('', '', p.path or '/', p.query, '')) + ' HTTP/1.1\r\n'
        request += ''.join(k + ': ' + v + '\r\n' for k, v in headers.items()) + '\r\n'
        active = False
        started = time.monotonic()
        transferred = {'upload': 0, 'download': 0}
        transfer_lock = threading.Lock()
        last_report = [started]

        def traffic(direction, size):
            with transfer_lock:
                transferred[direction] += size
                if time.monotonic() - last_report[0] >= 2:
                    event(self.sid, {'kind': 'ws-traffic', 'url': clean_url(target), 'bytes': transferred['upload'] + transferred['download'],
                                     'message': 'upload=' + str(transferred['upload']) + ' B; download=' + str(transferred['download']) + ' B'})
                    last_report[0] = time.monotonic()

        try:
            s.sendall(request.encode('latin-1'))
            response = b''
            while b'\r\n\r\n' not in response:
                chunk = s.recv(4096)
                if not chunk: raise OSError('Upstream closed during upgrade')
                response += chunk
                if len(response) > 65536: raise ValueError('Oversized upgrade response')
            first = response.split(b'\r\n', 1)[0].decode(errors='replace')
            event(self.sid, {'kind': 'ws-handshake', 'url': clean_url(target), 'status': first, 'ms': round((time.monotonic()-ws_start)*1000), 'message': 'source-origin=' + headers.get('Origin', '(none)')})
            tail = response.partition(b'\r\n\r\n')[2]
            LIMITER.reserve(self.rate_key,len(tail))
            self.wfile.write(response)
            self.wfile.flush()
            if b' 101 ' not in response.split(b'\r\n', 1)[0]: return
            active = True
            self.account('ws', connections=1, active=1)
            tail = response.partition(b'\r\n\r\n')[2]
            if tail:
                self.account('ws', upstream_rx=len(tail), client_tx=len(tail))
                traffic('download', len(tail))
            s.settimeout(None)

            def pump(a, b, incoming, outgoing, direction):
                try:
                    while True:
                        LIMITER.check(self.rate_key)
                        if not (isinstance(a, ssl.SSLSocket) and a.pending()) and not select.select([a], [], [], 1)[0]:continue
                        chunk = a.recv(65536)
                        if not chunk: break
                        self.account('ws', **{incoming: len(chunk)})
                        LIMITER.reserve(self.rate_key,len(chunk))
                        b.sendall(chunk)
                        self.account('ws', **{outgoing: len(chunk)})
                        traffic(direction, len(chunk))
                except (OSError, RateLimited): pass
                try: b.shutdown(socket.SHUT_WR)
                except OSError: pass

            t = threading.Thread(target=pump, args=(self.connection, s, 'client_rx', 'upstream_tx', 'upload'), daemon=True)
            t.start()
            pump(s, self.connection, 'upstream_rx', 'client_tx', 'download')
            try: self.connection.shutdown(socket.SHUT_RDWR)
            except OSError: pass
            t.join(timeout=2)
        finally:
            s.close()
            if active:
                self.account('ws', active=-1)
                event(self.sid, {'kind': 'ws-summary', 'url': clean_url(target), 'bytes': sum(transferred.values()),
                                 'ms': round((time.monotonic() - started) * 1000),
                                 'message': 'upload=' + str(transferred['upload']) + ' B; download=' + str(transferred['download']) + ' B'})
            self.close_connection = True

    def dispatch(self):
        try:
            self.handle_request()
        except RateLimited as e:
            if hasattr(self,'sid'):event(self.sid,{'kind':'rate-limit','status':429,'message':e.reason+'; retry in '+str(e.retry)+' seconds'})
            self._meter_response=False
            message=('ページ表示は直近60秒で5回までです。' if e.reason=='navigation' else 'HTTP＋WSSの送信量が直近60秒の50 MB枠を使い切ったか、応答を枠内に収められません。')
            self.reply(429,(message+' 約'+str(e.retry)+'秒後に再度お試しください。').encode('utf-8'), 'text/plain; charset=utf-8', [('Retry-After',str(e.retry)),('X-SitePort-Limit',e.reason)])
        except SessionExpired as e:
            self.reply(410, str(e).encode())
        except (ValueError, UnicodeError) as e:
            if hasattr(self, 'sid'):
                event(self.sid, {'kind': 'request-error', 'url': clean_url(self.path), 'status': 400, 'message': str(e)[:250]})
            self.reply(400, ('SitePort: ' + str(e)).encode())
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception as e:
            if hasattr(self, 'sid'):
                event(self.sid, {'kind': 'proxy-error', 'url': clean_url(self.path), 'message': type(e).__name__ + ': ' + str(e)[:250]})
            try: self.reply(502, ('SitePort upstream error: ' + type(e).__name__ + ': ' + str(e)[:250]).encode())
            except OSError: pass

    do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = dispatch


if __name__ == '__main__':
    print('SitePort experimental reverse proxy on 0.0.0.0:' + str(PORT), flush=True)
    print('Public HTTP/HTTPS destinations only; no account-safety or universal-compatibility guarantee.', flush=True)
    Server(('0.0.0.0', PORT), Handler).serve_forever()
