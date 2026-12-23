# -*- coding:utf-8 -*-
"""html 根元素 lang 属性解析（BUG-FOMS-479 / CR016-8，pm 裁定 PM-CR016-8-BUG-FOMS-479-r1）。

bricks/bricks/header.tmpl 的 `<html lang=...>` 改为
`<html lang="{{ html_lang|default('zh') }}">`，由 ahserver 在模板渲染命名空间
注入 `html_lang`（`BaseProcessor.set_run_env` 逐请求计算，不写 ServerEnv 全局）。

取值优先级（对齐项目设计正本 §2.4：i18n 语言传递）：
  1. cookie（名 = config.website.html_lang.cookie_name）
  2. query 参数（名 = config.website.html_lang.query_param）
  3. 配置默认（config.website.html_lang.default）
  4. 'zh'（或 supported 集合首个）
只接受 supported（默认 ['zh', 'en']）内的小写取值，其它一律视为未指定并落到下一档。

配置项（项目在 conf/config.json 的 website 节声明；cookie 名与默认值都走配置，
不硬编码进公共层）：

    "website": {
        "html_lang": {
            "cookie_name": "foms_spa_lang",
            "query_param": "lang",
            "default": "zh",
            "supported": ["zh", "en"]
        }
    }

未声明 `website.html_lang` 时逐项回退（全部来自配置，不写死项目专有值）：
  · cookie_name：site 名派生 `<website.name>_spa_lang`（foms → foms_spa_lang；
    website.name 也未配置则不读 cookie）；
  · query_param：'lang'；default：'zh'；supported：['zh', 'en']。
"""

from appPublic.jsonConfig import getConfig

CONF_KEY = 'html_lang'
FALLBACK_LANG = 'zh'
FALLBACK_QUERY_PARAM = 'lang'
FALLBACK_SUPPORTED = ('zh', 'en')


def _field(obj, key, default=None):
	"""兼容 DictObject / dict / 普通对象 / None 的字段读取。"""
	if obj is None:
		return default
	if isinstance(obj, dict):
		return obj.get(key, default)
	try:
		return obj[key]
	except Exception:
		return getattr(obj, key, default)


def _normalize(value, supported):
	if not isinstance(value, str):
		return None
	v = value.strip().lower()
	if v in supported:
		return v
	return None


def html_lang_conf(config=None):
	"""把 config.website.html_lang 归一成 {cookie_name, query_param, default, supported}。"""
	if config is None:
		try:
			config = getConfig()
		except Exception:
			config = None
	website = _field(config, 'website', None)
	section = _field(website, CONF_KEY, None)

	raw_supported = _field(section, 'supported', None)
	supported = []
	if isinstance(raw_supported, (list, tuple)):
		for x in raw_supported:
			if isinstance(x, str) and x.strip():
				supported.append(x.strip().lower())
	if not supported:
		supported = list(FALLBACK_SUPPORTED)

	cookie_name = _field(section, 'cookie_name', None)
	if isinstance(cookie_name, str):
		cookie_name = cookie_name.strip() or None
	else:
		cookie_name = None
	if not cookie_name:
		# 未显式配置 cookie_name：按站点名派生约定名（foms → foms_spa_lang），
		# 站点名也没配置则不读 cookie（不硬编码项目专有值）
		site_name = _field(website, 'name', None)
		if isinstance(site_name, str) and site_name.strip():
			cookie_name = '%s_spa_lang' % site_name.strip().lower()

	query_param = _field(section, 'query_param', FALLBACK_QUERY_PARAM)
	if isinstance(query_param, str):
		query_param = query_param.strip() or None

	default_lang = _normalize(_field(section, 'default', None), supported)
	if default_lang is None:
		default_lang = FALLBACK_LANG if FALLBACK_LANG in supported else supported[0]

	return {
		'cookie_name': cookie_name,
		'query_param': query_param,
		'default': default_lang,
		'supported': supported,
	}


def resolve_html_lang(request=None, config=None):
	"""按 cookie > query > 配置默认 求 html lang（纯函数，便于单测）。"""
	conf = html_lang_conf(config)
	supported = conf['supported']

	if request is not None and conf['cookie_name']:
		cookies = _field(request, 'cookies', None)
		if cookies is not None:
			try:
				raw = cookies.get(conf['cookie_name'])
			except Exception:
				raw = None
			v = _normalize(raw, supported)
			if v is not None:
				return v

	if request is not None and conf['query_param']:
		query = _field(request, 'query', None)
		if query is not None:
			try:
				raw = query.get(conf['query_param'])
			except Exception:
				raw = None
			if isinstance(raw, (list, tuple)):
				raw = raw[0] if raw else None
			v = _normalize(raw, supported)
			if v is not None:
				return v

	return conf['default']


def get_html_lang(request=None, config=None):
	"""逐请求取 html lang；配置不可读时仍返回保守默认（不抛异常、不中断渲染）。"""
	return resolve_html_lang(request, config)
