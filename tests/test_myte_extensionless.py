"""BUG-421 / T-454 回归用例：TmplLoader.get_source 的无后缀模板回退。

覆盖：
  1. 有后缀命中（契约不变）
  2. 无后缀命中 .ui
  3. 无后缀且文件不存在 -> TemplateNotFound（不得 TypeError/NameError）
  4. 多后缀优先级按 loader.subffixes 顺序
  5. {% extends %} / join_path 仍正常
  6. 非模板处理器后缀（.json 等）不参与回退
  7. fp is None 分支不抛 TypeError
  8. get_source 三返回值契约不变
  9. 带查询串的无后缀名
 10. processorResource 无后缀回退语义未被改动（只读断言）
"""

import os
import re
import sys

import pytest
from jinja2 import TemplateNotFound

import ahserver.myTE as myTE


class _Website:
    coding = 'utf-8'


class _Config:
    website = _Website()


@pytest.fixture(autouse=True)
def _patch_config(monkeypatch):
    # get_source 只用 config.website.coding；不打桩就需要整站 config 文件
    monkeypatch.setattr(myTE, 'getConfig', lambda *a, **kw: _Config())


def _mkloader(root, subffixes=('.tmpl',), indexes=('index.ui',)):
    return myTE.TmplLoader([[str(root), '']], list(indexes),
                           list(subffixes), inherit=True)


def _write(root, name, text='<div>{{ who }}</div>'):
    p = root / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding='utf-8')
    return p


def test_with_suffix_hit(tmp_path):
    f = _write(tmp_path, 'page.ui', 'hello-{{ who }}')
    loader = _mkloader(tmp_path)
    source, filename, uptodate = loader.get_source(None, '/page.ui')
    assert source == 'hello-{{ who }}'
    assert filename == str(f)
    assert callable(uptodate) and uptodate() is True


def test_extensionless_hits_ui(tmp_path):
    f = _write(tmp_path, 'modcatalog/asset/list.ui', 'LIST-{{ who }}')
    loader = _mkloader(tmp_path)
    source, filename, uptodate = loader.get_source(None, '/modcatalog/asset/list')
    assert source == 'LIST-{{ who }}'
    assert filename == str(f)
    assert callable(uptodate)


def test_extensionless_missing_raises_template_not_found(tmp_path):
    _write(tmp_path, 'exists.ui')
    loader = _mkloader(tmp_path)
    with pytest.raises(TemplateNotFound):
        loader.get_source(None, '/no/such/page')


def test_extensionless_missing_is_not_typeerror_or_nameerror(tmp_path):
    loader = _mkloader(tmp_path)
    try:
        loader.get_source(None, '/nothing/here')
    except TemplateNotFound:
        pass
    except (TypeError, NameError) as e:  # pragma: no cover - 失败即回归
        pytest.fail(f'get_source 抛出了 {type(e).__name__}: {e}')


def test_multi_suffix_priority_follows_loader_order(tmp_path):
    _write(tmp_path, 'both.tmpl', 'FROM-TMPL')
    _write(tmp_path, 'both.ui', 'FROM-UI')
    # subffixes 首项 .tmpl 优先
    loader = _mkloader(tmp_path, subffixes=('.tmpl',))
    source, filename, _ = loader.get_source(None, '/both')
    assert source == 'FROM-TMPL'
    assert filename.endswith('both.tmpl')
    # 反转声明顺序 -> 优先 .ui
    loader2 = _mkloader(tmp_path, subffixes=('.ui', '.tmpl'))
    source2, filename2, _ = loader2.get_source(None, '/both')
    assert source2 == 'FROM-UI'
    assert filename2.endswith('both.ui')


def test_extends_and_join_path_still_work(tmp_path):
    _write(tmp_path, 'sub/base.ui', '<html>{% block body %}{% endblock %}</html>')
    _write(tmp_path, 'sub/child.ui',
           '{% extends "base.ui" %}{% block body %}child-{{ who }}{% endblock %}')
    loader = _mkloader(tmp_path)
    engine = myTE.TemplateEngine(loader)
    out = engine.from_string(
        '{% extends "sub/child.ui" %}{% block body %}'
        '{{ super() }}-x{% endblock %}').render(who='W')
    assert out == '<html>child-W-x</html>'
    # join_path 走 relatedurl：同级文件名解析
    assert loader.join_path('base.ui', '/sub/child.ui') == '/sub/base.ui'


def test_non_template_suffix_not_fallback_target(tmp_path):
    # 只有 .json（非模板后缀）：无后缀请求不得命中它
    _write(tmp_path, 'data.json', '{"a":1}')
    loader = _mkloader(tmp_path, subffixes=('.tmpl',))
    with pytest.raises(TemplateNotFound):
        loader.get_source(None, '/data')


def test_fp_none_branch_no_typeerror(tmp_path):
    loader = _mkloader(tmp_path)
    assert loader._existing_file('/nope') is None
    assert loader._existing_file(None) is None
    assert loader._existing_file('') is None
    assert loader._existing_file(123) is None
    with pytest.raises(TemplateNotFound):
        loader.get_source(None, None)


def test_get_source_contract_unchanged(tmp_path):
    _write(tmp_path, 'c.ui', 'x')
    loader = _mkloader(tmp_path)
    ret = loader.get_source(None, '/c')
    assert isinstance(ret, tuple) and len(ret) == 3
    source, filename, uptodate = ret
    assert isinstance(source, str) and isinstance(filename, str)
    assert callable(uptodate)
    # 签名仍为 (self, env, template)
    import inspect
    params = list(inspect.signature(myTE.TmplLoader.get_source).parameters)
    assert params == ['self', 'env', 'template']


def test_extensionless_with_querystring(tmp_path):
    f = _write(tmp_path, 'q.ui', 'QUERY')
    loader = _mkloader(tmp_path)
    source, filename, _ = loader.get_source(None, '/q?x=1')
    assert source == 'QUERY'
    assert filename == str(f)


def test_processor_resource_extensionless_fallback_kept():
    """只读断言：processorResource 的无后缀回退与 404 语义未被本次改动动过。"""
    here = os.path.dirname(os.path.abspath(myTE.__file__))
    path = os.path.join(here, 'processorResource.py')
    with open(path, encoding='utf-8') as f:
        src = f.read()
    assert 'Fallback: try adding processor extensions for extensionless URLs' in src
    assert 'candidate = self.url2file(str(request.path) + ext)' in src
    assert 'raise InvalidPathError(str(request.url))' in src
    # myTE 侧：旧的不判 None 的裸 isfile 判定必须已消除，改为 None 安全路径
    myte_src = open(os.path.join(here, 'myTE.py'), encoding='utf-8').read()
    assert 'fp = self._existing_file(template)' in myte_src
    assert 'if not isinstance(name, str) or not name:' in myte_src
    assert 'raise TemplateNotFound(template)' in myte_src