import time
import uuid
from traceback import format_exc
from aiohttp_auth import auth
from aiohttp_auth.auth.ticket_auth import TktAuthentication
from os import urandom
from aiohttp import web
import aiohttp_session
# import aioredis
import redis.asyncio as redis
import base64
import binascii
import contextvars

from aiohttp_session import get_session, session_middleware, Session
from aiohttp_session.cookie_storage import EncryptedCookieStorage
from aiohttp_session.redis_storage import RedisStorage

from appPublic.jsonConfig import getConfig
from appPublic.dictObject import DictObject
from appPublic.rsawrap import RSA
from appPublic.log import info, debug, warning, error, critical, exception

# ---- 会话 Cookie 的 secure 取值（BUG-431 / CR-008 §A-2）----
# 优先级（pm 定死，不得自选）：
#   ① config.website.session_secure（显式 bool）优先；
#   ② 未配置：request.scheme == 'https'，反代场景以 X-Forwarded-Proto 首值为准；
#   ③ 无法判定（无 request / 异常）→ 回退 True（默认安全，禁止默认 False）。
SESSION_SECURE_DEFAULT = True
SESSION_SECURE_CONF_KEY = 'session_secure'
X_FORWARDED_PROTO = 'X-Forwarded-Proto'
_CURRENT_SESSION_REQUEST = contextvars.ContextVar(
	'ahserver_session_request', default=None)


def _conf_session_secure(conf):
	"""读 config.website.session_secure；未配置或类型不可判定时返回 None。"""
	try:
		v = getattr(getattr(conf, 'website', None), SESSION_SECURE_CONF_KEY)
	except Exception:
		return None
	if v is None:
		return None
	if isinstance(v, bool):
		return v
	if isinstance(v, str):
		s = v.strip().lower()
		if s in ('1', 'true', 'yes', 'on'):
			return True
		if s in ('0', 'false', 'no', 'off'):
			return False
		return None
	return bool(v)


def resolve_session_secure(request=None, conf=None):
	"""session cookie 的 secure 取值：全模块唯一实现，两处设置点同源。"""
	explicit = _conf_session_secure(conf)
	if explicit is not None:
		return explicit
	if request is not None:
		try:
			xfp = request.headers.get(X_FORWARDED_PROTO)
		except Exception:
			xfp = None
		if xfp:
			proto = str(xfp).split(',')[0].strip().lower()
			if proto in ('http', 'https'):
				return proto == 'https'
		try:
			return request.scheme == 'https'
		except Exception:
			return SESSION_SECURE_DEFAULT
	return SESSION_SECURE_DEFAULT


def resolve_session_cookie_flags(request=None, conf=None):
	"""session cookie 的 (secure, samesite) 组合：全模块唯一实现（BUG-431 / D-01）。

	浏览器规范（RFC6265bis）：SameSite=None 必须同时带 Secure，否则 Chromium
	直接丢弃该 cookie（真浏览器实测：secure=False + SameSite=None → 无 cookie 落库）。
	因此 samesite 由 secure 派生，不再单独硬编码：
	  secure is False -> samesite='Lax'（http 站点可用跨页导航保留登录态）
	  secure is True  -> samesite='None'（跨站/反代场景保持原有行为）
	调用点禁止另写判断，一律取本函数结果（构造点与 save_cookie 同源）。
	"""
	secure = resolve_session_secure(request, conf)
	return secure, ('None' if secure else 'Lax')


class _PerRequestSecureCookieStorage:
	"""把 session cookie 的 secure 从构造期固化改为按请求解析（BUG-431）。

	构造时传入的 secure 只是“无请求可判定”时的兜底值；真正写 cookie 时用
	save_session 登记的 request 重新取值（ctxvar，不跨请求串味）。
	save_cookie 是同步函数（内部无 await），临时替换 _cookie_params 不会与并发
	请求交错。其余 cookie 属性（httponly/samesite/path/domain）原样透传。
	"""
	session_conf = None

	def resolve_secure(self, request=None):
		return resolve_session_secure(request, getattr(self, 'session_conf', None))

	def resolve_flags(self, request=None):
		"""returns (secure, samesite) —— 唯一取值入口，见 resolve_session_cookie_flags。"""
		return resolve_session_cookie_flags(
			request, getattr(self, 'session_conf', None))

	async def save_session(self, request, response, session):
		token = _CURRENT_SESSION_REQUEST.set(request)
		try:
			return await super().save_session(request, response, session)
		finally:
			_CURRENT_SESSION_REQUEST.reset(token)

	def save_cookie(self, response, cookie_data, *, max_age=None):
		saved_params = self._cookie_params
		params = dict(saved_params)
		# secure 与 samesite 必须成对取值：secure=False 时 samesite 只能是 Lax，
		# 否则 SameSite=None + 无 Secure 会被浏览器整体丢弃（D-01）。
		params['secure'], params['samesite'] = self.resolve_flags(
			_CURRENT_SESSION_REQUEST.get())
		self._cookie_params = params
		try:
			return super().save_cookie(response, cookie_data, max_age=max_age)
		finally:
			self._cookie_params = saved_params


class SecureEncryptedCookieStorage(_PerRequestSecureCookieStorage,
								   EncryptedCookieStorage):
	pass


class CustomTktAuth(auth.SessionTktAuthentication):
	async def get_ticket(self, request):
		# 1. 优先尝试从你手动设置的缓存中取
		manual_ticket = request.get('WssCookies')
		if manual_ticket:
			return manual_ticket

		# 2. 如果没有，再走原有的 Headers/Cookies 逻辑
		return await super().get_ticket(request)
	def _get_ip(self, request):
		return request['client_ip']

	def _new_ticket(self, request, user_id):
		client_uuid = request.headers.get('client_uuid')
		ip = self._get_ip(request)
		valid_until = int(time.time()) + self._max_age
		return self._ticket.new(user_id, 
						valid_until=valid_until, 
						client_ip=ip, 
						user_data=client_uuid)

def get_client_ip(obj, request):
	return request['client_ip']

async def get_session_userinfo(request):
	d = await auth.get_auth(request)
	if d is None:
		return DictObject()
	ui = d.split(':')
	return DictObject(**{
		'userid':ui[0],
		'username':ui[1],
		'userorgid':ui[2]
	})
	
async def get_session_user(request):
	userinfo = await get_session_userinfo(request)
	return userinfo.userid

async def user_login(request, userid, username='', userorgid=''):
	ui = f'{userid}:{username}:{userorgid}'
	await auth.remember(request, ui)

async def user_logout(request):
	await auth.forget(request)

class MyRedisStorage(_PerRequestSecureCookieStorage, RedisStorage):
	def key_gen(self, request):
		key = request.headers.get('client_uuid')
		if not key:
			key = uuid.uuid4().hex
			return key
		if isinstance(key, str):
			key = key.encode('utf-8')
		key = binascii.hexlify(key)
		key = key.decode('utf-8')
		return key
		
	async def save_session(self, request: web.Request, 
					response: web.StreamResponse, 
					session: Session) -> None:
		# BUG-431：登记本次请求，供 save_cookie 按请求解析 secure
		token = _CURRENT_SESSION_REQUEST.set(request)
		try:
			key = session.identity
			if key is None:
				key = self.key_gen(request)
				self.save_cookie(response, key, max_age=session.max_age)
			else:
				if session.empty:
					self.save_cookie(response, "", max_age=session.max_age)
				else:
					key = str(key)
					self.save_cookie(response, key, max_age=session.max_age)

			data_str = self._encoder(self._get_session_data(session))
			await self._redis.set(
				self.cookie_name + "_" + key,
				data_str,
				ex=session.max_age,
			)
		finally:
			_CURRENT_SESSION_REQUEST.reset(token)

class AuthAPI:
	def __init__(self):
		self.conf = getConfig()

	def _session_secure(self, request=None):
		"""两处 session storage 设置点的同源取值入口（BUG-431 / CR-008 §A-2）。"""
		return resolve_session_secure(request, self.conf)

	def _session_cookie_flags(self, request=None):
		"""两处设置点的 (secure, samesite) 同源取值入口（BUG-431 / D-01）。"""
		return resolve_session_cookie_flags(request, self.conf)

	async def checkUserPermission(self, request, user, path):
		# print('************* checkUserPermission() use default one ****************')
		return True

	def getPrivateKey(self):
		if not hasattr(self,'rsaEngine'):
			self.rsaEngine = RSA()
			fname = self.conf.website.rsakey.privatekey
			self.privatekey = self.rsaEngine.read_privatekey(fname)
		return self.privatekey

	def rsaDecode(self,cdata):
		self.getPrivateKey()
		return self.rsaEngine.decode(self.privatekey,cdata)

	async def setupAuth(self,app):
		# setup session middleware in aiohttp fashion
		b = str(self.conf.website.port).encode('utf-8')
		cnt = 32 - len(b)
		secret = b + b'iqwertyuiopasdfghjklzxcvbnm12345'[:cnt]
		secure, samesite = self._session_cookie_flags()
		storage = SecureEncryptedCookieStorage(secret,
			secure=secure,		# BUG-431：config/scheme 驱动，见 resolve_session_secure
			samesite=samesite,	# BUG-431/D-01：由 secure 派生，False 时必为 Lax
			httponly=True,		# 安全建议：防止 XSS 攻击
			max_age=24*60*60  
		)
		if self.conf.website.session_redis:
			url = self.conf.website.session_redis.url
			# redis = await aioredis.from_url("redis://127.0.0.1:6379")
			redisdb = await redis.Redis.from_url(url)
			storage = MyRedisStorage(redisdb,
				secure=secure,		# BUG-431：config/scheme 驱动，见 resolve_session_secure
				samesite=samesite,	# BUG-431/D-01：由 secure 派生，False 时必为 Lax
				httponly=True,		# 安全建议：防止 XSS 攻击
				max_age=24*60*60  
			)
		# 两处设置点同源：storage 持有 conf，写 cookie 时按请求解析 secure
		storage.session_conf = self.conf
		aiohttp_session.setup(app, storage)

		# Create an auth ticket mechanism that expires after 1 minute (60
		# seconds), and has a randomly generated secret. Also includes the
		# optional inclusion of the users IP address in the hash
		session_max_time = 120
		session_reissue_time = 30
		if self.conf.website.session_max_time:
			session_max_time = self.conf.website.session_max_time
		if self.conf.website.session_reissue_time:
			session_reissue_time = self.conf.website.session_reissue_time
		
		policy = CustomTktAuth(secret, 
										session_max_time,
										reissue_time=session_reissue_time,
									   include_ip=True)

		# setup aiohttp_auth.auth middleware in aiohttp fashion
		# print('policy = ', policy)
		auth.setup(app, policy)
		app.middlewares.append(self.checkAuth)

	@web.middleware
	async def checkAuth(self,request, handler):
		t1 = time.time()
		path = request.path
		userinfo = await get_session_userinfo(request)
		user = userinfo.userid
		is_ok = await self.checkUserPermission(request, user, path)
		t2 = time.time()
		ip = get_client_ip(None, request)
		if is_ok:
			try:
				ret = await handler(request)
				t3 = time.time()
				if t3 - t1 > 1.0:
					debug(f'timecost=client({ip}) {user} access {path} cost {t3-t1:.3f}, ({t2-t1:.3f})')
				# Reissue ticket if needed (fix for StreamResponse not triggering process_response)
				from aiohttp_auth.auth.ticket_auth import _REISSUE_KEY
				if _REISSUE_KEY in request:
					policy = request.get('aiohttp_auth.policy')
					if policy and hasattr(policy, 'remember_ticket'):
						await policy.remember_ticket(request, request[_REISSUE_KEY])
				return ret
			except Exception as e:
				t3 = time.time()
				tb = format_exc()
				exception(f'Exception=client({ip}) {user} access {path} cost {t3-t1}, ({t2-t1}), except={e}\n{tb}')
				raise e
				
		if user is None:
			exception(f'timecost=client({ip}) {user} need login to access {path} ({t2-t1})')
			raise web.HTTPUnauthorized
		exception(f'timecost=client({ip}) {user} access {path} forbidden ({t2-t1})')
		raise web.HTTPForbidden()

	async def needAuth(self,path):
		return False

