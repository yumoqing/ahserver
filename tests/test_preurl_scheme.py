"""BUG-018 / T-597：ProcessorResource.parse_request 的 scheme 取值优先级。

判据（分诊正本 T-594 §1）：
  ① X-Forwarded-Proto（多值取首值）优先；
  ② 其次 X-Forwarded-Scheme（历史兼容头）；
  ③ 都没有 → 回落 request.scheme。
nginx 侧只发 X-Forwarded-Proto，旧代码读 X-Forwarded-Scheme 导致反代下来的
https 站点在 _preurl 里仍渲染成 http（BUG-018 根因）。
断言：解析出的自 _scheme 与 _preurl 的 scheme 前缀。
"""

from ahserver.processorResource import ProcessorResource


class _Req:
	"""最小 request 替身：只提供 parse_request 用到的 scheme/headers/host/下标存取。"""

	def __init__(self, scheme='http', headers=None, host='example.com', path='/'):
		self.scheme = scheme
		self.headers = headers or {}
		self.host = host
		self.path = path
		self.base_url = None
		self._state = {}

	def __setitem__(self, key, value):
		# BUG-HRS-074：parse_request 按请求存 base（base_url / ah_base），
		# 替身按 aiohttp Request 语义支持任意键（原实现只放行 base_url）
		self._state[key] = value
		if key == 'base_url':
			self.base_url = value

	def __getitem__(self, key):
		return self._state[key]


def _parse(scheme='http', headers=None):
	obj = ProcessorResource.__new__(ProcessorResource)
	obj.parse_request(_Req(scheme, headers))
	return obj


def test_xfp_https_overrides_http_scheme():
	"""(1) XFP: https, http（多值）→ 取首值 https。"""
	obj = _parse('http', {'X-Forwarded-Proto': 'https, http'})
	assert obj._scheme == 'https'
	assert obj._preurl.startswith('https://'), obj._preurl


def test_xfp_http_overrides_https_scheme():
	"""(2) XFP: http → 覆盖 request.scheme=https。"""
	obj = _parse('https', {'X-Forwarded-Proto': 'http'})
	assert obj._scheme == 'http'
	assert obj._preurl.startswith('http://'), obj._preurl


def test_only_xfs_https_compatible():
	"""(3) 仅 XFS: https（历史头仍兼容）。"""
	obj = _parse('http', {'X-Forwarded-Scheme': 'https'})
	assert obj._scheme == 'https'
	assert obj._preurl.startswith('https://'), obj._preurl


def test_only_xfs_http_compatible():
	"""(4) 仅 XFS: http。"""
	obj = _parse('https', {'X-Forwarded-Scheme': 'http'})
	assert obj._scheme == 'http'
	assert obj._preurl.startswith('http://'), obj._preurl


def test_both_headers_conflict_xfp_wins():
	"""(5) 双头冲突 → XFP 优先（BUG-018 防复发核心）。"""
	obj = _parse('http', {
		'X-Forwarded-Proto': 'https',
		'X-Forwarded-Scheme': 'http',
	})
	assert obj._scheme == 'https'
	assert obj._preurl.startswith('https://'), obj._preurl


def test_no_forwarded_headers_falls_back_to_request_scheme():
	"""(6) 双头皆无 → 回落 request.scheme。"""
	obj = _parse('https', {})
	assert obj._scheme == 'https'
	assert obj._preurl.startswith('https://'), obj._preurl