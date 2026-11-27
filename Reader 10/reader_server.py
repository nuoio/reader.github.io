#!/usr/bin/env python3
"""Loopback-only bridge for the reader's official translation APIs. No third-party packages."""
import hashlib
import html
import json
import secrets
import socket
import subprocess
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PAGE_NAME = 'nuoio_Reader.html'
ROOT = Path(__file__).resolve().parent
PROVIDERS = ('deepl', 'google', 'baidu')
CONFIG = {name: {} for name in PROVIDERS}
CONFIG_LOCK = threading.Lock()
REQUEST_LIMIT = threading.BoundedSemaphore(4)
TOKEN = secrets.token_urlsafe(32)


class TranslationError(Exception):
    pass


def public_configuration():
    with CONFIG_LOCK:
        return {name: bool(CONFIG[name].get('key') and (name != 'baidu' or CONFIG[name].get('appid'))) for name in PROVIDERS}


def settings_status():
    configured = public_configuration()
    with CONFIG_LOCK:
        tier = CONFIG['deepl'].get('tier', 'auto')
    return {'configured': configured, 'deeplTier': tier}


def configure(data):
    provider = data.get('provider')
    if provider not in PROVIDERS:
        raise TranslationError('请选择支持的官方翻译引擎。')
    for field in ('key', 'appid'):
        value = data.get(field, '')
        if not isinstance(value, str) or len(value) > 4096:
            raise TranslationError('凭证格式不正确。')
    with CONFIG_LOCK:
        candidate = dict(CONFIG[provider])
        if provider == 'deepl':
            tier = data.get('tier', 'auto')
            if tier not in ('auto', 'free', 'pro'):
                raise TranslationError('DeepL 账户类型无效。')
            candidate['tier'] = tier
        if data.get('clear') is True:
            CONFIG[provider] = {}
            return
        if data.get('key', '').strip():
            candidate['key'] = data['key'].strip()
        if provider == 'baidu' and data.get('appid', '').strip():
            candidate['appid'] = data['appid'].strip()
        if not candidate.get('key') or provider == 'baidu' and not candidate.get('appid'):
            raise TranslationError('请填写 API Key；百度还需要 APP ID。')
        CONFIG[provider] = candidate


def upstream_json(url, payload, headers=None, form=False):
    body = urllib.parse.urlencode(payload).encode('utf-8') if form else json.dumps(payload, ensure_ascii=False).encode('utf-8')
    request_headers = {'Content-Type': 'application/x-www-form-urlencoded' if form else 'application/json', 'Accept': 'application/json', 'User-Agent': 'LeafReader/3.0'}
    request_headers.update(headers or {})
    request = urllib.request.Request(url, data=body, headers=request_headers, method='POST')
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read(2_000_000).decode('utf-8'))
    except urllib.error.HTTPError as error:
        messages = {401: 'API 凭证无效或已过期。', 403: '服务拒绝访问，请检查凭证、服务开通状态与账户权限。', 429: '服务正在限流或账户额度不足。', 456: 'DeepL 本期额度已用完。'}
        raise TranslationError(messages.get(error.code, '翻译服务返回 HTTP %s，请稍后重试。' % error.code)) from None
    except (urllib.error.URLError, TimeoutError, socket.timeout):
        raise TranslationError('无法连接所选翻译服务。请检查本机网络后重试，或切换另一个引擎。') from None
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise TranslationError('翻译服务没有返回有效的 JSON。') from None


def translate_official(provider, text, context=''):
    if provider not in PROVIDERS:
        raise TranslationError('翻译引擎无效。')
    if not isinstance(text, str) or not text.strip() or len(text) > 12000:
        raise TranslationError('请提供 1 至 12000 个字符的英文。')
    if not isinstance(context, str) or len(context) > 16000:
        raise TranslationError('上下文太长。')
    with CONFIG_LOCK:
        credentials = dict(CONFIG[provider])
    key = credentials.get('key', '')
    if not key or provider == 'baidu' and not credentials.get('appid'):
        raise TranslationError('尚未配置此引擎的 API 凭证，请打开「翻译设置」。')
    if provider == 'deepl':
        free_account = credentials.get('tier') == 'free' or credentials.get('tier', 'auto') == 'auto' and key.endswith(':fx')
        endpoint = 'https://api-free.deepl.com/v2/translate' if free_account else 'https://api.deepl.com/v2/translate'
        payload = {'text': [text], 'source_lang': 'EN', 'target_lang': 'ZH', 'model_type': 'prefer_quality_optimized'}
        if context:
            payload['context'] = context
        data = upstream_json(endpoint, payload, {'Authorization': 'DeepL-Auth-Key ' + key})
        translations = data.get('translations', [])
        result = '\n'.join(item['text'] for item in translations if isinstance(item, dict) and isinstance(item.get('text'), str))
    elif provider == 'google':
        # Google Cloud Translation Basic, authenticated with the documented API-key parameter.
        endpoint = 'https://translation.googleapis.com/language/translate/v2?key=' + urllib.parse.quote(key, safe='')
        data = upstream_json(endpoint, {'q': text, 'source': 'en', 'target': 'zh-CN', 'format': 'text', 'model': 'nmt'})
        result = '\n'.join(html.unescape(item['translatedText']) for item in data.get('data', {}).get('translations', []) if isinstance(item, dict) and isinstance(item.get('translatedText'), str))
    else:
        if len(text.encode('utf-8')) > 5800:
            raise TranslationError('这段内容超过百度单次长度限制，请选择较短的句子。')
        appid = credentials['appid']
        salt = secrets.token_hex(12)
        signature = hashlib.md5((appid + text + salt + key).encode('utf-8')).hexdigest()
        data = upstream_json('https://fanyi-api.baidu.com/api/trans/vip/translate', {'q': text, 'from': 'en', 'to': 'zh', 'appid': appid, 'salt': salt, 'sign': signature}, form=True)
        if data.get('error_code'):
            messages = {'52001': '百度翻译请求超时。', '52003': '百度身份认证失败，请检查 APP ID 和密钥。', '54001': '百度签名验证失败，请检查 APP ID 和密钥。', '54003': '百度请求过于频繁，请稍后重试。', '54004': '百度账户余额不足或额度已用完。', '58002': '百度翻译服务尚未开通，请在平台开通通用文本翻译。'}
            raise TranslationError(messages.get(str(data['error_code']), '百度翻译返回错误码 %s，请检查账户服务状态。' % data['error_code']))
        result = '\n'.join(item['dst'] for item in data.get('trans_result', []) if isinstance(item, dict) and isinstance(item.get('dst'), str))
    if not result.strip():
        raise TranslationError('服务未返回译文，请重试。')
    return {'text': result.strip(), 'source': provider}


class ReaderHandler(BaseHTTPRequestHandler):
    server_version = 'LeafReader'

    def log_message(self, *args):
        # Avoid writing requests, selected text or credentials to logs.
        pass

    def local_request(self):
        host = self.headers.get('Host', '')
        allowed = {'127.0.0.1:%d' % self.server.server_port, 'localhost:%d' % self.server.server_port}
        if host not in allowed:
            return False
        origin = self.headers.get('Origin')
        return origin is None or origin in {'http://' + value for value in allowed}

    def send_bytes(self, payload, content_type, status=200):
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(payload)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('X-Frame-Options', 'DENY')
        self.end_headers()
        self.wfile.write(payload)

    def send_json(self, data, status=200):
        self.send_bytes(json.dumps(data, ensure_ascii=False).encode('utf-8'), 'application/json; charset=utf-8', status)

    def do_GET(self):
        if not self.local_request():
            self.send_json({'error': 'Only same-origin local requests are accepted.'}, 403)
            return
        path = urllib.parse.urlsplit(self.path).path
        if path in ('/', '/' + PAGE_NAME):
            page = ROOT / PAGE_NAME
            if not page.is_file():
                self.send_json({'error': '请把网页文件和 reader_server.py 放在同一文件夹。'}, 404)
                return
            content = page.read_text(encoding='utf-8').replace('</head>', '<meta name="leaf-bridge-token" content="%s"></head>' % TOKEN)
            self.send_bytes(content.encode('utf-8'), 'text/html; charset=utf-8')
        elif path == '/nuoio_Review.html':
            page = ROOT / 'nuoio_Review.html'
            if not page.is_file():
                self.send_json({'error': 'Review page not found'}, 404)
                return
            self.send_bytes(page.read_bytes(), 'text/html; charset=utf-8')
        elif path == '/api/health':
            self.send_json({'app': 'leaf-reader-bridge-v1'})
        elif path == '/api/settings':
            if not secrets.compare_digest(self.headers.get('X-Leaf-Token', ''), TOKEN):
                self.send_json({'error': '请重新打开本机阅读器。'}, 403)
                return
            self.send_json(settings_status())
        else:
            self.send_json({'error': 'Not found'}, 404)

    def do_POST(self):
        if not self.local_request() or not secrets.compare_digest(self.headers.get('X-Leaf-Token', ''), TOKEN):
            self.send_json({'error': '请求未被本机阅读器授权，请重新打开页面。'}, 403)
            return
        if self.headers.get('Content-Type', '').split(';')[0] != 'application/json':
            self.send_json({'error': 'Expected JSON'}, 415)
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length <= 128000:
                raise TranslationError('请求长度无效。')
            data = json.loads(self.rfile.read(length).decode('utf-8'))
            if not isinstance(data, dict):
                raise TranslationError('请求格式无效。')
            path = urllib.parse.urlsplit(self.path).path
            if path == '/api/settings':
                configure(data)
                self.send_json(settings_status())
            elif path == '/api/translate':
                if not REQUEST_LIMIT.acquire(blocking=False):
                    self.send_json({'error': '正在处理其他翻译，请稍后再试。'}, 429)
                    return
                try:
                    result = translate_official(data.get('provider'), data.get('text'), data.get('context', ''))
                finally:
                    REQUEST_LIMIT.release()
                self.send_json(result)
            else:
                self.send_json({'error': 'Not found'}, 404)
        except TranslationError as error:
            self.send_json({'error': str(error)}, 400)
        except (ValueError, UnicodeDecodeError):
            self.send_json({'error': '请求格式无效。'}, 400)
        except Exception:
            self.send_json({'error': '本机翻译服务遇到错误，请重试。'}, 500)


def main():
    server = None
    for port in range(8771, 8781):
        try:
            server = ThreadingHTTPServer(('127.0.0.1', port), ReaderHandler)
            break
        except OSError:
            continue
    if server is None:
        print('未能启动：本机端口被占用。请先关闭旧阅读器服务后重试。')
        return 1
    url = 'http://127.0.0.1:%d/' % server.server_port
    print('nuoio 英语阅读已启动：' + url)
    print('请在网页「翻译设置」中填写 API 凭证。密钥仅在此进程内存中保留。')
    print('使用时请保留此窗口；按 Control+C 关闭服务并清除内存中的密钥。')
    if sys.platform == 'darwin':
        result = subprocess.run(['/usr/bin/open', '-a', 'Google Chrome', url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if result.returncode:
            webbrowser.open(url)
    else:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        with CONFIG_LOCK:
            CONFIG.clear()
    return 0


if __name__ == '__main__':
    sys.exit(main())
