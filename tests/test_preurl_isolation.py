"""BUG-HRS-074 / ITFIX3-02：ProcessorResource base url 按请求隔离。

判据（DR-20261220-02 §2.1 / 卡 ITFIX3-02）：
 ① 两个并发/交替请求（Host A vs Host B）各自 entireUrl 结果只含本请求 Host；
 ② 单请求行为与 fe399b5 等价（X-Forwarded-Proto/Host/Port/Prepath 语义、
    request['base_url']、绝对/相对 url 拼接、url2path、不向进程级 os.environ 写请求态）。

缺陷正本：processorResource 进程级单例把每请求 scheme/host/port/prepath/preurl 写入
共享实例属性 self._preurl 并写 os.environ['_LAST_BASEURL']，aiohttp 单事件循环下
直连 127.0.0.1:9188 的请求与外站请求交错时互相踩，外站页面子资源被改写成 127.0.0.1:9188。
"""

import asyncio
import os

from ahserver.processorResource import ProcessorResource


class _Req:
	"""最小 request 替身：scheme/headers/host/path + aiohttp Request 式下标存取。"""

	def __init__(self, scheme='http', headers=None, host='example.com', path='/'):
		self.scheme = scheme
		self.headers = _Headers(headers or {})
		self.host = host
		self.path = path
		self._state = {}

	def __setitem__(self, key, value):
		self._state[key] = value

	def __getitem__(self, key):
		return self._state[key]

	def __contains__(self, key):
		return key in self._state


class _Headers:
	"""大小写不敏感 headers（aiohttp CIMultiDict 语义），只实现 get。"""

	def __init__(self, data):
		self._data = dict(data)

	def get(self, key, default=None):
		for k, v in self._data.items():
			if k.lower() == key.lower():
				return v
		return default


def _obj(rootpath=''):
	obj = ProcessorResource.__new__(ProcessorResource)
	obj.rootpath = rootpath
	return obj


def test_sequential_alternating_requests_keep_own_host():
	"""① 交替：A parse → B parse → 各自 entireUrl 仍用各自 Host。"""
	obj = _obj()
	a = _Req('http', {'X-Forwarded-Host': 'a.example.com', 'X-Forwarded-Proto': 'https'},
			 host='a.example.com', path='/user/login.ui')
	b = _Req('http', {'X-Forwarded-Host': 'b.example.com', 'X-Forwarded-Proto': 'https'},
			 host='b.example.com', path='/user/login.ui')
	obj.parse_request(a)
	obj.parse_request(b)
	ua = obj.entireUrl(a, '/bricks/header.tmpl')
	ub = obj.entireUrl(b, '/bricks/header.tmpl')
	assert ua == 'https://a.example.com/bricks/header.tmpl', ua
	assert ub == 'https://b.example.com/bricks/header.tmpl', ub
	assert 'b.example.com' not in ua and 'a.example.com' not in ub


def test_concurrent_requests_keep_own_host():
	"""① 并发：两个 asyncio 任务交替执行（让出事件循环），各自 URL 只含本请求 Host。"""
	obj = _obj()
	log = []

	async def handle(host, pre):
		req = _Req('http',
				   {'X-Forwarded-Host': host, 'X-Forwarded-Proto': 'https',
					'X-Forwarded-Port': '443', 'X-Forwarded-Prepath': pre},
				   host='127.0.0.1:9188', path='/user/login.ui')
		obj.parse_request(req)
		await asyncio.sleep(0)
		u1 = obj.entireUrl(req, '/bricks/header.tmpl')
		await asyncio.sleep(0)
		u2 = obj.entireUrl(req, '/bricks/footer.tmpl')
		await asyncio.sleep(0)
		return u1, u2

	async def main():
		return await asyncio.gather(
			handle('a.example.com', 'sitea'),
			handle('b.example.com', 'siteb'),
		)

	(ua, ua2), (ub, ub2) = asyncio.run(main())
	assert ua == 'https://a.example.com/sitea/bricks/header.tmpl', ua
	assert ua2 == 'https://a.example.com/sitea/bricks/footer.tmpl', ua2
	assert ub == 'https://b.example.com/siteb/bricks/header.tmpl', ub
	assert ub2 == 'https://b.example.com/siteb/bricks/footer.tmpl', ub2


def test_single_request_equivalent_baseurl(tmp_path):
	"""② 单请求等价：X-Forwarded-* 语义、base_url、绝对/相对 url、url2path。"""
	obj = _obj(str(tmp_path))
	req = _Req('http',
			   {'X-Forwarded-Host': 'hrs.opencomputing.cn',
				'X-Forwarded-Proto': 'https, http',
				'X-Forwarded-Port': '443',
				'X-Forwarded-Prepath': 'hrs'},
			   host='127.0.0.1:9188', path='/user/login.ui')
	obj.parse_request(req)
	assert req['base_url'] == 'https://hrs.opencomputing.cn/hrs'
	assert obj.entireUrl(req, '/bricks/header.tmpl') == \
		'https://hrs.opencomputing.cn/hrs/bricks/header.tmpl'
	# 绝对 url 原样返回
	assert obj.entireUrl(req, 'http://cdn.example.com/a.js') == 'http://cdn.example.com/a.js'
	# 相对 url 以 request.path 目录为基准拼接
	assert obj.entireUrl(req, 'api/list.dspy') == \
		'https://hrs.opencomputing.cn/hrs/user/login.ui/api/list.dspy'
	# url2path 剥掉本请求 base
	assert obj.url2path('https://hrs.opencomputing.cn/hrs/a/b.js') == '/a/b.js'
	# 非本 base 原样返回
	assert obj.url2path('https://other.example.com/a/b.js') == 'https://other.example.com/a/b.js'


def test_no_forwarded_headers_equivalent():
	"""② 单请求等价：无转发头时按 request.host/port 与 scheme 推 base（与 fe399b5 一致）。"""
	obj = _obj()
	r1 = _Req('http', {}, host='example.com:8080')
	obj.parse_request(r1)
	assert r1['base_url'] == 'http://example.com:8080'
	assert obj.entireUrl(r1, '/x.js') == 'http://example.com:8080/x.js'

	r2 = _Req('https', {}, host='example.com')
	obj.parse_request(r2)
	assert r2['base_url'] == 'https://example.com'
	assert obj.entireUrl(r2, '/x.js') == 'https://example.com/x.js'

	# X-Forwarded-Prepath 不带前导斜杠（nginx 惯例）→ 统一补一个 '/'
	r3 = _Req('http', {'X-Forwarded-Host': 'h.example.com', 'X-Forwarded-Prepath': 'p'}, host='x')
	obj.parse_request(r3)
	assert r3['base_url'] == 'http://h.example.com/p'


def test_parse_request_does_not_write_process_env(monkeypatch):
	"""请求态不得写入进程级 os.environ['_LAST_BASEURL']（跨请求共享可变状态）。"""
	monkeypatch.delenv('_LAST_BASEURL', raising=False)
	obj = _obj()
	req = _Req('http', {'X-Forwarded-Host': 'a.example.com', 'X-Forwarded-Proto': 'https'},
			   host='a.example.com')
	obj.parse_request(req)
	assert '_LAST_BASEURL' not in os.environ
