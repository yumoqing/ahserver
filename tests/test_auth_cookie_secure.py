"""BUG-431 / T-456：ahserver 会话 Cookie 的 secure/samesite 取值（CR-008 §A-2 + D-01）。

判据（pm 定死）：
  ① config.website.session_secure（显式 bool）优先；
  ② 未配置：request.scheme == 'https'，反代以 X-Forwarded-Proto 首值为准；
  ③ 无法判定（无 request / 异常）→ 回退 True（默认安全，禁止默认 False）。
D-01：samesite 由 secure 派生（secure=False → Lax，secure=True → None），
      因为浏览器规范禁止 SameSite=None 且无 Secure 的组合（Chromium 直接丢弃）。
断言：Set-Cookie 里的 Secure 只在 ①显式 true / ②https 时为真；http + 未配置无 Secure
      且 samesite 必须是 Lax；任何场景都不许出现「SameSite=None 且无 Secure」。
端到端：真实 aiohttp 服务 + http.cookiejar 自动回送（不手工拼 Cookie 头）
完成 登录 → 页面访问 → 接口调用；另加一条按浏览器 SameSite 规则实现的
非 cookiejar 策略验证（http.cookiejar 不实现 SameSite，会掩盖 D-01）。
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
	resolve_session_cookie_flags,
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


# ---------------- secure/samesite 组合合法性（D-01） ----------------

def _assert_legal(cookie_header):
	"""浏览器规范：SameSite=None 必须同时带 Secure，否则 cookie 被丢弃。"""
	is_none = 'samesite=none' in cookie_header.lower()
	has_secure = 'secure' in cookie_header.lower()
	assert not (is_none and not has_secure), cookie_header
	return is_none, has_secure


def test_flags_secure_false_derives_lax():
	assert resolve_session_cookie_flags(_Req('http'), _Conf(False)) == (False, 'Lax')
	# 无 request 也无法判定时回退 True，因此 samesite='None' 且必有 Secure
	assert resolve_session_cookie_flags(None, _Conf()) == (True, 'None')


def test_flags_secure_true_keeps_none():
	assert resolve_session_cookie_flags(_Req('https'), _Conf()) == (True, 'None')
	assert resolve_session_cookie_flags(_Req('http'), _Conf(True)) == (True, 'None')


def test_flags_matrix_never_illegal():
	"""全场景矩阵：secure 与 samesite 一一对应，不允许 None+no-Secure。"""
	cases = [
		(_Req('http'), _Conf(False)),
		(_Req('https'), _Conf(False)),
		(_Req('http'), _Conf('0')),
		(_Req('http'), _Conf()),
		(_Req('https'), _Conf()),
		(_Req('http', {'X-Forwarded-Proto': 'http'}), _Conf()),
		(_Req('http', {'X-Forwarded-Proto': 'https'}), _Conf()),
		(_Req('http'), _Conf(True)),
		(_Req('https'), _Conf(True)),
		(None, _Conf()),
		(None, None),
		(_Boom(), _Boom()),
	]
	for req, conf in cases:
		secure, samesite = resolve_session_cookie_flags(req, conf)
		assert samesite == ('None' if secure else 'Lax'), (secure, samesite)
		if samesite == 'None':
			assert secure is True


def _cookie_header(srv, path='/login', headers=None):
	"""用裸 http.client 拿原始 Set-Cookie（不经 cookiejar 过滤）。"""
	import http.client
	conn = http.client.HTTPConnection('127.0.0.1', srv.port, timeout=10)
	conn.request('GET', path, headers=headers or {})
	resp = conn.getresponse()
	body = resp.read().decode('utf-8')
	sc = resp.getheader('Set-Cookie', '')
	conn.close()
	return resp.status, body, sc


def test_policy_illegal_combo_cannot_be_emitted(server_factory):
	"""反向用例：构造期硬写 samesite='None'（_make_app 的对抗性构造），
	conf 解析为 secure=False 时实际发出的仍是 SameSite=Lax —— 非法组合无法漏出。"""
	srv = server_factory(_Conf(False))
	status, body, set_cookie = _cookie_header(srv)
	assert status == 200 and body == 'login-ok'
	is_none, has_secure = _assert_legal(set_cookie)
	assert is_none is False, set_cookie
	assert has_secure is False, set_cookie
	assert 'samesite=lax' in set_cookie.lower(), set_cookie


def _parse_set_cookie(header):
	parts = [p.strip() for p in header.split(';')]
	name, _, value = parts[0].partition('=')
	attrs = {}
	for p in parts[1:]:
		k, _, v = p.partition('=')
		attrs[k.strip().lower()] = (v.strip() or True)
	return name.strip(), value.strip(), attrs


class _BrowserPolicyJar:
	"""按 Chromium 的 SameSite/Secure 规则决定「存不存/回送不回送」。

	不是 http.cookiejar（它不实现 SameSite，正是父卡 e2e 掩盖 D-01 的原因）：
	  - http:// 响应里的 Secure cookie → 不存；
	  - SameSite=None 且无 Secure → 整条丢弃（浏览器拒绝）。
	"""

	def __init__(self):
		self.store = {}

	def __len__(self):
		return len(self.store)

	def items(self):
		return list(self.store.items())

	def header(self):
		return '; '.join(f'{k}={v}' for k, (v, _a) in self.store.items())

	def absorb(self, set_cookie, scheme='http'):
		name, value, attrs = _parse_set_cookie(set_cookie)
		is_none = str(attrs.get('samesite', '')).lower() == 'none'
		has_secure = 'secure' in attrs
		if is_none and not has_secure:
			return False	# 浏览器丢弃
		if has_secure and scheme != 'https':
			return False	# Secure cookie 不能存到 http 源
		self.store[name] = (value, attrs)
		return True


def test_e2e_browser_policy_login_page_api_non_cookiejar(server_factory):
	"""非 cookiejar 验证：按浏览器规则决定存/回送，完成 登录 → 页面 → 接口。"""
	srv = server_factory()
	jar = _BrowserPolicyJar()

	status, body, set_cookie = _cookie_header(srv, '/login')
	assert status == 200 and body == 'login-ok'
	_assert_legal(set_cookie)
	assert jar.absorb(set_cookie, 'http') is True, set_cookie
	assert len(jar) == 1
	(name, (value, attrs)) = jar.items()[0]
	assert name == 'AIOHTTP_SESSION'
	assert 'secure' not in attrs, attrs
	assert str(attrs.get('samesite', '')).lower() == 'lax', attrs

	status, body, _ = _cookie_header(srv, '/page', {'Cookie': jar.header()})
	assert (status, body) == (200, 'page:tester')

	status, body, _ = _cookie_header(srv, '/api', {'Cookie': jar.header()})
	assert status == 200 and json.loads(body) == {'user': 'tester'}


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
	is_none, has_secure = _assert_legal(set_cookie)
	assert is_none is False and has_secure is False, set_cookie
	assert 'HttpOnly' in set_cookie and 'SameSite=Lax' in set_cookie, set_cookie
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
	# 有 Secure 才允许 SameSite=None（组合合法）
	is_none, has_secure = _assert_legal(set_cookie)
	assert (is_none, has_secure) == (True, True), set_cookie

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
	_assert_legal(set_cookie)


def test_e2e_http_explicit_false_beats_forwarded_https(server_factory):
	"""显式 false 优先于 X-Forwarded-Proto: https → 仍无 Secure。"""
	srv = server_factory(_Conf(False))
	opener, _ = _opener()

	status, _, set_cookie = srv.get(
		opener, '/login', headers={'X-Forwarded-Proto': 'https'})
	assert status == 200
	assert 'Secure' not in set_cookie, set_cookie
	assert 'SameSite=Lax' in set_cookie, set_cookie
	_assert_legal(set_cookie)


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