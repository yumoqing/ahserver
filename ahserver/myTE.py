import os
import codecs

from appPublic.Singleton import SingletonDecorator
from appPublic.jsonConfig import getConfig

from jinja2 import Template,Environment, BaseLoader, TemplateNotFound
from .serverenv import ServerEnv
from .url2file import Url2File, TmplUrl2File

class TmplLoader(BaseLoader, TmplUrl2File):
	def __init__(self, paths, indexes, subffixes=['.tmpl'], inherit=False):
		BaseLoader.__init__(self)
		TmplUrl2File.__init__(self,paths,indexes=indexes,subffixes=subffixes, inherit=inherit)
	
	# 无后缀模板名回退用的候选后缀：优先 loader 自身 subffixes
	# （config.website.processors 中 type=tmpl 的后缀，顺序即优先级），
	# 再保证覆盖 bricks UI（.ui，type=bui，由 BricksUIProcessor 走模板渲染）
	# 与经典模板（.tmpl）。去重保序。
	_EXTRA_SUBFFIXES = ('.ui', '.tmpl')

	def _candidate_subffixes(self):
		exts = []
		for ext in (getattr(self, 'subffixes', None) or []):
			if ext and ext not in exts:
				exts.append(ext)
		for ext in self._EXTRA_SUBFFIXES:
			if ext not in exts:
				exts.append(ext)
		return exts

	@staticmethod
	def _append_ext(name, ext):
		# 保留查询串：'/a?x=1' + '.ui' -> '/a.ui?x=1'
		if '?' in name:
			head, _, tail = name.partition('?')
			return head + ext + '?' + tail
		return name + ext

	def _existing_file(self, name):
		# url2file() 对解析不出的名字返回 None；os.path.isfile(None) 会抛
		# TypeError，故必须先判 None，且只对字符串做解析。
		if not isinstance(name, str) or not name:
			return None
		fp = self.url2file(name)
		if not fp or not isinstance(fp, str):
			return None
		if not os.path.isfile(fp):
			return None
		return fp

	def get_source(self,env: Environment,template: str):
		config = getConfig()
		coding = config.website.coding

		fp = self._existing_file(template)
		if fp is None and isinstance(template, str) and template:
			# 无后缀 URL 回退：依次尝试 template+ext，命中即用；
			# 全部失败则抛 TemplateNotFound（模板缺失 = 404，绝不 500）。
			for ext in self._candidate_subffixes():
				fp = self._existing_file(self._append_ext(template, ext))
				if fp is not None:
					break
		if fp is None:
			raise TemplateNotFound(template)
		mtime = os.path.getmtime(fp)
		with codecs.open(fp,'r',coding) as f:
			source =  f.read()
		return source,fp,lambda:mtime == os.path.getmtime(fp)

	def join_path(self,name, parent):
		return self.relatedurl(parent,name)

	def list_templates(self):
		return []


class TemplateEngine(Environment):
	def __init__(self,loader=None):
		Environment.__init__(self,loader=loader, enable_async=True)
		self.urlpaths = {}
		self.loader = loader
	
	def join_path(self,template: str, parent: str):
		return self.loader.join_path(template, parent)

	async def render(self,___name: str, **globals):
		t = self.get_template(___name,globals=globals)
		return await t.render_async(globals)
	
	async def renders(self, tmplstr, data):
		t = self.from_string(tmplstr)
		return await t.render_async(data)

def setupTemplateEngine():
	config = getConfig()
	subffixes = [ i[0] for i in config.website.processors if i[1] == 'tmpl' ]
	loader = TmplLoader(config.website.paths,
				config.website.indexes,
				subffixes,
				inherit=True)
	engine = TemplateEngine(loader)
	g = ServerEnv()
	g.tmpl_engine = engine

