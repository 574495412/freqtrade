"""DAmorné riskexit609 session_low. Only feature IO and session bounds are supplied externally."""
from contextvars import ContextVar
FRAMES=ContextVar("features")

from types import SimpleNamespace
import pandas as pd
from decimal import Decimal as D

ARM = 'RX'
SCALE = True
MINIMUM = True
FOLLOW = True
KEY = 'SOXL-USDT'

def pulse(r):
    if r.net != int(r.net): raise ValueError("fractional signed print count")
    if r.gap or r.net*r.net < 4*r.n:
        return 0
    move = D(str(r.px))-D(str(r.op))
    if abs(move)*1000 < D(str(r.op)) or move*int(r.net) <= 0:
        return 0
    return 1 if r.net > 0 else -1

def step(x):
    return (x*100//1)/100

def lots(value):
    raw = D(str(value))
    rounded = raw.quantize(D('.01'))
    if abs(raw-rounded)>D('1e-8'):
        raise ValueError('SOXL fill off lot grid')
    return rounded

def leverage(width):    return max(1,min(25,int(1/(max(.02,width)+.02))))


def profit_exit(s,now,px,cost):
    if s.trim_at is None or not s.spent or s.anchor is None:
        return px*1.0004<=cost*.9696
    return now%60000==0 and now-60000>=s.expanded_at and s.minute_low[now]<=s.anchor*.99

def mark_signal(mark,close,px):
    if not (mark and mark>0 and close and close>0 and px and px>0):return False
    covered=close*.9996>mark*1.0004
    return px*.9996>mark*1.0004 and not covered

class TrialEngine:
    def __init__(self):
        self.reset()

    def reset(self):
        self.exit = self.trim = False
        self.completed=0
        self.pair_limit=D(0)
        self.budget = None
        self.batch = self.ordered = D(0)
        self.anchor = self.breach = self.wave = None
        self.done = False
        self.job = self.cash_anchor = None
        self.trim_at = None
        self.seen = False
        self.reverse = self.resting = False
        self.probe = self.cost = self.spent = D(0)
        self.expanded_at=None

    def generate(self, data_map):
        self.__init__()
        self.leverage_by_minute={}
        self.minutes={}
        g=data_map[KEY]
        idx=g.index.as_unit("ms").asi8
        self.daily_low=dict(zip(idx+60000,g.low.groupby(idx//86400000).cummin()))
        self.minute_low=dict(zip(idx+60000,g.low))
        self.last_trade_close=dict(zip(idx+60000,g.close.where(g.volume>0)))
        self.bars={}
        self.seconds={}
        self.bids={}
        d=FRAMES.get()["trial_market"]
        self.market={r.sent:r for r in d.itertuples()}
        self.confirm={r.t:r for r in FRAMES.get()["confirm"].itertuples()}
        self.spreads=FRAMES.get()["spreads"].set_index('t').spread.to_dict()
        for t in self.market:
            self.minutes.setdefault(t//60000*60000,[]).append(t)
        return {k:{s:pd.Series(0.,index=v.index) for s in ('LONG','SHORT')} for k,v in data_map.items()}

    def hedge_tape_decision_clocks(self,minute):
        return self.minutes.get(pd.Timestamp(minute).value//1000000,[])

    def select_hedge_tape_orders(self,scores,state,timestamp,fills):
        for f in fills:
            qty = abs(lots(f['signed_quantity']))
            amount = qty*D(str(f['execution_price']))
            if f['action']=='close':
                self.reset()
            elif f['action']=='reduce':
                if not self.spent and not self.trim:
                    self.budget=None
                    self.ordered=D(0)
                if not self.spent and not self.trim:
                    self.trim_at = pd.Timestamp(timestamp).value//1000000
                self.trim = True
            elif self.budget is None:
                self.probe += qty
                self.cost += amount
            else:
                if not self.spent:
                    self.expanded_at=pd.Timestamp(timestamp).value//1000000
                self.spent += amount
                self.batch += qty
                if self.batch>self.ordered:
                    raise ValueError('parent overfill')
                if self.batch==self.ordered:
                    self.completed+=1
                    self.batch = self.ordered = D(0)
        return {}

    def select_hedge_tape_clock_orders(self,scores,state,timestamp):
        now = pd.Timestamp(timestamp).value//1000000
        m=now//60000*60000
        side='SHORT'
        live=state['positions'].get(KEY,{}).get(side)
        pending=state['pending_orders'].get(KEY,{}).get(side)
        row=getattr(self,"deferred_row",None) or self.market.get(now)
        if not live:
            if pending or row is None or not row.entry or now in self.events:
                return {}
            if not self.book.start<=now<self.book.cut-300000:
                return {}
            self.reset()
            self.cash_anchor=self.spreads.get(m)
            self.anchor=self.daily_low.get(m) if m%86400000 else None
            qty=trial_size(D(str(row.px)),D(str(state['equity'])),True)
            if not qty:return {}
            self.leverage=leverage(self.width[m])
            return {KEY:{side:dict(target_quantity=float(qty),entry_leverage=self.leverage,
                    limit_price=round(row.px*.995,2),execution='aggressive',delay_ms=1000,ttl_ms=5000)}}
        start=pd.Timestamp(state['position_entry_times'][KEY][side]).value//1000000
        age=now-start
        cost=live['entry_price']
        px=self.book.snap.get(now,self.prices[m]) if row is None else row.px
        if now%10000==0 and self.spent and self.trim_at is None:
            if self.exit or (age>=3600000 and self.waiting is not None) or now>=self.book.cut or px>=cost*1.02 or (self.resting and not pending):
                self.exit=True
                self.resting=False
                return {KEY:{side:dict(target_quantity=0.,limit_price=round(px*1.005,2),
                                        execution='aggressive',delay_ms=1000,ttl_ms=10000)}}
            if pending:return {}
            self.resting=True
            cover=(self.cost/self.probe*D('.97')).quantize(D('.01'))
            return {KEY:{side:dict(target_quantity=0.,limit_price=float(cover),
                                    execution='passive',delay_ms=1000,ttl_ms=7200000)}}
        if now%10000==0:
            if (self.exit or age>=3600000 or now>=self.book.cut or px>=cost*1.02
                    or (age>=300000 and not self.spent and not self.trim and px*1.0004>=cost*.9996)
                    or profit_exit(self,now,px,cost) or (not self.spent and self.trim_at is not None and now-self.trim_at>=300000)):
                self.exit=True
                if pending and pending['target_quantity']==0:return {}
                return {KEY:{side:dict(target_quantity=0.,limit_price=round(px*1.005,2),
                                       execution='aggressive',delay_ms=1000,ttl_ms=10000)}}
        if not SCALE or pending or self.spent or self.exit or age>=3600000 or now>=self.book.cut:
            return {}
        if not self.trim and now%60000==0 and now in self.book.snap and px<=cost*.99:
            reduce_lots=round(live['size']*100)//4
            if reduce_lots:
                remaining=(round(live['size']*100)-reduce_lots)/100
                return {KEY:{side:dict(target_quantity=remaining,limit_price=round(px*1.005,2),
                                       execution='aggressive',delay_ms=1000,ttl_ms=10000)}}
        if self.budget is not None or not permit(now,start,self.trim_at):return {}
        if self.trim:
            if row is None or row.entry or px*1.0004>=cost*.9996:return {}
        else:
            if now%10000 or m<=start//60000*60000 or self.cash_anchor is None:return {}
            if self.spreads.get(m,0)<=self.cash_anchor:return {}
            proof=self.confirm.get(now)
            if proof is None or not proof.edge>0:return {}
            if proof.last-61000<start:
                if m-60000<start or not mark_signal(state["previous_mark_closes"].get(KEY),
                        self.last_trade_close.get(m),self.book.snap.get(now)):return {}
            px=self.book.snap.get(now)
            if px is None or px<cost:return {}
        limit=min(direct_size(state,px,self.leverage,self.width[m]),int(self.depth[m]))
        if not self.trim:
            limit=min(limit,int(100*state['account_equity']/px))
        held=round(100*live['size'])
        if (limit-held)*px<500:return {}
        self.budget=D(str(state['equity']))
        self.ordered=D(limit-held)/100
        return {KEY:{side:dict(target_quantity=limit/100,limit_price=px,execution='passive',
                               delay_ms=1000,ttl_ms=19000)}}

def trial_size(px,equity,allow_minimum):
    if equity<=0:return D(0)
    limit=(px*D('.995')).quantize(D('.01'))
    if limit<=0:return D(0)
    q=step(min(D(10),equity/1000)/px)
    if q*limit<5:
        if not allow_minimum:return D(0)
        q=(D(5)/limit).quantize(D('.01'),rounding='ROUND_CEILING')
    if q*px>10 or equity<q*px:return D(0)
    return q


def permit(now,start,trim):
    last=start if trim is None else trim
    return 0<=now-last<300000

class SideEngine(TrialEngine):
    def generate(self, data_map):
        base = super().generate(data_map)
        g = data_map[KEY]
        self.prices = dict(zip(g.index.as_unit("ms").asi8 + 60000, g.close))
        self.depth = dict(zip(self.prices, g.volume.rolling(5).sum()))
        self.events = {r.sent: r for r in FRAMES.get()["gap"].itertuples()}
        self.vol = dict(zip(self.prices, g.volume))
        w = g.high.rolling(60).max() / g.low.rolling(60).min() - 1
        self.width = dict(zip(self.prices, w))
        for t in self.events:
            m = t // 60000 * 60000
            self.minutes[m] = sorted(set(self.minutes.get(m, [])) | {t})
        self.extra = None
        return base

    def hedge_tape_decision_clocks(self, minute):
        t = pd.Timestamp(minute).value // 1000000
        clocks = super().hedge_tape_decision_clocks(minute)
        return sorted({t, *clocks})

    def select_hedge_tape_orders(self, scores, state, timestamp, fills):
        if self.extra is not None:
            if self.extra.mechanism=="split":
                for f in fills:
                    if f["action"] in ("open","increase"):
                        self.slices.append((round(100*abs(f["signed_quantity"])),f["execution_price"]))
            if any(f["action"] == "close" for f in fills):
                self.extra = None
                self.flatten = False
                self.reset()
            return {}
        return super().select_hedge_tape_orders(scores, state, timestamp, fills)

    def select_hedge_tape_clock_orders(self, scores, state, timestamp):
        t = pd.Timestamp(timestamp).value // 1000000
        pos = state["positions"].get(KEY, {})
        pending = state["pending_orders"].get(KEY, {})
        if state.get("pending_reductions",{}).get(KEY,{}).get("SHORT"):
            assert self.extra is not None and self.extra.mechanism=="split"
            pending=True
        if self.extra is None:
            order = super().select_hedge_tape_clock_orders(scores, state, timestamp)
            if order or pos or pending or t not in self.events:
                return order
            self.extra = self.events[t]
            self.slices=[]
            self.scheduled=None
            self.risk_cut=False
            self.base_volume = self.depth[t // 60000 * 60000]
            self.volume_seen = 0.0
            self.last_minute = t // 60000 * 60000 - 60000
            self.take = self.flatten = False
            self.lev = int(1 / (max(0.02, self.width[t // 60000 * 60000]) + 0.0258))
            self.released = False
            self.clip_units = None
            self.last_size = 0
            self.add_until = t + 300000
            self.goal = int(0.95 * state["available_cash"] * self.lev * 100 / self.extra.px)
        e = self.extra
        if e.mechanism=="direct":
            state=state["split_budget"]
            if t==e.sent:
                self.goal=direct_size(state,e.px,self.lev,self.width[t//60000*60000])
        if t != e.sent and t % 60000:
            if self.scheduled and not self.risk_cut and not self.flatten and t%10000==0 and not pending and t-e.sent<7200000:
                live=pos["SHORT"]
                return self.passive_stage(round(100*live["size"]))

            return {}
        side = "LONG" if e.side == 1 else "SHORT"
        live = pos.get(side)
        if not live and t != e.sent and not pending:
            self.extra = None
            return {}
        if not live and pending:
            return {}
        minute = t // 60000 * 60000
        px = e.px if t == e.sent else self.prices[t]
        held = round(100 * live["size"]) if live else 0
        age = t - e.sent
        if live and e.mechanism == "split":
            if age < 300000 and not self.released:
                if px * 1.0004 < live["entry_price"] * 0.9996:
                    self.released = True
                    available = state["split_budget"]["available_cash"]
                    self.goal = held + int(0.95 * max(0, available) * self.lev * 100 / px)
            if self.released:
                state = state["split_budget"]
                if held > self.last_size:
                    self.add_until = t + 300000
                self.last_size = held
        ceiling = max(0, state["equity"]) * self.lev * 100 / px
        if minute > self.last_minute:
            self.volume_seen += self.vol[minute]
            self.last_minute = minute
        active = False
        if live and (self.flatten or age >= 7200000):
            target = 0
            self.flatten = active = True
        elif live and held > ceiling:
            target = int(0.95 * ceiling)
            if target * px < 500:
                target = 0
            self.risk_cut=True
            self.take = active = True
        else:
            if pending:
                return {}
            room = int(0.95 * max(0, state["available_cash"]) * self.lev * 100 / px)
            quota = int(self.goal * min(1.0, self.volume_seen / self.base_volume)) if self.base_volume > 0 else 0
            target = min(quota, held + min(room, int(self.vol[minute])))
            if e.mechanism == "split" and target > held:
                shock = self.width[minute]
                if not 0 <= shock < float("inf"):
                    raise ValueError("invalid trailing hourly range")
                shock = max(shock, 0.03)
                reserve = stress_per_unit(shock)
                limit = int(max(0, state["equity"]) * 100 / (px * reserve))
                target = min(target, max(held, limit))
                if live:
                    assert self.clip_units is not None and self.clip_units > 0
                    target = min(target, held + self.clip_units)
            if e.mechanism == "direct":
                target = self.goal if not live else held
            expired = t >= self.add_until if live and e.mechanism == "split" and self.released else age >= 300000
            if self.take or expired or (target - held) * px < 500:
                if not live:
                    self.extra = None
                    return {}
                self.take = True
                if e.mechanism=="split" and not self.risk_cut:
                    if self.scheduled is None:
                        assert sum(q for q,p in self.slices)==held
                        self.scheduled=group_prices(self.slices,self.width[minute])
                    return self.passive_stage(held)
                if e.mechanism == "direct" and e.side == -1:
                    goal = round(live["entry_price"] * ((1 - (0.03 + 0.0004)) / (1 + 0.0004)), 2)
                    if px > goal:
                        return {}
                    self.flatten = True
                    return {KEY: {side: dict(target_quantity=0.0,
                        limit_price=round(px * 1.005, 2), execution="aggressive",
                        delay_ms=1000, ttl_ms=10000)}}
                return {
                    KEY: {
                        side: dict(
                            target_quantity=0.0,
                            limit_price=round(live["entry_price"] * ((1 + e.side * (0.03 + 0.0004)) / (1 - e.side * 0.0004)), 2),
                            execution="passive",
                            delay_ms=1000,
                            ttl_ms=7200000,
                        )
                    }
                }
        order = dict(
            target_quantity=target / 100,
            limit_price=round(px * (1 - e.side * 0.005 if active else 1), 2),
            execution="aggressive" if active else "passive",
            delay_ms=1000,
            ttl_ms=600000 if not live and e.mechanism == "direct" else 60000,
        )
        if not live:
            order["entry_leverage"] = self.lev
        return {KEY: {side: order}}

    def passive_stage(self,held):
        for left,quote in self.scheduled:
            if held>left:
                return {KEY:{"SHORT":dict(target_quantity=left/100,limit_price=quote,execution="passive",delay_ms=1000,ttl_ms=7200000)}}
        raise AssertionError("no remaining quantity")

def group_prices(fills,width):
    if not 0<=width<float("inf"):raise ValueError("invalid width")
    edge=max(D(".03"),D(str(width)))
    def cost(seq):
        return sum(D(str(p))*q for q,p in seq)/sum(q for q,p in seq)
    def quote(seq):
        return float(round(cost(seq)*(D(".9996")-edge)/D("1.0004"),2))
    if quote(fills)<=0 or edge>=D(".9996"):return [(0,float(round(cost(fills)*9696/10004,2)))]
    avg=cost(fills)
    high=[(q,p) for q,p in fills if D(str(p))>avg]
    low=[(q,p) for q,p in fills if D(str(p))<=avg]
    if not high or not low or min(sum(q for q,p in f)*quote(f) for f in (high,low))<500:
        return [(0,quote(fills))]
    return [(sum(q for q,p in low),quote(high)),(0,quote(low))]

class LongCycle:
    extra = None
    ordered = False

    def __init__(self, g, start, cut):
        self.start, self.cut = start, cut
        self.prices = dict(zip(g.index.as_unit("ms").asi8 + 60000, g.close))
        prior = g.shift(1)
        bull = g.close > prior.high.rolling(1440).max()
        bear = g.close < prior.low.rolling(1440).min()
        active = bull.astype("boolean").where(bull | bear).ffill().fillna(False)
        self.on = dict(zip(self.prices, active))
        self.width = dict(zip(self.prices, g.high.rolling(60).max() / g.low.rolling(60).min() - 1))

    def profit_price(self, t, cost):
        from statistics import median
        import math

        distance = median(self.width[t - i * 3600000] for i in range(24))
        if not math.isfinite(distance):
            raise ValueError("missing long history")
        minimum = math.floor(cost * 1.0004 / 0.9996 * 100) + 1
        return max(minimum / 100, round(cost * (1 + distance), 2))

    anchor = None

    def select_hedge_tape_orders(self, scores, state, timestamp, fills):
        for fill in fills:
            if fill["action"] == "close":
                self.anchor = fill["execution_price"]
        return {}

    def select_hedge_tape_clock_orders(self, scores, state, timestamp):
        t = pd.Timestamp(timestamp).value // 1000000
        if t % 60000 or t < self.start:
            return {}
        pos = state["positions"].get(KEY, {}).get("LONG")
        wait = state["pending_orders"].get(KEY, {}).get("LONG")
        px = self.prices[t]
        if not self.on[t] or t >= self.cut:
            self.anchor = None
            if pos:
                order = dict(
                    target_quantity=0.0,
                    limit_price=round(px * 0.995, 2),
                    execution="aggressive",
                    delay_ms=1000,
                    ttl_ms=60000,
                )
            elif wait:
                order = None
            else:
                return {}
        elif pos:
            if wait and wait["target_quantity"] == 0:
                return {}
            order = dict(
                target_quantity=0.0,
                limit_price=self.profit_price(t, pos["entry_price"]),
                execution="passive",
                delay_ms=1000,
                ttl_ms=self.cut - t,
            )
        elif not wait:
            self.leverage = int(1 / (max(0.02, self.width[t]) + 0.0258))
            limit = round((self.anchor if self.anchor is not None else px) * 0.996, 2)
            qty = float(trial_size(D(str(limit)), D(str(state["equity"])), MINIMUM))
            if qty * limit > 0.95 * self.leverage * state["available_cash"]:
                return {}
            if qty * limit < 5:
                return {}
            order = dict(
                target_quantity=qty,
                limit_price=limit,
                execution="passive",
                entry_leverage=self.leverage,
                delay_ms=1000,
                ttl_ms=self.cut - t,
            )
        else:
            return {}
        return {KEY: {"LONG": order}}

class Renewal(LongCycle):
    def __init__(self,g,start,cut):
        super().__init__(g,start,cut)
        self.until=0
        self.snap=FRAMES.get()["bid_seconds"].set_index("t").px.to_dict()
        self.cost=None
        m=g.index.as_unit("ms").asi8+60000
        self.up=dict(zip(m,g.high.rolling(120).max()/g.open.shift(119)-1))
        self.day_width=dict(zip(m,g.high.rolling(1440).max()/g.low.rolling(1440).min()-1))
        cash=(g.close*g.volume).rolling(60).sum()
        hours=cash[m%3600000==0]
        self.starts=set(m[m%3600000==0][(hours>hours.shift().rolling(24).max()).to_numpy()])

    def profit_price(self,m,cost):
        import math
        from statistics import median
        dist=median(self.up[m-i*7200000] for i in range(12))
        assert math.isfinite(dist) and dist>=0
        return max((math.floor(cost*1.0004/.9996*100)+1)/100,round(cost*(1+dist),2))

    def select_hedge_tape_orders(self,scores,state,timestamp,fills):
        for f in fills:
            if f["action"]=="open":
                self.cost=f["execution_price"]
                self.open_ms=pd.Timestamp(timestamp).value//1000000
                self.stop=self.cost*(1-max(.02,self.day_width[self.open_ms//60000*60000]))
                self.triggered=False
            if f["action"]=="close":
                t=pd.Timestamp(timestamp).value//1000000
                if t<self.until and f["execution_price"]*.9996>self.cost*1.0004:
                    self.until=min(self.cut,t+86400000)
                self.cost=None
        return {}

    def select_hedge_tape_clock_orders(self,scores,state,timestamp):
        t=pd.Timestamp(timestamp).value//1000000
        if t%10000 or t<self.start:
            return {}
        m=t//60000*60000
        if t in self.starts:
            self.until=min(self.cut,t+86400000)
        pos=state["positions"].get(KEY,{}).get("LONG")
        wait=state["pending_orders"].get(KEY,{}).get("LONG")
        if pos and self.prices[m]<=self.stop:
            self.triggered=True
        if t>=self.until or (pos and self.triggered):
            if pos:
                order=dict(target_quantity=0.,limit_price=round(self.prices[m]*.995,2),
                           execution="aggressive",delay_ms=1000,ttl_ms=60000)
            elif wait:
                order=None
            else:
                return {}
        elif pos:
            if wait and wait["target_quantity"]==0:
                return {}
            order=dict(target_quantity=0.,limit_price=self.profit_price(m,pos["entry_price"]),
                       execution="passive",delay_ms=1000,ttl_ms=3600000)
        elif wait and t in self.snap and wait["target_quantity"]>0:
            fresh=round(float(self.snap[t])*.996,2)
            if round(100*fresh)*10000 < round(100*wait["limit_price"])*10040:
                return {}
            order=None
        elif not wait:
            lev=max(1,int(1/(max(.02,self.width[m])+.0258)))
            if t not in self.snap:return {}
            limit=round(float(self.snap[t])*.996,2)
            qty=float(trial_size(D(str(limit)),D(str(state["equity"])),MINIMUM))
            if not 5<=qty*limit<=.95*lev*state["available_cash"]:
                return {}
            order=dict(target_quantity=qty,limit_price=limit,execution="passive",
                       entry_leverage=lev,delay_ms=1000,ttl_ms=min(self.cut-t,7200000))
        else:
            return {}
        return {KEY:{"LONG":order}}

class CycleSide(SideEngine):
    def attach(self, book):
        self.book = book
        self.small = False
        self.last_probe = None

    def select_hedge_tape_orders(self, scores, state, timestamp, fills):
        now = pd.Timestamp(timestamp).value // 1000000
        if fills and not self.small and self.last_probe is not None:
            if self.last_probe + 1000 < now < self.last_probe + 10000 and fills[0]["action"] == "open":
                self.small = True
                self.stop = fills[0]["execution_price"] * (1 + max(0.02, self.book.day_width[now // 60000 * 60000]))
                self.timeout = min(self.book.cut, now + 86400000)
                self.force = False
        if self.small:
            if any(f["action"] == "close" for f in fills):
                self.small = False
                self.last_probe = None
                self.reset()
            return {}
        return super().select_hedge_tape_orders(scores, state, timestamp, fills)

    def select_hedge_tape_clock_orders(self, scores, state, timestamp):
        t = pd.Timestamp(timestamp).value // 1000000
        m = t // 60000 * 60000
        live = state["positions"].get(KEY, {}).get("SHORT")
        pending = state["pending_orders"].get(KEY, {}).get("SHORT")
        if self.small:
            assert live and self.extra is None
            if t % 10000:
                return {}
            self.force = self.force or t >= self.timeout or self.prices[m] >= self.stop
            if self.force:
                order = dict(
                    target_quantity=0.0,
                    limit_price=round(self.prices[m] * 1.005, 2),
                    execution="aggressive",
                    delay_ms=1000,
                    ttl_ms=60000,
                )
            elif pending and pending["target_quantity"] == 0:
                return {}
            else:
                order = dict(
                    target_quantity=0.0,
                    limit_price=self.book.profit_price(m, live["entry_price"], False),
                    execution="passive",
                    delay_ms=1000,
                    ttl_ms=3600000,
                )
            return {KEY: {"SHORT": order}}
        core = super().select_hedge_tape_clock_orders(scores, state, timestamp)
        if core or live or pending or self.extra is not None or t in self.events:
            if core:
                self.last_probe = None
            return core
        if not self.book.start <= t < self.book.cut or t % 10000 or t not in self.book.snap or not self.book.short_allowed:
            return {}
        price = self.book.snap[t]
        limit = round(price * 0.995, 2)
        qty = float(trial_size(D(str(price)), D(str(state["equity"])), MINIMUM))
        lev = max(1, int(1 / (max(0.02, self.width[m]) + 0.0258)))
        if not 5 <= qty * limit <= 0.95 * lev * state["available_cash"]:
            return {}
        self.book.freeze_range(t,False)
        self.last_probe = t
        return {
            KEY: {
                "SHORT": dict(
                    target_quantity=qty,
                    limit_price=limit,
                    execution="aggressive",
                    entry_leverage=lev,
                    delay_ms=1000,
                    ttl_ms=10000,
                )
            }
        }


class CycleBuy(Renewal):
    def __init__(self, g, start, cut):
        super().__init__(g, start, cut)
        self.starts = set()
        self.bearish = FRAMES.get()["bearish"].allowed.to_dict()
        self.pulses = set(FRAMES.get()["impulse_session_low"].t)
        m = g.index.as_unit("ms").asi8 + 60000
        opening = g.open.shift(119)
        self.down = dict(zip(m, 1 - g.low.rolling(120).min() / opening))
        self.returns = dict(zip(m, g.close / opening - 1))
        self.until = 0

    def profit_price(self, m, cost, long=True):
        import math
        from statistics import median

        sign = 1 if long else -1
        prices = self.up if long else self.down
        clocks = [m - i * 7200000 for i in range(12)]
        favorable = [prices[t] for t in clocks if sign * self.returns[t] > 0]
        width = median(favorable or [prices[t] for t in clocks])
        assert math.isfinite(width) and width >= 0
        price = round(cost * (1 + sign * width), 2)
        if long:
            return max(price, (math.floor(cost * 1.0004 / 0.9996 * 100) + 1) / 100)
        return min(price, (math.ceil(cost * 0.9996 / 1.0004 * 100) - 1) / 100)

    def select_hedge_tape_orders(self, scores, state, timestamp, fills):
        for f in fills:
            if f["action"] == "close" and f["execution_price"] * 0.9996 <= self.cost * 1.0004:
                self.until = 0
            if f["action"] == "open":
                t = pd.Timestamp(timestamp).value // 1000000
                self.until = min(self.cut, t + 86400000)
        return super().select_hedge_tape_orders(scores, state, timestamp, fills)

    def select_hedge_tape_clock_orders(self, scores, state, timestamp):
        t = pd.Timestamp(timestamp).value // 1000000
        live = state["positions"].get(KEY, {}).get("LONG")
        pending = state["pending_orders"].get(KEY, {}).get("LONG")
        if live:
            return super().select_hedge_tape_clock_orders(scores, state, timestamp)
        if not pending and (t % 60000 or not self.start <= t < self.cut or (t >= self.until and not self.bearish[t])):
            return {}
        # Evaluate a resting bid under the old reset rule until expiry. No pre-fill renewal.
        until = self.until
        self.until = self.cut
        try:
            return super().select_hedge_tape_clock_orders(scores, state, timestamp)
        finally:
            self.until = until

def untrimmed_active(s,pos):
    return bool(pos and not s.small and s.extra is None and s.spent and s.trim_at is None)

class PrioritySide(CycleSide):
    def attach(self, book):
        super().attach(book)
        self.saved = None
        self.allowed = {t for t, r in self.bars.items() if r.entry and r.covered and not r.gap5}
        for t in self.allowed | set(self.events):
            due = t + 5000
            m = due // 60000 * 60000
            self.minutes[m] = sorted(set(self.minutes.get(m, [])) | {due})

    def select_hedge_tape_clock_orders(self, scores, state, timestamp):
        t = pd.Timestamp(timestamp).value // 1000000
        if self.saved is not None and t + 1000 >= self.saved[1]:
            self.saved = None
        trial_live=bool(not self.small and self.extra is None and self.probe>0 and not self.spent
                        and self.budget is None and self.job is None and not self.exit
                        and state["positions"].get(KEY,{}).get("SHORT")
                        and not state["pending_orders"].get(KEY,{}).get("SHORT"))
        expanded=untrimmed_active(self,state["positions"].get(KEY,{}).get("SHORT"))
        if expanded and t in self.events and t not in self.allowed:
            self.exit=True
        trial_live=trial_live or expanded
        if self.saved is None and ((self.small and (t in self.allowed or t in self.events))
                                   or (trial_live and t in self.events and t not in self.allowed)):
            ttl = 10000 if t in self.allowed else 600000 if self.events[t].mechanism == "direct" else 60000
            self.saved = (timestamp, t + ttl, t)
            self.force = True
        if self.saved is not None and t % 5000 == 0:
            saved, until, start = self.saved
            if self.small or trial_live:
                if t == start or (t - start) % 10000 == 0:
                    price = self.prices[t // 60000 * 60000]
                    return {
                        KEY: {
                            "SHORT": dict(
                                target_quantity=0.0,
                                limit_price=round(price * 1.005, 2),
                                delay_ms=1000,
                                ttl_ms=60000,
                                execution="aggressive",
                            )
                        }
                    }
                return {}
            if state["positions"].get(KEY, {}).get("SHORT") or state["pending_orders"].get(KEY, {}).get("SHORT"):
                return {}
            self.saved = None
            order = SideEngine.select_hedge_tape_clock_orders(self, scores, state, saved)
            if order:
                intent = order[KEY]["SHORT"]
                assert intent["target_quantity"] > 0 and start + intent["ttl_ms"] == until
                intent["ttl_ms"] = until - t
            return order
        return super().select_hedge_tape_clock_orders(scores, state, timestamp)

def completed_ranges(g):
    h=g.resample("1h",closed="left",label="right")
    full=h.close.count().eq(60)
    prev=h.close.last().where(full).shift()
    top=h.high.max()
    low=h.low.min()
    tr=pd.concat([top-low,(top-prev).abs(),(low-prev).abs()],axis=1).max(axis=1,skipna=False)
    mean=tr.where(full).rolling(14).mean().dropna()
    return dict(zip(mean.index.as_unit("ms").asi8,mean))

class FeedbackBuy(CycleBuy):
    def __init__(self, g, start, cut):
        super().__init__(g,start,cut)
        self.deadline=0
        self.ending=False
        self.ranges=completed_ranges(g)
        self.distance={}
        self.rebid_at = None
        self.continuation=False
        self.disabled = False
        self.long_live=False
        self.long_allowed=False
        self.short_allowed=False
        self.seed=set()
        armed=False
        for t in sorted(self.pulses):
            m=t//60000*60000
            if not self.bearish[m]:
                continue
            self.seed.add(t)
        edges=set()
        for m,on in sorted(self.bearish.items()):
            if not on:
                armed=True
            elif armed:
                for t in range(m,m+60000,10000):
                    if t in self.seed and start<=t<cut:
                        edges.add(t)
                        armed=False
                        break
        self.seed=edges
        bull=FRAMES.get()["bullish"].allowed
        self.long_seed=set()
        armed=False
        for m,on in bull.items():
            if not on:
                armed=True
            elif armed:
                for t in range(m,m+60000,10000):
                    if t in self.pulses and start<=t<cut:
                        self.long_seed.add(t)
                        armed=False
                        break

        renewed=FRAMES.get()["rearm_session_low"]
        for t,side in renewed.itertuples(index=False,name=None):
            if start<=t<cut and t in self.pulses:
                (self.long_seed if side==1 else self.seed).add(t)

    def profit_price(self,m,cost,long=True):
        import math
        if long: return round(cost*1.01,2)
        if self.continuation: return round(cost*.99,2)
        distance=self.distance[long]
        target=round(cost+(distance if long else -distance),2)
        if long:
            return max(target,(math.floor(cost*1.0004/.9996*100)+1)/100)
        return min(target,(math.ceil(cost*.9996/1.0004*100)-1)/100)

    def freeze_range(self,t,long):
        self.distance[long]=self.ranges[t//3600000*3600000]
        assert self.distance[long]>=0

    def select_hedge_tape_orders(self,scores,state,timestamp,fills):
        for f in fills:
            if f["action"]=="open":
                self.long_live=True
                if not self.deadline:
                    self.deadline=min(self.cut,pd.Timestamp(timestamp).value//1000000+86400000)
            if f["action"]=="close":
                if not self.ending and f["execution_price"]*.9996>self.cost*1.0004:
                    self.rebid_base=float(f["execution_price"])
                    self.rebid_at=(pd.Timestamp(timestamp).value//10000000000+1)*10000
                self.long_live=False
                self.deadline=0
                if f["execution_price"]*.9996<=self.cost*1.0004:
                    self.ending=True
            super().select_hedge_tape_orders(scores,state,timestamp,[f])
        return {}

    def select_hedge_tape_clock_orders(self,scores,state,timestamp):
        t=pd.Timestamp(timestamp).value//1000000
        live=state["positions"].get(KEY,{}).get("LONG")
        if live:
            if self.ending:
                self.triggered=True
            change=super().select_hedge_tape_clock_orders(scores,state,timestamp)
            if self.triggered:
                self.ending=True
            return change
        pending=state["pending_orders"].get(KEY,{}).get("LONG")
        if self.disabled and pending:
            return {KEY:{"LONG":None}}
        rejoin=(self.rebid_at==t and not self.long_allowed and not self.disabled and not pending)
        if self.rebid_at is not None and t>=self.rebid_at:
            self.rebid_at=None
        if rejoin and not self.ending and t in self.snap and t+1000<self.cut:
            bid=round(self.rebid_base*.996,2)
            units=float(trial_size(D(str(bid)),D(str(state["equity"])),MINIMUM))
            leverage=max(1,int(1/(max(.02,self.width[t//60000*60000])+.0258)))
            if 5<=units*bid<=.95*leverage*state["available_cash"]:
                self.freeze_range(t,True)
                return {KEY:{"LONG":dict(target_quantity=units,limit_price=bid,execution="passive",
                                 entry_leverage=leverage,delay_ms=1000,ttl_ms=min(86400000,self.cut-t))}}
        if not self.long_allowed or self.ending or t%10000 or t not in self.snap or t>=self.cut:
            return {}
        if state["pending_orders"].get(KEY,{}).get("LONG"):
            return {}
        price=float(self.snap[t])
        limit=round(price*1.005,2)
        qty=float(trial_size(D(str(price)),D(str(state["equity"])),MINIMUM))
        lev=max(1,int(1/(max(.02,self.width[t//60000*60000])+.0258)))
        if not 5<=qty*limit<=.95*lev*state["available_cash"]:
            return {}
        self.freeze_range(t,True)
        return {KEY:{"LONG":dict(target_quantity=qty,limit_price=limit,execution="aggressive",
                    entry_leverage=lev,delay_ms=1000,ttl_ms=10000)}}

def defer_trial(wait,t,row,busy,pending,priority,price):
    if priority:
        return None,None
    if row is not None and row.entry:
        return ((t,row.px) if busy else None),None
    if wait is None or t+5000>wait[0]+300000:
        return None,None
    if busy or pending or t%10000 or t<=wait[0]:
        return wait,None
    if price is not None and wait[1]*.995<=price<=wait[1]*1.005:
        return None,SimpleNamespace(entry=True,px=float(price))
    return None,None

class FeedbackSide(PrioritySide):
    def attach(self,book):
        super().attach(book)
        self.waiting=None
        self.queued=False
        self.next_sell=None

    def select_hedge_tape_orders(self,scores,state,timestamp,fills):
        closed=self.small and any(f["action"]=="close" for f in fills)
        if closed:
            due=(pd.Timestamp(timestamp).value//10000000000+1)*10000
            if self.queued and not self.force and due<self.timeout:
                self.next_sell=due
            self.queued=False
        return super().select_hedge_tape_orders(scores,state,timestamp,fills)

    def select_hedge_tape_clock_orders(self,scores,state,timestamp):
        t=pd.Timestamp(timestamp).value//1000000
        side="SHORT"
        pos=state["positions"].get(KEY,{}).get(side)
        pending=state["pending_orders"].get(KEY,{}).get(side)
        priority=(t in self.events or self.first_ticket is not None or self.extra is not None
                  or self.saved is not None or t>=self.book.cut-300000)
        if pos and not self.small and not untrimmed_active(self,pos):
            priority=True
        self.waiting,self.deferred_row=defer_trial(self.waiting,t,self.market.get(t),
                    bool(pos),bool(pending),priority,self.book.snap.get(t))
        if self.small and self.waiting is not None and self.waiting[0]==t:
            self.force=True
            self.queued=False
            self.next_sell=None
        if self.first_ticket is not None:
            request,deadline,check=self.first_ticket
            if t+1000>=deadline:
                self.first_ticket=None
                if not pos and not pending:
                    self.extra=None
            elif check is None:
                assert not pos and not pending
                if t%10000 or self.observed.get(t,0)<request["limit_price"]:
                    return {}
                until=min(t+10000,deadline)
                self.first_ticket=(request,deadline,until)
                return {KEY:{side:dict(request,execution="aggressive",ttl_ms=until-t,
                        limit_price=round(self.observed[t]*.995,2))}}
            elif t<check:
                return {}
            else:
                self.first_ticket=None
                if not pending:
                    held=pos["size"] if pos else 0.
                    left=request["target_quantity"]-held
                    if left>1e-8 and left*request["limit_price"]>=5:
                        new=dict(request,ttl_ms=deadline-t)
                        if pos:new.pop("entry_leverage",None)
                        return {KEY:{side:new}}
                if not pos and not pending:self.extra=None
        action=super().select_hedge_tape_clock_orders(scores,state,timestamp)
        req=action.get(KEY,{}).get(side)
        if (not pos and not pending and self.extra is not None and req and
                req.get("execution")=="passive" and req["target_quantity"]>0):
            assert "entry_leverage" in req
            self.first_ticket=(dict(req),t+req["ttl_ms"],None)
            return {}
        return action

    def sync(self,t,short_busy):
        b=self.book
        priority=t in self.allowed or t in self.events or self.saved is not None
        if b.long_live:
            if t>=b.deadline or b.prices[t//60000*60000]<=b.stop:
                b.ending=True
        else:
            b.ending=False
            b.deadline=0
        if self.small and priority:
            self.force=True
        core_busy=short_busy and not self.small
        b.disabled=priority or core_busy or self.extra is not None
        b.long_allowed=(not b.long_live and t in b.long_seed and not priority
                        and not core_busy and self.extra is None)
        if priority or (self.small and self.force):
            self.queued=False
            self.next_sell=None
        elif self.small and t in b.seed:
            self.queued=True
        retry=t==self.next_sell
        if not short_busy:
            b.continuation=retry and t not in b.seed
        if self.next_sell is not None and t>=self.next_sell:
            self.next_sell=None
        b.short_allowed=(not short_busy and (t in b.seed or retry) and not priority and self.extra is None)

def stress_per_unit(shock):
    if not 0.03<=shock<float("inf"):
        raise ValueError("invalid stress")
    return shock+(1+shock)/25+.0004*(2+shock)

def direct_size(state,px,lev,width):
    if not 0<=width<float("inf"):
        raise ValueError("invalid width")
    shock=max(.03,width)
    reserve=stress_per_unit(shock)
    return max(0,int(100*min(.95*state["available_cash"]*lev,state["equity"]/reserve)/px))

def together(order,schedule,size):
    q=order["target_quantity"]
    assert 0<q<size and q==schedule[0][0]/100 and schedule[1][0]==0
    assert order["execution"]=="passive" and order["limit_price"]>=schedule[1][1]
    return {"primary":dict(order,delay_ms=1000),
            "resting_reduction":dict(reduce_quantity=q,limit_price=schedule[1][1],
                                      delay_ms=1000,ttl_ms=order["ttl_ms"])}

class SignalEngine:
    def generate(self, data_map):
        b = FeedbackSide()
        output = b.generate(data_map)
        b.events = {t: e for t, e in b.events.items() if e.side == -1}
        self.books = {"SHORT": b, "LONG": FeedbackBuy(data_map[KEY], FRAMES.get()["start_ms"], FRAMES.get()["until_ms"])}
        b.attach(self.books["LONG"])
        b.first_ticket=None
        b.observed=FRAMES.get()["confirmed"].set_index("t").px.to_dict()
        on = self.books["LONG"].on
        b.events = {t: e for t, e in b.events.items() if e.mechanism != "direct" or not on[t // 60000 * 60000]}
        self.limits = {}
        return output

    def hedge_tape_decision_clocks(self, minute):
        m=pd.Timestamp(minute).value//1000000
        clocks=self.books["SHORT"].hedge_tape_decision_clocks(minute)
        return sorted(set(clocks).union(range(m,m+60000,10000)))

    def select_hedge_tape_orders(self, scores, state, timestamp, fills):
        for side, b in self.books.items():
            subset = [f for f in fills if f["position_side"] == side]
            if subset:
                b.select_hedge_tape_orders(scores, state, timestamp, subset)
        short=self.books["SHORT"]
        if (any(f["position_side"]=="SHORT" and f["signed_quantity"]>0 for f in fills)
                and short.extra is not None and short.extra.mechanism=="split"
                and not short.risk_cut and not short.flatten and short.scheduled
                and len(short.scheduled)==2
                and pd.Timestamp(timestamp).value//1000000-short.extra.sent<7200000
                and not state.get("pending_reductions",{}).get(KEY,{}).get("SHORT")
                and not state["pending_orders"].get(KEY,{}).get("SHORT")):
            held=round(100*state["positions"].get(KEY,{}).get("SHORT",{}).get("size",0))
            if held==short.scheduled[0][0] and held>0:
                return short.passive_stage(held)
        return {}

    def select_hedge_tape_clock_orders(self, scores, state, timestamp):
        pos = state["positions"].get(KEY, {})
        pending = state["pending_orders"].get(KEY, {})
        eq = max(0.0, float(state["equity"]))
        free = max(0.0, float(state["available_cash"]))
        price = state["previous_mark_closes"].get(KEY)
        if not price:
            assert not pos and not pending
            return {}
        committed = 0.0
        for side, p in pending.items():
            size = pos.get(side, {}).get("size", 0.0)
            left = max(0.0, p["target_quantity"] - size)
            committed += left * max(price, p["limit_price"]) / self.limits[side]
        free = max(0.0, free - committed)
        self.books["SHORT"].sync(pd.Timestamp(timestamp).value//1000000, "SHORT" in pos or "SHORT" in pending)
        updates = {}
        opened = False
        for side, b in self.books.items():
            size = pos.get(side, {}).get("size", 0.0)
            used = size * price / self.limits[side] if size else 0.0
            room = min(free, max(0.0, eq / 2 - used))
            if opened and not size and side not in pending:
                continue
            local = dict(
                state,
                equity=eq / 2,
                available_cash=room,
                positions={KEY: {side: pos[side]}} if side in pos else {},
                pending_orders={KEY: {side: pending[side]}} if side in pending else {},
            )
            if side == "SHORT":
                qty = pos.get("LONG", {}).get("size", 0.0)
                bid = pending.get("LONG", {})
                inc = max(0.0, bid.get("target_quantity", 0.0) - qty)
                reserved = max(
                    10.0, (qty * price + inc * max(price, bid.get("limit_price", 0.0))) / self.limits.get("LONG", 1)
                )
                allowance = max(0.0, eq - reserved)
                split_room = min(free, max(0.0, allowance - used))
                local["account_equity"]=eq
                local["split_budget"] = dict(local, equity=allowance, available_cash=split_room)
            change = b.select_hedge_tape_clock_orders(scores, local, timestamp)
            if side == "SHORT" and b.extra is not None and (b.extra.mechanism == "direct" or (b.extra.mechanism == "split" and b.released)):
                room = split_room
            if not change:
                continue
            assert list(change[KEY]) == [side]
            order = change[KEY][side]
            if order and order["target_quantity"] > size:
                proposed = order.pop("entry_leverage", None)
                if proposed is not None:
                    assert 1 <= proposed <= 25 and not size
                    self.limits[side] = int(proposed)
                allowed = self.limits[side]
                cap = int(100 * room * 0.95 * float(allowed) / max(order["limit_price"], price)) / 100
                if order["target_quantity"] > size + cap + 1e-8:
                    if cap * order["limit_price"] < 5:
                        if side=="SHORT" and b.first_ticket is not None and proposed is not None:
                            b.first_ticket=None
                            b.extra=None
                        continue
                    order["target_quantity"] = round(size + cap, 2)
                    if b.extra is None and b.ordered and b.batch == 0:
                        b.ordered = lots(cap)
                    if "taker_quantity" in order:
                        order["taker_quantity"] = min(cap, order["taker_quantity"])
                free = max(
                    0.0, free - (order["target_quantity"] - size) * max(price, order["limit_price"]) / self.limits[side]
                )
                if side=="SHORT" and b.first_ticket is not None and proposed is not None:
                    b.first_ticket[0]["target_quantity"]=min(b.first_ticket[0]["target_quantity"],order["target_quantity"])
                    if b.extra.mechanism == "split":
                        b.clip_units = round(order["target_quantity"] * 100)
                opened = True
            if side=="SHORT" and b.extra is not None and b.extra.mechanism=="split" and order:
                low=state.get("pending_reductions",{}).get(KEY,{}).get(side)
                if low:
                    assert order.get("execution")=="aggressive" and order["target_quantity"]<size
                    order={"primary":order,"resting_reduction":None}
                elif b.scheduled and len(b.scheduled)==2 and not b.risk_cut and not b.flatten and order["target_quantity"]>0:
                    order=together(order,b.scheduled,size)
            updates[side] = order
        return {KEY: updates} if updates else {}
