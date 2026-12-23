# -*- coding:utf-8 -*-
"""BUG-FOMS-479 / CR016-8：壳页 `<html lang>` 随语言优先级输出。

覆盖（pm 裁定 PM-CR016-8-BUG-FOMS-479-html-lang上游裁定-r1）：
  1. 取值优先级：cookie > query > 配置默认 > zh（§2.4）
  2. 合法值集合受限（非 zh/en 视为未指定，落到下一档）
  3. cookie 名 / query 名 / 默认值 / 支持集合 全部来自 config.website.html_lang（无硬编码）
  4. BaseProcessor.set_run_env 逐请求注入 html_lang（两个请求不同 cookie 互不污染）
  5. BricksUIProcessor 包装链真实渲染 bricks/header.tmpl：
     html_lang=zh → `<html lang="zh">`；html_lang=en → `<html lang="en">`；未注入 → 默认 zh
"""

import asyncio
import os

import pytest
from jinja2 import Environment, FileSystemLoader

from appPublic.dictObject import DictObject

from ahserver.baseProcessor import BaseProcessor, BricksUIProcessor, TemplateProcessor
import ahserver.html_lang as html_lang_mod
from ahserver.html_lang import html_lang_conf, resolve_html_lang


def _cfg(section):
	return {'website': {'html_lang': section}}


def _req(path='/app.ui', cookies=None, query=None):
	class _R:
		def __init__(self):
			self.path = path
			self.cookies = DictObject(cookies or {})
			self.query = DictObject(query or {})
			self.app = object()
			self._state = {}

		def __setitem__(self, k, v):
			self._state[k] = v
	return _R()


# ---------------- 1~3：优先级与配置驱动 ----------------

def test_cookie_beats_query_and_default():
	cfg = _cfg({'cookie_name': 'foms_spa_lang', 'query_param': 'lang',
				'default': 'zh', 'supported': ['zh', 'en']})
	r = _req(cookies={'foms_spa_lang': 'en'}, query={'lang': 'zh'})
	assert resolve_html_lang(r, cfg) == 'en'


def test_query_used_when_no_cookie():
	cfg = _cfg({'cookie_name': 'foms_spa_lang', 'query_param': 'lang',
				'default': 'zh', 'supported': ['zh', 'en']})
	r = _req(query={'lang': 'en'})
	assert resolve_html_lang(r, cfg) == 'en'


def test_invalid_cookie_falls_to_query():
	cfg = _cfg({'cookie_name': 'foms_spa_lang', 'query_param': 'lang',
				'default': 'zh', 'supported': ['zh', 'en']})
	r = _req(cookies={'foms_spa_lang': 'fr'}, query={'lang': 'en'})
	assert resolve_html_lang(r, cfg) == 'en'


def test_invalid_both_falls_to_config_default():
	cfg = _cfg({'cookie_name': 'foms_spa_lang', 'query_param': 'lang',
				'default': 'en', 'supported': ['zh', 'en']})
	r = _req(cookies={'foms_spa_lang': 'fr'}, query={'lang': 'de'})
	assert resolve_html_lang(r, cfg) == 'en'


def test_no_config_falls_back_to_zh_and_no_cookie_read():
	# 未配置 website.html_lang：不读 cookie（cookie 名必须由项目配置），默认 zh
	r = _req(cookies={'foms_spa_lang': 'en'}, query={})
	assert resolve_html_lang(r, {}) == 'zh'
	assert resolve_html_lang(None, None) == 'zh'


def test_cookie_name_derived_from_site_name_when_not_configured():
	# 未声明 website.html_lang.cookie_name：随 website.name 派生（foms → foms_spa_lang）
	cfg = {'website': {'name': 'foms'}}
	r = _req(cookies={'foms_spa_lang': 'en'})
	assert resolve_html_lang(r, cfg) == 'en'
	assert resolve_html_lang(_req(query={'lang': 'en'}), cfg) == 'en'
	assert resolve_html_lang(_req(), cfg) == 'zh'


def test_cookie_name_is_config_driven_not_hardcoded():
	cfg = _cfg({'cookie_name': 'my_lang', 'query_param': 'lang',
				'default': 'zh', 'supported': ['zh', 'en']})
	r = _req(cookies={'foms_spa_lang': 'en', 'my_lang': 'en'})
	assert resolve_html_lang(r, cfg) == 'en'
	r2 = _req(cookies={'foms_spa_lang': 'en'})
	assert resolve_html_lang(r2, cfg) == 'zh'


def test_query_param_is_config_driven():
	cfg = _cfg({'cookie_name': 'my_lang', 'query_param': 'hl',
				'default': 'zh', 'supported': ['zh', 'en']})
	assert resolve_html_lang(_req(query={'lang': 'en'}), cfg) == 'zh'
	assert resolve_html_lang(_req(query={'hl': 'en'}), cfg) == 'en'


def test_conf_normalizes_case_and_rejects_bad_default():
	cfg = _cfg({'cookie_name': 'foms_spa_lang', 'query_param': 'lang',
				'default': 'fr', 'supported': ['zh', 'EN']})
	conf = html_lang_conf(cfg)
	assert conf['supported'] == ['zh', 'en']
	assert conf['default'] == 'zh'
	assert resolve_html_lang(_req(query={'lang': ' EN '}), cfg) == 'en'


def test_get_config_reads_website_html_lang(monkeypatch):
	cfg = _cfg({'cookie_name': 'foms_spa_lang', 'query_param': 'lang',
				'default': 'zh', 'supported': ['zh', 'en']})
	monkeypatch.setattr(html_lang_mod, 'getConfig', lambda *a, **kw: cfg)
	r = _req(cookies={'foms_spa_lang': 'en'})
	assert html_lang_mod.get_html_lang(r) == 'en'


def test_get_config_failure_does_not_raise(monkeypatch):
	def _boom(*a, **kw):
		raise RuntimeError('no config')
	monkeypatch.setattr(html_lang_mod, 'getConfig', _boom)
	assert html_lang_mod.get_html_lang(_req()) == 'zh'


# ---------------- 4：set_run_env 逐请求注入 ----------------

async def _request2ns():
	return DictObject()


class _HeaderEngine:
	"""最小模板引擎替身：按 path 后缀选择真实 bricks header.tmpl 或占位正文/页脚。"""

	def __init__(self):
		self.header_dir = _bricks_bricks_dir()
		self.env = Environment(loader=FileSystemLoader(str(self.header_dir)))
		self.seen_ns = []

	async def render(self, path, **ns):
		self.seen_ns.append((path, ns.get('html_lang')))
		g = {
			'entire_url': lambda u: 'http://test' + u,
			'cssfiles': lambda: [],
			'jsfiles': lambda: [],
			'html_lang': ns.get('html_lang'),
		}
		if path.endswith('/header.tmpl'):
			return self.env.get_template('header.tmpl').render(**g)
		if path.endswith('/footer.tmpl'):
			return '</body></html>'
		return '<div id="page-body"></div>'


class _Resource:
	def __init__(self, engine):
		self.y_env = {
			'request2ns': _request2ns,
			'tmpl_engine': engine,
			'entire_url': lambda u: 'http://test' + u,
		}

	def url2file(self, path):
		return '/fake' + path

	async def path_call(self, request, path, params=None):
		p = TemplateProcessor(path, self)
		params = dict(params or {})
		params['path'] = path
		return await p.be_call(request, params=params)


def _bricks_header():
	p = os.environ.get('BRICKS_HEADER_TMPL')
	if p and os.path.isfile(p):
		return p
	here = os.path.dirname(os.path.abspath(__file__))
	cand = os.path.join(here, '..', '..', 'bricks', 'bricks', 'header.tmpl')
	if os.path.isfile(cand):
		return os.path.abspath(cand)
	pytest.skip('bricks/bricks/header.tmpl 不在同级目录且未设 BRICKS_HEADER_TMPL')


def _bricks_bricks_dir():
	return os.path.dirname(_bricks_header())


def test_set_run_env_injects_html_lang_per_request(monkeypatch):
	cfg = _cfg({'cookie_name': 'foms_spa_lang', 'query_param': 'lang',
				'default': 'zh', 'supported': ['zh', 'en']})
	monkeypatch.setattr(html_lang_mod, 'getConfig', lambda *a, **kw: cfg)
	engine = _HeaderEngine()
	res = _Resource(engine)

	async def run():
		r1 = _req(cookies={'foms_spa_lang': 'en'})
		p1 = BaseProcessor('/x.ui', res)
		await p1.set_run_env(r1)
		r2 = _req(query={'lang': 'en'})
		p2 = BaseProcessor('/x.ui', res)
		await p2.set_run_env(r2)
		r3 = _req()
		p3 = BaseProcessor('/x.ui', res)
		await p3.set_run_env(r3)
		return p1.run_ns['html_lang'], p2.run_ns['html_lang'], p3.run_ns['html_lang']

	en1, en2, zh3 = asyncio.run(run())
	assert (en1, en2, zh3) == ('en', 'en', 'zh')


def test_bui_wrap_renders_html_lang_zh_by_default(monkeypatch):
	cfg = _cfg({'cookie_name': 'foms_spa_lang', 'query_param': 'lang',
				'default': 'zh', 'supported': ['zh', 'en']})
	monkeypatch.setattr(html_lang_mod, 'getConfig', lambda *a, **kw: cfg)
	engine = _HeaderEngine()
	res = _Resource(engine)
	req = _req()

	async def run():
		proc = BricksUIProcessor('/app.ui', res)
		await proc.set_run_env(req)
		await proc.datahandle(req)
		return proc.content

	out = asyncio.run(run())
	assert '<html lang="zh">' in out, out[:200]
	assert '<html lang="en">' not in out
	assert out.endswith('</body></html>')


def test_bui_wrap_renders_html_lang_en_from_cookie(monkeypatch):
	cfg = _cfg({'cookie_name': 'foms_spa_lang', 'query_param': 'lang',
				'default': 'zh', 'supported': ['zh', 'en']})
	monkeypatch.setattr(html_lang_mod, 'getConfig', lambda *a, **kw: cfg)
	engine = _HeaderEngine()
	res = _Resource(engine)
	req = _req(cookies={'foms_spa_lang': 'en'})

	async def run():
		proc = BricksUIProcessor('/app.ui', res)
		await proc.set_run_env(req)
		await proc.datahandle(req)
		return proc.content

	out = asyncio.run(run())
	assert '<html lang="en">' in out, out[:200]
	assert '<html lang="zh">' not in out


def test_bui_wrap_renders_html_lang_en_from_query(monkeypatch):
	cfg = _cfg({'cookie_name': 'foms_spa_lang', 'query_param': 'lang',
				'default': 'zh', 'supported': ['zh', 'en']})
	monkeypatch.setattr(html_lang_mod, 'getConfig', lambda *a, **kw: cfg)
	engine = _HeaderEngine()
	res = _Resource(engine)
	req = _req(query={'lang': 'en'})

	async def run():
		proc = BricksUIProcessor('/user/login.ui', res)
		await proc.set_run_env(req)
		await proc.datahandle(req)
		return proc.content

	out = asyncio.run(run())
	assert '<html lang="en">' in out, out[:200]
