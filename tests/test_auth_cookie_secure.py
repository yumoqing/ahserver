"""BUG-431 / T-456：ahserver 会话 Cookie 的 secure 取值（CR-008 §A-2）。

判据（pm 定死）：
  ① config.website.session_secure（显式 bool）优先；
  ② 未配置：request.scheme == 'https'，反代以 X-Forwarded-Proto 首值为准；
  ③ 无法判定（无 request / 异常）→ 回退 True（默认安全，禁止默认 False）。
断言：Set-Cookie 里的 Secure 只在 ①显式 true / ②https 时为真；http + 未配置无 Secure。
端到端：真实 aiohttp 服务 + http.cookiejar 自动回送（不手工拼 Cookie 头）
完成 登录 → 页面访问 → 接口调用。
"""

import asyncio
import json
import threading
import urllib.error
import urllib.request
from http.cookiejar import CookieJar

import pytest
from aiohttp import web
import aiohttp_session
from aiohttp_session import get_session

from ahserver.auth_api import (
	SESSION_SECURE_DEFAULT,
	SecureEncryptedCookieStorage,
	resolve_session_secure,
)


class _Req:
	"""最小 request 替身：只提供 scheme / headers。"""

	def __init__(self, scheme='http', headers=None):
		self.scheme = scheme
		self.headers = headers or {}


_UNSET = object()


class _Website:
	def __init__(self, secure):
		if secure is not _UNSET:
			self.session_secure = secure


class _Conf:
	def __init__(self, secure=_UNSET):
		self.website = _Website(secure)


class _Boom:
	class website:
		@property
		def session_secure(self):
			raise RuntimeError('config broken')


# ---------------- 取值优先级（单元） ----------------

def test_explicit_true_beats_http_scheme():
	assert resolve_session_secure(_Req('http'), _Conf(True)) is True


def test_explicit_false_beats_https_scheme():
	assert resolve_session_secure(_Req('https'), _Conf(False)) is False


def test_explicit_false_string_form():
	assert resolve_session_secure(_Req('https'), _Conf('false')) is False
	assert resolve_session_secure(_Req('http'), _Conf('true')) is True


def test_unset_plus_https_is_true():
	req = _Req('https')
	assert resolve_session_secure(req, _Conf()) is True


def test_unset_plus_http_is_false():
	req = _Req('http')
	assert resolve_session_secure(req, _Conf()) is False


def test_unset_plus_no_request_falls_back_true():
	assert resolve_session_secure(None, _Conf()) is SESSION_SECURE_DEFAULT
	assert resolve_session_secure(None, None) is True


def test_forwarded_proto_first_value_wins():
	assert resolve_session_secure(
		_Req('http', {'X-Forwarded-Proto': 'https, http'}), _Conf()) is True
	assert resolve_session_secure(
		_Req('https', {'X-Forwarded-Proto': 'http, https'}), _Conf()) is False


def test_broken_config_and_request_fall_back_true():
	assert resolve_session_secure(_Boom(), _Boom()) is True


# ---------------- 真实服务 + cookiejar 全链路 ----------------

def _make_app(conf):
	app = web.Application()
	# 与生产同参：httponly/samesite 原样保留
	storage = SecureEncryptedCookieStorage(
		b'0123456789abcdef0123456789abcdef',
		secure=True,
		samesite='None',
		httponly=True,
		max_age=3600,
	)
	storage.session_conf = conf
	aiohttp_session.setup(app, storage)

	async def login(request):
		session = await get_session(request)
		session['user'] = 'tester'
		return web.Response(text='login-ok')

	async def page(request):
		session = await get_session(request)
		user = session.get('user')
		if not user:
			return web.Response(text='need-login', status=401)
		return web.Response(text=f'page:{user}')

	async def api(request):
		session = await get_session(request)
		user = session.get('user')
		if not user:
			return web.json_response({'error': 'need-login'}, status=401)
		return web.json_response({'user': user})

	app.router.add_get('/login', login)
	app.router.add_get('/page', page)
	app.router.add_get('/api', api)
	return app


class _Server:
	def __init__(self, conf):
		self.loop = asyncio.new_event_loop()
		self.runner = web.AppRunner(_make_app(conf))
		self.loop.run_until_complete(self.runner.setup())
		site = web.TCPSite(self.runner, '127.0.0.1', 0)
		self.loop.run_until_complete(site.start())
		self.port = site._server.sockets[0].getsockname()[1]
		self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
		self.thread.start()

	@property
	def base(self):
		return f'http://127.0.0.1:{self.port}'

	def get(self, opener, path, headers=None):
		req = urllib.request.Request(self.base + path, headers=headers or {})
		try:
			with opener.open(req, timeout=10) as resp:
				return resp.status, resp.read().decode('utf-8'), resp.headers.get('Set-Cookie', '')
		except urllib.error.HTTPError as e:
			return e.code, e.read().decode('utf-8'), e.headers.get('Set-Cookie', '')

	def close(self):
		self.loop.call_soon_threadsafe(self.loop.stop)
		self.thread.join(timeout=5)
		self.loop.run_until_complete(self.runner.cleanup())
		self.loop.close()


@pytest.fixture
def server_factory():
	servers = []

	def _new(conf=None):
		s = _Server(_Conf(_UNSET) if conf is None else conf)
		servers.append(s)
		return s

	yield _new
	for s in servers:
		s.close()


def _opener():
	jar = CookieJar()
	return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar)), jar


def test_e2e_http_unset_no_secure_and_session_survives(server_factory):
	""""http + 未配置 → 无 Secure，且 cookiejar 自动回送保持登录态。"""
	srv = server_factory()
	opener, jar = _opener()

	status, body, set_cookie = srv.get(opener, '/login')
	assert status == 200 and body == 'login-ok'
	assert 'Secure' not in set_cookie, set_cookie
	assert 'HttpOnly' in set_cookie and 'SameSite=None' in set_cookie, set_cookie
	assert len(jar) == 1

	status, body, _ = srv.get(opener, '/page')
	assert (status, body) == (200, 'page:tester')

	status, body, _ = srv.get(opener, '/api')
	assert status == 200 and json.loads(body) == {'user': 'tester'}


def test_e2e_http_explicit_true_has_secure_and_starves_client(server_factory):
	"""显式 true：Set-Cookie 带 Secure；http 下 cookiejar 不回送 → 登录态丢失（BUG 原形）。"""
	srv = server_factory(_Conf(True))
	opener, jar = _opener()

	status, _, set_cookie = srv.get(opener, '/login')
	assert status == 200
	assert 'Secure' in set_cookie, set_cookie

	status, body, _ = srv.get(opener, '/page')
	assert status == 401 and body == 'need-login'


def test_e2e_http_unset_with_forwarded_https_has_secure(server_factory):
	"""未配置 + X-Forwarded-Proto: https（反代）→ 有 Secure。"""
	srv = server_factory()
	opener, _ = _opener()

	status, _, set_cookie = srv.get(
		opener, '/login', headers={'X-Forwarded-Proto': 'https, http'})
	assert status == 200
	assert 'Secure' in set_cookie, set_cookie


def test_e2e_http_explicit_false_beats_forwarded_https(server_factory):
	"""显式 false 优先于 X-Forwarded-Proto: https → 仍无 Secure。"""
	srv = server_factory(_Conf(False))
	opener, _ = _opener()

	status, _, set_cookie = srv.get(
		opener, '/login', headers={'X-Forwarded-Proto': 'https'})
	assert status == 200
	assert 'Secure' not in set_cookie, set_cookie


def test_e2e_config_file_drives_setup_path(tmp_path, server_factory):
	"""真配置文件 session_secure:false → AuthAPI._session_secure() → 无 Secure 且登录态保持。"""
	from appPublic.jsonConfig import getConfig
	from ahserver.auth_api import AuthAPI

	(tmp_path / 'conf').mkdir()
	(tmp_path / 'conf' / 'config.json').write_text(json.dumps({
		'website': {'port': 9188, 'session_secure': False},
	}), encoding='utf-8')
	conf = getConfig(str(tmp_path))

	api = AuthAPI.__new__(AuthAPI)   # 只验证取值入口，不跑 setupAuth 的 redis/auth 中间件
	api.conf = conf
	assert api._session_secure() is False
	assert api._session_secure(_Req('https')) is False

	srv = server_factory(api.conf)
	opener, jar = _opener()
	status, body, set_cookie = srv.get(opener, '/login')
	assert status == 200 and body == 'login-ok'
	assert 'Secure' not in set_cookie, set_cookie
	status, body, _ = srv.get(opener, '/page')
	assert (status, body) == (200, 'page:tester')
	status, body, _ = srv.get(opener, '/api')
	assert status == 200 and json.loads(body) == {'user': 'tester'}