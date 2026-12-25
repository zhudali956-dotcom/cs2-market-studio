import unittest
import sqlite3
from types import SimpleNamespace
from unittest.mock import patch
import uu_worker as w
import uu_market as m

class Ranked(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        m.init(self.db)
        self.worker=w.Market(None,self.db,{},set())

    def test_sort_filter_and_page_must_match(self):
        params=dict(pageIndex=2,pageSize=20,minPrice=30.01,listSortType=7,sortType=2)
        data=dict(Code=0,TotalCount=1000,Data=[dict(id=1,commodityHashName="a",price=44,onSaleCount=123)])
        self.assertEqual(w.parse(200,params,data,"轮转",2)[1],50)
        for changes in [dict(pageIndex=1),dict(sortType=1),dict(listSortType=0),dict(minPrice=0),dict(pageSize=50)]:
            with self.assertRaises(ValueError):
                w.parse(200,dict(params,**changes),data,"轮转",2)
        with self.assertRaises(w.Limited):
            w.parse(429,params,data,"轮转",2)

    def test_second_cycle_revisits_hot_and_continues_tail(self):
        self.assertEqual(w.INTERVAL,150)
        self.assertEqual(w.LIMIT,30)
        self.assertGreaterEqual(w.PAGE_GAP,3)
        a,b=object(),object()
        agent=self.worker
        agent.tab=iter([a,b]).__next__
        def cycle():
            plans=agent.plans()
            agent.requests=0
            result=None
            history=[]
            for _ in range(w.LIMIT):
                tab,category,page=plans.send(result)
                history.append((tab,category,page))
                agent.requests+=1
                result=True
                if category=="轮转":
                    agent.nextpage=page+1
            return history
        first=cycle()
        second=cycle()
        self.assertEqual([page for tab,cat,page in first if cat=="热门"],list(range(1,w.HOT+1)))
        self.assertEqual([page for tab,cat,page in second if cat=="热门"],list(range(1,w.HOT+1)))
        tail=[p for tab,c,p in first+second if c=="轮转"]
        self.assertEqual(tail,list(range(w.HOT+1,w.HOT+1+len(tail))))
        self.assertEqual(sum(c=="预热" for _,c,_ in first),2)

    def test_tail_pause_is_not_a_missing_observation(self):
        catalog={"n":True}
        for i in range(6):
            t=1000+i*150
            rid=m.begin(self.db,t)
            if i in (0,3,5):
                m.save_page(self.db,catalog,rid,"轮转",12,t,t+1,[dict(commodityHashName="n",id=1,price=88,onSaleCount=170)])
            else:
                m.save_page(self.db,catalog,rid,"轮转",12 if i==4 else 33,t,t+1,[])
            m.finish(self.db,rid,t+2)
        self.assertEqual([r[0] for r in self.db.execute("select chain from quotes order by rid")],[1001,1001,1751])

    def test_never_go_above_60_in_rolling_window(self):
        wkr=self.worker
        for n in range(60):
            self.db.execute("insert into uu_actions values(?,'列表',NULL)",(1000+n*3,))
        with patch('time.time',return_value=1220):
            self.assertFalse(wkr.reserve("列表",1305))

