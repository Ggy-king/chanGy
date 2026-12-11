# -*- coding: utf-8 -*-
"""
缠论多品种预警 · 本地双向服务
- 一个端口(8000)：
    /pc            电脑列表页（17品种状态+统计；页面命名定稿 2026-10-27：
                   /pc=列表页 /pc/matrix=监控页 /pc/positions=持仓页 /pc/review=复盘页）
    /pc/detail     电脑单品种详情（?sym=MA2610）
    /m             手机预警列表
    /m/detail      手机单品种详情（?sym=MA2610）
    /ws            WebSocket 双向频道（带品种信号/消息）
- 后台每 15 分钟刷新全部品种，任一品种出现新分型买卖点即推送给所有在线设备
运行：py server.py   （或双击 启动预警服务.bat）
"""
import sys, os, time, asyncio, datetime as dt, socket, json, base64, threading, re
import requests
from collections import deque
from contextlib import asynccontextmanager

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, 'pylibs'))
sys.path.insert(0, _HERE)

# 屏蔽系统Anaconda里与pylibs numpy 2.x冲突的可选依赖（pyarrow/numexpr/bottleneck）
# 这些都是pandas的可选性能优化库，不影响核心功能
import types as _types
for _mod in ['pyarrow', 'pyarrow.lib', 'pyarrow.compute', 'numexpr', 'numexpr.interpreter', 'bottleneck', 'bottleneck.move']:
    if _mod not in sys.modules:
        _m = _types.ModuleType(_mod)
        setattr(_m, '__version__', '0.0.0')  # 动态挂属性，避免类型检查器误报
        sys.modules[_mod] = _m

import uvicorn
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Request
from fastapi.responses import FileResponse, JSONResponse

import engine, fees, backtest, trading_time, config, alert_manager

try:                                    # Agent 包（Phase 1：周复盘分析师），缺文件不致命
    from agent import llm as agent_llm, weekly_analyst as agent_weekly, tools as agent_tools
except Exception as _agent_err:
    print('[agent] 包加载失败，AI 分析不可用:', _agent_err)
    agent_llm = agent_weekly = agent_tools = None


# ==================== 日志落盘（用户定稿 2026-10-11） ====================
# print 原样输出到终端，同时抄写进 data/logs/server_YYYYMMDD.log。
# 跨天自动换新文件并清理 30 天前的旧文件——在写入时按日期判断，不用定时器，平时零开销。
class _TeeLog:
    KEEP_DAYS = 30

    def __init__(self, stream):
        self._stream = stream
        self._dir = os.path.join(_HERE, 'data', 'logs')
        self._date = None
        self._fh = None

    def _ensure(self):
        d = dt.date.today()
        if d != self._date:
            if self._fh:
                try:
                    self._fh.close()
                except Exception:
                    pass
            os.makedirs(self._dir, exist_ok=True)
            self._fh = open(os.path.join(self._dir, f'server_{d:%Y%m%d}.log'), 'a', encoding='utf-8')
            self._date = d
            self._prune()

    def _prune(self):
        try:
            cutoff = time.time() - self.KEEP_DAYS * 86400
            for fn in os.listdir(self._dir):
                if fn.startswith('server_') and fn.endswith('.log'):
                    p = os.path.join(self._dir, fn)
                    if os.path.getmtime(p) < cutoff:
                        os.remove(p)
        except Exception:
            pass

    def __getattr__(self, name):
        # 未显式实现的属性（isatty/encoding/fileno 等）透传给原终端，
        # 否则 uvicorn 等库访问 sys.stdout.isatty() 会崩（2026-10-11 启动报错）
        return getattr(self._stream, name)

    def isatty(self):
        return False

    def write(self, s):
        try:
            self._ensure()
            if self._fh:
                self._fh.write(s)
                self._fh.flush()
        except Exception:
            pass
        try:
            return self._stream.write(s)
        except Exception:
            return 0

    def flush(self):
        for f in (self._fh, self._stream):
            try:
                if f:
                    f.flush()
            except Exception:
                pass


sys.stdout = _TeeLog(sys.stdout)
sys.stderr = _TeeLog(sys.stderr)
from chanlun.pattern import fingerprint as pattern_fingerprint
from chanlun.zs import zs_trend as _zs_trend
import chanlun.pattern as _pattern_mod
import chanlun.qsq as _qsq

WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'web')
PORT = 8000
HISTORY_KEEP = 60


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(('8.8.8.8', 80))
        return s.getsockname()[0]
    except Exception:
        return '127.0.0.1'
    finally:
        s.close()


class Manager:
    def __init__(self):
        self.conns = []
        self.history = []
        self._seq = 0

    def devices(self):
        return [{'role': c['role'], 'name': c['name']} for c in self.conns]

    async def send(self, ws, msg):
        try:
            await ws.send_json(msg)
        except Exception:
            pass

    async def broadcast(self, msg, exclude=None):
        for c in list(self.conns):
            if c['ws'] is exclude:
                continue
            await self.send(c['ws'], msg)

    def remember(self, msg):
        self.history.append(msg)
        if len(self.history) > HISTORY_KEEP:
            self.history = self.history[-HISTORY_KEEP:]

    def remember_replace(self, msg):
        """同指纹的历史卡片原位更新（事件流延续触发时，保持首次推送时间不变）。"""
        fp = msg.get('fingerprint')
        for i, old in enumerate(self.history):
            if old.get('fingerprint') == fp:
                self.history[i] = msg
                return
        self.remember(msg)

    async def connect(self, ws, role):
        await ws.accept()
        self._seq += 1
        name = ('电脑端' if role == 'pc' else '手机端') + f"#{self._seq}"
        conn = {'ws': ws, 'role': role, 'name': name}
        self.conns.append(conn)
        await self.send(ws, {'type': 'init', 'role': role, 'name': name,
                             'devices': self.devices(),
                             'history': self.history[-30:]})
        await self.broadcast({'type': 'devices', 'devices': self.devices(),
                              'ts': time.time()}, exclude=ws)
        return conn

    def disconnect(self, conn):
        if conn in self.conns:
            self.conns.remove(conn)


manager = Manager()


async def do_refresh(broadcast=True):
    """刷新全部品种总览（页面数据靠它）。
    旧"分型买卖点 signal 推送"已停用（用户指示：被形态预警系统取代，设计文档 §5.5）。"""
    if broadcast:
        await manager.broadcast({'type': 'status', 'text': '正在刷新全部品种行情…', 'ts': time.time()})
    ov, _new_sigs = await engine.refresh_and_detect_all_async()
    if broadcast:
        await manager.broadcast({'type': 'overview', 'overview': ov, 'ts': time.time()})
    return ov, []


async def periodic():
    # 启动先拉一次并记录各品种信号基线（不把历史信号当新预警），完成后广播总览
    if not _MON['enabled']:
        print('[监控] 总开关为关：跳过启动基线拉取（预警/总览停用，看盘不受影响）')
    else:
        try:
            ov, _ = await engine.refresh_and_detect_all_async()
            await manager.broadcast({'type': 'overview', 'overview': ov, 'ts': time.time()})
        except Exception as e:
            print('initial refresh error:', e)
    while True:
        if not _MON['enabled']:
            await asyncio.sleep(3)   # 总开关关闭：空转零网络请求
            continue
        now = dt.datetime.now()
        nxt = now.replace(minute=(now.minute // 15) * 15, second=20, microsecond=0)
        if nxt <= now:
            nxt += dt.timedelta(minutes=15)
        await asyncio.sleep(max(5, (nxt - now).total_seconds()))
        try:
            if trading_time.is_trading_time():
                await do_refresh(broadcast=True)
            else:
                st = trading_time.trading_status()
                print(f'[periodic] {dt.datetime.now().strftime("%H:%M")} {st["reason"]}，跳过15分刷新')
        except Exception as e:
            print('periodic error:', e)


async def alert_loop():
    # 5 秒一轮（2026-11-04 甲醇 3402 下穿不响事故：30 秒点采样错过"瞬时打穿又收回"，
    # K线 low 已到 3401 而两轮采样点都在线上方。新浪批量一次请求 ~100ms，5s 无压力）
    await asyncio.sleep(5)
    while True:
        try:
            # 价格预警不归监控总开关管（用户定稿 2026-10-12）：看盘配套，永远跑
            if not trading_time.is_trading_time():
                await asyncio.sleep(10)
                continue
            loop = asyncio.get_event_loop()
            # 只拉设了预警线的品种：没设线就零请求（用户定稿 2026-10-11）。
            # 价格改走新浪hq（一次 HTTP 批量请求，线程池里跑），天勤长连接只服务
            # K 线监控，预警不再上去抢锁——新浪实时价与列表页同源（用户定稿 2026-10-11）
            syms = sorted({a['symbol'] for a in alert_manager.get_active_alerts()})
            if not syms:
                await asyncio.sleep(30)
                continue
            raw = await loop.run_in_executor(None, engine.get_quotes, syms)
            quotes = (raw or {}).get('quotes') or {}
            prices = {s: v['price'] for s, v in quotes.items()
                      if isinstance(v, dict) and v.get('price')}
            triggered = alert_manager.check_prices(prices)
            for a in triggered:
                msg = {'type': 'price_alert', 'id': a['id'], 'symbol': a['symbol'],
                       'name': a['name'], 'price': a['price'], 'direction': a['direction'],
                       'triggered_price': a['triggered_price'], 'triggered_at': a['triggered_at'],
                       'ts': time.time()}
                # remember 进 history：手机端 WS 断线（切后台被冻结）期间触发的预警，
                # 重连后从 init.history 补弹（2026-11-04，与 pattern_alert 同权）
                manager.remember(msg)
                await manager.broadcast(msg)
        except Exception as e:
            print('[alert_loop] error:', e)
        await asyncio.sleep(5)


# ==================== 留言自然语言设预警线（2026-11-04 手机端诉求：留言直说"甲醇4648"即设线，
# 不用说上穿下穿——按现价自动判；"取消甲醇"删线。解析失败/成功都回执 chat） ====================

_ALERT_PRICE_RE = re.compile(r'(\d{3,6}(?:\.\d+)?)(?!\s*(?:分钟|分|秒|小时|个点|点|%|手))')
_CANCEL_RE = re.compile(r'取消|撤销|删除|删掉|撤掉')
_DIR_UP_RE = re.compile(r'上穿|涨穿|涨到|突破|涨破|上破')
_DIR_DOWN_RE = re.compile(r'下穿|跌穿|跌到|跌破|下破')


def _parse_alert_text(text):
    """留言 → (symbol, name, price) 或 None（2026-11-04 单测 12 用例定稿）。
    品种锚点：中文名任意位置（"甲醇15分钟级别4648"）/ 合约代码（"MA3402"字母前缀+价格、
    "MA2701"完整合约号则价格取其后）；价格=锚点后第一个 ≥3 位数字，排除"15分钟/34个点/2%"类。"""
    if not text:
        return None
    low = text.lower()
    best = None          # (pos, contract, price)：取出现最早的一个锚点
    for c in config.CONTRACTS:
        got = None
        i = low.find(c['name'].lower())
        if i >= 0:
            pm = _ALERT_PRICE_RE.search(text, i + len(c['name']))
            if pm:
                got = (i, float(pm.group(1)))
        pfx = re.match(r'[A-Za-z]+', c['symbol']).group(0)
        num = re.search(r'\d+', c['symbol']).group(0)
        for m in re.finditer(re.escape(pfx) + r'\s?(\d{3,6})', text, re.IGNORECASE):
            n = m.group(1)
            if n == num:                          # 完整合约号"MA2701"：真正的价格在其后
                if got is None:
                    pm = _ALERT_PRICE_RE.search(text, m.end())
                    if pm:
                        got = (m.start(), float(pm.group(1)))
            elif got is None:                     # "MA3402"/"ma 3402"：数字即价格
                got = (m.start(), float(n))
        if got and (best is None or got[0] < best[0]):
            best = (got[0], c, got[1])
    if not best or not (100 <= best[2] <= 1000000):
        return None
    return best[1]['symbol'], best[1]['name'], best[2]


def _parse_alert_symbol(text):
    """留言 → (symbol, name)：只要品种不要价格（"取消甲醇"删线路径用）。"""
    if not text:
        return None
    low = text.lower()
    for c in config.CONTRACTS:
        if c['name'].lower() in low:
            return c['symbol'], c['name']
    for c in config.CONTRACTS:
        pfx = re.escape(re.match(r'[A-Za-z]+', c['symbol']).group(0))
        if re.search(pfx + r'\s?\d{3,4}', low):
            return c['symbol'], c['name']
    return None


async def _alert_reply(text):
    """电脑端口吻回执（进 history，手机断线重连也看得到）。"""
    msg = {'type': 'chat', 'text': text, 'from': 'pc', 'ts': time.time()}
    manager.remember(msg)
    await manager.broadcast(msg)


_KB_QA_RE = re.compile(
    r'买卖点|买点|卖点|背驰|背弛|中枢|级别|区间套|分型|线段|走势|趋势|盘整|金卡|'
    r'一类|二类|三类|一买|二买|三买|一卖|二卖|三卖|'
    r'什么是|是什么|啥意思|什么意思|怎么判|如何判|怎么用|什么叫|区别|定义|解释|'
    r'新闻|资讯|公告|报道|消息面|搜索|搜一下|查一下|查下|帮我查|https?://')


_FETCH_REG_CACHE = None   # fetch 外部工具注册表缓存：成功后复用；失败不缓存（下次留言重试，自愈）


def _fetch_registry_safe():
    """fetch 外部工具（MCP client 桥，v0.3）：成功缓存复用；失败返回 None 降级为纯知识库。
    在留言线程池里惰性初始化；并发竞态最多多拉一次清单，无害。"""
    global _FETCH_REG_CACHE
    if _FETCH_REG_CACHE is None:
        try:
            from mcp_server import client as mcp_client
            _FETCH_REG_CACHE = mcp_client.fetch_registry()
        except Exception as e:
            print(f'[kb_qa] fetch 工具不可用，本次仅知识库: {e}')
            return None
    return _FETCH_REG_CACHE


def _kb_qa_work(text, llm, tools):
    """留言问答（同步执行）：kb_search 检索知识库 + fetch 抓公开网页（可用时）→ 带出处回答。"""
    schemas, executors = tools.kb_qa_registry()
    ext = _fetch_registry_safe()
    if ext:
        from mcp_server import client as mcp_client
        schemas, executors = mcp_client.merge_registry(schemas, executors, *ext)
    system = ('你是缠论知识+资讯助理，有两类工具：'
              'kb_search 检索本地知识库（双层：缠论 108 课原文，出处=第几课；本系统私有口径——'
              '体系疑问结论/周复盘行动/术语表，出处=类别与日期）；'
              'fetch 抓取公开网页（需要具体 URL，你没有搜索引擎——没有合适网址时如实说'
              '"请给我一个具体网址或信息来源"，绝不要编造 URL）。'
              '回答只依据工具返回的片段并标注出处（课号 / 类别与日期 / URL）；'
              '查不到就如实说，不许凭印象编造。回答控制在 300 字以内，直接给结论，不要客套。')
    res = llm.chat_tools(system, [{'role': 'user', 'content': text}],
                         schemas, lambda n, a: executors[n](a))
    return res['text']


async def _chat_kb_qa(text):
    """留言问答入口：不是设线指令、且命中问答触发词（缠论概念/资讯查询）→ 检索+带出处回答。"""
    if not (agent_llm and agent_tools):
        return
    llm, tools = agent_llm, agent_tools     # 局部别名：Pylance 不做跨语句收窄
    try:
        if not llm.get_key():
            return
        await _alert_reply('📚 查询中…')
        ans = await asyncio.get_event_loop().run_in_executor(
            None, _kb_qa_work, text, llm, tools)
        await _alert_reply('📚 ' + ans[:900])
    except Exception as e:
        await _alert_reply(f'📚 知识库问答失败：{e}')


async def _chat_alert_hook(data):
    try:
        text = str(data.get('text') or '').strip()
        if not text:
            return
        hit = _parse_alert_text(text)
        if _CANCEL_RE.search(text):
            sym = _parse_alert_symbol(text)              # 取消只要品种，不用价格
            if not sym:
                return
            sym, name = sym
            n = 0
            for a in alert_manager.get_alerts():
                if a['symbol'] == sym and not a['triggered']:
                    alert_manager.remove_alert(a['id'])
                    n += 1
            await _alert_reply(f"🗑 已取消 {name} 的 {n} 条未触发预警线")
            return
        if not hit:
            if re.search(r'预警|提醒|报警|设线|警戒线', text):
                await _alert_reply("⚠️ 没认出预警线。请说「品种名+价格」，如「甲醇3402」；方向可用实时价自动判，也可明说「甲醇上穿3402」")
            elif _KB_QA_RE.search(text):
                await _chat_kb_qa(text)          # 留言知识问答（RAG 验证入口，2026-11-15）
            return
        sym, name, price = hit
        direction = None
        if _DIR_UP_RE.search(text):
            direction = 'up'
        elif _DIR_DOWN_RE.search(text):
            direction = 'down'
        loop = asyncio.get_event_loop()
        if direction is None:                            # 方向没明说 → 现价自动判（用户定稿 2026-11-04）
            raw = await loop.run_in_executor(None, engine.get_quotes, [sym])
            q = ((raw or {}).get('quotes') or {}).get(sym) or {}
            cur = q.get('price')
            if not cur:
                await _alert_reply(f"⚠️ {name} 现价获取失败（可能不在交易时段），预警线未设。可明说方向再试：「{name}上穿{price:g}」")
                return
            direction = 'up' if price > cur else ('down' if price < cur else None)
            if direction is None:
                await _alert_reply(f"⚠️ {name} {price:g} 与现价相同，分不出上穿下穿，请明说「{name}上穿{price:g}」")
                return
        for a in alert_manager.get_active_alerts():      # 同价同向去重
            if a['symbol'] == sym and abs(a['price'] - price) < 1e-9 and a['direction'] == direction:
                await _alert_reply(f"ℹ️ {name} {price:g} 的{'上穿' if direction == 'up' else '下穿'}线已存在，不重复设")
                return
        alert_manager.add_alert(sym, name, price, direction)
        await _alert_reply(f"✅ 已设 {name} {price:g} 预警线：{'上穿' if direction == 'up' else '下穿'}时报警"
                           f"{'（按现价自动判）' if not (_DIR_UP_RE.search(text) or _DIR_DOWN_RE.search(text)) else ''}。"
                           f"说「取消{name}」可删")
    except Exception as e:
        print('[chat_alert] 解析异常:', e)


# ==================== 背驰-V反 形态预警系统（docs/背驰反转形态预警系统设计.md §5/§9） ====================

_PATTERN_LABEL = {'30': '30秒', '1': '1分', '3': '3分', '5': '5分', '15': '15分',
                  '30m': '30分', '60': '60分', 'daily': '日线'}
_CELL_RANK = {'conf_a': 5, 'trig_b': 4, 'cand_a': 3, 'cand_b': 2, 'watch_a': 1, 'gone_b': 0, 'idle': 0}
_pattern_cells = {}      # (symbol, period) -> cell dict（监控页全量状态）
_pattern_reported = {}   # (symbol, period) -> set(结构指纹)，进程内去重
_qsq_cards = {}          # 区间套金卡（2026-11-04）：(symbol, side) -> card dict，只存 live/fired
# —— 顺大逆小影子打标（2026-10-23 对齐定稿）——
# _lv_trend: (symbol, period) -> 'up'/'down'，各周期扫描时由 engine.zs_trend 算好缓存。
# 映射单一父级别链：3→15、5→30m、15→60、30m→60；元组首位=打标用主参考，其余只进审计快照。
# 只打标不拦截（影子模式），逆才显示；父方向未知（重启空窗）不打标，宁可缺不误标。
_lv_trend = {}           # (symbol, period) -> {'v': 'up'/'down', 'ts': 写入时刻}
_TREND_TTL_MIN = {'3': 15, '5': 25, '15': 60, '30m': 120, '60': 240}   # 4倍扫描间隔：超龄视为未知


def _lv_trend_get(sym, pq):
    """带新鲜度守卫的父方向读取（2026-10-26 白糖逆15复盘）：扫描静默失败时旧方向
    会被无限期沿用误标——超龄一律视为未知不打标（宁可缺不误标）。"""
    e = _lv_trend.get((sym, pq))
    if not e:
        return None
    if time.time() - e['ts'] > _TREND_TTL_MIN.get(pq, 120) * 60:
        return None
    return e['v']
_PARENT_OF = {'3': ('15', '30m'), '5': ('30m', '15'), '15': ('60',), '30m': ('60',)}
_PARENT_LAB = {'15': '15', '30m': '30', '60': '60'}


def _parent_tag(sym, period, side):
    """子信号相对唯一父级别的影子标签：逆才给字（如'逆30'），顺/未知给 None。"""
    chain = _PARENT_OF.get(period)
    pq = chain[0] if chain else None
    if not pq:
        return None
    tr = _lv_trend_get(sym, pq)
    if not tr:
        return None
    my = 'up' if side == 'long' else 'down'
    if my == tr:
        return None
    return '逆' + _PARENT_LAB.get(pq, pq)


def _parent_dirs(sym, period):
    """父级别方向快照（审计统计备用，v2 选父级别/判拦截都用它）：15/30/60 有算过才带。"""
    out = {}
    for pq in _PARENT_OF.get(period, ()):
        tr = _lv_trend_get(sym, pq)
        if tr:
            out[{'15': 'parent_15', '30m': 'parent_30', '60': 'parent_60'}[pq]] = tr
    return out


def _parent_state(sym, period, side):
    """格子角标用：只给一个字（顺/逆）。父方向未知 → None。"""
    chain = _PARENT_OF.get(period)
    pq = chain[0] if chain else None
    if not pq:
        return None
    tr = _lv_trend_get(sym, pq)
    if not tr:
        return None
    my = 'up' if side == 'long' else 'down'
    return '顺' if my == tr else '逆'


async def _backfill_parent_tags():
    """老卡回填（2026-10-23 顺大逆小）：快照恢复的旧事件没有 ptag/parent_* 字段。
    用当前K线序列在每张卡的触发时刻截断父级别笔序列重算中枢方向（历史近似：
    截断时刻仍在进行中的笔不计入）。一次性后台任务：每 (品种,父级别) 只拉一次行情，
    做完落盘即止；之后的新事件走 _apply_pattern 正常路径，本任务不再有任何开销。"""
    await asyncio.sleep(25)          # 等基线扫描与行情连接稳定
    if not _MON['enabled']:          # 监控总开关为关：与 keepwarm 同一原则，零行情拉取
        print('[ptag回填] 监控关闭，跳过回填')
        return
    try:
        # 覆盖所有映射周期的老卡：基线期产生的信号父级别可能尚未缓存（ptag=None），
        # 且"按事件时刻截断重算"本就比拿当前方向套历史更准——每次启动全量重算，幂等自愈
        need = [m for m in _pattern_events
                if m.get('period') in _PARENT_OF and m.get('side')]
        if not need:
            print('[ptag回填] 无需回填（无映射周期的老卡）')
            return
        pairs = {}
        for m in need:
            for pq in _PARENT_OF[m['period']]:
                pairs.setdefault((m['symbol'], pq), None)
        for (sym, pq) in list(pairs):
            try:
                pairs[(sym, pq)] = await asyncio.to_thread(
                    engine.bi_series, sym, pq, 1000, _pattern_bi_conf)
            except Exception as e:
                print(f'[ptag回填] {sym} {pq} 拉数失败：{str(e)[:80]}')
        n = 0
        for m in need:
            try:
                t = dt.datetime.fromisoformat(str(m.get('trigger_time') or m.get('time')))
            except Exception:
                continue
            dirs = {}
            for pq in _PARENT_OF[m['period']]:
                bl = pairs.get((m['symbol'], pq)) or []
                trunc = [b for b in bl
                         if b.get('end_datetime') and _to_dt(b['end_datetime']) <= t]
                if len(trunc) < 3:
                    continue
                tr = _zs_trend(trunc)
                if tr:
                    dirs[pq] = tr
            if not dirs:
                continue
            for pq, tr in dirs.items():
                m[{'15': 'parent_15', '30m': 'parent_30', '60': 'parent_60'}[pq]] = tr
            chain = _PARENT_OF[m['period']]
            tr0 = dirs.get(chain[0])
            if tr0:
                my = 'up' if m.get('side') == 'long' else 'down'
                m['ptag'] = None if my == tr0 else '逆' + _PARENT_LAB.get(chain[0], chain[0])
            n += 1
        if n:
            # 顺手刷新现存格子的顺逆角标（基线期父方向可能还没缓存，此处自愈）并广播
            for key, cell in list(_pattern_cells.items()):
                if not cell.get('side'):
                    continue
                old = (cell.get('ptag'), cell.get('pstate'))
                cell['ptag'] = _parent_tag(key[0], key[1], cell['side'])
                cell['pstate'] = _parent_state(key[0], key[1], cell['side'])
                if (cell.get('ptag'), cell.get('pstate')) != old:
                    asyncio.ensure_future(manager.broadcast(
                        {'type': 'pattern_state', 'cell': cell, 'ts': time.time()}))
            _pattern_save_snapshot()
            print(f'[ptag回填] 完成：{n}/{len(need)} 张老卡已补方向标签（刷新页面可见）')
        else:
            print('[ptag回填] 老卡均无法回填（截断后笔不足），跳过')
    except Exception as e:
        print(f'[ptag回填] 异常终止：{str(e)[:120]}')


def _to_dt(v):
    if isinstance(v, str):
        try:
            return dt.datetime.fromisoformat(v)
        except Exception:
            return None
    return v
# 事件流容量规划（用户定稿 2026-10-15）：容量必须 ≥ 两个交易日的推送量。
# 曾用 100 时 3 天窗口的转移事件总数已顶满（~100），FIFO 挤压 + 形态A全量重放复活
# 造成入队序与触发时间序脱节——焦煤5分确认卡（触发时间居中）反被当"最老"挤掉
# （2026-10-15 事故）。定稿双保险：
#   1) 容量 300（观测单日 ~60-100 条，两日 ~140-200，300 给足余量，正常永远满不了）；
#   2) 真满员时按触发时间淘汰最老卡（不是 FIFO）——与展示语义自洽：
#      页面只看回看窗口，最老的卡本来就接近自然淡出，中间的卡永远安全。
# _event_day_stats 每日统计真实推送量（存快照），一周后按"两日峰值"回检容量。
# 客户端 EVTS 裁剪上限需同步 ≥ 此值（pc_matrix.html）。
_EVENT_CAP = 300
_pattern_events = deque()   # 满员淘汰由 _evict_oldest_event 手动执行（按触发时间）
_event_day_stats = {}     # 'YYYY-MM-DD' -> 当日新入流事件条数（存快照持久化）
_event_stat_day = None


def _count_event_push():
    """每日推送量统计（容量规划用）：新卡片入流时调用，跨天时打印前一日总量。"""
    global _event_stat_day
    d = dt.date.today().isoformat()
    _event_day_stats[d] = _event_day_stats.get(d, 0) + 1
    if _event_stat_day is not None and _event_stat_day != d:
        print(f'[事件流统计] {_event_stat_day} 新事件 {_event_day_stats.get(_event_stat_day, 0)} 条'
              f'（容量=两个交易日推送量，当前上限 300）')
    _event_stat_day = d
    if len(_event_day_stats) > 15:   # 只留最近两周，防无限增长
        for k in sorted(_event_day_stats)[:-15]:
            _event_day_stats.pop(k, None)


def _evict_oldest_event():
    """满员淘汰（用户定稿 2026-10-15）：按触发时间删最老卡，不按入队序 FIFO。
    Why: 形态A重放会把被挤掉的老卡复活插到队尾，入队序早已不代表新旧；
    按触发时间淘汰与展示语义自洽——最老的卡最接近回看窗口边缘，本就该先走。"""
    if len(_pattern_events) < _EVENT_CAP:
        return
    oldest = min(_pattern_events, key=lambda m: str(m.get('trigger_time') or m.get('time') or ''))
    for i, m in enumerate(_pattern_events):
        if m is oldest:
            del _pattern_events[i]
            break
    print(f"[事件流] 容量 {_EVENT_CAP} 满，按触发时间淘汰最老卡："
          f"{oldest.get('symbol')} {oldest.get('period')} {oldest.get('pattern')} "
          f"{oldest.get('trigger_time')}")
_pattern_ready = False   # 首轮静默：只建基线不推送（§5.2）
_snapshot_done = False   # 启动机会快照只推一次
_snapshot_msgs = []      # 静默基线扫描期间收集的新鲜事件（快照用）

# 笔六开关：监控跟随详情页⚙面板（localStorage cl_bi_conf），进监控页时前端同步过来。
# 变更后静默重扫全量（~18s/85单元）并重推机会快照；调试期频繁改动也只在实际进页面时才触发。
# 持久化到 data/pattern_bi_conf.json：重启后立即用上次的笔配置（否则监控用默认配置算笔，
# 与用户详情页图上黄线（自定义配置，笔数差一倍）对不上——成笔判定全错位（2026-10-13）。
_PATTERN_BI_CONF_FILE = os.path.join(_HERE, 'data', 'pattern_bi_conf.json')
_pattern_bi_conf = dict(engine.BI_CONF_DEFAULT)
try:
    with open(_PATTERN_BI_CONF_FILE, encoding='utf-8') as _f:
        _pattern_bi_conf.update(json.load(_f))
except Exception:
    pass

# 反向中枢否定开关（2026-10-14，监控页⚙声音设置面板控制，默认关）：
# 开=A类结构被反向脱离区间的新中枢否定后作废重算；持久化 data/pattern_flags.json
_PATTERN_FLAGS_FILE = os.path.join(_HERE, 'data', 'pattern_flags.json')
try:
    with open(_PATTERN_FLAGS_FILE, encoding='utf-8') as _f:
        _pf = json.load(_f)
    _pattern_mod.OPP_ZS_KILL = bool(_pf.get('opp_zs_kill'))
    _pattern_mod.CONF_ZONE_KILL = bool(_pf.get('conf_zone_kill'))
    _m = str(_pf.get('a3_diver_mode') or 'strict')
    _pattern_mod.A3_DIVER_MODE = _m if _m in ('strict', 'bars', 'fusion') else 'strict'
except Exception:
    pass


def _coerce_bi_conf(raw):
    """前端 biConf（字符串值，如 '1'/'0'/'normal'/'strict'）→ 引擎笔配置（正确类型）。"""
    conf = dict(engine.BI_CONF_DEFAULT)
    if not isinstance(raw, dict):
        return conf
    for k in conf:
        if raw.get(k) is None:
            continue
        v = raw[k]
        if isinstance(conf[k], bool):
            conf[k] = str(v).lower() in ('1', 'true')
        else:
            conf[k] = str(v)
    return conf


# ==================== 指纹去重集合（防无限增长，用户定稿 2026-10-11） ====================
# 指纹格式 pattern|p1|p2 不含时间，无法从指纹本身判断新旧 → 加一层 _DatedSet
# 记录每个指纹的入库日期，每天（写入时按日期判断，不用定时器）清理 30 天前的旧指纹。
# 近期事件流里仍存在的指纹不清理（防止"延续触发"被误清后重复推卡）。
class _DatedSet(set):
    def __init__(self, iterable=()):
        super().__init__(iterable)
        self._dates = {}   # fingerprint -> 'YYYY-MM-DD' 入库日期

    def add(self, fp):
        super().add(fp)
        self._dates[fp] = dt.date.today().isoformat()


_fp_prune_date = None


def _prune_reported(keep_days=30):
    global _fp_prune_date
    today = dt.date.today().isoformat()
    if _fp_prune_date == today:
        return
    _fp_prune_date = today
    cutoff = (dt.date.today() - dt.timedelta(days=keep_days)).isoformat()
    recent = {ev.get('fingerprint') for ev in _pattern_events}
    n = 0
    for rep in _pattern_reported.values():
        if not isinstance(rep, _DatedSet):
            continue
        for fp in [f for f, d in rep._dates.items() if d < cutoff and f not in recent]:
            rep._dates.pop(fp, None)
            rep.discard(fp)
            n += 1
    if n:
        print(f'[pattern] 指纹清理：移除 {keep_days} 天前的旧指纹 {n} 条')


# ==================== 事件快照落盘（用户定稿 2026-10-11） ====================
# 增删改查全在内存做（快），JSON 只是定期把内存抄一份到磁盘：重启后恢复事件流
# （24h 卡片不丢、首次发现时间不重置）和去重指纹（重启后旧结构不会被当新事件重推）。
# 文件永远只有一份、事件最多 100 条（deque 上限），不会越存越多，无需按时间清理。
_PATTERN_SNAPSHOT_FILE = os.path.join(_HERE, 'data', 'pattern_snapshot.json')


def _pattern_save_snapshot():
    try:
        os.makedirs(os.path.dirname(_PATTERN_SNAPSHOT_FILE), exist_ok=True)
        data = {
            'saved_at': dt.datetime.now().isoformat(timespec='seconds'),
            'days_back': _pattern_days_back,
            'events': list(_pattern_events),
            'day_stats': dict(_event_day_stats),   # 每日推送量统计（容量规划回检用）
            'reported': {f'{s}|{p}': sorted(rep) for (s, p), rep in _pattern_reported.items()},
            'reported_dates': {f'{s}|{p}': dict(getattr(rep, '_dates', {}))
                               for (s, p), rep in _pattern_reported.items()},
            # 区间套金卡活卡（2026-11-04，只增字段）：跨重启恢复等待中的锚定卡
            'qsq': {f'{s}|{d}': c for (s, d), c in _qsq_cards.items()},
        }
        tmp = _PATTERN_SNAPSHOT_FILE + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, _PATTERN_SNAPSHOT_FILE)
    except Exception as e:
        print('[pattern] 事件快照保存失败:', e)


def _pattern_load_snapshot():
    global _pattern_days_back, _event_day_stats, _event_stat_day
    try:
        if not os.path.exists(_PATTERN_SNAPSHOT_FILE):
            return
        with open(_PATTERN_SNAPSHOT_FILE, 'r', encoding='utf-8') as f:
            data = json.load(f)
        if data.get('days_back') in (2, 3):
            _pattern_days_back = int(data['days_back'])   # 重启后窗口设置不丢
        if isinstance(data.get('day_stats'), dict):       # 每日推送量统计恢复（跨天打印不丢历史日）
            _event_day_stats = {k: v for k, v in data['day_stats'].items() if isinstance(v, int) and v > 0}
            if _event_day_stats:
                _event_stat_day = sorted(_event_day_stats)[-1]
        _ok_syms = {c['symbol'] for c in config.monitor_contracts()}
        for ev in data.get('events', []):
            sym = str(ev.get('symbol') or '')
            if sym and sym not in _ok_syms:
                continue   # 合约换月后旧合约历史事件不复活（2026-10-14 生猪2611→2701 残留事故）
            fp = str(ev.get('fingerprint') or '')
            if sym and fp and not fp.startswith(sym + '|'):
                ev['fingerprint'] = f'{sym}|{ev.get("period", "")}|{fp}'   # 旧快照指纹迁移（2026-10-12 加前缀）
            _pattern_events.append(ev)
        for k, fps in (data.get('reported') or {}).items():
            s, _, p = k.rpartition('|')
            if s and s not in _ok_syms:
                continue   # 旧合约去重指纹同步丢弃
            rep = _DatedSet(fps)
            rep._dates = dict((data.get('reported_dates') or {}).get(k, {}))
            _pattern_reported[(s, p)] = rep
        for k, c in (data.get('qsq') or {}).items():   # 区间套金卡活卡恢复（只恢复 live）
            s, _, d = k.rpartition('|')
            if s and s in _ok_syms and isinstance(c, dict) and c.get('state') == 'live':
                _qsq_cards[(s, d)] = c
        if _pattern_events:
            print(f'[pattern] 已恢复事件快照：{len(_pattern_events)} 条事件'
                  f'（{data.get("saved_at")} 保存），去重指纹已同步恢复')
    except Exception as e:
        print('[pattern] 事件快照恢复失败（按冷启动处理）:', e)


_pattern_load_snapshot()


def _push_rescan_task():
    async def _rescan():
        global _pattern_ready, _snapshot_done
        if not _MON['enabled']:
            # 总开关关闭（用户 2026-10-14 bug 报告）：打开监控页会同步本机笔配置并走到这里，
            # 关就是关——只保存配置并标记待重建，绝不拉数；下次开启监控时 pattern_loop
            # 见 _pattern_ready=False 自动重建基线（顺带解决"关监控还偷偷重扫 18 秒"）
            _pattern_ready = False
            _snapshot_done = False
            print('[pattern] 总开关为关：跳过静默重扫（配置已保存，开启监控时自动重建基线）')
            return
        _pattern_ready = False          # 静默重建基线（新配置下历史指纹全部作废）
        _snapshot_done = False
        await _pattern_scan_once(False)
        _pattern_ready = True
        await _push_startup_snapshot()  # 重推当前机会快照
        _pattern_save_snapshot()        # 重建后事件/指纹可能变化，同步落盘
    return asyncio.ensure_future(_rescan())


async def _pattern_scan_once(push, periods=None):
    global _snapshot_msgs
    if not push:
        _snapshot_msgs = []   # 每轮静默基线扫描重新收集
    periods = periods or config.PATTERN_PERIODS
    # 大级别先扫（2026-10-23 顺大逆小）：父级别方向先入缓存，子级别信号打标才拿得到值，
    # 否则基线期 3/5分信号会全部打不出标（60→30m→15→5→3）
    periods = sorted(periods, key=lambda p: -{'3': 3, '5': 5, '15': 15, '30m': 30, '60': 60}.get(p, 0))
    # 点击插队（2026-10-26）：用户兜底等待过的品种本轮排最先登记，其余保持原顺序
    try:
        _prio_syms = {k[0] for k in engine.tq.TqData().take_priority()}
    except Exception:
        _prio_syms = set()
    _cl = config.monitor_contracts()
    if _prio_syms:
        _cl = sorted(_cl, key=lambda c: 0 if engine.tq.to_tq_symbol(c['symbol']) in _prio_syms else 1)
    for c in _cl:
        sym, name = c['symbol'], c['name']
        for period in periods:
            key = (sym, period)
            rep = _pattern_reported.setdefault(key, _DatedSet())
            try:
                # 线程池里跑（fetch+算笔是同步阻塞），避免卡住事件循环
                snap = await asyncio.get_event_loop().run_in_executor(
                    None, engine.pattern_snapshot, sym, period, rep, _pattern_bi_conf)
            except Exception:
                continue   # 掐线重连窗口/空数据 → 跳过该单元本轮，下轮自然恢复
            try:
                # 中枢序列方向入缓存（顺大逆小）：zs_trend 挂在快照外层，_apply_pattern 拿的是内层 result
                if snap.get('zs_trend') in ('up', 'down'):
                    _lv_trend[(sym, period)] = {'v': snap['zs_trend'], 'ts': time.time()}
                await _apply_pattern(sym, name, period, snap['result'], push,
                                     snap.get('bi_tail'))
                # 区间套金卡（2026-11-04）：3分快照就绪后对本品种活卡做锚定重放
                if period == '3':
                    try:
                        await _qsq_scan_sym(sym, name, snap, push)
                    except Exception as e:
                        print('[qsq] scan', sym, 'error:', e)
            except Exception as e:
                print(f'[pattern] apply {sym} {period} error:', e)
    _fade_pattern_cells()


def _pattern_brief(pattern, ev):
    """标准缠论话术（不含品种/级别前缀），一个关键价格。
    用户术语：A类=背驰反转（候选=突破 / 确认=回调笔确立，即二买进场关注）；
    B类=三买卖点（候选=突破+幅度过滤 / 触发=回调笔成立未碰5，即进场关注）。"""
    p = pattern
    if p == 'VREV_LONG':
        return f"突破 <b>{ev['p2']:g}</b> · A类候选（等回调确认二买）"
    if p == 'VREV_SHORT':
        return f"跌破 <b>{ev['p2']:g}</b> · A类候选（等反抽确认二卖）"
    if p == 'VREV_CONF_LONG':
        return f"回调笔确立 <b>{ev['price']:g}</b> · A类确认（二买进场关注）"
    if p == 'VREV_CONF_SHORT':
        return f"回调笔确立 <b>{ev['price']:g}</b> · A类确认（二卖进场关注）"
    if p == '3BUY_CAND':
        return f"三买候选 · 回踩不破 <b>{ev['p1']:g}</b> 确认（幅度 {ev.get('ratio', '?')}×）"
    if p == '3SELL_CAND':
        return f"三卖候选 · 反抽不破 <b>{ev['p1']:g}</b> 确认（幅度 {ev.get('ratio', '?')}×）"
    if p == '3BUY_TRIG':
        return f"三买触发 · 回踩不破 <b>{ev['p1']:g}</b>（进场关注）"
    if p == '3SELL_TRIG':
        return f"三卖触发 · 反抽不破 <b>{ev['p1']:g}</b>（进场关注）"
    return f"{p} @ {ev.get('price', ''):g}"


def _pattern_text(name, period, ev):
    return f"{name} {_PATTERN_LABEL.get(period, period)} {_pattern_brief(ev['pattern'], ev)}"


def _fmt_time_str(time_val):
    """ISO 时间字符串 → 'MM-DD HH:MM'（前端直接显示，避免各页 fmtTime 兼容问题）。"""
    try:
        t = dt.datetime.fromisoformat(str(time_val))
        return t.strftime('%m-%d %H:%M')
    except Exception:
        return ''


_PATTERN_SCAN_DAYS = 3    # 扫描保留：固定最近 3 个交易日（最大回看档），展示时按用户选择再筛
_pattern_days_back = 3    # 用户选的展示窗口（2/3 个交易日，不含今天）；监控页「回看」按钮控制


def _window_start(days_back=None):
    """事件保留窗口起点：今天不算，往前推 days_back 个交易日，从那天 0 点起。
    交易日直接查 trading_time 日历（akshare+本地缓存，跨年自动重拉），
    不做任何夜盘归属/交易时长换算——日历一刀切，零歧义。"""
    import trading_time as tt
    if days_back is None:
        days_back = _PATTERN_SCAN_DAYS
    d = dt.date.today()
    found = 0
    while found < days_back and (dt.date.today() - d).days < 45:
        d -= dt.timedelta(days=1)
        if tt.is_trading_day(d):
            found += 1
    return dt.datetime.combine(d, dt.time(0, 0))


def _outside_show_window(e):
    """展示窗口过滤（仅矩阵接口返回时用）：早于用户选的回看起点
    （2/3 个交易日 0 点）的事件不返回。扫描底仓固定 3 天，与此互不影响。"""
    try:
        t = dt.datetime.fromisoformat(str(e.get('trigger_time') or e.get('time') or ''))
        if t.tzinfo is not None:
            t = t.replace(tzinfo=None)
        return t < _window_start(_pattern_days_back)
    except Exception:
        return False


def _is_stale_structure(time_str):
    """【仅用于推送区/事件流】触发时刻早于扫描保留窗口（固定最近 3 个交易日，
    不含今天，0 点起卡）的推送视为历史——固定 3 天做最大底仓，展示窗口
    （2/3 天）在矩阵接口返回时再筛，切换无需重扫。
    格子（矩阵）不用此函数——格子上永远实时显示状态机的当前阶段，无任何时间过滤。
    解析失败按新鲜处理。"""
    try:
        t = dt.datetime.fromisoformat(str(time_str))
        if t.tzinfo is not None:
            t = t.replace(tzinfo=None)
        return t < _window_start(_PATTERN_SCAN_DAYS)
    except Exception:
        return False


def _pick_active(result):
    """从多空两侧评估结果里挑矩阵格子该显示的状态（优先级 > 时间新）。
    格子=实时状态：观察/候选/确认（A）与候选/触发（B）都是真实阶段，无任何时间过滤
    （阶段终止只由状态机规则决定：破背驰点作废/离开确认分型区域/结构重建）。
    _is_stale_structure 仅用于推送区/事件流（§5.5），不要在这里调用。"""
    best = None
    for side in ('long', 'short'):
        st = result[side]
        if st['state'] == 'idle' or not st['struct']:
            continue
        s = st['struct']
        item = {'state': st['state'], 'side': side, 'struct': s,
                'price': s['p3'], 'time': s['t3'], 'pattern': None, 'fp': None}
        if st['state'] == 'cand_a':
            item['pattern'] = 'VREV_LONG' if side == 'long' else 'VREV_SHORT'
        elif st['state'] == 'conf_a':
            item['pattern'] = 'VREV_CONF_LONG' if side == 'long' else 'VREV_CONF_SHORT'
        elif st['state'] == 'cand_b':
            item['pattern'] = '3BUY_CAND' if side == 'long' else '3SELL_CAND'
        elif st['state'] == 'trig_b':
            item['pattern'] = '3BUY_TRIG' if side == 'long' else '3SELL_TRIG'
        if st['fired']:
            ev = st['fired'][-1]   # 最新事件为准（价格/时间/指纹）
            item.update({'pattern': ev['pattern'], 'price': ev['price'],
                         'time': ev['time'], 'fp': ev['fingerprint'], 'ratio': ev.get('ratio')})
        else:
            if item['pattern']:
                item['fp'] = pattern_fingerprint(item['pattern'], s)
        key = (_CELL_RANK[st['state']], str(s.get('t3', '')))
        if best is None or key > best[0]:
            best = (key, item)
    return best[1] if best else None


# ---- 成笔判定（2026-10-13 用户定稿）：确认/触发卡的 未成笔/已成笔 徽标，
# 按"图上最新笔"判（engine.pattern_snapshot 的 bi_tail = 完成笔+进行中笔，
# 与详情页黄线画法一致）——黄线画出来就算成笔，不等锁死确认；延伸/被吃跟着最新状态走。


def _bi_formed_in_tail(bi_tail, side, t3, p2):
    """图上成笔判定（用户定稿 2026-10-13：按最新的笔算，图上能画出来就是成立）。
    回调笔特征 = 起点时刻不早于结构锚 t3 且 起点价越过 p2（A类的回调笔起点=
    突破笔端点必破 p2；B类回调笔起点=7 点本身，p2=6 恒成立）。
    t3 之后、突破之前可能有同方向的震荡笔（起点价不越 p2）→ 用起点价排除。
    时间匹配与 merged 坐标无关 → 重启后历史卡照样能翻转。"""
    a3 = str(t3 or '')
    if not a3 or p2 is None:
        return False
    try:
        p2f = float(p2)
    except (TypeError, ValueError):
        return False
    if side == 'long':    # 回调向下笔，起点=突破高点 > p2
        return any(b.get('d') == 'down' and str(b.get('st') or '') >= a3
                   and float(b.get('sp')) > p2f for b in (bi_tail or []))
    return any(b.get('d') == 'up' and str(b.get('st') or '') >= a3
               and float(b.get('sp')) < p2f for b in (bi_tail or []))


async def _upsert_event_card(msg):
    """事件卡片：同指纹已存在 → 原位更新（保留首次时间，时间线刷新，广播 update 类型）；
    不存在 → 新建。端点没变化不广播（进行中笔每轮重评会重复产出同一事件）。
    用户定稿 2026-10-08：候选/确认无优先级、纯时间序；延续触发只更新卡片不另开新卡。"""
    fp = msg.get('fingerprint')
    dup_idx = [i for i, old in enumerate(_pattern_events) if old.get('fingerprint') == fp]
    if dup_idx:
        # 历史遗留：多级别单元同指纹曾各自入队（快照收集期不去重所致），清掉多余条目只留第一个
        for j in sorted(dup_idx[1:], reverse=True):
            del _pattern_events[j]
        old = _pattern_events[dup_idx[0]]
        if old.get('time') == msg.get('time') and old.get('price') == msg.get('price') \
                and bool(old.get('bi_formed')) == bool(msg.get('bi_formed')):
            return                     # 端点没变且成笔状态没变，无需更新
        msg['first_time'] = old.get('first_time') or old.get('time')
        msg['type'] = 'pattern_alert_update'
        _pattern_events[dup_idx[0]] = msg
        manager.remember_replace(msg)
        await manager.broadcast(msg)
        return
    msg['first_time'] = msg.get('time')
    _evict_oldest_event()
    _count_event_push()
    _pattern_events.append(msg)
    manager.remember(msg)
    await manager.broadcast(msg)


async def _apply_pattern(sym, name, period, result, push, bi_tail=None):
    key = (sym, period)
    old = _pattern_cells.get(key)
    now = time.time()

    # —— 1) fired 事件 → pattern_alert 消息（§5.3）——
    _psec = engine._TQ_PERIOD.get(period, 900)
    for side in ('long', 'short'):
        for ev in result[side]['fired']:
            if _is_stale_structure(ev.get('time')):
                continue   # 超过24h交易时长的历史事件不进推送区
            # 触发时刻 = 端点K线的完结时刻（开始时刻+周期）——用户定稿：排序/展示
            # 都用触发时刻，不用K线开始时刻（60分K线21:00开始→22:00才触发→标22:00）
            try:
                _trig = str(dt.datetime.fromisoformat(str(ev['time'])) + dt.timedelta(seconds=_psec))
            except Exception:
                _trig = str(ev.get('time') or '')
            _conf = 'CONF' in ev['pattern'] or 'TRIG' in ev['pattern']   # 确认/触发卡：带成笔状态
            _formed = _conf and _bi_formed_in_tail(bi_tail, side, ev.get('t3'), ev.get('p2'))
            msg = {'type': 'pattern_alert', 'pattern': ev['pattern'],
                   'kind': 'A' if ev['pattern'].startswith('VREV') else 'B',
                   'side': 'long' if 'LONG' in ev['pattern'] or 'BUY' in ev['pattern'] else 'short',
                   'symbol': sym, 'name': name, 'period': period,
                   'price': ev['price'], 'time': ev['time'], 'trigger_time': _trig,
                   'time_str': _fmt_time_str(ev['time']),
                   'p1': ev['p1'], 'p2': ev['p2'], 'p3': ev['p3'],
                   't1': ev.get('t1'), 't2': ev.get('t2'), 't3': ev.get('t3'),
                   'bi_span': ev.get('bi_span'), 'ratio': ev.get('ratio'),
                   'bi_formed': bool(_formed),
                   'brief': _pattern_brief(ev['pattern'], ev),
                   # 指纹带 symbol|period（2026-10-12）：纯 pattern|p1|p2 会让不同周期/品种
                   # 的同锚结构撞车（实测甲醇3分与15分同指纹互相覆盖事件卡，卡片"消失"）
                   'fingerprint': f'{sym}|{period}|{ev["fingerprint"]}',
                   'text': _pattern_text(name, period, ev), 'ts': time.time(),
                   'first_time': ev['time']}   # 快照重建时首检时刻≈触发时刻（内存流不丢首次显示）
            # 顺大逆小影子打标（2026-10-23）：ptag=逆才给字；parent_* 只进审计/快照，v2 统计用
            msg['ptag'] = _parent_tag(sym, period, msg['side'])
            msg.update(_parent_dirs(sym, period))
            # 区间套金卡（2026-11-04 定稿）：15分 A类确认/B类触发 = 3分锚定前提。
            # 前提笔 = 本事件回调笔（bi_tail 里端点价=事件价的反向笔），其起点=锚点。
            if period == '15' and bi_tail and (
                    'VREV_CONF' in ev['pattern'] or 'TRIG' in ev['pattern']):
                _qsq_on_premise(sym, name, ev, bi_tail)
            if push:
                await _upsert_event_card(msg)
            else:
                # 基线期（push=False）：重发事件若已有卡片 → 静默原位更新（不广播不响铃）。
                # 否则会被 _push_startup_snapshot 按"指纹已存在"丢弃——重启后成笔翻转
                # 与延续时间全部丢失，卡片永久卡在旧状态（2026-10-13 纸浆/VC 卡死事故）。
                dup = next((m for m in _pattern_events
                            if m.get('fingerprint') == msg['fingerprint']), None)
                if dup is not None:
                    if (dup.get('bi_formed') != msg.get('bi_formed')
                            or dup.get('time') != msg.get('time')
                            or dup.get('price') != msg.get('price')):
                        msg['first_time'] = dup.get('first_time') or dup.get('time')
                        for _i, _m in enumerate(_pattern_events):
                            if _m is dup:
                                _pattern_events[_i] = msg
                                break
                        manager.remember_replace(msg)
                else:
                    _snapshot_msgs.append(msg)   # 全新事件：收集后由快照统一推送

    # —— 2) 格子状态推导（§9.3 消退/钉住规则；历史告警在 _pick_active 内已过滤）——
    act = _pick_active(result)
    new_state = act['state'] if act else 'idle'
    if old and old['state'] == 'cand_b' and new_state == 'idle':
        new_state, act = 'gone_b', None          # B 类候选作废：短暂显示
    if old and old['state'] == 'gone_b' and new_state == 'gone_b' and now - old['ts'] > 600:
        new_state, act = 'idle', None            # 10 分钟后自动回 idle

    cell = {'symbol': sym, 'name': name, 'period': period, 'state': new_state,
            'side': act['side'] if act else None, 'ts': now,
            'ptag': _parent_tag(sym, period, act['side']) if act else None,   # 影子标签随格子实时刷新
            'pstate': _parent_state(sym, period, act['side']) if act else None}   # 顺/逆单字（格子角标）
    if act:
        s = act['struct']
        cell.update({'pattern': act.get('pattern'), 'price': act.get('price'),
                     'time': act.get('time'), 'p1': s['p1'], 'p2': s['p2'], 'p3': s['p3'],
                     't1': s.get('t1'), 't2': s.get('t2'), 't3': s.get('t3'),   # 结构三点时刻（详情页画结构区间用）
                     'fp': act.get('fp'), 'ratio': act.get('ratio')})
    if old and old['state'] == new_state and old.get('side') == cell.get('side') \
            and old.get('fp') == cell.get('fp') and old.get('price') == cell.get('price'):
        return                                    # 无变化不广播
    _pattern_cells[key] = cell
    await manager.broadcast({'type': 'pattern_state', 'cell': cell, 'ts': time.time()})


# ==================== 区间套金卡（2026-11-04 用户定稿） ====================
# 15分 A类确认/B类触发 → 3分从回调笔起点锚定重算（起始笔过滤），等 3分同向 A类确认。
# 纯逻辑在 chanlun/qsq.py（历史验证 validate_qjt.py v3：374 锚点报卡 28 张，MFE/MAE≈2.3:1）。

def _qsq_on_premise(sym, name, ev, bi_tail):
    """15分确认/触发事件 → 创建/替换该 (sym, side) 的金卡前提。
    前提笔 = bi_tail 中端点价=事件价的反向笔（确认=回调笔），其起点=3分锚点。"""
    pat = ev['pattern']
    side = 'long' if ('LONG' in pat or 'BUY' in pat) else 'short'
    opp_dir = 'down' if side == 'long' else 'up'
    ep = float(ev['price'])
    cb = next((b for b in reversed(bi_tail or [])
               if b.get('d') == opp_dir and b.get('ep') is not None
               and abs(float(b['ep']) - ep) < 1e-6), None)
    if cb is None:
        return
    kind_anchor = 'conf' if 'VREV_CONF' in pat else 'trig_b'
    key = (sym, side)
    fp = f'{sym}|15|{ev["fingerprint"]}'
    old = _qsq_cards.get(key)
    if old and old.get('premise_fp') == fp:
        return                          # 同一前提（延续重评）不重复建卡
    _qsq_cards[key] = {
        'sym': sym, 'name': name, 'side': side, 'kind_anchor': kind_anchor,
        'premise_fp': fp, 'premise_pattern': pat,
        'premise_price': ep, 'premise_time': str(ev.get('time') or ''),
        'anchor_t': str(cb.get('st') or ''), 'anchor_p': float(cb.get('sp')),
        'kill_p': float(ev['p3']) if kind_anchor == 'conf' else float(ev['p1']),
        'state': 'live', 'cand_pushed': False, 'created_ts': time.time(),
    }
    try:
        _pattern_save_snapshot()
    except Exception:
        pass
    print(f'[qsq] 金卡前提 {sym} {side} {kind_anchor} 锚={_qsq_cards[key]["anchor_p"]:g} '
          f'@{_qsq_cards[key]["anchor_t"][:16]}')


def _qsq_msg(card, pattern, price, time_str, brief, fingerprint):
    """金卡事件消息（kind='Q' 金色，前端 popup_cards/pc_matrix 已支持）。"""
    try:
        _trig = str(dt.datetime.fromisoformat(str(time_str)) + dt.timedelta(seconds=180))
    except Exception:
        _trig = str(time_str)
    return {'type': 'pattern_alert', 'pattern': pattern, 'kind': 'Q',
            'side': card['side'], 'symbol': card['sym'], 'name': card['name'],
            'period': '3', 'price': price, 'time': time_str, 'trigger_time': _trig,
            'time_str': _fmt_time_str(time_str),
            'anchor_p': card['anchor_p'], 'anchor_t': card['anchor_t'],
            'premise': card.get('premise_pattern'),
            'brief': brief, 'text': f"{card['name']} {brief}",
            'fingerprint': fingerprint, 'ts': time.time(),
            'first_time': time_str, 'bi_formed': False}


async def _qsq_push(msg, push):
    """金卡推送：live 走 _upsert_event_card（弹卡+响铃管线复用）；基线期静默入快照。"""
    if push:
        await _upsert_event_card(msg)
        return
    dup = next((m for m in _pattern_events
                if m.get('fingerprint') == msg['fingerprint']), None)
    if dup is not None:
        if dup.get('time') != msg.get('time') or dup.get('price') != msg.get('price'):
            msg['first_time'] = dup.get('first_time') or dup.get('time')
            msg['type'] = 'pattern_alert_update'
            for _i, _m in enumerate(_pattern_events):
                if _m is dup:
                    _pattern_events[_i] = msg
                    break
            manager.remember_replace(msg)
    else:
        _snapshot_msgs.append(msg)


async def _qsq_scan_sym(sym, name, snap, push):
    """3分扫描轮：对该品种所有活卡做锚定重放，推候选/确认，落死卡。"""
    cards = [(k, c) for k, c in _qsq_cards.items() if k[0] == sym and c.get('state') == 'live']
    if not cards:
        return
    bis3, merged3, raw3 = snap.get('bis'), snap.get('merged'), snap.get('raw')
    if bis3 is None or merged3 is None or raw3 is None:
        return
    for key, card in cards:
        r = _qsq.eval_card(card, raw3, merged3, bis3)
        outcome = r.get('outcome')
        if outcome == 'confirm':
            card['cand_pushed'] = True     # 确认同轮到位时不再单推候选
            card['state'] = 'fired'
            await _qsq_push(_qsq_msg(
                card, '金卡确认', r.get('fire_price'), r.get('fire_time'),
                f"区间套确认 · 3分A类确认（第{r.get('fire_bi_n')}笔）· 锚 {card['anchor_p']:g}（15分"
                f"{'A类确认' if card['kind_anchor'] == 'conf' else 'B类触发'}后）",
                f"{sym}|q3|conf|{card['premise_fp']}"), push)
            _qsq_cards.pop(key, None)
        elif outcome in ('dead_break', 'dead_kill', 'expired'):
            if card.get('cand_pushed'):
                await _qsq_push(_qsq_msg(
                    card, '金卡作废', card.get('premise_price'),
                    r.get('fire_time') or card.get('premise_time'),
                    f"金卡作废 · {r.get('reason') or ''}",
                    f"{sym}|q3|cand|{card['premise_fp']}"), push)
            _qsq_cards.pop(key, None)
        elif r.get('cand_bi_n') and not card.get('cand_pushed'):
            card['cand_pushed'] = True
            await _qsq_push(_qsq_msg(
                card, '金卡候选', card.get('premise_price'), r.get('cand_time'),
                f"区间套候选 · 3分走出中枢（第{r['cand_bi_n']}笔）· 等 3分A类确认",
                f"{sym}|q3|cand|{card['premise_fp']}"), push)


def _fade_pattern_cells():
    """24h 自动淡化 fired/conf；gone_b 10 分钟后回 idle（§9.3）。"""
    now = time.time()
    for key, cell in list(_pattern_cells.items()):
        expire = {'gone_b': 600}.get(cell['state'])   # 格子上所有状态实时显示，唯一例外=作废态短暂过渡
        if expire and now - cell['ts'] > expire:
            cell = {'symbol': cell['symbol'], 'name': cell['name'], 'period': cell['period'],
                    'state': 'idle', 'side': None, 'ts': now}
            _pattern_cells[key] = cell
            asyncio.ensure_future(manager.broadcast({'type': 'pattern_state', 'cell': cell, 'ts': now}))


async def _push_startup_snapshot():
    """静默基线扫描收集到的新鲜事件（候选+确认，均在回看窗口内）按时间升序统一推送。
    不做候选/确认取舍——事件流全量入 deque(100)，监控页按页签裁剪（全部50/确认40）。"""
    global _snapshot_done, _snapshot_msgs
    if _snapshot_done:
        return
    _snapshot_done = True
    # 按触发时刻升序（前端再按触发时刻排序展示，新事件置顶）
    _snapshot_msgs.sort(key=lambda m: str(m.get('trigger_time') or m.get('time') or ''))
    seen = {}
    for msg in _snapshot_msgs:
        # 同指纹去重（指纹已带 symbol|period → 只挡同一单元的重复推送，不同级别各留各卡）
        fp = msg.get('fingerprint')
        old = seen.get(fp)
        if old is None or str(msg.get('trigger_time') or msg.get('time') or '') > str(old.get('trigger_time') or old.get('time') or ''):
            seen[fp] = msg
    for msg in seen.values():
        if any(m.get('fingerprint') == msg.get('fingerprint') for m in _pattern_events):
            continue   # 事件流已有同指纹卡片，不重复入队
        _evict_oldest_event()
        _count_event_push()
        _pattern_events.append(msg)
        manager.remember(msg)
        await manager.broadcast(msg)
    _snapshot_msgs = []


# 各级别扫描间隔（分钟）：按挂钟对齐（当天第 N 分钟 % 间隔 == 0 才拉该级别），
# 重启不会累积计数；15 分级别在 :00/:15/:30/:45 拉，与 3/5 的对齐点重合时同一轮内各自只拉一次
_PERIOD_SCAN_MIN = {'3': 3, '5': 5, '15': 15, '30m': 30, '60': 60}
_last_scan_minute = {}    # period -> 上次扫描的 minute_of_day（防同一分钟内 30s tick 重复拉）


_SESSION_CLOSE_MIN = (11 * 60 + 30, 15 * 60, 23 * 60, 2 * 60 + 30)   # 各时段真实收盘（分钟）
_last_catchup = None       # (日期, 收盘分钟) 防同一次收盘重复收尾
_baseline_ts = 0.0         # 基线完成时刻（刚跑完基线就无需收尾，数据相同）
_last_loop_ts = None       # 上一轮循环时刻（检测停摆：合盖休眠超 4 分钟 → 恢复后立即补扫）
_in_sess_prev = False      # 上一轮循环的交易时段状态（检测时段开启边缘 → 开盘预热摸一次连接）

# ============ 监控总开关（用户定稿 2026-10-12，语义 10-12 修正）============
# 只管"形态监控"：pattern_loop（矩阵卡片）+ periodic（总览预警信号）。
# 价格预警(alert_loop)与手续费刷新(fees)是看盘配套，不归它管、永远运行。
# 开机保持关闭则形态监控不启动；运行时可在监控页设置切换，看盘不受影响。
_MON_FILE = os.path.join(_HERE, 'data', 'monitor_switch.json')
def _monitor_enabled():
    try:
        with open(_MON_FILE, encoding='utf-8') as f:
            return bool(json.load(f).get('enabled', True))
    except Exception:
        return True
_MON = {'enabled': _monitor_enabled()}
def _monitor_save():
    try:
        with open(_MON_FILE, 'w', encoding='utf-8') as f:
            json.dump({'enabled': _MON['enabled']}, f)
    except Exception as e:
        print('[监控开关] 保存失败:', e)


# ============ 收盘战报（用户 2026-10-15：每个时段收盘后终端打印当日小结，续启动菜单的仪式感）============
_SESSION_LABEL = {690: '上午盘', 900: '日盘', 1380: '夜盘', 150: '夜盘尾场'}

def _print_session_report(close_min):
    """时段收盘战报：当日事件统计 + 确认/触发清单 + 持仓判决 + 今日平仓记录。
    由 pattern_loop 的收尾扫描分支调用（收盘+3分钟，数据含最后一根K线后打印）。"""
    C, Y, G, R, B, D, RST = '\033[96m', '\033[33m', '\033[32m', '\033[91m', '\033[1m', '\033[2m', '\033[0m'
    today = dt.date.today().isoformat()
    label = _SESSION_LABEL.get(close_min, f'{close_min // 60:02d}:{close_min % 60:02d}')

    # —— 当日事件统计 ——
    new_n = _event_day_stats.get(today, 0)
    flow_n = len(_pattern_events)
    trig = [m for m in _pattern_events
            if str(m.get('trigger_time') or '').startswith(today)
            and ('CONF' in (m.get('pattern') or '') or 'TRIG' in (m.get('pattern') or ''))]
    trig.sort(key=lambda m: str(m.get('trigger_time') or ''))

    # —— 持仓判决（与前端同一套格子推导，终端简版）——
    pos_lines = []
    try:
        for p in _positions_load():
            long = '买' in (p.get('entry') or '')
            my_side = 'long' if long else 'short'
            cell = _pattern_cells.get((p.get('symbol'), p.get('period'))) or {}
            st, side = cell.get('state') or 'idle', cell.get('side')
            opp = bool(side) and side != my_side
            if opp and st == 'conf_a':
                mark, mc = '⚠ 离场预警（反向A类确认）', R
            elif opp and st == 'trig_b':
                mark, mc = '⛔ 反向触发（无条件全平）', R
            elif opp and st in ('cand_a', 'cand_b'):
                mark, mc = '🟡 反向候选（观察）', Y
            elif st in ('conf_a', 'trig_b'):
                mark, mc = '⬆ 同向确认（可升级关注）', G
            elif st in ('cand_a', 'cand_b', 'watch_a'):
                mark, mc = '🟢 结构延续中', G
            else:
                mark, mc = '🟢 监控中', G
            lv = {'3': '3分', '5': '5分', '15': '15分', '30m': '30分', '60': '60分'}.get(p.get('period'), p.get('period'))
            pos_lines.append(f'     · {p.get("name")} {lv} {"多单" if long else "空单"}'
                             f'（{str(p.get("open_time") or "")[:11]}进场）  {mc}{mark}{RST}')
        if not pos_lines:
            pos_lines.append(f'     {D}（当前无持仓）{RST}')
    except Exception as e:
        pos_lines.append(f'     {D}（持仓读取失败: {e}）{RST}')

    # —— 今日平仓记录（history.json 同步数据）——
    close_lines = []
    try:
        with open(_HISTORY_FILE, encoding='utf-8') as f:
            hist = json.load(f).get('history', [])
        for h in hist:
            if not str(h.get('close_iso') or '').startswith(today):
                continue
            pnl = str(h.get('close_pnl') or '')
            pc = G if pnl.startswith('+') else (R if pnl.startswith('-') else D)
            close_lines.append(f'     · {h.get("name")} {h.get("entry")}→{h.get("exit") or "平仓"}'
                               f'  {h.get("close_result")}  {pc}{pnl}{RST}  {D}{h.get("close_time")}{RST}')
        close_lines.reverse()   # 最近的在前
    except Exception:
        pass

    print(f'\n  {B}{"═" * 52}{RST}')
    print(f'  📊 {B}{today[5:]} {label}收盘战报{RST}')
    print(f'  {D}{"─" * 52}{RST}')
    print(f'  今日新事件 {B}{new_n}{RST} 张 │ 事件流 {B}{flow_n}{RST}/300 │ 确认·触发 {B}{len(trig)}{RST} 条')
    if trig:
        for m in trig[-8:]:
            tt = str(m.get('trigger_time') or '')[11:16]
            kind = 'A类' if m.get('kind') == 'A' else 'B类'
            sd = '空头' if m.get('side') == 'short' else '多头'
            pn = (m.get('pattern') or '')
            if kind == 'A类':
                name = '确认' if 'CONF' in pn else '触发'
            else:
                name = ('三买' if 'BUY' in pn else '三卖') + ('确认' if 'CONF' in pn else '触发')
            print(f'     · {m.get("name")} {m.get("period")} {kind}{sd}{name}  {D}{tt}{RST}')
    else:
        print(f'     {D}（今日暂无确认/触发）{RST}')
    print(f'  🚗 持仓 {len(pos_lines)} 笔：' if pos_lines and pos_lines[0] != f'     {D}（当前无持仓）{RST}' else '  🚗 持仓：')
    for ln in pos_lines:
        print(ln)
    print(f'  📋 今日平仓：')
    if close_lines:
        for ln in close_lines[:6]:
            print(ln)
    else:
        print(f'     {D}（今日无平仓记录）{RST}')
    print(f'  {D}{"═" * 52}{RST}\n')


async def pattern_loop():
    """形态监视主循环（§5.2/§5.4 + 用户节奏要求）：
    交易时段每 30s 醒来检查挂钟——3 分级别每 3 分钟、5 分每 5 分钟、15/30/60 各按自己的
    分钟倍数对齐拉取（重合时刻同一序列只拉一次）。
    时段收尾扫描（用户定稿 2026-10-11）：收盘 3 分钟后补扫一轮全级别——各品种"收盘最后一根
    K 线"的数据到达时序有竞争，23:00 整收线的单元可能在对齐扫描轮漏发（白糖60 事件），收尾补齐。
    窗口 [收盘+3min, 收盘+5min)，落在 trading_time 的 5 分钟缓冲内（11:35/15:05/23:59/02:35）。
    节假日/非交易时段：只在启动后拉一遍基线（矩阵有数据可看），之后完全停止拉取，
    每分钟只检查一次是否进入交易时段——开市自动恢复，期间零网络请求。
    停摆恢复（用户定稿 2026-10-11）：循环空闲间隔超 4 分钟（合盖休眠/系统挂起，正常只睡
    30s/60s）→ 恢复后立即补扫全级别，不等各自主对齐点（否则 3 分最多等 3 分钟、
    30 分要等 30 分钟、60 分等 1 小时）。阈值 4 分钟 > 最小级别 3 分钟，短断片由各级别
    自己的对齐点自愈，不触发全扫。"""
    global _pattern_ready, _last_catchup, _baseline_ts, _last_loop_ts, _in_sess_prev
    await asyncio.sleep(15)   # 等服务与其他初始化就绪
    while True:
        try:
            if not _MON['enabled']:
                await asyncio.sleep(3)   # 总开关关闭：不扫描不拉行情，看盘不受影响
                continue
            now = dt.datetime.now()
            gap = _last_loop_ts is not None and (now - _last_loop_ts).total_seconds() > 240
            _prune_reported()   # 每天首次进入循环时清一次 30 天前的旧指纹（日期判断，非定时器）
            in_sess = trading_time.is_trading_time()
            if in_sess and not _in_sess_prev:
                # 时段开启边缘（08:55/13:25/20:55/00:00，含提前5分钟窗）：
                # 天勤连接跨长休市（周末/隔夜）已死，先摸一个品种强制重连，
                # 把"死亡判定→重建→重新订阅→等历史块"的成本消化在开盘前的窗口里，
                # 而不是 09:00 第一波扫描+用户点击的排队里（2026-10-26 周一开盘拥堵复盘：
                # 85单元+17品种同时撞死连接，详情接口 5-8s/请求，约15分钟才自愈）。
                # 08:55 属于交易时段定义内，不违反"非交易时段完全不摸连接"的定稿。
                try:
                    w0 = time.time()
                    await asyncio.get_event_loop().run_in_executor(
                        None, lambda: engine.fetch_kline(config.CONTRACTS[0]['symbol'], 900, data_length=30))
                    print(f'[pattern_loop] {now:%H:%M} 时段开启预热完成（{time.time()-w0:.1f}s），连接就绪')
                except Exception as e:
                    print(f'[pattern_loop] {now:%H:%M} 时段开启预热失败（首轮扫描会自然重试）:', e)
            _in_sess_prev = in_sess
            if in_sess:
                if not _pattern_ready:
                    # 启动基线：全级别立即扫一遍（否则 60 分级别要等下一个整点，矩阵空窗太长），
                    # 之后进入挂钟对齐节奏；基线静默不推送
                    await _pattern_scan_once(False)
                    _pattern_ready = True
                    _baseline_ts = time.time()
                    await _push_startup_snapshot()
                    _pattern_save_snapshot()
                    print(f'[pattern_loop] {dt.datetime.now():%H:%M} 启动基线扫描完成，进入挂钟对齐节奏')
                elif gap:
                    print(f'[pattern_loop] {now:%H:%M} 停摆恢复（间隔超 4 分钟），立即补扫全级别')
                    await _pattern_scan_once(True)
                    _pattern_save_snapshot()
                    # 标记本轮已扫过的级别，避免紧跟的对齐点重复拉同一轮
                    for period in config.PATTERN_PERIODS:
                        iv = _PERIOD_SCAN_MIN.get(period)
                        if iv and now.minute % iv == 0:
                            _last_scan_minute[period] = now.hour * 60 + now.minute
                else:
                    # —— 时段收尾扫描：收盘 +3 分钟补一轮全级别，补齐"最后一根K线"漏发 ——
                    # 刚跑完基线（5 分钟内）则跳过：数据相同，补扫是冗余
                    nmin = now.hour * 60 + now.minute
                    for c in _SESSION_CLOSE_MIN:
                        if c + 3 <= nmin < c + 5 and _last_catchup != (now.date().isoformat(), c) \
                                and time.time() - _baseline_ts > 300:
                            _last_catchup = (now.date().isoformat(), c)
                            print(f'[pattern_loop] {now:%H:%M} 时段收尾扫描（{c//60:02d}:{c%60:02d} 收盘补齐，全级别）')
                            await _pattern_scan_once(True)
                            _pattern_save_snapshot()
                            try:
                                _print_session_report(c)   # 收盘战报（数据含最后一根K线后再打印）
                            except Exception as e:
                                print('[收盘战报] 打印失败:', e)
                            try:
                                await asyncio.to_thread(_save_daily_audit)   # 日审计快照存档（内含 fees.load/审计CPU，2026-10-26 丢线程）
                            except Exception as e:
                                print('[复盘] 日审计快照失败:', e)
                            break
                    mod = now.hour * 60 + now.minute
                    due = []
                    for period in config.PATTERN_PERIODS:
                        iv = _PERIOD_SCAN_MIN.get(period)
                        if iv and mod % iv == 0 and _last_scan_minute.get(period) != mod:
                            _last_scan_minute[period] = mod
                            due.append(period)
                    if due:
                        await _pattern_scan_once(True, periods=due)
                        _pattern_save_snapshot()
                await asyncio.sleep(30)
            else:
                # 节假日/非交易时段：启动后只拉一遍基线（矩阵有数据可看），之后零拉取
                if not _pattern_ready:
                    await _pattern_scan_once(False)
                    _pattern_ready = True
                    _baseline_ts = time.time()
                    await _push_startup_snapshot()
                    print(f'[pattern_loop] {dt.datetime.now():%H:%M} 非交易时段基线就绪，'
                          f'停止定时拉取，等待开市自动恢复')
                elif gap:
                    # 停摆横跨收盘/休市（如 22:50 合盖 23:05 打开）：补扫一轮，
                    # 覆盖休眠期间收盘的最后K线
                    print(f'[pattern_loop] {now:%H:%M} 停摆恢复（非交易时段），补扫一轮全级别')
                    await _pattern_scan_once(True)
                    _pattern_save_snapshot()
                await asyncio.sleep(60)   # 非交易时段每分钟只查一次是否开市（不发任何数据请求）
            _last_loop_ts = dt.datetime.now()   # 一轮工作全部完成才更新——gap 度量空闲间隔，
            # 耗时长的扫描不会误判成停摆（否则会级联触发一轮又一轮全扫）
        except Exception as e:
            print('[pattern_loop] error:', e)
            await asyncio.sleep(30)


# ==================== 主力合约自动切换（2026-11-23 用户定稿） ====================
# 规则：天勤主连(KQ.m@品种) 的 underlying_symbol = 当前主力（持仓量最大原则，同花顺/文华同款）。
# 与 config 不一致 → 连续两轮检查一致才切换（防移仓期抖动）；该品种有持仓 → 暂缓（平仓后自动切）。
# 切换动作：改 config.py 对应行 + 内存 CONTRACTS/CONTRACT_MAP 同步 + contracts.json 推 Gitee（手机端自动跟随）。
_dominant_candidate = {}   # 品种前缀(大写) -> {'sym': 新合约, 'seen': 连续确认次数}


def _product_prefix(symbol):
    """'MA2701' -> 'MA'（品种前缀，大写）。"""
    return re.sub(r'[0-9]+', '', str(symbol)).upper()


def _expand_contract_digits(digits):
    """郑商所3位年月('705') -> 4位('2705')：首位=年份末位，后两位=月份，取最近的未来。"""
    d = str(digits)
    if len(d) == 4:
        return d
    yl, mm = int(d[0]), int(d[1:])
    now = dt.datetime.now()
    best = None
    floor = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    for y in range(now.year - 1, now.year + 4):
        if y % 10 == yl:
            try:
                cand = dt.datetime(y, mm, 1)
            except ValueError:
                return d
            if cand >= floor and (best is None or cand < best):
                best = cand
    return f'{best.year % 100:02d}{mm:02d}' if best else d


def _tq_underlying_to_config(underlying, old_symbol):
    """'CZCE.MA705' + 'MA2701' -> 'MA2705'（品种字母保留 config 原大小写，只换数字部分）。"""
    m_old = re.match(r'([A-Za-z]+)', str(old_symbol))
    if not m_old:
        return None
    part = str(underlying).split('.')[-1]
    m = re.match(r'([A-Za-z]+)(\d+)', part)
    if not m or m.group(1).upper() != m_old.group(1).upper():
        return None
    return m_old.group(1) + _expand_contract_digits(m.group(2))


def dominant_contract_check():
    """全品种主力检查（阻塞式，调用方放线程池）。返回切换日志列表。
    链路：天勤主连 underlying_symbol → 与 config 比对 → 连续 2 轮一致 → 无持仓 → 切换。"""
    logs = []
    for c in list(config.CONTRACTS):
        old = c['symbol']
        letters = _product_prefix(old)
        try:
            us = engine.tq.TqData().get_underlying(old)
        except Exception as e:
            print(f'[主力] {letters} 查询失败：{type(e).__name__}: {str(e)[:80]}')
            continue
        new = _tq_underlying_to_config(us, old)
        if not new or new == old:
            _dominant_candidate.pop(letters, None)
            continue
        held = [p.get('symbol', '') for p in _positions_load()
                if _product_prefix(p.get('symbol', '')) == letters]
        if held:
            print(f'[主力] {letters} 主力已移至 {new}，但有持仓 {held} → 暂不切换（平仓后自动切）')
            _dominant_candidate.pop(letters, None)
            continue
        st = _dominant_candidate.setdefault(letters, {'sym': new, 'seen': 0})
        if st['sym'] != new:
            st.update(sym=new, seen=1)
            continue
        st['seen'] += 1
        if st['seen'] < 2:
            print(f'[主力] {letters} 候选新主力 {new}（第{st["seen"]}/2 次确认）')
            continue
        _dominant_candidate.pop(letters, None)
        try:
            cfg_path = os.path.join(_HERE, 'config.py')
            with open(cfg_path, encoding='utf-8') as f:
                src = f.read()
            needle = f'"symbol": "{old}"'
            if needle not in src:
                print(f'[主力] config.py 未找到 {needle}，跳过写盘（请手工核对）')
                continue
            with open(cfg_path, 'w', encoding='utf-8') as f:
                f.write(src.replace(needle, f'"symbol": "{new}"', 1))
        except Exception as e:
            print(f'[主力] 写 config.py 失败：{e}')
            continue
        c['symbol'] = new
        config.CONTRACT_MAP.clear()
        config.CONTRACT_MAP.update({x['symbol']: x for x in config.CONTRACTS})
        _sync_contracts_to_gitee()
        log = f'[主力] {letters} 主力切换 {old} → {new}（连续2轮确认、无持仓）。config.py 已改写，contracts.json/Gitee 已同步，手机端自动跟随'
        print(log)
        logs.append(log)
    return logs


async def fees_refresh_loop():
    """启动 3 分钟后拉一次手续费/保证金（用户定稿 2026-10-10：每次启动都刷新，
    特殊行情交易所调费率快；避开启动重活——首次行情基线+形态基线扫描那时已完成，
    akshare 拉取在线程池里跑，不卡事件循环；失败沿用旧缓存）。"""
    await asyncio.sleep(180)
    # 手续费不归监控总开关管（用户定稿 2026-10-12）：看盘配套，永远跑
    try:
        await asyncio.get_event_loop().run_in_executor(None, lambda: fees.load(force=True))
        print('[fees] 启动刷新完成（手续费/保证金）')
    except Exception as e:
        print('[fees] 启动刷新失败（沿用旧缓存）：', e)
    # ===== 主力合约自动检查（2026-11-23 用户定稿）：紧跟手续费刷新首查，此后每 30 分钟一轮 =====
    while True:
        try:
            await asyncio.get_event_loop().run_in_executor(None, dominant_contract_check)
        except Exception as e:
            print('[主力] 检查循环异常：', type(e).__name__, str(e)[:120])
        await asyncio.sleep(1800)


async def keepwarm_loop():
    """连接保温（2026-10-21 事故复盘，用户定稿：只在监控关闭时运行）：
    监控总开关关闭后没有任何循环去摸天勤连接，而 TqSdk 的断线重连只在
    wait_update 里推进（拉式、无后台线程）——闲置半小时连接必死（free-api
    周期性掐线）。此时第一次点详情页要吃整套恢复流程：3s+15s 死亡判定 →
    主动重建重新认证 → 重新订阅 → 等历史块落地（最多15s），前端转圈十几秒。
    监控开着时 pattern_loop 本身在持续摸连接，无需保温（零重复开销）。
    所以：仅当 _MON['enabled']=False 且有品种在交易时段，每 60s 把盯盘清单
    过一遍（只拉数不算形态）。2026-10-26 减量：每品种只摸 15分 一个周期——
    保温要的只是"连接上有数据流动"，全周期摸（17×5≈85键/分钟）在连接刚被
    重建清空时会变成 85键×15s 的锁内重订阅风暴，把用户点击饿死几分钟
    （盘中卡死分钟级的共犯），减量后 17 键/分钟，保活效果等价。"""
    await asyncio.sleep(25)
    while True:
        try:
            if not _MON['enabled'] and trading_time.any_product_in_session():
                loop = asyncio.get_event_loop()
                # 点击插队（2026-10-26）：用户兜底等待过的品种排最前，登记不再按固定顺序傻排
                try:
                    _prio_syms = {k[0] for k in engine.tq.TqData().take_priority()}
                except Exception:
                    _prio_syms = set()
                _cl = config.monitor_contracts()
                if _prio_syms:
                    _cl = sorted(_cl, key=lambda c: 0 if engine.tq.to_tq_symbol(c['symbol']) in _prio_syms else 1)
                for c in _cl:
                    try:
                        await loop.run_in_executor(
                            None, engine.tq.fetch_kline, c['symbol'], 900, 1000)
                    except engine.tq.TqAuthError:
                        return   # 认证失败不可自愈，保温无意义，等改配置重启
                    except Exception:
                        pass     # 掐线重连窗口：本轮跳过，下轮自愈
        except Exception as e:
            print('[keepwarm] 保温循环异常:', e)
        await asyncio.sleep(60)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 启动自检：关键配置缺失时明确说出来，避免"静默失败跑几天才发现"（2026-10-11）
    if not os.path.exists(os.path.join(_HERE, 'secret.py')):
        print('[启动自检] !! 缺少 secret.py（天勤账号配置），行情登录会失败')
    if not os.path.exists(os.path.join(_HERE, 'data', 'gitee_conf.json')):
        print('[启动自检] !! 缺少 data/gitee_conf.json（持仓云同步配置），持仓推送会一直失败')
    else:
        threading.Thread(target=_sync_contracts_to_gitee, daemon=True).start()   # 后台执行，启动不等网络
    if not _MON['enabled']:
        print('[监控] 总开关为关：本次启动不扫描/不预警/不拉行情（看盘不受影响）；可在监控页设置里开启')
    task = asyncio.create_task(periodic())
    alert_task = asyncio.create_task(alert_loop())
    pattern_task = asyncio.create_task(pattern_loop())
    fees_task = asyncio.create_task(fees_refresh_loop())
    posbi_task = asyncio.create_task(posbi_loop())
    warm_task = asyncio.create_task(keepwarm_loop())
    ptag_task = asyncio.create_task(_backfill_parent_tags())   # 老卡顺逆标签一次性回填
    await asyncio.to_thread(trading_time.warmup)   # 预热交易日历（akshare 网络，2026-10-26 工程审计：丢线程）
    yield
    task.cancel()
    alert_task.cancel()
    pattern_task.cancel()
    ptag_task.cancel()
    fees_task.cancel()
    posbi_task.cancel()
    warm_task.cancel()


app = FastAPI(lifespan=lifespan)


def _page(name):
    """HTML 页面统一禁缓存：改版后浏览器普通刷新即拿到新版（用户曾因缓存看到旧页面）。"""
    return FileResponse(os.path.join(WEB_DIR, name), headers={'Cache-Control': 'no-cache'})


_START_TS = time.time()   # server 进程启动时刻（自检页"连续运行"用）

# ---------- 系统诊断：项目规模/数据体积/运行环境（2026-10-27 新增端点，既有接口零改动） ----------
# 性能定稿（用户明确要求"一定要不浪费性能"）：第一次访问 /api/sysdiag 时在子线程算一次，
# 结果常驻内存缓存，服务不重启不重算（代码在运行期不会变，重算毫无意义）；
# 不在启动时统计，也不随页面 10s 刷新重复算——连接诊断的实时计数走 /api/tqstats，两不相干。
_sysdiag_cache = None

def _sysdiag_collect():
    """遍历项目目录统计代码规模/数据体积 + 接口盘点 + 采集进程运行环境（同步重活，仅执行一次）。"""
    import platform as _pf
    import resource
    import ast
    root = os.path.dirname(os.path.abspath(__file__))
    skip = {'.venv', 'venv', '__pycache__', '.git', 'node_modules', '.codebuddy',
            '.pytest_cache', 'dist', 'build'}
    py_files = py_lines = py_sloc = 0
    web_files = web_lines = 0
    fn_count = cls_count = todo_count = 0
    top = []          # (行数, 相对路径) —— Python 文件 Top榜
    data_size = log_size = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in skip]
        for fn in filenames:
            p = os.path.join(dirpath, fn)
            rel = os.path.relpath(p, root)
            try:
                if fn.endswith('.py'):
                    n = s = 0
                    with open(p, encoding='utf-8-sig', errors='ignore') as f:   # utf-8-sig：剥 BOM，否则 ast.parse 全挂
                        src = f.read()
                    n = src.count('\n') + 1
                    for line in src.splitlines():
                        t = line.strip()
                        if t and not t.startswith('#'):
                            s += 1
                        if 'TODO' in line or 'FIXME' in line:
                            todo_count += 1
                    py_files += 1; py_lines += n; py_sloc += s
                    top.append((n, rel))
                    try:   # AST 结构统计：函数/类（比行数更能反映结构密度）
                        tree = ast.parse(src)
                        for node in ast.walk(tree):
                            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                                fn_count += 1
                            elif isinstance(node, ast.ClassDef):
                                cls_count += 1
                    except SyntaxError:
                        pass
                elif fn.endswith(('.html', '.js', '.css')):
                    with open(p, encoding='utf-8', errors='ignore') as f:
                        n = sum(1 for _ in f)
                    web_files += 1; web_lines += n
                elif rel.startswith('data' + os.sep) and fn.endswith(('.json', '.csv')):
                    data_size += os.path.getsize(p)
                elif fn == 'server.log':
                    log_size = os.path.getsize(p)
            except OSError:
                pass
    top.sort(reverse=True)
    # 外部依赖数（requirements.txt 非注释行）
    dep_count = 0
    try:
        with open(os.path.join(root, 'requirements.txt'), encoding='utf-8') as f:
            dep_count = sum(1 for line in f
                            if line.strip() and not line.strip().startswith('#'))
    except OSError:
        pass
    # 接口盘点：运行时内省 app.routes（零解析成本；路由静态，缓存无碍）
    api_get = api_post = api_ws = 0
    endpoints = []
    for r in getattr(app, 'routes', []):
        p = getattr(r, 'path', '')
        if not p:
            continue
        methods = getattr(r, 'methods', None)
        if methods:
            for m in sorted(methods - {'HEAD', 'OPTIONS'}):
                endpoints.append({'m': m, 'p': p})
                if m == 'GET': api_get += 1
                elif m == 'POST': api_post += 1
        else:
            endpoints.append({'m': 'WS', 'p': p})
            api_ws += 1
    endpoints.sort(key=lambda e: (0 if e['p'].startswith(('/pc', '/m', '/ws')) else 1, e['p']))
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss   # macOS=字节 Linux=KB
    rss_mb = rss / 1048576 if sys.platform == 'darwin' else rss / 1024
    return {
        'code': {'py_files': py_files, 'py_lines': py_lines, 'py_sloc': py_sloc,
                 'web_files': web_files, 'web_lines': web_lines,
                 'functions': fn_count, 'classes': cls_count,
                 'todos': todo_count, 'deps': dep_count},
        'api': {'get': api_get, 'post': api_post, 'ws': api_ws, 'endpoints': endpoints},
        'top_files': [{'file': r, 'lines': n} for n, r in top[:6]],
        'data': {'data_mb': round(data_size / 1048576, 1), 'log_mb': round(log_size / 1048576, 2)},
        'runtime': {'uptime_h': round((time.time() - _START_TS) / 3600, 1),
                    'threads': threading.active_count(), 'rss_mb': round(rss_mb, 1),
                    'python': _pf.python_version(), 'platform': _pf.system()},
    }

@app.get('/api/sysdiag')
async def api_sysdiag():
    """系统诊断数据（2026-10-27）：
    - code/data/runtime：首次访问算一次永久缓存（服务不重启不重算，用户定稿不浪费性能）
    - git 提交统计：每次打开页面现拉（本地 git 命令毫秒级，用户定稿"点开再看"）"""
    global _sysdiag_cache
    if _sysdiag_cache is None:
        _sysdiag_cache = await asyncio.to_thread(_sysdiag_collect)
    d = dict(_sysdiag_cache)
    d['git'] = await asyncio.to_thread(_sysdiag_git)
    return d

def _sysdiag_git():
    """GitHub 提交统计：全部走本地 git 命令（零网络请求，毫秒级），每次现拉。"""
    import subprocess
    root = os.path.dirname(os.path.abspath(__file__))
    def run(*args):
        try:
            r = subprocess.run(args, capture_output=True, text=True, timeout=10, cwd=root)
            return (r.stdout or '').strip()
        except Exception:
            return ''
    total = run('git', 'rev-list', '--count', 'HEAD')
    today = run('git', 'rev-list', '--count', '--since=midnight', 'HEAD')
    week = run('git', 'rev-list', '--count', '--since=7.days', 'HEAD')
    last_raw = run('git', 'log', '-1', '--format=%ci|%s')
    last_time, last_msg = '', ''
    if '|' in last_raw:
        last_time, last_msg = last_raw.split('|', 1)
        last_time = last_time[:16]
    st = run('git', 'status', '-sb')
    ahead = behind = 0
    import re as _re
    m = _re.search(r'ahead (\d+)', st)
    if m: ahead = int(m.group(1))
    m = _re.search(r'behind (\d+)', st)
    if m: behind = int(m.group(1))
    return {'total': int(total) if total.isdigit() else 0,
            'today': int(today) if today.isdigit() else 0,
            'week': int(week) if week.isdigit() else 0,
            'ahead': ahead, 'behind': behind,
            'last_time': last_time, 'last_msg': last_msg,
            'remote': 'github.com/Ggy-king/chanGy'}



def _health_checks():
    """全绿自检（爽感清单 #1，2026-10-17）：每行一个 OK/WARN/FAIL，3 秒定位断在哪条线。
    全部读本地内存/文件状态，零网络请求，毫秒级返回。"""
    checks = []

    def add(name, lvl, detail):
        checks.append({'name': name, 'lvl': lvl, 'detail': detail})

    # 1) 天勤账户连接（懒创建：休市期未建立属正常）
    try:
        from tqsdk_data import TqData
        inst = TqData()
        st = trading_time.trading_status()
        if getattr(inst, '_auth_failed', False):
            add('天勤账户', 'red', '认证失败——检查 secret.py 账号密码后重启')
        elif getattr(inst, '_api', None) is not None:
            add('天勤账户', 'green', '已连接（ws 断线由 TqSdk 自动重连）')
        elif st.get('trading'):
            add('天勤账户', 'yellow', '交易中但连接未建立——打开任意看盘页会自动拉起')
        else:
            add('天勤账户', 'green', '休市中，连接懒创建（首次看盘自动拉起）')
    except Exception as e:
        add('天勤账户', 'red', '状态读取失败: ' + str(e)[:60])
    # 2) 交易日历
    try:
        st = trading_time.trading_status()
        add('交易日历', 'green', ('交易日 · ' if st.get('trading_day') else '非交易日 · ')
            + ('交易中' if st.get('trading') else '休市'))
    except Exception as e:
        add('交易日历', 'red', str(e)[:60])
    # 3) 监控总开关
    if _MON['enabled']:
        add('监控总开关', 'green', '开启（扫描/预警/手续费刷新运行中）')
    else:
        add('监控总开关', 'yellow', '已关闭（纯看盘模式，属正常操作）')
    # 4) 形态扫描心跳
    if not _MON['enabled']:
        add('扫描心跳', 'yellow', '监控关闭，心跳停摆属正常')
    elif _last_loop_ts is None:
        add('扫描心跳', 'yellow', '启动后尚未完成第一轮')
    else:
        age = (dt.datetime.now() - _last_loop_ts).total_seconds()
        lvl = 'green' if age < 180 else ('yellow' if age < 900 else 'red')
        add('扫描心跳', lvl, f'最近一轮 {age:.0f} 秒前（正常节奏 30-60 秒/轮）')
    # 5) 事件流容量
    n = len(_pattern_events)
    add('事件流容量', 'green' if n < 270 else 'yellow',
        f'{n}/{_EVENT_CAP}' + ('（满后滚动淘汰最旧）' if n >= 270 else ''))
    # 6) 事件快照年龄
    try:
        age = time.time() - os.path.getmtime(_PATTERN_SNAPSHOT_FILE)
        txt = f'{age / 60:.0f} 分钟前保存' if age < 86400 else f'{age / 86400:.1f} 天前保存'
        trading_now = trading_time.trading_status().get('trading')
        lvl = 'green' if (age < 7200 if trading_now else age < 7 * 86400) else 'yellow'
        add('事件快照', lvl, txt + '（重启恢复事件流用）')
    except Exception:
        add('事件快照', 'red', 'pattern_snapshot.json 不存在')
    # 7) Gitee 云同步
    if _POS_LAST_ERR[0]:
        add('Gitee 云同步', 'red', str(_POS_LAST_ERR[0])[:80])
    else:
        add('Gitee 云同步', 'green', '持仓/历史/合约三件套推送正常')
    # 8) 手续费缓存
    try:
        fmap = fees.load()
        need = len(config.CONTRACT_MAP)
        add('手续费缓存', 'green' if len(fmap) >= need else 'yellow', f'{len(fmap)}/{need} 品种')
    except Exception as e:
        add('手续费缓存', 'red', str(e)[:60])
    # 9) 数据文件五件套
    bad = []
    for fn in ('positions.json', 'history.json', 'reviews.json', 'sl_lines.json', 'pattern_snapshot.json'):
        p = os.path.join(_HERE, 'data', fn)
        if not os.path.exists(p):
            bad.append(fn)
            continue
        try:
            with open(p, encoding='utf-8') as f:
                json.load(f)
        except Exception:
            bad.append(fn + '(损坏)')
    if bad:
        add('数据文件', 'yellow', '缺失/损坏: ' + '、'.join(bad))
    else:
        add('数据文件', 'green', '五件套齐全且可解析')
    # 10) 连续运行
    up = time.time() - _START_TS
    add('连续运行', 'green', f'{int(up // 3600)} 小时 {int(up % 3600 // 60)} 分（无重启）')
    # 11) 在办假设（体系疑问清单）
    try:
        qs = [q for q in _reviews_load().get('questions', []) if q.get('status') == 'open']
        if qs:
            days = (dt.date.today() - dt.date.fromisoformat(min(q.get('created', '') for q in qs))).days
            add('在办假设', 'yellow' if days > 28 else 'green', f'{len(qs)} 个在办，最久的拖了 {days} 天')
        else:
            add('在办假设', 'green', '无在办假设（有困惑就来立项）')
    except Exception:
        add('在办假设', 'yellow', '读取失败')
    # 12) 昨日审计
    try:
        yest = (dt.date.today() - dt.timedelta(days=1)).isoformat()
        a = _reviews_load().get('daily', {}).get(yest) or _audit_day(yest)
        st = a.get('status') or ''
        add('昨日审计', {'green': 'green', 'yellow': 'yellow', 'red': 'red', 'closed': 'green'}.get(st, 'yellow'),
            {'green': '全合规', 'yellow': '有疑似项待裁决', 'red': '有确定违规', 'closed': '休市日'}.get(st, '未生成'))
    except Exception:
        add('昨日审计', 'yellow', '读取失败')
    return checks


@app.get('/api/health')
async def api_health():
    # 2026-10-26 工程审计：_health_checks 里有 fees.load（缓存过期时走 akshare 网络）+ 审计计算，丢线程
    checks = await asyncio.get_event_loop().run_in_executor(None, _health_checks)
    return JSONResponse({
        'checks': checks,
        'all_ok': not any(c['lvl'] == 'red' for c in checks),
        'red': sum(1 for c in checks if c['lvl'] == 'red'),
        'yellow': sum(1 for c in checks if c['lvl'] == 'yellow'),
        'uptime': int(time.time() - _START_TS),
        'ts': dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')})


@app.get('/')
async def index():
    # 启动彩蛋（爽感清单 #1）：根目录=自检 splash，全绿后自动跳控制台
    return _page('pc_health.html')


@app.get('/pc/health')
async def page_pc_health():
    """全绿自检页（常驻入口，不自动跳转）。"""
    return _page('pc_health.html')


@app.get('/pc/tqstats')
async def page_pc_tqstats():
    """系统诊断页（2026-10-27 由"天勤连接诊断"升格：连接诊断+项目规模/数据体积/运行环境，列表页设置菜单进入）。"""
    return _page('pc_tqstats.html')


@app.get('/pc')
async def page_pc_overview():
    """列表页（用户定稿 2026-10-27：不叫总览/仪表盘）。"""
    return _page('pc_overview.html')


@app.get('/pc/detail')
async def page_pc_detail():
    return _page('pc_detail.html')


@app.get('/pc/positions')
async def page_pc_positions():
    """持仓页（用户定稿 2026-10-27，旧称驾驶舱）：持有许可灯+实时判决，独立页面常开大字显示。"""
    return _page('pc_positions.html')


@app.get('/pc/stats')
async def page_pc_stats():
    """交易统计监督页（2026-10-14）：纪律指标为主、结果指标为辅，自动生成账本结论。"""
    return _page('pc_stats.html')


@app.get('/pc/review')
async def page_pc_review():
    """复盘页（2026-10-17）：日审计/周复盘/月复盘/统计入口，docs/复盘系统设计.md v0.2。"""
    return _page('pc_review.html')


@app.get('/struct_zone.js')
async def asset_struct_zone_js():
    """结构区间浮层模块（详情页引用；独立于中枢，2026-10-12 用户定稿）"""
    return _page('struct_zone.js')


@app.get('/popup_cards.js')
async def asset_popup_cards_js():
    """右上角预警弹卡全局组件（监控/详情/列表页共用，2026-10-12 用户定稿）"""
    return _page('popup_cards.js')


@app.get('/posbi_cards.js')
async def asset_posbi_cards_js():
    """左上角持仓确认笔强制提醒全局组件（2026-10-21 定稿）"""
    return _page('posbi_cards.js')


@app.get('/hotkeys.js')
async def asset_hotkeys_js():
    """全局键盘热键组件：1-9/0 切品种、Shift+数字=11-20、退格返回（2026-10-30 定稿）"""
    return _page('hotkeys.js')


@app.get('/favicon.svg')
async def asset_favicon_svg():
    return _page('favicon.svg')


@app.get('/favicon.png')
async def asset_favicon_png():
    return _page('favicon.png')


@app.get('/positions_core.js')
async def asset_positions_core_js():
    """移动端持仓共享逻辑层（/m 与 APK 离线壳共用，PC 端不动，2026-10-12 用户定稿）"""
    return _page('positions_core.js')


@app.get('/m')
async def page_m_list():
    return _page('m_list.html')


@app.get('/m/detail')
async def page_m_detail():
    return _page('m_detail.html')


@app.get('/pc/backtest')
async def page_backtest():
    return _page('pc_backtest.html')


@app.get('/pc/help')
async def page_pc_help():
    return _page('pc_help.html')


@app.get('/pc/matrix')
async def page_pc_matrix():
    """监控页：全品种×全级别形态矩阵（设计文档 §9，用户主力常驻页面；用户定稿 2026-10-27 叫监控页）。"""
    return _page('pc_matrix.html')


@app.get('/api/pattern_matrix')
async def api_pattern_matrix():
    """监控页全量状态：cells + 事件流 + 行列定义（行列由 config 驱动，改 config 页面零改动）。
    ready=启动基线+快照推送是否已完成（测试/前端可据此等待流稳定）。"""
    return JSONResponse({
        'cells': list(_pattern_cells.values()),
        'events': [e for e in _pattern_events if not _outside_show_window(e)],
        'periods': list(reversed(config.PATTERN_PERIODS)),   # 倒序：日线在最上（加上后）
        'contracts': config.monitor_contracts(),
        'ready': _snapshot_done,
        'days_back': _pattern_days_back,
        'mon_enabled': _MON['enabled'],
        'ts': time.time(),
    })


@app.post('/api/pattern_days')
async def api_pattern_days(request: Request):
    """监控页「回看」窗口设置（2/3 个交易日，不含今天、0 点起卡）。
    即时生效：服务端扫描始终保留 3 个交易日底仓，此设置只控制接口返回时筛哪个窗口，
    切换不重扫——页面改完重拉一次矩阵即可（毫秒级）。"""
    global _pattern_days_back
    try:
        raw = await request.json()
    except Exception:
        raw = {}
    days = raw.get('days') if isinstance(raw, dict) else None
    if days not in (2, 3):
        return JSONResponse({'ok': False, 'error': 'days 只能是 2 或 3'})
    days = int(days)
    changed = days != _pattern_days_back
    if changed:
        _pattern_days_back = days
        _pattern_save_snapshot()
    return JSONResponse({'ok': True, 'changed': changed, 'days': days})


@app.post('/api/pattern_bi_conf')
async def api_pattern_bi_conf(request: Request):
    """同步详情页⚙面板的笔六开关到监控系统（监控页进入时前端 POST localStorage cl_bi_conf）。
    配置有变化时：清空基线 → 静默重扫全量（85单元约18秒）→ 重推当前机会快照。"""
    global _pattern_bi_conf
    try:
        raw = await request.json()
    except Exception:
        raw = None
    new_conf = _coerce_bi_conf(raw)
    old_json = json.dumps(_pattern_bi_conf, sort_keys=True)
    new_json = json.dumps(new_conf, sort_keys=True)
    if new_json == old_json:
        return JSONResponse({'ok': True, 'changed': False})
    _pattern_bi_conf = new_conf
    try:   # 持久化：重启后监控直接用上次的笔配置，与详情页图上黄线保持一致
        with open(_PATTERN_BI_CONF_FILE, 'w', encoding='utf-8') as f:
            json.dump(new_conf, f, ensure_ascii=False)
    except Exception:
        pass
    _pattern_cells.clear()
    _pattern_reported.clear()
    _push_rescan_task()
    return JSONResponse({'ok': True, 'changed': True, 'conf': new_conf})


@app.get('/api/pattern_flags')
async def api_pattern_flags_get():
    """实验开关当前状态（监控页⚙设置面板启动时读取）。conf_zone_kill / a3_diver_mode 为新增可选字段。"""
    return JSONResponse({'opp_zs_kill': bool(_pattern_mod.OPP_ZS_KILL),
                         'conf_zone_kill': bool(_pattern_mod.CONF_ZONE_KILL),
                         'a3_diver_mode': str(getattr(_pattern_mod, 'A3_DIVER_MODE', 'strict'))})


@app.post('/api/pattern_flags')
async def api_pattern_flags(request: Request):
    """实验开关（opp_zs_kill=反向中枢否定 2026-10-14；conf_zone_kill=A类确认取消线改区间边 2026-10-21；
    a3_diver_mode=A类背驰确认三档口径 strict/bars/fusion 2026-10-24）。
    变更时与笔配置同步同款：清空基线 → 静默重扫全量（85单元约18秒）→ 重推机会快照；
    持久化到 data/pattern_flags.json，重启后保持。只传一个键时其他保持不变（向前兼容）。"""
    try:
        raw = await request.json()
    except Exception:
        raw = {}
    cur = {'opp_zs_kill': bool(_pattern_mod.OPP_ZS_KILL),
           'conf_zone_kill': bool(_pattern_mod.CONF_ZONE_KILL),
           'a3_diver_mode': str(getattr(_pattern_mod, 'A3_DIVER_MODE', 'strict'))}
    new = dict(cur)
    for k in ('opp_zs_kill', 'conf_zone_kill'):
        if k in raw:
            new[k] = bool(raw[k])
    if 'a3_diver_mode' in raw and str(raw['a3_diver_mode']) in ('strict', 'bars', 'fusion'):
        new['a3_diver_mode'] = str(raw['a3_diver_mode'])
    if new == cur:
        return JSONResponse({'ok': True, 'changed': False, **new})
    _pattern_mod.OPP_ZS_KILL = new['opp_zs_kill']
    _pattern_mod.CONF_ZONE_KILL = new['conf_zone_kill']
    _pattern_mod.A3_DIVER_MODE = new['a3_diver_mode']
    try:
        with open(_PATTERN_FLAGS_FILE, 'w', encoding='utf-8') as f:
            json.dump(new, f, ensure_ascii=False)
    except Exception:
        pass
    _pattern_cells.clear()
    _pattern_reported.clear()
    _push_rescan_task()
    return JSONResponse({'ok': True, 'changed': True, **new})


# ==================== 持仓状态（监控页/详情页/手机端，2026-10-09） ====================
# 架构：Gitee 私有仓库 = 唯一权威数据源（positions.json=当前持仓, history.json=平仓简报）。
# 电脑端：本地 data/*.json 为缓存，写=本地立即生效+后台线程推 Gitee（失败重试）；
#         读=本地 + 限频拉取远端（手机端改了电脑能看到）。
# 手机端：直连 Gitee API 读写（CORS 已实测全放行），不依赖局域网。

_POSITIONS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data', 'positions.json')
_HISTORY_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data', 'history.json')
_CONTRACTS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data', 'contracts.json')
_REMOTE_LOCAL = {'positions.json': _POSITIONS_FILE, 'history.json': _HISTORY_FILE, 'contracts.json': _CONTRACTS_FILE}
_POS_EXIT_MAP = {'二买': '二卖', '二卖': '二买', '三买': '三卖', '三卖': '三买'}
_POS_WEEKDAYS = ['周一', '周二', '周三', '周四', '周五', '周六', '周日']
_POS_LIMIT = 4
_POS_LOCK = threading.Lock()
_GITEE_SHA = {}                                          # remote_path -> 上次已同步 sha
_POS_DIRTY = {'positions.json': False, 'history.json': False, 'contracts.json': False}
_POS_LAST_ERR = ['']
_LAST_PULL = [0.0]
_SYNC_LOCK = threading.Lock()                            # 推送串行化（并发线程会互相用旧sha覆盖）


def _positions_load():
    try:
        with open(_POSITIONS_FILE, encoding='utf-8') as f:
            return json.load(f).get('positions', [])
    except Exception:
        return []


def _positions_save(positions):
    with open(_POSITIONS_FILE, 'w', encoding='utf-8') as f:
        json.dump({'positions': positions}, f, ensure_ascii=False, indent=1)


def _history_load():
    try:
        with open(_HISTORY_FILE, encoding='utf-8') as f:
            return json.load(f).get('history', [])
    except Exception:
        return []


def _history_save(hist):
    with open(_HISTORY_FILE, 'w', encoding='utf-8') as f:
        json.dump({'history': hist}, f, ensure_ascii=False, indent=1)


def _sync_contracts_to_gitee():
    """把 config.CONTRACTS 落成 data/contracts.json 并推 Gitee（2026-10-12）。
    手机端 positions.html 启动时拉它 → 改 config 重启后手机合约自动跟随，无需重打 APK。
    内容没变就不标脏（避免每次重启都多一个 Gitee 提交）。"""
    try:
        data = {'contracts': [{'symbol': c['symbol'], 'name': c['name']} for c in config.CONTRACTS],
                'ts': time.time()}
        new_text = json.dumps(data, ensure_ascii=False, indent=1)
        try:
            with open(_CONTRACTS_FILE, encoding='utf-8') as f:
                old_contracts = json.load(f).get('contracts', [])
        except Exception:
            old_contracts = None
        if old_contracts != data['contracts']:
            with open(_CONTRACTS_FILE, 'w', encoding='utf-8') as f:
                f.write(new_text)
            need_push = True
        else:
            # 本地与 config 一致，但远端可能缺失（如上次推送失败后重启，脏标记已丢）→ 查一次远端补推
            need_push = False
            conf = _gitee_conf()
            if conf.get('token'):
                try:
                    api, _c = _gitee_api('contracts.json')
                    r = requests.get(api, params={'access_token': conf['token'],
                                                  'ref': conf.get('branch', 'master')}, timeout=8)
                    if not (r.status_code == 200 and isinstance(r.json(), dict)):
                        need_push = True
                except Exception:
                    pass   # 查远端失败不阻塞启动，等下次重启或改 config 时再补
        if need_push:
            _POS_DIRTY['contracts.json'] = True
            _bg_sync()
            print('[合约] contracts.json 已更新并推送 Gitee')
    except Exception as e:
        print('[合约] contracts.json 同步失败（不影响运行）:', str(e)[:120])


def _gitee_conf():
    try:
        with open(os.path.join(os.path.dirname(_POSITIONS_FILE), 'gitee_conf.json'), encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return {}


def _gitee_api(remote):
    conf = _gitee_conf()
    api = f"https://gitee.com/api/v5/repos/{conf.get('owner')}/{conf.get('repo')}/contents/{remote}"
    return api, conf


def _gitee_push_file(remote, local):
    """推单个文件（GET sha → PUT 内容）。返回 ''=成功，否则错误串。"""
    api, conf = _gitee_api(remote)
    token, branch = conf.get('token'), conf.get('branch', 'master')
    sha = _GITEE_SHA.get(remote)
    if sha is None:
        try:
            r = requests.get(api, params={'access_token': token, 'ref': branch}, timeout=10)
            if r.status_code == 200:
                d = r.json()
                sha = d.get('sha') if isinstance(d, dict) else None   # Gitee 对不存在文件偶发返回 []（视为新建）
            elif r.status_code != 404:
                return f'GET {r.status_code}'
        except Exception as e:
            return str(e)[:120]
    with open(local, 'rb') as f:
        content = base64.b64encode(f.read()).decode()
    body = {'access_token': token, 'content': content,
            'message': f'持仓同步 {dt.datetime.now().strftime("%m-%d %H:%M:%S")}', 'branch': branch}
    if sha:
        body['sha'] = sha
    try:
        # Gitee 规则：新建文件必须 POST（PUT 会报 "sha is missing"），更新才用 PUT
        r = (requests.put if sha else requests.post)(api, json=body, timeout=15)
        if r.status_code in (200, 201):
            _GITEE_SHA[remote] = (r.json().get('content') or {}).get('sha') or sha
            return ''
        if sha:
            _GITEE_SHA[remote] = None   # sha 冲突等：作废缓存，下轮重取再推
        return f'{"PUT" if sha else "POST"} {r.status_code}: {r.text[:150]}'
    except Exception as e:
        return str(e)[:120]


def _bg_sync():
    """后台推送线程：把脏文件推到 Gitee，整体重试 2 轮；仍失败保留脏标记，
    下次任意持仓 API 调用时再触发（自愈）。"""
    def run():
        with _SYNC_LOCK:                 # 串行：并发推送会互相用旧 sha 覆盖（实测教训）
            last_err = ''                # 全部轮次都没失败时也要有值（否则收尾 print 会 NameError）
            for _ in range(3):
                errs = []
                for remote, dirty in list(_POS_DIRTY.items()):
                    if not dirty:
                        continue
                    err = _gitee_push_file(remote, _REMOTE_LOCAL[remote])
                    if err:
                        errs.append(f'{remote}: {err}')
                    else:
                        _POS_DIRTY[remote] = False
                if not errs:
                    _POS_LAST_ERR[0] = ''
                    if not any(_POS_DIRTY.values()):
                        return           # 收尾复查：期间若有新变更则再跑一轮
                    continue
                last_err = '; '.join(errs)
                _POS_LAST_ERR[0] = last_err
                time.sleep(2)
            if last_err:
                print(f'[持仓] Gitee 同步失败（将于下次操作时重试）: {last_err}')
    threading.Thread(target=run, daemon=True).start()


def _history_pull_merge(force=False):
    """拉取远端 history.json 并按 id 合并进本地（2026-10-13）。
    根因修复：此前 PC 从不回拉 history.json，本地缓存陈旧；PC 端平仓时会把
    陈旧本地 history 整体推上 Gitee，覆盖掉手机端写入的记录（保本简报丢失）。"""
    conf = _gitee_conf()
    if not (conf.get('token') and conf.get('owner')):
        return
    try:
        api, conf = _gitee_api('history.json')
        r = requests.get(api, params={'access_token': conf['token'],
                                      'ref': conf.get('branch', 'master')}, timeout=8)
        if r.status_code != 200:
            return
        d = r.json()
        if not isinstance(d, dict) or not d.get('sha'):
            return
        if not force and d['sha'] == _GITEE_SHA.get('history.json'):
            return
        remote = json.loads(base64.b64decode(d['content']).decode()).get('history', [])
        with _POS_LOCK:
            if _POS_DIRTY.get('history.json'):
                # 本地有未推送变更 → 并集合并（保护本地新记录不被远端覆盖）。
                # 注意并集无法传播别处做的"删除"：云端删掉的记录若本地还有（非脏），
                # 走下面的远端权威分支才会跟着删。
                local = _history_load()
                rids = {x.get('id') for x in remote}
                merged = [x for x in local if x.get('id') not in rids] + remote
                _history_save(merged)
            else:
                # 本地无未推送变更 → 远端权威，整体采纳（云端删除/修改都能同步到本地；
                # 2026-10-14 鸡蛋记录事故：云端删了本地并集保留，统计里永远阴魂不散）
                _history_save(remote)
        _GITEE_SHA['history.json'] = d['sha']
    except Exception:
        pass


def _gitee_pull_if_stale():
    """限频拉取远端 positions（手机端改动回灌电脑端）；本地有未推变更时跳过。"""
    if _POS_DIRTY['positions.json'] or time.time() - _LAST_PULL[0] < 8:
        return
    _LAST_PULL[0] = time.time()
    conf = _gitee_conf()
    if not (conf.get('token') and conf.get('owner')):
        return
    remote = conf.get('remote_path', 'positions.json')
    api, _c = _gitee_api(remote)
    try:
        r = requests.get(api, params={'access_token': conf['token'], 'ref': conf.get('branch', 'master')}, timeout=8)
        if r.status_code != 200:
            return
        d = r.json()
        sha = d.get('sha')
        if not sha or sha == _GITEE_SHA.get(remote):
            return
        data = json.loads(base64.b64decode(d['content']).decode())
        with _POS_LOCK:
            _positions_save(data.get('positions', []))
        _GITEE_SHA[remote] = sha
    except Exception:
        pass
    _history_pull_merge()   # history.json 同步回灌（手机端平仓简报→电脑可见)


@app.get('/api/positions')
async def api_positions():
    # 2026-10-26 致命修复：回灌含 Gitee HTTP（timeout=8s，history 合并再来一次），
    # 直接在主线程跑会把事件循环冻住 8-16s——驾驶舱每 30s 轮询即周期性冻结全服务。
    # _LAST_PULL 先置位再发网络，天然防并发重复拉。丢线程池。
    await asyncio.get_event_loop().run_in_executor(None, _gitee_pull_if_stale)
    if any(_POS_DIRTY.values()):
        _bg_sync()   # 有未推成功的变更（上轮失败/被互斥跳过）→ 补推
    return JSONResponse({'positions': _positions_load(), 'limit': _POS_LIMIT,
                         'gitee_err': _POS_LAST_ERR[0], 'ts': time.time()})


@app.post('/api/positions/add')
async def api_positions_add(request: Request):
    p = await request.json()
    sym, period = str(p.get('symbol', '')), str(p.get('period', ''))
    entry = str(p.get('entry', ''))
    if sym not in config.CONTRACT_MAP:
        return JSONResponse({'error': f'未知品种 {sym}'}, status_code=400)
    if entry not in _POS_EXIT_MAP:
        return JSONResponse({'error': f'买卖点须为 {"、".join(_POS_EXIT_MAP)}'}, status_code=400)
    with _POS_LOCK:
        positions = _positions_load()
        if len(positions) >= _POS_LIMIT:
            return JSONResponse({'error': f'持仓已达上限（{_POS_LIMIT}个）'}, status_code=400)
        now = dt.datetime.now()
        rec: dict = {'id': str(int(now.timestamp() * 1000)), 'symbol': sym,
               'name': config.CONTRACT_MAP[sym]['name'], 'period': period,
               'entry': entry, 'exit': str(p.get('exit') or _POS_EXIT_MAP[entry]),
               'open_time': now.strftime('%m-%d %H:%M'), 'weekday': _POS_WEEKDAYS[now.weekday()],
               'open_iso': now.isoformat(timespec='seconds'), 'note': str(p.get('note', '') or '')[:200],
               'result': '', 'pnl': ''}
        if p.get('entry_fp'):   # 进场时的活跃结构指纹（持仓卡"回调笔延伸中"判定用，2026-10-13）
            rec['entry_fp'] = str(p['entry_fp'])[:120]
        # 开仓瞬间信号快照（2026-10-17 定稿）：信号流只留 2-3 天，事后回扫会误判/扫不到；
        # 录入延迟（如手机晚 20 分钟记一笔）也能按真实开仓时刻判定
        sb, ab = _signal_state(sym, now, period, 30)
        rec['sig_snap'] = {'t': now.isoformat(timespec='seconds'),
                           'same': ('none', 'early', 'signal')[sb],
                           'any': ('none', 'early', 'signal')[ab]}
        rec['sig_snap'].update(_parent_dirs(sym, period))   # 开仓瞬间父级别方向（顺大逆小 v2 统计用）
        for k in ('open_price', 'lots'):   # 可选开仓价/手数：填了才参与 2% 风险审计
            v = _fnum(p.get(k))
            if v:
                rec[k] = v
        positions.append(rec)
        _positions_save(positions)
    _POS_DIRTY['positions.json'] = True
    _bg_sync()
    return JSONResponse({'ok': True, 'positions': positions})


@app.post('/api/positions/update')
async def api_positions_update(request: Request):
    p = await request.json()
    pid = str(p.get('id', ''))
    with _POS_LOCK:
        positions = _positions_load()
        rec = next((x for x in positions if x['id'] == pid), None)
        if rec is None:
            return JSONResponse({'error': '未找到该持仓'}, status_code=404)
        for k in ('entry', 'exit', 'note', 'result', 'pnl', 'period', 'price'):
            if k in p:
                rec[k] = str(p[k])[:200]
        for k in ('open_price', 'lots'):   # 数值字段（2% 风险审计用）；清空即移除
            if k in p:
                v = _fnum(p.get(k))
                if v:
                    rec[k] = v
                else:
                    rec.pop(k, None)
        if 'entry' in p:
            rec['exit'] = str(p.get('exit') or _POS_EXIT_MAP.get(rec['entry'], rec['entry']))
        _positions_save(positions)
    _POS_DIRTY['positions.json'] = True
    _bg_sync()
    return JSONResponse({'ok': True, 'positions': positions})


@app.post('/api/monitor_switch')
async def api_monitor_switch(request: Request):
    """监控总开关（用户定稿 2026-10-12）：关=四个循环空转零网络请求，只剩看盘；持久化到 data/。"""
    p = await request.json()
    _MON['enabled'] = bool(p.get('enabled'))
    _monitor_save()
    state_txt = '开' if _MON['enabled'] else '关'
    print('[监控] 总开关 → ' + state_txt + ('' if _MON['enabled'] else '（扫描/预警/手续费刷新全部停用，看盘不受影响）'))
    try:
        await manager.broadcast({'type': 'monitor_state', 'enabled': _MON['enabled']})
    except Exception:
        pass
    return JSONResponse({'ok': True, 'enabled': _MON['enabled']})


@app.post('/api/positions/delete')
async def api_positions_delete(request: Request):
    """平仓删除：记录移入 history.json（简报：止盈/止损/保本 + 盈亏，选填；
    自动补持仓时长/平仓时间/星期），positions 与 history 一起推 Gitee。"""
    p = await request.json()
    pid = str(p.get('id', ''))
    result = str(p.get('close_result', '') or '')
    pnl = str(p.get('close_pnl', '') or '')
    # 写前强拉远端合并，防止陈旧本地 history 推送覆盖手机记录（Gitee HTTP 8s+，2026-10-26 丢线程）
    await asyncio.get_event_loop().run_in_executor(
        None, lambda: _history_pull_merge(force=True))
    with _POS_LOCK:
        positions = _positions_load()
        rec = next((x for x in positions if x['id'] == pid), None)
        if rec is None:
            return JSONResponse({'error': '未找到该持仓'}, status_code=404)
        now = dt.datetime.now()
        try:
            opened = dt.datetime.fromisoformat(str(rec.get('open_iso') or '') or now.isoformat())
            if opened.tzinfo is not None:
                # 手机端 open_iso 是 UTC 带时区格式（new Date().toISOString()），转本地 naive，
                # 否则 now-opened 报 "naive and offset-aware" TypeError → 500 → 前端静默失败
                opened = opened.astimezone().replace(tzinfo=None)
        except Exception:
            opened = now
        # 空简报（结果和盈亏都空）= 试验单，纯删除不进 history
        hist_rec = None
        if result or pnl:
            hist_rec = {**rec, 'close_result': result, 'close_pnl': pnl,
                        'close_time': now.strftime('%m-%d %H:%M'),
                        'close_iso': now.isoformat(timespec='seconds'),
                        'weekday_close': _POS_WEEKDAYS[now.weekday()],
                        'hold_min': max(0, int((now - opened).total_seconds() // 60))}
            hist = _history_load()
            hist.insert(0, hist_rec)
            _history_save(hist)
        left = [x for x in positions if x['id'] != pid]
        _positions_save(left)
    if hist_rec:
        _POS_DIRTY['history.json'] = True
    _POS_DIRTY['positions.json'] = True
    _bg_sync()
    return JSONResponse({'ok': True, 'positions': left, 'closed': hist_rec})


@app.get('/api/positions/history')
async def api_positions_history():
    await asyncio.get_event_loop().run_in_executor(
        None, _history_pull_merge)   # 手机端简报先回灌，统计页看到的就是全量最新（Gitee HTTP 8s+，2026-10-26 丢线程）
    return JSONResponse({'history': _history_load()})


# ==================== 持仓确认笔提醒（2026-10-21 定稿） ====================
# 持仓 品种×级别 独立扫描：新完成笔（确认笔）成立 → 推左上角强制弹卡，点"确认"才消。
# 有独立开关（与形态监控开关互不影响）；数据存 data/posbi.json，跨页面/跨设备一致。
_POSBI_FILE = os.path.join(_HERE, 'data', 'posbi.json')
_POSBI_LOCK = asyncio.Lock()


def _posbi_load():
    """每次从盘上读（文件小、30s 一轮，代价可忽略）——手工改文件也能即时生效，便于调试。"""
    try:
        with open(_POSBI_FILE, encoding='utf-8') as f:
            d = json.load(f)
        return {'switch': bool(d.get('switch')), 'alerts': d.get('alerts') or [], 'seen': d.get('seen') or {}}
    except Exception:
        return {'switch': False, 'alerts': [], 'seen': {}}


def _posbi_save(d):
    try:
        with open(_POSBI_FILE, 'w', encoding='utf-8') as f:
            json.dump(d, f, ensure_ascii=False, indent=1)
    except Exception as e:
        print('[posbi] 保存失败:', e)


def _posbi_pairs():
    """当前持仓的 品种×级别 去重列表 [(sym, period, name)]"""
    pairs, seen = [], set()
    for p in _positions_load():
        key = (p['symbol'], p.get('period', '15'))
        if key in seen:
            continue
        seen.add(key)
        pairs.append((p['symbol'], key[1], config.CONTRACT_MAP.get(p['symbol'], {}).get('name', p['symbol'])))
    return pairs


def _posbi_last_bi(sym, period):
    """该品种级别最后一根完成笔（不含进行中笔）；拉不到/算不出返回 None"""
    import pandas as pd
    try:
        period_sec = engine._TQ_PERIOD.get(period, 900)
        df = engine.tq.fetch_kline(sym, period_sec, data_length=500)
        if df is None or len(df) == 0:
            return None
        df = df.reset_index(drop=True)
        if df['datetime'].dt.tz is None:
            df['datetime'] = pd.to_datetime(df['datetime'])
        df = df.dropna(subset=['open', 'high', 'low', 'close'])
        if len(df) > 1:   # 剔除未完结K线（与形态监控同口径，2026-10-08 定稿）
            _last = df['datetime'].iloc[-1]
            _now = pd.Timestamp.now(tz=_last.tz) if _last.tzinfo else pd.Timestamp.now()
            if (_now - _last).total_seconds() < period_sec:
                df = df.iloc[:-1]
        merged = engine.merge_klines(df)
        top_fx, bottom_fx = engine.find_fenxing(merged)
        bi_list = engine.build_bi(top_fx, bottom_fx, merged, **_pattern_bi_conf)
        if not bi_list:
            return None
        b = bi_list[-1]
        return {'fp': f"{b['end_datetime']}|{round(float(b['end_price']), 1)}",
                'dir': 'up' if b['direction'] == 'up' else 'down',
                'price': float(b['end_price']), 'time': str(b['end_datetime'])[:16]}
    except Exception as e:
        print(f'[posbi] {sym} {period} 扫描失败: {e}')
        return None


async def posbi_loop():
    """持仓确认笔扫描循环（独立于 pattern_loop/监控开关）：30s 一轮。
    首次见到某 品种×级别 → 静默建基线（避免开启瞬间历史笔轰炸）；
    之后每出现一根新完成笔 → 建提醒 + WS 广播；平仓即清基线，再进场重新静默。"""
    await asyncio.sleep(20)
    while True:
        try:
            pb = _posbi_load()
            if pb['switch']:
                async with _POSBI_LOCK:
                    changed = False
                    pairs = _posbi_pairs()
                    valid = {f'{s}|{p}' for s, p, _ in pairs}
                    for k in list(pb['seen']):        # 平仓的品种×级别清出基线：
                        if k not in valid:            # 再进场时视为首见，重新静默建基线（不弹旧笔）
                            del pb['seen'][k]
                            changed = True
                    for sym, period, name in pairs:
                        key = f'{sym}|{period}'
                        # 2026-10-26 工程审计：fetch_kline+缠论计算是分钟级重活，必须丢线程
                        info = await asyncio.to_thread(_posbi_last_bi, sym, period)
                        if info is None:
                            continue
                        if key not in pb['seen']:
                            pb['seen'][key] = info['fp']          # 基线：静默
                            changed = True
                        elif pb['seen'][key] != info['fp']:
                            pb['seen'][key] = info['fp']
                            changed = True
                            alert = {'id': str(int(time.time() * 1000)), 'sym': sym, 'name': name,
                                     'period': period, 'dir': info['dir'], 'price': info['price'],
                                     'time': info['time'],
                                     'created': dt.datetime.now().strftime('%m-%d %H:%M')}
                            pb['alerts'].insert(0, alert)
                            pb['alerts'] = pb['alerts'][:50]      # 上限保护
                            print(f"[posbi] 确认笔: {name} {period} {info['dir']} {info['price']}")
                            await manager.broadcast({'type': 'posbi_new', 'alert': alert, 'ts': time.time()})
                    if changed:
                        _posbi_save(pb)
        except Exception as e:
            print('[posbi] 循环异常:', e)
        await asyncio.sleep(30)


@app.get('/api/posbi')
async def api_posbi():
    pb = _posbi_load()
    return JSONResponse({'switch': pb['switch'], 'alerts': pb['alerts']})


@app.post('/api/posbi/switch')
async def api_posbi_switch(request: Request):
    p = await request.json()
    on = bool(p.get('on'))
    async with _POSBI_LOCK:
        pb = _posbi_load()
        pb['switch'] = on
        if not on:
            pb['alerts'] = []          # 关闭即清空未确认卡（都关功能了，卡不该再飘着）
        _posbi_save(pb)
    await manager.broadcast({'type': 'posbi_switch', 'on': on, 'alerts': pb['alerts'], 'ts': time.time()})
    return JSONResponse({'ok': True, 'switch': on, 'alerts': pb['alerts']})


@app.post('/api/posbi/ack')
async def api_posbi_ack(request: Request):
    p = await request.json()
    aid = str(p.get('id', ''))
    removed = None
    async with _POSBI_LOCK:
        pb = _posbi_load()
        hit = [x for x in pb['alerts'] if x['id'] == aid]
        if hit:
            removed = hit[0]
            pb['alerts'] = [x for x in pb['alerts'] if x['id'] != aid]
            _posbi_save(pb)
    if removed:
        await manager.broadcast({'type': 'posbi_ack', 'id': aid, 'ts': time.time()})
    return JSONResponse({'ok': True})


@app.get('/api/positions/history')


@app.post('/api/positions/history/violation')
async def api_history_violation(request: Request):
    """统计页违规标记（2026-10-19）：history 记录级布尔位。
    统计出两口径：全量 / 剔除违规——前端双份展示，本接口只负责标记持久化。"""
    p = await request.json()
    hid = str(p.get('id', ''))
    vio = bool(p.get('violation'))
    # 写前强拉合并，防覆盖手机端新简报（Gitee HTTP 8s+，2026-10-26 丢线程）
    await asyncio.get_event_loop().run_in_executor(
        None, lambda: _history_pull_merge(force=True))
    with _POS_LOCK:
        hist = _history_load()
        rec = next((x for x in hist if x['id'] == hid), None)
        if rec is None:
            return JSONResponse({'error': '未找到该平仓记录'}, status_code=404)
        if vio:
            rec['violation'] = True       # 只增字段，兼容旧记录与手机端
        else:
            rec.pop('violation', None)    # 取消标记=物理移除，保持记录干净
        _history_save(hist)
    _POS_DIRTY['history.json'] = True
    _bg_sync()
    return JSONResponse({'ok': True, 'id': hid, 'violation': vio})


# ==================== 持仓出场提示（三个价，2026-10-14 定稿） ====================
# 规则文档：持仓出场逻辑-止盈规则说明（用户与外部 AI 对话定稿，本系统口径优先）。
# 口径对齐：中枢=本级别笔中枢（chanlun/zs.py），延伸=关 → [ZD,ZG] 成枢后固定（与文档一致，
# 也与用户图上 cl_zs_conf 约定一致）；三买确认=本级别回调笔不回中枢（与形态C _eval_c_long
# 同口径，文档写"次级别回抽"按系统实现落到本级别回调笔）。次级别信号一律=噪音。
_BIG_LEVEL = {'3': '5', '5': '15', '15': '30m', '30m': '60', '60': 'daily'}


def _exit_hint(symbol, period, entry, entry_price):
    """三个价提示（纯提示性接口，不做任何推送/持久化）：
    硬止损 / 保本价 / 移动止盈锚 + 中枢与离开状态 + 判决 + 升级迹象。"""
    import pandas as pd
    from chanlun.zs import build_zs
    is_long = '买' in (entry or '')
    out = {'symbol': symbol, 'period': period, 'entry': entry, 'long': is_long,
           'has_zs': False, 'entry_price': float(entry_price) if entry_price else None}
    try:
        out['name'] = config.CONTRACT_MAP[symbol]['name']
    except KeyError:
        out['error'] = 'unknown symbol'
        return out
    period_sec = engine._TQ_PERIOD.get(period, 900)
    try:
        df = engine.tq.fetch_kline(symbol, period_sec, data_length=1000)
    except Exception as e:
        out['error'] = f'fetch: {e}'
        return out
    if df is None or len(df) == 0:
        out['error'] = 'empty data'
        return out
    df = df.reset_index(drop=True)
    if df['datetime'].dt.tz is None:
        df['datetime'] = pd.to_datetime(df['datetime'])
    df = df.dropna(subset=['open', 'high', 'low', 'close'])
    if len(df) > 1:
        _last = df['datetime'].iloc[-1]
        _now = pd.Timestamp.now(tz=_last.tz) if _last.tzinfo else pd.Timestamp.now()
        if (_now - _last).total_seconds() < period_sec:
            df = df.iloc[:-1]
    merged = engine.merge_klines(df)
    top_fx, bottom_fx = engine.find_fenxing(merged)
    conf = dict(engine.BI_CONF_DEFAULT)
    conf.update({k: v for k, v in _pattern_bi_conf.items() if k in conf})
    bis = engine.build_bi(top_fx, bottom_fx, merged, **conf)
    zss = build_zs(bis, zs_extend=False, zs_merge=False, zs_first_bi=False)
    px = round(float(df['close'].iloc[-1]), 1)
    out['last_price'] = px
    if not bis:
        out['error'] = 'no bis'
        return out

    # —— 无中枢：MD §9"真空"——锚保持挂最近中枢上沿；连中枢都没有=等本级别中枢形成
    if not zss:
        hard = min(b['end_price'] for b in bis) if is_long else max(b['end_price'] for b in bis)
        out.update({'verdict': 'warn',
                    'verdict_txt': '本级别尚无中枢——锚无处可挂，先按硬止损防守，等中枢形成',
                    'hard': round(hard, 1), 'hard_src': '窗口极值·估',
                    'anchor': None, 'anchor_prev': None, 'zs': None, 'prev_zs': None,
                    'leave': {'state': 'in_zs', 'amp': 0.0, 'mult': 0.0,
                              'reached_2x': False, 'pullback': ''},
                    'upgrade': {'pens': 0, 'overlap': False}})
        return out

    z = zss[-1]
    prev = zss[-2] if len(zss) >= 2 else None
    x_w = max(z['high'] - z['low'], 1e-9)
    # 三买后上方成新中枢（多）/三卖后下方成新中枢（空）：锚取新枢边界，硬止损取原枢边界
    prev_edge = (prev['high'] if is_long else prev['low']) if prev else None
    moved = bool(prev and ((is_long and z['low'] > prev['high'])
                           or ((not is_long) and z['high'] < prev['low'])))
    anchor = z['high'] if is_long else z['low']
    anchor_prev = prev_edge if moved else None
    hard, hard_src = None, ''
    if '三' in (entry or ''):
        hard = prev_edge if moved else anchor
        hard_src = '原中枢' + ('上沿' if is_long else '下沿')
    else:   # 二买/二卖：硬止损 = 一买低点/一卖高点 = 进入笔起点
        src_z = (prev or z) if moved else z   # moved=True 蕴含 prev 非空
        bi_in = src_z['bi_in']
        if bi_in is not None and bi_in >= 0:
            hard = bis[bi_in]['start_price']
            hard_src = '一' + ('买低点' if is_long else '卖高点')
    if hard is None:   # 兜底：回看窗口极值（估）
        hard = min(b['end_price'] for b in bis) if is_long else max(b['end_price'] for b in bis)
        hard_src = '窗口极值·估'
    hard = float(hard)

    # —— 离开与回抽（MD §5/§8：离开幅度相对 X；回抽判定用本级别回调笔）——
    leave = {'state': 'in_zs', 'amp': 0.0, 'mult': 0.0, 'reached_2x': False, 'pullback': ''}
    if z['bi_out'] is not None and z['bi_out'] >= 0:
        lb = bis[z['bi_out']]
        amp = (lb['end_price'] - z['high']) if (is_long and lb['direction'] == 'up') else \
              (z['low'] - lb['end_price']) if ((not is_long) and lb['direction'] == 'down') else None
        if amp is None or amp <= 0:
            leave['state'] = 'break'        # 反向离开=结构已坏
        else:
            leave.update({'state': 'left', 'amp': round(amp, 1),
                          'mult': round(amp / x_w, 2), 'reached_2x': amp >= 2 * x_w})
            pull = next((b for b in bis[z['bi_out'] + 1:]
                         if b['direction'] == ('down' if is_long else 'up')), None)
            if pull is None:
                leave['pullback'] = 'wait'   # 离开后尚无回调笔——等回抽确认
            elif (pull['end_price'] < z['high']) if is_long else (pull['end_price'] > z['low']):
                leave['pullback'] = 'fail'   # 回抽重回中枢——离开失败（保本）
            else:
                leave['pullback'] = 'hold'   # 回抽不破——三买/三卖确认，锚上移生效

    # —— 判决（MD §13 枚举；前端用实时 quotes 复算同一套阈值）——
    def _verdict(p):
        if (is_long and p < hard) or ((not is_long) and p > hard):
            return 'stop', f'已破硬止损（{hard_src} {hard}）——无条件止损'
        if leave['state'] == 'break':
            return 'take', '价格反向离开中枢——结构已坏，止盈离场'
        if leave.get('pullback') == 'fail':
            return 'breakeven', '回抽重回中枢——本级别离开失败，保本走（挂成本价）'
        if (is_long and p < anchor) or ((not is_long) and p > anchor):
            return 'take', ('跌破' if is_long else '涨破') + '移动止盈锚（中枢' + ('上沿' if is_long else '下沿') + '）——止盈离场'
        if leave.get('pullback') == 'wait':
            return 'warn', '离开后回抽中——等回抽不破中枢' + ('上沿' if is_long else '下沿') + '（三' + ('买' if is_long else '卖') + '确认）'
        if (is_long and p < anchor + 0.25 * x_w) or ((not is_long) and p > anchor - 0.25 * x_w):
            return 'warn', '贴近中枢边界——警戒测试锚位，未破不动'
        return 'hold', '中枢边界完好——持有许可，现在卖出=违反体系'

    v_key, v_txt = _verdict(px)

    # —— 升级迹象（MD §11/§13）：中枢笔数（延伸段数）+ 相邻中枢重合=扩张/升级嫌疑 + 大级别参照 ——
    big = None
    big_p = _BIG_LEVEL.get(period)
    if big_p:
        try:
            bs = engine.get_live(symbol, big_p)
            bz = (bs.get('zs') or [])
            if bz:
                b = bz[-1]
                big = {'period': big_p, 'high': b['high'], 'low': b['low'],
                       'pos': 'in' if b['low'] <= px <= b['high'] else ('above' if px > b['high'] else 'below')}
        except Exception:
            big = None
    upgrade = {'pens': z['end_bi'] - z['begin_bi'] + 1, 'overlap': False, 'big': big}
    if prev:
        # 延伸=关时相邻会出现完全同区间的重复枢（已知特性），那是延伸不算扩张；
        # 扩张嫌疑 = 有重合但区间不完全相同（MD §10/§11 升级迹象，仅提示不动作）
        same = abs(z['high'] - prev['high']) < 1e-9 and abs(z['low'] - prev['low']) < 1e-9
        upgrade['overlap'] = (z['low'] <= prev['high'] and z['high'] >= prev['low']) and not same
        upgrade['prev'] = {'high': prev['high'], 'low': prev['low']}

    out.update({
        'has_zs': True,
        'zs': {'high': z['high'], 'low': z['low'], 'x': round(x_w, 1)},
        'prev_zs': {'high': prev['high'], 'low': prev['low']} if prev else None,
        'anchor': round(anchor, 1), 'anchor_prev': round(anchor_prev, 1) if anchor_prev else None,
        'hard': round(hard, 1), 'hard_src': hard_src,
        'leave': leave, 'verdict': v_key, 'verdict_txt': v_txt,
        'upgrade': upgrade,
    })
    return out


@app.get('/api/exit_hint')
def api_exit_hint(symbol: str, period: str, entry: str = '', price: float = 0):
    """持仓出场提示（提示性：前端约 60s 拉一次；现价判决由前端用 /api/quotes 实时复算同一套阈值）。"""
    return JSONResponse(_exit_hint(symbol, period, entry, price))


@app.get('/api/overview')
async def api_overview():
    # 2026-10-26：缓存未热时首次构建=17品种×build_symbol（每个都可能等天勤），必须丢线程池
    return JSONResponse(await asyncio.get_event_loop().run_in_executor(None, engine.get_overview))


@app.get('/api/quotes')
async def api_quotes():
    """轻量行情：一次请求拉全部品种最新价/涨跌/保证金，不触碰K线与统计。"""
    loop = asyncio.get_event_loop()
    return JSONResponse(await loop.run_in_executor(None, engine.get_quotes))


@app.get('/api/tqstats')
async def api_tqstats():
    """天勤连接诊断计数（2026-10-26 盘中卡顿排查，新增端点，既有接口零改动）。
    只读、零网络。stale_serves 高=锁被长任务霸占（重订阅风暴/全量扫描）；
    recreates 高=free-api 掐线频繁或限流死亡循环。"""
    d = engine.tq.TqData()
    now = time.time()
    return JSONResponse({
        'stats': dict(getattr(d, '_stats', {})),
        'subscribed': len(d._klines),
        'snapshots': len(getattr(d, '_last_df', {})),
        'seconds_since_recreate': round(time.time() - d._last_recreate, 1) if d._last_recreate else None,
        'lv_trend': {f'{s}|{p}': {'v': e['v'], 'age_min': round((now - e['ts']) / 60, 1)}
                     for (s, p), e in _lv_trend.items()},
    })


@app.get('/api/detail')
async def api_detail(sym: str):
    # 未知合约（已换月/参数写错）直接 404 说明，不让 engine.build_symbol 的
    # CONTRACT_MAP[symbol] 抛 KeyError 变成 500 整屏堆栈（2026-12-11 修）
    if sym not in config.CONTRACT_MAP:
        return JSONResponse({'symbol': sym, 'error': f'未知合约 {sym}，不在 config.CONTRACTS 里（可能已换月）'},
                            status_code=404)
    # 2026-10-26：缓存未命中时 get_detail 内部会 build_symbol（等天勤），丢线程池
    return JSONResponse(await asyncio.get_event_loop().run_in_executor(None, engine.get_detail, sym))


@app.get('/api/fees')
async def api_fees():
    # 2026-10-26 工程审计：fees.load 缓存过期时会同步走 akshare 网络，丢线程
    return JSONResponse(await asyncio.get_event_loop().run_in_executor(None, fees.load))


@app.get('/api/simulate')
async def api_simulate(sym: str, side: str = 'buy'):
    if side not in ('buy', 'sell'):
        side = 'buy'
    return JSONResponse(await asyncio.get_event_loop().run_in_executor(
        None, lambda: engine.simulate(sym, side)))


@app.get('/api/backtest')
async def api_backtest(sym: str = 'ALL', months: int = 1, strategy: str = ''):
    # 空/未知品种兜成 ALL（页面下拉未就绪时点击不再 500）；异常转 JSON 错误消息（2026-10-16）
    if not sym or sym not in config.CONTRACT_MAP:
        sym = 'ALL'
    try:
        # 2026-10-26：回测要拉全品种K线（分钟级重活），丢线程池
        res = await asyncio.get_event_loop().run_in_executor(
            None, lambda: backtest.run_backtest(sym, months, strategy or None))
        return JSONResponse(res)
    except Exception as e:
        return JSONResponse({'error': f'回测失败：{e}'})


@app.get('/api/backtest/strategy')
async def api_backtest_strategy():
    """策略注册表：前端「策略」面板与回测页默认说明的数据源。"""
    return JSONResponse({'strategies': backtest.STRATEGIES,
                         'default': backtest.DEFAULT_STRATEGY})


# ==================== 复盘系统（2026-10-17，docs/复盘系统设计.md v0.2） ====================
# 架构：审计=数据 diff（信号流×交易流水），人只做主观确认与决策；纯本机存档 data/reviews.json。
_REVIEW_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data', 'reviews.json')
_REVIEW_LOCK = threading.Lock()


def _reviews_load():
    try:
        with open(_REVIEW_FILE, encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return {}


def _reviews_save(d):
    tmp = _REVIEW_FILE + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(tmp, _REVIEW_FILE)


def _capital_base():
    """总资金基数（单笔2%审计用）：secret.py 的 CAPITAL，未配置返回 None（审计项自动跳过）。"""
    try:
        import secret
        v = float(getattr(secret, 'CAPITAL', 0) or 0)
        return v if v > 0 else None
    except Exception:
        return None


def _bj_naive(iso):
    """open/close ISO → 北京时间 naive（PC 写 naive 本地；手机写 UTC 带 Z）。"""
    if not iso:
        return None
    s = str(iso).replace('Z', '+00:00')
    try:
        d = dt.datetime.fromisoformat(s)
        if d.tzinfo is not None:
            d = d.astimezone(dt.timezone(dt.timedelta(hours=8)))
        return d.replace(tzinfo=None)
    except Exception:
        return None


def _fnum(v):
    """安全转 float：None/空串/NaN → None（f!=f 即 NaN）。"""
    try:
        f = float(v)
        return None if f != f else f
    except (TypeError, ValueError):
        return None


def _t_pub(t):
    """审计流水 → JSON 安全副本（datetime 转字符串）。"""
    x = dict(t)
    x['open_bj'] = t['open_bj'].isoformat(sep=' ')[:16] if t['open_bj'] else None
    x['close_bj'] = t['close_bj'].isoformat(sep=' ')[:16] if t['close_bj'] else None
    return x


def _all_trades():
    """已平仓（history）+ 在仓（positions）统一成审计流水：
    {id,sym,name,period,entry,side,open_bj,close_bj,pnl,result,src}"""
    out = []
    for h in _history_load():
        out.append({'id': str(h.get('id') or ''), 'sym': h.get('symbol'), 'name': h.get('name'),
                    'period': str(h.get('period') or ''), 'entry': h.get('entry') or '',
                    'open_bj': _bj_naive(h.get('open_iso')), 'close_bj': _bj_naive(h.get('close_iso')),
                    'pnl': _fnum(h.get('close_pnl')),
                    'result': h.get('close_result') or '', 'src': 'history',
                    'sig_snap': h.get('sig_snap'),
                    'open_price': _fnum(h.get('open_price')), 'lots': _fnum(h.get('lots'))})
    with _POS_LOCK:
        for p in _positions_load():
            out.append({'id': str(p.get('id') or ''), 'sym': p.get('symbol'), 'name': p.get('name'),
                        'period': str(p.get('period') or ''), 'entry': p.get('entry') or '',
                        'open_bj': _bj_naive(p.get('open_iso')), 'close_bj': None, 'pnl': None,
                        'result': '', 'src': 'open',
                        'sig_snap': p.get('sig_snap'),
                        'open_price': _fnum(p.get('open_price')), 'lots': _fnum(p.get('lots'))})
    return out


def _signal_state(sym, when, ref_period, window_min=30):
    """when 前 window_min 分钟内该品种的信号状态，返回 (本级别最佳, 任意级别最佳)：
    0=无 1=候选/观察 2=确认/触发。开仓瞬间调用一次存进 sig_snap，审计时直接用。"""
    if when is None:
        return 0, 0
    w0 = when - dt.timedelta(minutes=window_min)
    same_best = any_best = 0
    for ev in _pattern_events:
        if ev.get('symbol') != sym:
            continue
        t = _bj_naive(ev.get('trigger_time') or ev.get('time'))
        if t is None or t > when or t < w0:
            continue
        p = str(ev.get('pattern') or '')
        lvl = 2 if ('CONF' in p or 'TRIG' in p) else 1
        if lvl > any_best:
            any_best = lvl
        if str(ev.get('period') or '') == str(ref_period) and lvl > same_best:
            same_best = lvl
    return same_best, any_best


def _signal_verdict(sym, period, open_bj, snap=None):
    """开仓判定：优先用开仓瞬间快照 sig_snap（不受信号流滚动/录入延迟影响），
    无快照（旧数据）再回扫事件流近 30 分钟。返回 (verdict, sig_t)：2=确认/触发（合规）1=仅候选（提前）0=无（冲动）。"""
    if snap:
        same = str(snap.get('same') or 'none')
        return {'signal': 'signal', 'early': 'early', 'none': 'impulse'}.get(same, 'impulse'), None
    if open_bj is None:
        return 'unknown', None
    w0 = open_bj - dt.timedelta(minutes=30)
    best, best_t = 0, None
    for ev in _pattern_events:
        if ev.get('symbol') != sym or ev.get('period') != period:
            continue
        t = _bj_naive(ev.get('trigger_time') or ev.get('time'))
        if t is None or t > open_bj or t < w0:
            continue
        p = str(ev.get('pattern') or '')
        lvl = 2 if ('CONF' in p or 'TRIG' in p) else 1
        if lvl > best:
            best, best_t = lvl, t
    return {0: 'impulse', 1: 'early', 2: 'signal'}[best], best_t


def _audit_day(day):
    """某交易日（YYYY-MM-DD）审计。三级判定（2026-10-17 定稿）：
    certain=确定违规（数据可证：持仓越界、单笔风险>2%资金）；suspect=疑似（冲动/提前/加仓/续杯——
    录入延迟常误判，由用户人工裁决）；info=提示（同赛道）。item.key 稳定，前端逐条处置用。"""
    d0 = dt.datetime.fromisoformat(day + ' 00:00')
    if d0.weekday() >= 5:   # 周末不开盘，无审计意义
        return {'date': day, 'status': 'closed', 'items': [], 'trades': [], 'opens': 0, 'max_concurrent': 0}
    trades = _all_trades()
    items = []
    d1 = d0 + dt.timedelta(days=1)
    day_open = [t for t in trades if t['open_bj'] and d0 <= t['open_bj'] < d1]
    seq = 0

    def add(_type, sev, text, t=None):
        nonlocal seq
        seq += 1
        items.append({'key': f'{day}:{_type}:{t["id"] if t else seq}', 'type': _type, 'sev': sev,
                      'trade': t['id'] if t else None, 'sym': t['sym'] if t else None,
                      'hour': t['open_bj'].hour if (t and t['open_bj']) else None, 'text': text})

    # 1) 逐笔开仓判定（冲动/提前 → 疑似；有快照按快照判，老数据回扫事件流）
    for t in day_open:
        v, sig_t = _signal_verdict(t['sym'], t['period'], t['open_bj'], t.get('sig_snap'))
        if v == 'impulse':
            src = '开仓时快照无信号' if t.get('sig_snap') else '开仓前30分钟事件流无信号'
            add('impulse', 'suspect', f"疑似冲动：{t['name']} {t['period']} {src}（录入延迟会误判，请人工裁决）", t)
        elif v == 'early':
            when = f"（信号时刻 {sig_t:%H:%M}）" if sig_t else ''
            add('early', 'suspect', f"疑似提前：{t['name']} {t['period']} 开仓时信号仅候选未确认{when}", t)

    # 2) 持仓越界（>4 确定违规）+ 单笔风险 >2% 资金（确定违规，需开仓价/手数/止损线齐全才可算）
    timeline = []
    for t in trades:
        if t['open_bj']:
            timeline.append((t['open_bj'], 1, t))
        if t['close_bj']:
            timeline.append((t['close_bj'], -1, t))
    timeline.sort(key=lambda x: x[0])
    cur, max_n = {}, 0
    for tm, delta, t in timeline:
        if delta == 1:
            cur[t['id']] = t
        else:
            cur.pop(t['id'], None)
        n = len(cur)
        if d0 <= tm < d1 and n > max_n:
            max_n = n
    if max_n > 4:
        add('overlimit', 'certain', f'确定违规：当日同时持仓峰值 {max_n} 个（上限 4）——数据可证')
    cap = _capital_base()
    if cap:
        try:
            fee_map = fees.load()
        except Exception:
            fee_map = {}
        for t in day_open:
            op, lots = t.get('open_price'), t.get('lots')
            slp = (_sl_lines.get(t['sym']) or {}).get('price')
            if not op or not lots or not slp:
                continue
            mult = (fee_map.get(t['sym']) or {}).get('multiplier', 10) or 10
            risk = abs(op - slp) * lots * mult
            if risk > cap * 0.02:
                add('risk2pct', 'certain', f"确定违规：{t['name']} 单笔风险 {risk:.0f} 元 ≈ 资金的 {risk / cap * 100:.1f}%（上限 2%）", t)
    # 当日的同品种加仓（疑似）/同赛道（提示）：只认"这笔开仓前已开且未平"的持仓，
    # 不能拿当天更晚才开的仓来倒打一耙（2026-10-17 修 bug：曾把未来仓算成"已有持仓"）
    for t in day_open:
        others = [x for x in trades if x['id'] != t['id'] and x['open_bj'] and x['open_bj'] <= t['open_bj'] and
                  (not x['close_bj'] or x['close_bj'] > t['open_bj']) and x['open_bj'] >= d1 - dt.timedelta(days=30)]
        same_sym = [x for x in others if x['sym'] == t['sym']]
        if same_sym:
            add('pyramid', 'suspect', f"疑似变相加仓：{t['name']} 开仓时同品种已有持仓", t)
        sec = config.sector_of(t['sym'] or '')
        if sec:
            ss = sorted({x['name'] for x in others if x['sym'] != t['sym'] and config.sector_of(x['sym'] or '') == sec})
            if ss:
                add('sector', 'info', f"同赛道提示：{t['name']} 与 {('、'.join(ss))} 同属{sec}驱动，合计风险注意", t)

    # 3) 换仓续杯：当日平仓 + 同品种 24h 内重开且级别更高（疑似）
    P_RANK = {'3': 3, '5': 5, '15': 15, '30m': 30, '60': 60}
    closes_today = [t for t in trades if t['close_bj'] and d0 <= t['close_bj'] < d1]
    for c in closes_today:
        for t in trades:
            if t['sym'] != c['sym'] or t['id'] == c['id'] or not t['open_bj']:
                continue
            if c['close_bj'] < t['open_bj'] <= c['close_bj'] + dt.timedelta(hours=24) \
                    and P_RANK.get(t['period'], 0) > P_RANK.get(c['period'], 0):
                add('rollover', 'suspect', f"疑似续杯：{c['name']} {c['period']} 平仓后 24h 内重开 {t['period']}——"
                                           f"是否按独立新单管理（独立止损/仓位/盈亏比）？", t)

    status = 'green' if not items else ('red' if any(i['sev'] == 'certain' for i in items) else 'yellow')
    # 当日交易明细（绿灯也要让用户看到账——审计不能是黑箱）
    day_trades = []
    for t in day_open:
        v, _ = _signal_verdict(t['sym'], t['period'], t['open_bj'], t.get('sig_snap'))
        x = _t_pub(t)
        x['verdict'] = v
        day_trades.append(x)
    for t in trades:
        if t['close_bj'] and d0 <= t['close_bj'] < d1 and not any(x['id'] == t['id'] for x in day_trades):
            x = _t_pub(t)
            x['verdict'] = _signal_verdict(t['sym'], t['period'], t['open_bj'], t.get('sig_snap'))[0] if t['open_bj'] else 'unknown'
            day_trades.append(x)
    day_trades.sort(key=lambda x: x['open_bj'] or '')
    return {'date': day, 'status': status, 'items': items, 'trades': day_trades,
            'opens': len(day_open), 'max_concurrent': max_n}


def _save_daily_audit(day=None):
    """收盘战报后调用：把当天审计快照存档（周复盘聚合用，防信号流滚动丢失判定依据）。"""
    day = day or dt.date.today().isoformat()
    try:
        with _REVIEW_LOCK:
            d = _reviews_load()
            d.setdefault('daily', {})[day] = _audit_day(day)
            d['daily'][day]['saved_at'] = dt.datetime.now().isoformat(timespec='seconds')
            _reviews_save(d)
    except Exception as e:
        print('[复盘] 日审计存档失败:', e)


@app.get('/api/review/daily')
async def api_review_daily(date: str = ''):
    day = date or dt.date.today().isoformat()
    stored = _reviews_load().get('daily', {}).get(day, {})
    audit = stored if stored.get('items') is not None else _audit_day(day)
    return JSONResponse({'audit': audit, 'read': bool(stored.get('read')),
                         'dismissed': stored.get('dismissed', []), 'capital': _capital_base()})


@app.get('/api/review/streak')
async def api_review_streak():
    """连续已阅天数（从今天/昨天往回数，断档即停）。"""
    d = _reviews_load().get('daily', {})
    day = dt.date.today()
    if not d.get(day.isoformat(), {}).get('read'):
        day -= dt.timedelta(days=1)   # 今天还没点则从昨天起算，保住连续记录
    streak = 0
    while d.get(day.isoformat(), {}).get('read'):
        streak += 1
        day -= dt.timedelta(days=1)
    return JSONResponse({'streak': streak})


@app.post('/api/review/daily')
async def api_review_daily_post(request: Request):
    p = await request.json()
    day = str(p.get('date') or dt.date.today().isoformat())
    with _REVIEW_LOCK:
        d = _reviews_load()
        rec = d.setdefault('daily', {}).setdefault(day, {})
        if p.get('action') == 'read':
            rec['read'] = True
        elif p.get('action') == 'dismiss' and p.get('idx') is not None:
            dis = rec.setdefault('dismissed', [])
            if int(p['idx']) not in dis:
                dis.append(int(p['idx']))
        _reviews_save(d)
    return JSONResponse({'ok': True})


def _weekly_report(items, disp, done=None):
    """合规报告（2026-10-17 二次定稿）：不必等全部处置完——边处置边出阶段性结论，全处置后自动成终版。
    确认违规=你亲手点的【确实违规】；certain=数据可证的硬违规单列。
    经验分级参考职业交易纪律常识（报复性交易、连亏停手、单品种连错停做、盈利期松懈）。"""
    def agg(seq, k):
        out = {}
        for i in seq:
            key = str(i.get(k) or '未知')
            out[key] = out.get(key, 0) + 1
        return dict(sorted(out.items(), key=lambda x: -x[1]))

    certain = [i for i in items if i.get('sev') == 'certain']
    suspect = [i for i in items if i.get('sev') == 'suspect']
    info = [i for i in items if i.get('sev') == 'info']
    mis = [i for i in items if disp.get(i['key']) == 'misjudge']
    vio = [i for i in items if disp.get(i['key']) == 'violation']
    n = len(items)
    compliance = round((n - len(vio)) / n * 100) if n else 100
    vio_syms, vio_hours = agg(vio, 'sym'), agg(vio, 'hour')
    partial = done is not None and done < n

    advice = []
    if n and partial:
        advice.append(f'阶段性结论（已处置 {done}/{n}）——没处置完的项默认暂不计违规，全处置后刷新为终版。')
    if n:
        if compliance >= 90:
            advice.append('合规率 ≥90%：执行已不是瓶颈。职业经验：这个阶段最危险的敌人是松懈——盈利期悄悄省略流程，比亏损期的冲动更隐蔽，复盘流程照旧一步不省。')
        elif compliance >= 80:
            advice.append('合规率 80~89%：良好但有漏。看下面的聚合——违规已在品种/时段上集中，只挑最集中的那一个，定一条下周行动项，别贪多。')
        elif compliance >= 70:
            advice.append('合规率 70~79%（警戒区）：纪律问题开始成模式。职业共识：连亏之后最容易报复性开仓/变相加仓——到逐笔表里查一查，违规是不是紧跟在亏损单后面。')
        else:
            advice.append('合规率 <70%（危险区）：先谈生存再谈盈利。纪律崩塌期最好的交易是不交易——下周主动降半仓或减品种，用小单量把执行信心重新建起来，这是职业风控的标准处理。')
        # 误判不统计不建议（2026-10-17 定稿）：误判按钮的价值是逼用户回看当笔心态，
        # 手工做单误判恒有，等接入实盘账户再谈统计
        sym0 = next(iter(vio_syms), None)
        if sym0 and vio_syms[sym0] >= 3:
            advice.append(f'{sym0} 一周被你确认违规 {vio_syms[sym0]} 次：单品种反复出问题，职业惯例是连错 3 次停做该品种一个交易日，让注意力换台再回来。')
        hr0 = max(vio_hours, key=lambda k: vio_hours[k]) if vio_hours else None
        if hr0 and hr0 != '未知' and vio_hours[hr0] >= 2:
            advice.append(f'违规集中在 {hr0} 点时段（{vio_hours[hr0]} 次）：午后犯困/夜盘疲劳是经典的高违规时段，考虑该时段只看不动，或强制降仓。')
        if certain:
            advice.append(f'{len(certain)} 条是数据可证的硬违规（并发越界/单笔风险>2%）——这类没有误判空间，直接写进下周行动项。')
    return {'total': n, 'certain': len(certain), 'suspect': len(suspect), 'info': len(info),
            'misjudge': len(mis), 'violation': len(vio),
            'compliance': compliance, 'done': done, 'partial': partial,
            'vio_syms': vio_syms, 'vio_hours': vio_hours,
            'suspect_syms': agg(suspect, 'sym'), 'advice': advice}


def _weekly_data(week: str = ''):
    """周复盘聚合（页面接口与 Agent 共用的唯一数据源）。仅周一~周五；不算胜率盈亏。
    week 兼容两种格式：ISO 周（'2026-W47'，Agent/MCP 用）与具体日期（'2026-11-16'，
    前端周导航锚点用——2026-11-18 修旧 bug：此前只认 ISO 周，日期格式静默回退今天，
    导致"上周/下周"按钮永远显示当前周）。日期锚点自动吸附到所在周周一。"""
    try:
        if week and len(week) == 7:            # ISO 周：'2026-W47'
            anchor = dt.date.fromisoformat(week + '-1')
        elif week:                             # 具体日期：'2026-11-16'
            anchor = dt.date.fromisoformat(week)
        else:
            anchor = dt.date.today()
    except Exception:
        anchor = dt.date.today()
    monday = anchor - dt.timedelta(days=anchor.weekday())
    reviews = _reviews_load()
    days, items_all = {}, []
    for i in range(5):   # 周一~周五，周末不开盘
        day = (monday + dt.timedelta(days=i)).isoformat()
        stored = reviews.get('daily', {}).get(day, {})
        its = stored.get('items')
        # 旧格式快照（无稳定 key）不直接用，重算补上处置锚点
        a = stored if its is not None and all('key' in it for it in its) else _audit_day(day)
        days[day] = {'status': a['status'], 'items': a['items'], 'opens': a['opens']}
        items_all.extend(a['items'])
    d0 = dt.datetime.fromisoformat(monday.isoformat() + ' 00:00')
    d1 = d0 + dt.timedelta(days=5)
    trades = []
    for t in _all_trades():
        if (t['open_bj'] and d0 <= t['open_bj'] < d1) or (t['close_bj'] and d0 <= t['close_bj'] < d1):
            v, _ = _signal_verdict(t['sym'], t['period'], t['open_bj'], t.get('sig_snap')) if t['open_bj'] else ('unknown', None)
            t['verdict'] = v
            trades.append(_t_pub(t))
    trades.sort(key=lambda t: (t['close_bj'] or t['open_bj'] or ''), reverse=True)   # 序列化后已是字符串，字典序=时间序
    wk = f'{monday.isocalendar().year}-W{monday.isocalendar().week:02d}'
    saved = reviews.get('weekly', {}).get(wk, {})
    disp = saved.get('disp') or {}
    undone = [it for it in items_all if it['key'] not in disp]
    done, total = len(items_all) - len(undone), len(items_all)
    report = _weekly_report(items_all, disp, done=done) if items_all else None
    return {'week': wk, 'monday': monday.isoformat(), 'days': days,
            'items': items_all, 'disp': disp, 'done': done, 'total': total,
            'report': report, 'trades': trades, 'saved': saved}


@app.get('/api/review/weekly')
async def api_review_weekly(week: str = ''):
    return JSONResponse(_weekly_data(week))


@app.post('/api/review/weekly')
async def api_review_weekly_post(request: Request):
    p = await request.json()
    wk = str(p.get('week') or '')
    if not wk:
        return JSONResponse({'error': '缺少 week'}, status_code=400)
    with _REVIEW_LOCK:
        d = _reviews_load()
        rec = d.setdefault('weekly', {}).setdefault(wk, {})
        if p.get('disp') is not None:              # 逐项处置：合并（每次点一个按钮）
            rec.setdefault('disp', {}).update(p['disp'])
        if p.get('answers') is not None:
            rec['answers'] = p.get('answers') or {}
        if p.get('actions') is not None:
            rec['actions'] = (p.get('actions') or [])[:2]
        rec['confirm'] = p.get('confirm') or {}
        rec['saved_at'] = dt.datetime.now().isoformat(timespec='seconds')
        _reviews_save(d)
    return JSONResponse({'ok': True})


def _agent_weekly_pack(week: str = ''):
    """第一个 Agent（周复盘分析师）的数据包：聚合 + 用户问答/行动项/在办假设。
    脱敏在 agent/tools.redact_trades 收口（时间到小时、无资金总量）。"""
    assert agent_tools is not None          # 调用方（api_agent_weekly）已守卫；此处仅供类型检查
    d = _weekly_data(week)
    disp, tdisp = d['disp'], {}
    for it in d['items']:
        if it.get('trade'):
            tdisp.setdefault(it['trade'], {})[it['type']] = disp.get(it['key'])
    raw_trades = [dict(t, dispositions=tdisp.get(t['id'])) for t in d['trades']]
    questions_open = [{'text': q.get('text'), 'created': q.get('created')}
                      for q in _reviews_load().get('questions', []) if q.get('status') == 'open']
    saved = d['saved']
    rep = d['report']
    ans = saved.get('answers') or {}
    answers = {}
    for k, lab in (('q1', '该走没走_该进没进'), ('q2', '浮盈破例_加仓_止盈_手痒'), ('q3', '最难忍的冲动_最满意的执行')):
        if ans.get(k):
            answers[lab] = ans[k]
    try:   # 上周教练建议（连续性：这周验证上周说的做没做）
        prev_mon = dt.date.fromisoformat(d['monday']) - dt.timedelta(days=7)
        prev_wk = f'{prev_mon.isocalendar().year}-W{prev_mon.isocalendar().week:02d}'
        prev_agent = (_reviews_load().get('weekly', {}).get(prev_wk, {}).get('agent') or {}).get('text')
    except Exception:
        prev_agent = None
    return {'week': d['week'],
            'days': {k: {'status': v['status'], 'opens': v['opens']} for k, v in d['days'].items()},
            'compliance': {k: rep[k] for k in ('compliance', 'total', 'violation', 'certain',
                                               'misjudge', 'suspect', 'info', 'vio_syms', 'vio_hours')} if rep else None,
            'trade_flow': agent_tools.redact_trades(raw_trades),
            'audit_items': agent_tools.redact_audit_items(d['items']),
            'answers': answers or None,
            'actions': saved.get('actions') or None,
            'last_week_coach': prev_agent,
            'questions_open': questions_open or None}


@app.post('/api/agent/weekly')
async def api_agent_weekly(request: Request):
    """AI 纪律教练：分析一周复盘数据（只读，结果存档 weekly[week].agent，重跑覆盖）。"""
    if not (agent_llm and agent_weekly and agent_tools):
        return JSONResponse({'error': 'agent 包未加载，检查 server 启动日志'}, status_code=500)
    p = await request.json()
    d = _weekly_data(str(p.get('week') or ''))
    if not d['trades'] and not d['items']:
        return JSONResponse({'error': '本周无交易与审计数据，无可分析'}, status_code=400)
    if not agent_llm.get_key():
        return JSONResponse({'error': 'LLM 未配置：在 secret.py 配置 LLM_API_URL / LLM_MODEL / LLM_API_KEY'
                                      '（任何 OpenAI 兼容服务均可：智谱 / DeepSeek / OpenAI / 本地 Ollama）'}, status_code=400)
    pack = _agent_weekly_pack(d['week'])
    wa = agent_weekly                       # 局部别名：闭包/lambda 内 Pylance 不做跨变量收窄
    try:
        res = await asyncio.get_event_loop().run_in_executor(None, lambda: wa.run(pack))
    except Exception as e:
        return JSONResponse({'error': '分析失败：' + str(e)}, status_code=500)
    with _REVIEW_LOCK:
        rev = _reviews_load()
        rec = rev.setdefault('weekly', {}).setdefault(d['week'], {})
        rec['agent'] = {'text': res['text'], 'model': res['model'], 'created': res['created'],
                        'citations': res.get('citations') or [], 'tools_used': res.get('tools_used') or [],
                        'rounds': res.get('rounds') or 0}
        _reviews_save(rev)
    print(f"[agent] 周分析完成 {d['week']}（{res['model']}，{len(res['text'])} 字）")
    return JSONResponse({'ok': True, 'week': d['week'], 'agent': rec['agent']})


@app.get('/api/review/questions')
async def api_review_questions():
    return JSONResponse({'questions': _reviews_load().get('questions', [])})


@app.post('/api/review/questions')
async def api_review_questions_post(request: Request):
    p = await request.json()
    act = p.get('action')
    with _REVIEW_LOCK:
        d = _reviews_load()
        qs = d.setdefault('questions', [])
        if act == 'add':
            text = str(p.get('text') or '').strip()
            if text:
                qs.insert(0, {'id': str(int(time.time() * 1000)), 'text': text,
                              'created': dt.date.today().isoformat(), 'status': 'open', 'note': ''})
        else:
            qid = str(p.get('id') or '')
            q = next((x for x in qs if x['id'] == qid), None)
            if q:
                if act == 'resolve':
                    q['status'] = 'resolved'
                elif act == 'reject':
                    q['status'] = 'rejected'
                elif act == 'reopen':
                    q['status'] = 'open'
                elif act == 'delete':
                    qs.remove(q)
                elif act == 'note_add':      # 结论追加一条（带日期，可天天补）
                    t = str(p.get('text') or '').strip()
                    if t:
                        q.setdefault('notes', []).append(
                            {'date': dt.date.today().isoformat(), 'text': t[:500]})
                elif act == 'note_edit':
                    notes = q.setdefault('notes', [])
                    if not notes and q.get('note'):      # 旧数据单条 note 迁移
                        notes.append({'date': q.get('created', ''), 'text': q['note']})
                    try:
                        idx = int(p.get('idx', -1))
                    except (TypeError, ValueError):
                        idx = -1
                    if 0 <= idx < len(notes):
                        notes[idx]['text'] = str(p.get('text') or '')[:500]
                elif act == 'note_del':
                    notes = q.get('notes') or []
                    try:
                        idx = int(p.get('idx', -1))
                    except (TypeError, ValueError):
                        idx = -1
                    if 0 <= idx < len(notes):
                        notes.pop(idx)
        _reviews_save(d)
    return JSONResponse({'ok': True, 'questions': d.get('questions', [])})


@app.get('/api/review/monthly')
async def api_review_monthly(month: str = ''):
    m = month or dt.date.today().isoformat()[:7]
    trades = [t for t in _all_trades() if t['close_bj'] and t['close_bj'].isoformat()[:7] == m]
    pnls = [t['pnl'] for t in trades if t['pnl'] is not None]
    wins = [v for v in pnls if v > 0]
    losses = [v for v in pnls if v < 0]
    cum, peak, mdd = 0, 0, 0
    for t in sorted(trades, key=lambda x: x['close_bj']):
        if t['pnl'] is None:
            continue
        cum += t['pnl']
        peak = max(peak, cum)
        mdd = max(mdd, peak - cum)
    extreme: dict = {'best': None, 'worst': None}
    if pnls:
        extreme['best'] = _t_pub(max(trades, key=lambda t: t['pnl'] or 0))
        extreme['worst'] = _t_pub(min(trades, key=lambda t: t['pnl'] if t['pnl'] is not None else 0))
    d = _reviews_load()
    return JSONResponse({
        'month': m, 'trades': len(trades), 'net': sum(pnls),
        'win_rate': round(len(wins) / len(wins + losses) * 100) if (wins or losses) else None,
        'pf': (sum(wins) / abs(sum(losses))) if losses else None,
        'mdd': mdd,
        'best': extreme['best'], 'worst': extreme['worst'],
        'violations': sum(1 for k, v in d.get('daily', {}).items() if k[:7] == m and v.get('status') == 'red'),
        'questions': {'open': sum(1 for q in d.get('questions', []) if q['status'] == 'open'),
                      'resolved': sum(1 for q in d.get('questions', []) if q['status'] == 'resolved')},
        'capital': _capital_base()})


def _smart_markers(sym, period):
    """智能端点标记（用户定稿 2026-10-11）：只标当前有效结构上的买卖点，
    判不出的一律不显示（不回落成价格）。
    A类确认 → 2买/2卖（回调/反抽笔端点即买卖点位）；
    B类确认/触发 → 3买/3卖（回踩笔端点）；候选事件触发笔端点是突破极值、不是买卖点位，不标。
    同刻同向多标签合并（如 A类确认+B类确认同点位 → '2买+3买'）。"""
    labels = {}
    for ev in _pattern_events:
        if ev.get('symbol') != sym or ev.get('period') != period:
            continue
        p = str(ev.get('pattern') or '')
        if 'CONF' not in p and 'TRIG' not in p:
            continue   # 候选事件端点是突破极值，不是买卖点位
        if 'VREV' in p:
            lab, pos, color = ('2买', 'belowBar', '#ef5350') if 'LONG' in p else ('2卖', 'aboveBar', '#26a69a')
        elif '3BUY' in p:
            lab, pos, color = '3买', 'belowBar', '#ef5350'
        elif '3SELL' in p:
            lab, pos, color = '3卖', 'aboveBar', '#26a69a'
        else:
            continue
        try:
            # 与 engine.get_live 的 marker 时间基准一致：naive 北京时间按 UTC 取 epoch（前端 +8h 修正）
            ts = int(dt.datetime.fromisoformat(str(ev['time'])).replace(tzinfo=dt.timezone.utc).timestamp())
        except Exception:
            continue
        labels.setdefault((ts, pos), set()).add(lab)
    markers = [{'time': ts, 'position': pos, 'color': color, 'shape': 'circle',
                'text': '+'.join(sorted(labs))}
               for (ts, pos), labs in labels.items()
               for color in ['#ef5350' if pos == 'belowBar' else '#26a69a']]
    markers.sort(key=lambda m: m['time'])
    return markers[-30:]


@app.get('/api/live')
async def api_live(sym: str, period: str = '15', subpeak: str = '1',
                   algo: str = 'normal', strict: str = '1', fxcheck: str = 'strict',
                   endpeak: str = '1', gap: str = '0',
                   zsextend: str = '1', zsmerge: str = '0', zsfirst: str = '0',
                   mk: str = 'price', force: str = '0'):
    """看盘模式：指定周期K线+笔，独立于15分钟预警缓存。
    六个笔开关对应 chan.py CBiConfig，默认值=原版默认：
    algo(normal/fx) strict(1/0) fxcheck(loss/half/strict/totally)
    endpeak(1/0) subpeak(1/0) gap(1/0)
    三个中枢开关（边界处理参考 chan.py，默认=最标准缠论）：
    zsextend(1/0)中枢延伸 zsmerge(1/0)相邻中枢合并 zsfirst(1/0)允许首笔成枢"""
    if period not in ('30', '1', '3', '5', '15', '30m', '60', 'daily'):
        period = '15'
    if algo not in ('normal', 'fx'):
        algo = 'normal'
    if fxcheck not in ('loss', 'half', 'strict', 'totally'):
        fxcheck = 'strict'
    bi_conf = {
        'bi_algo': algo,
        'is_strict': strict != '0',
        'bi_fx_check': fxcheck,
        'bi_end_is_peak': endpeak != '0',
        'bi_allow_sub_peak': subpeak != '0',
        'gap_as_kl': gap == '1',
    }
    zs_conf = {
        'zs_extend': zsextend != '0',
        'zs_merge': zsmerge == '1',
        'zs_first_bi': zsfirst == '1',
    }
    try:
        # 2026-10-26 致命修复：取数是同步阻塞（锁内等待/重连/等历史块最坏分钟级），
        # 直接在主线程跑会把整个事件循环冻住——连页面HTML都发不出去
        # （浏览器左上角转圈圈、重启后8000全端口无响应的真凶）。一律丢线程池。
        loop = asyncio.get_event_loop()
        s = await loop.run_in_executor(
            None, lambda: engine.get_live(sym, period, bi_conf=bi_conf, zs_conf=zs_conf, force=force == '1'))
        # 端点标记三档（⚙→📊 图表设置）：price=只有价格文字无圆点 / bs=原版箭头+买卖 / smart=2买3买2卖3卖（判不出不显示）
        if mk == 'bs':
            for m in s.get('markers') or []:
                m['text'] = '买' if m.get('position') == 'belowBar' else '卖'
                m['shape'] = 'arrowUp' if m.get('position') == 'belowBar' else 'arrowDown'
        elif mk == 'price':
            for m in s.get('markers') or []:
                m['size'] = 0   # 圆点缩为不可见，只留价格文字（marker 形状是必需项，库不支持无形状）
        elif mk == 'smart':
            s['markers'] = _smart_markers(sym, period)
        return JSONResponse(s)
    except Exception as e:
        return JSONResponse({'symbol': sym, 'error': str(e)[:120]}, status_code=200)
@app.get('/api/trading_status')
async def api_trading_status():
    """当前交易时段状态，供前端决定是否自动刷新。"""
    return JSONResponse(trading_time.trading_status())


@app.get('/api/contracts')
async def api_contracts():
    """盯盘合约清单（按 config.py 顺序），供详情页上下切换合约。"""
    return JSONResponse({'contracts': [{'symbol': c['symbol'], 'name': c['name']} for c in config.CONTRACTS]})


@app.post('/api/popups/dismiss')
async def api_popups_dismiss(request: Request):
    """弹卡全局叉掉（2026-10-22 跨浏览器定稿）：任一端点 × → 广播 popup_dismiss → 所有端同步消失。
    消息记入 WS 历史：晚打开的端消化历史时先处理叉掉记录，被叉的卡不复活。
    全新端点，不动任何既有接口字段。"""
    try:
        raw = await request.json()
    except Exception:
        raw = {}
    fp = str(raw.get('fp') or '')
    if not fp:
        return JSONResponse({'ok': False, 'error': 'missing fp'})
    msg = {'type': 'popup_dismiss', 'fp': fp, 'ts': time.time()}
    manager.remember(msg)
    await manager.broadcast(msg)
    return JSONResponse({'ok': True})


@app.get('/api/alerts')
async def api_get_alerts():
    return JSONResponse({'alerts': alert_manager.get_alerts()})


@app.get('/api/triggered_alerts')
async def api_get_triggered_alerts():
    return JSONResponse({'alerts': alert_manager.get_triggered_alerts()})


@app.post('/api/alerts')
async def api_add_alert(symbol: str, name: str, price: float, direction: str):
    a = alert_manager.add_alert(symbol, name, price, direction)
    return JSONResponse({'ok': True, 'alert': a})


@app.delete('/api/alerts/{alert_id}')
async def api_remove_alert(alert_id: str):
    alert_manager.remove_alert(alert_id)
    return JSONResponse({'ok': True})


@app.patch('/api/alerts/{alert_id}')
async def api_update_alert(alert_id: str, request: Request):
    try:
        body = await request.json()
    except:
        body = {}
    price = body.get('price')
    direction = body.get('direction')
    alert = alert_manager.update_alert(alert_id, price=price, direction=direction)
    if alert:
        return JSONResponse({'ok': True, 'alert': alert})
    return JSONResponse({'ok': False, 'error': 'not found'}, status_code=404)


@app.post('/api/alerts/clear_triggered')
async def api_clear_triggered():
    alert_manager.clear_triggered()
    return JSONResponse({'ok': True})


@app.post('/api/alerts/clear_all')
async def api_clear_all():
    alert_manager.clear_all()
    return JSONResponse({'ok': True})


# ===== 一键止损线（详情页 · 按现价反算金额/手数/点数）=====
# 存 JSON 文件（用户定稿 2026-10-10：像预警线一样随文件活，项目重启也在）。
# 每个品种一条通用线（不按级别分——止损位是交易的属性，拖动就是为了调整）。
_SL_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data', 'sl_lines.json')
_sl_lines = {}   # symbol -> {'price': float, 'ts': float}

def _sl_load():
    global _sl_lines
    try:
        with open(_SL_FILE, 'r', encoding='utf-8') as f:
            _sl_lines = json.load(f)
    except Exception:
        _sl_lines = {}

def _sl_save():
    try:
        os.makedirs(os.path.dirname(_SL_FILE), exist_ok=True)
        with open(_SL_FILE, 'w', encoding='utf-8') as f:
            json.dump(_sl_lines, f, ensure_ascii=False, indent=1)
    except Exception as e:
        print('[sl_line] 写文件失败：', e)

_sl_load()


@app.get('/api/sl_line')
async def api_sl_get(sym: str):
    rec = _sl_lines.get(sym)
    return JSONResponse({'price': rec['price'] if rec else None})


@app.post('/api/sl_line')
async def api_sl_set(request: Request):
    try:
        d = await request.json()
        sym = str(d['sym'])
        price = float(d['price'])
    except Exception:
        return JSONResponse({'ok': False, 'error': 'bad params'}, status_code=400)
    _sl_lines[sym] = {'price': price, 'ts': time.time()}
    _sl_save()
    return JSONResponse({'ok': True})


@app.delete('/api/sl_line')
async def api_sl_del(sym: str):
    _sl_lines.pop(sym, None)
    _sl_save()
    return JSONResponse({'ok': True})


@app.websocket('/ws')
async def ws_endpoint(ws: WebSocket):
    role = ws.query_params.get('role', 'pc')
    if role not in ('pc', 'm'):
        role = 'pc'
    conn = await manager.connect(ws, role)
    try:
        while True:
            data = await ws.receive_json()
            t = data.get('type')
            if t in ('signal', 'chat', 'ack'):
                msg = dict(data)
                msg['from'] = role
                msg['ts'] = time.time()
                manager.remember(msg)
                await manager.broadcast(msg, exclude=ws)
                if t == 'chat':
                    asyncio.create_task(_chat_alert_hook(msg))   # 留言直说"甲醇3402"即设线
            elif t == 'refresh_request':
                asyncio.create_task(do_refresh(broadcast=True))
            elif t == 'get_overview':
                ov = await asyncio.get_event_loop().run_in_executor(None, engine.get_overview)
                await manager.send(ws, {'type': 'overview', 'overview': ov, 'ts': time.time()})
    except WebSocketDisconnect:
        manager.disconnect(conn)
        await manager.broadcast({'type': 'devices', 'devices': manager.devices(), 'ts': time.time()})
    except Exception:
        manager.disconnect(conn)
        await manager.broadcast({'type': 'devices', 'devices': manager.devices(), 'ts': time.time()})


if __name__ == '__main__':
    # ============ 启动命令行（用户定稿 2026-10-12）：↑↓ 选择 + 回车确认；-y 全默认 ============
    import sys as _sys

    _ASK = _sys.stdin.isatty() and not ('-y' in _sys.argv[1:] or '--yes' in _sys.argv[1:])

    _C, _Y, _G, _R, _B, _D, _RST = '\033[36m', '\033[33m', '\033[32m', '\033[31m', '\033[1m', '\033[2m', '\033[0m'

    def _mask(u):
        u = str(u)
        return u[:3] + '****' + u[-2:] if len(u) > 7 else u[0] + '****'

    def _load_accounts():
        """secret.py 只存数据；本函数负责读取与兼容（新 ACCOUNTS / 旧 TQ_USER）"""
        try:
            import secret
            accs = getattr(secret, 'ACCOUNTS', None)
            if accs:
                return [(a.get('name') or a['user'], a['user'], a['pwd']) for a in accs]
            u = getattr(secret, 'TQ_USER', None)
            pw = getattr(secret, 'TQ_PASS', None)
            if not (u and pw):
                raise RuntimeError('secret.py 缺少 TQ_USER/TQ_PASS（新格式请改用 ACCOUNTS 列表）')
            return [('main', u, pw)]
        except ImportError:
            return []

    def _pick(title, options, default_idx):
        """↑↓ 移动 + 回车确认（零依赖）；Windows 用 msvcrt，Unix 用 termios；
非交互环境（管道/自启）直接用默认"""
        if not _ASK:
            return default_idx
        sel = max(0, min(default_idx, len(options) - 1))

        def _draw(first):
            if not first:
                print(f'\x1b[{len(options)}A', end='')   # 光标上移重画
            for i, o in enumerate(options):
                cur, hl = ('❯ ', _C + _B) if i == sel else ('  ', _D)
                print(f'  {cur}{hl}{o}{_RST}\x1b[K')

        print(title)
        if _sys.platform == 'win32':
            import msvcrt
            # 旧版 conhost 需手动开启 ANSI 转义序列；Windows Terminal 默认已开
            try:
                import ctypes
                _k32 = ctypes.windll.kernel32
                _h = _k32.GetStdHandle(-11)
                _mode = ctypes.c_uint32()
                if _k32.GetConsoleMode(_h, ctypes.byref(_mode)):
                    _k32.SetConsoleMode(_h, _mode.value | 0x0004)
            except Exception:
                pass
            print('\x1b[?25l', end='')   # 隐藏光标
            _draw(True)
            try:
                while True:
                    ch = msvcrt.getwch()
                    if ch in ('\x00', '\xe0'):    # 功能键前缀，需再读一键
                        k = msvcrt.getwch()
                        if k == 'H':              # ↑
                            sel = (sel - 1) % len(options)
                        elif k == 'P':            # ↓
                            sel = (sel + 1) % len(options)
                    elif ch in ('\r', '\n'):
                        return sel
                    elif ch == '\x03':
                        raise KeyboardInterrupt
                    _draw(False)
            finally:
                print('\x1b[?25h', end='')
            return sel
        import termios, tty
        fd = _sys.stdin.fileno()
        old = termios.tcgetattr(fd)
        print('\x1b[?25l', end='')   # 隐藏光标
        try:
            tty.setcbreak(fd)
            _draw(True)
            while True:
                ch = _sys.stdin.read(1)
                if ch == '\x1b':
                    seq = _sys.stdin.read(2)
                    if seq == '[A':
                        sel = (sel - 1) % len(options)
                    elif seq == '[B':
                        sel = (sel + 1) % len(options)
                elif ch in ('\r', '\n'):
                    return sel
                elif ch == '\x03':
                    raise KeyboardInterrupt
                _draw(False)
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)
            print('\x1b[?25h', end='')

    print()
    print(f'  {_B}⚡ 缠论预警 · 监控服务{_RST}')
    print(f'  {_D}{"─" * 48}{_RST}')

    # ---- ① 天勤账户（先选账户，用户定稿 2026-10-12）----
    accs = _load_accounts()
    acc_name = ''
    if not accs:
        print(f'  {_C}①{_RST} {_B}天勤账户{_RST}   {_R}⚠ 未找到 secret.py —— 行情登录会失败{_RST}')
    else:
        _LAST_ACC = os.path.join(_HERE, 'data', 'last_account.json')
        last_user = ''
        try:
            with open(_LAST_ACC, encoding='utf-8') as f:
                last_user = json.load(f).get('user', '')
        except Exception:
            pass
        default_i = next((i for i, a in enumerate(accs) if a[1] == last_user), 0)
        opts = [f'👤 {name}   {_mask(user)}' for name, user, _p in accs]
        idx = _pick(f'  {_C}①{_RST} {_B}天勤账户{_RST} {_D}(↑↓ 移动，回车确认){_RST}', opts, default_i)
        name, user, pwd = accs[idx]
        acc_name = name
        import tqsdk_data as _tq
        _tq.set_account(user, pwd)
        try:
            with open(_LAST_ACC, 'w', encoding='utf-8') as f:
                json.dump({'name': name, 'user': user}, f)
        except Exception:
            pass
        print(f'  {_C}①{_RST} 账户 → {_G}{name}{_RST} {_D}({_mask(user)}){_RST}')

    # ---- ② 监控服务 ----
    mon_opts = ['🔔 开启   （扫描 · 矩阵卡片 · 总览信号）',
                '🌙 关闭   （只剩看盘；价格预警/手续费不受影响）']
    idx = _pick(f'  {_C}②{_RST} {_B}监控服务{_RST} {_D}(↑↓ 移动，回车确认){_RST}', mon_opts, 0 if _MON['enabled'] else 1)
    _MON['enabled'] = (idx == 0)
    _monitor_save()
    print(f'  {_C}②{_RST} 监控 → ' + (_G + '🔔 开启' if _MON['enabled'] else _D + '🌙 关闭（价格预警/手续费/看盘不受影响）') + _RST)

    print(f'  {_D}{"─" * 48}{_RST}')
    ip = lan_ip()
    mon_txt = (_Y + '🔔 开' if _MON['enabled'] else _D + '🌙 关') + _RST
    print(f'  🚀 {_B}启动中{_RST} → {_C}http://localhost:{PORT}/pc{_RST}')
    print(f'     📱 手机列表  http://{ip}:{PORT}/m   （手机连同一 WiFi）')
    print(f'     🔔 监控: {mon_txt}   👤 账户: {acc_name or "（未配置）"}   {_D}Ctrl+C 退出{_RST}')
    print(f'  {_D}{"─" * 48}{_RST}')
    # 预初始化天勤连接（后台线程，不阻塞启动）
    def _init_tq():
        try:
            import tqsdk_data as tq
        except Exception as e:
            print(f'[TqData] 导入数据源模块失败: {e}')
            return
        if not accs:
            return
        try:
            tq.TqData()._ensure_api()
            print(f'[TqData] 天勤连接预初始化完成（账户: {acc_name}）')
        except tq.TqAuthError as e:
            # 致命认证错误：明确提示用户改 secret.py 后重启，不会静默重试
            print(f'[TqData] 预初始化失败（致命 - 不会自动重试）: {e}')
        except Exception as e:
            # 网络等瞬时错误：保留旧的"首次请求时会自动重试"提示
            print(f'[TqData] 预初始化失败（首次请求时会自动重试）: {e}')
    import threading as _th
    _th.Thread(target=_init_tq, daemon=True).start()
    try:
        uvicorn.run(app, host='0.0.0.0', port=PORT, log_level='warning')
    finally:
        # 优雅退出（用户 2026-10-15）：Ctrl+C / 正常关闭都打印收尾横幅并落盘事件快照
        try:
            _pattern_save_snapshot()
        except Exception:
            pass
        _G2, _D2, _RST2, _B2 = '\033[32m', '\033[2m', '\033[0m', '\033[1m'
        print(f'\n  {_D2}{"─" * 48}{_RST2}')
        print(f'  👋 {_B2}正在退出{_RST2}  事件快照已保存：'
              f'{_G2}{len(_pattern_events)} 条{_RST2}（下次启动自动恢复）')
        print(f'     账户: {acc_name or "（未配置）"}   {_D2}今天辛苦了，再见{_RST2}')
        print(f'  {_D2}{"─" * 48}{_RST2}')
