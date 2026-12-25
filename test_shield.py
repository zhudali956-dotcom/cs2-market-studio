import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

import shield


SID="76561198000000001"


def page(ctx,aid="901",count=1):
    return dict(success=1,total_inventory_count=count,
        assets=[dict(appid=730,contextid=str(ctx),assetid=aid,classid="9",instanceid="1",amount="1")],
        descriptions=[dict(classid="9",instanceid="1",market_hash_name="A (Factory New)",
            market_name="饰品甲 (崭新出厂)",tradable=0,tags=[dict(category="Quality",localized_tag_name="普通")],
            owner_descriptions=[dict(value="交易保护 [date]1798714800[/date]")])],
        asset_properties=[dict(assetid=aid,asset_properties=[dict(propertyid=2,float_value="0.0606766827"),
            dict(propertyid=1,int_value="29"),dict(propertyid=6,string_value="不要输出证书")])])


class ShieldTest(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        self.db=shield.connect(self.root)
        self.addCleanup(self.db.close)
        self.item=shield.parse_pages([page(16)],16)[0]

    def account(self,at=1200):
        return shield.snapshot(self.root,at)["accounts"][0]

    def test_input_forms_and_no_arbitrary_hosts(self):
        self.assertEqual(shield.resolve(SID),SID)
        self.assertEqual(shield.resolve("https://steamcommunity.com/profiles/"+SID+"/"),SID)
        self.assertEqual(shield.resolve("https://steamcommunity.com/tradeoffer/new/?partner=123456&token=discard"),str(shield.BASE+123456))
        self.assertEqual(shield.resolve("https://steamcommunity.com/id/test/",lambda slug:SID),SID)
        for x in ("0","https://example.org/profiles/"+SID,"https://steamcommunity.com.evil/id/test"):
            with self.assertRaises(ValueError):
                shield.resolve(x)

    def test_actual_owner_fields_and_public_unknown(self):
        a=self.item
        self.assertEqual((a["assetid"],a["seed"],a["wear"],a["until"]),("901",29,"崭新出厂",1798714800))
        self.assertAlmostEqual(a["float"],.0606766827)
        self.assertNotIn("不要输出证书",json.dumps(a,ensure_ascii=False))
        shield.save(self.db,SID,False,1000,shield.parse_pages([page(2)],2))
        b=self.account()
        self.assertEqual((b["protectedCount"],b["publicCount"],b["total"]),(None,1,None))
        self.assertIsNone(b["items"][0]["until"])

    def test_incomplete_response_never_replaces_inventory(self):
        for bad in [dict(success=0),dict(success=1),page(16,count=2),dict(page(16),more_items=True),page(2)]:
            with self.assertRaises(ValueError):
                shield.parse_pages([bad],16)
        self.assertEqual(shield.parse_pages([dict(success=1,total_inventory_count=0)],16),[])
        a,b=page(16,count=2),page(16,"902",2)
        a.update(more_items=1,last_assetid="901")
        self.assertEqual(len(shield.parse_pages([a,b],16)),2)
        with self.assertRaises(ValueError):
            shield.parse_pages([a,dict(a,more_items=False)],16)

    def test_protection_transition_and_failure(self):
        shield.save(self.db,SID,True,1000,[self.item])
        self.assertEqual(self.account()["events"],[])
        shield.fail(self.db,SID,True,1010,"限流")
        a=self.account()
        self.assertEqual((a["at"],a["protectedCount"],a["total"],a["events"]),(1000,1,1,[]))
        self.assertIn("限流",a["status"])
        plain=shield.parse_pages([page(2)],2)
        shield.save(self.db,SID,True,1100,plain)
        shield.save(self.db,SID,True,1150,plain)
        a=self.account()
        self.assertEqual((a["protectedCount"],a["publicCount"],a["total"]),(0,1,1))
        self.assertEqual([e["type"] for e in a["events"]],["解除保护"])
        self.assertNotEqual(self.account(9000)["status"],"ok")
        with self.assertRaises(ValueError):
            shield.save(self.db,SID,True,1190,[self.item,*plain])
        self.assertEqual(self.account()["at"],1150)

    def test_changes_and_exact_pricing(self):
        price=sqlite3.connect(self.root/"multi.sqlite")
        price.execute("create table quotes(name,source,ask_cents,observed)")
        price.executemany("insert into quotes values(?,?,?,?)",[("A (Factory New)","uu",6500,1000),
            ("A (Factory New)","buff",6600,1000),("A (Well-Worn)","uu",2000,1000)])
        price.commit()
        price.close()
        shield.save(self.db,SID,True,1000,[])
        shield.save(self.db,SID,True,1100,[self.item])
        a=self.account()
        self.assertEqual((a["value"],a["priced"],a["events"][0]["type"]),(6500,1,"新增"))
        shield.save(self.db,SID,True,1150,[])
        self.assertEqual(self.account()["events"][0]["type"],"减少")

    def test_missing_db_is_read_only(self):
        path=self.root/"missing"
        self.assertIsNone(shield.snapshot(path,1))
        self.assertFalse(path.exists())

    def test_owner_missing_one_group_is_not_zero(self):
        with self.assertRaises(ValueError):
            shield.owner(self.db,dict(id=SID,groups={"16":[page(16)]}),1000)
        a=shield.snapshot(self.root,1000)["accounts"]
        self.assertFalse(any(x["total"] is not None for x in a))

    def test_public_pages_and_repeated_cursor(self):
        first=dict(page(2,count=2),more_items=1,last_assetid="901")
        second=page(2,"902",2)
        calls=[]
        def read(url,params):
            calls.append((url,dict(params)))
            return first if len(calls)==1 else second
        items=shield.public_items(SID,read)
        self.assertTrue(all(url.endswith("/730/2") for url,_ in calls))
        self.assertEqual(calls[1][1]["start_assetid"],"901")
        self.assertEqual(len(items),2)
        with self.assertRaises(ValueError):
            shield.public_items(SID,lambda url,params:first)

    def test_non_owner_cannot_replace_owner(self):
        shield.owner(self.db,dict(id=SID,groups={"16":[page(16)],"2":[page(2,"902")]}),1000)
        shield.save(self.db,SID,False,1100,[])
        shield.fail(self.db,SID,False,1120,"限流")
        self.assertEqual(self.account()["total"],2)
        self.assertEqual(self.account()["status"],"ok")

    def test_unique_wear_and_seed_link_reissued_id_without_double_counting(self):
        plain=shield.parse_pages([page(2,"902")],2)
        self.assertEqual(shield.changes([self.item],plain),{("疑似解除保护","饰品甲 (崭新出厂)"):1})
        changed=shield.changes([self.item],[dict(plain[0],seed=30)])
        self.assertEqual(len(changed),2)

    def test_bad_database_cannot_break_main_api(self):
        other=self.root/"test"
        other.mkdir()
        (other/"shield.sqlite").write_bytes(b"broken")
        self.assertIsNone(shield.snapshot(other,1200))

    def test_dynamic_targets_add_label_remove_and_owner_guard(self):
        sid=shield.add_target(self.root,"https://steamcommunity.com/profiles/"+SID+"/","对手盘A",now=1000)
        self.assertEqual(sid,SID)
        snap=shield.snapshot(self.root,1010)
        acc=snap["accounts"][0]
        self.assertIn("对手盘A",acc["label"])
        self.assertIsNone(acc["publicCount"])
        shield.remove_target(self.root,SID)
        self.assertEqual(shield.snapshot(self.root,1020)["accounts"],[])
        # 本人账号不允许通过 remove_target 删除
        shield.save(self.db,SID,True,1000,[self.item])
        with self.assertRaises(ValueError):
            shield.remove_target(self.root,SID)

    def test_item_classification_and_category_summary(self):
        self.assertEqual(shield.classify("★ Karambit | Doppler (Factory New)"),"刀具")
        self.assertEqual(shield.classify("★ Sport Gloves | Vice (Field-Tested)"),"手套")
        self.assertEqual(shield.classify("AK-47 | Redline (Field-Tested)"),"步枪/狙击")
        self.assertEqual(shield.classify("USP-S | Printstream (Minimal Wear)"),"手枪")
        self.assertEqual(shield.classify("Sticker | ZywOo (Gold) | Paris 2023"),"印花/挂件")
        self.assertEqual(shield.classify("Kilowatt Case"),"箱子/胶囊")
        items=[
            dict(assetid="1",name="AK-47 | Redline (Field-Tested)",cn="AK红线",group="public",qty=1,wear="久经沙场",float=0.2,seed=1,quality="普通",until=None,tradable=True,price=None,source=None),
            dict(assetid="2",name="★ Karambit | Doppler (Factory New)",cn="爪子刀",group="protected",qty=1,wear="崭新出厂",float=0.01,seed=2,quality="隐秘",until=1798714800,tradable=False,price=None,source=None),
        ]
        shield.save(self.db,SID,True,1000,items)
        acc=self.account()
        cats={c["cat"]:c["qty"] for c in acc["categories"]}
        self.assertEqual(cats,{"步枪/狙击":1,"刀具":1})

    def test_shared_steam_gate_cooldown_and_proxy_env_file(self):
        (self.root/shield.PROXY_ENV_FILE).write_text("STEAM_PROXY=http://user:secret@45.67.89.10:8080\n",encoding="utf-8")
        px=shield.steam_proxy(self.root)
        self.assertEqual(px,"http://user:secret@45.67.89.10:8080")
        lbl=shield.proxy_label(px)
        self.assertIn("45.67.89.10:8080",lbl)
        self.assertNotIn("secret",lbl)
        now=int(shield.time.time())
        w=shield.public_gate_set_cooldown(self.root,now,"1200")
        self.assertEqual(w,1200)
        ok,cd=shield.public_gate_acquire(self.root,pace_sec=0)
        self.assertFalse(ok)
        self.assertGreaterEqual(cd,now+1200)

    def test_steam_get_socks5_uses_stdin_config_without_leaking_secret_in_argv(self):
        from unittest.mock import patch,MagicMock
        fake_proc=MagicMock(returncode=0,stdout=b"HTTP/2 200\r\nContent-Type: application/json\r\n\r\n{\"success\":1}",stderr=b"")
        with patch("subprocess.run",return_value=fake_proc) as mrun:
            r=shield.steam_get("https://steamcommunity.com/inventory/1/730/2",{"count":10},"socks5h://u:secret@1.2.3.4:6026")
        self.assertEqual(r.status_code,200)
        self.assertEqual(r.json(),{"success":1})
        argv=mrun.call_args.args[0]
        self.assertNotIn("secret"," ".join(argv))
        self.assertIn(b"socks5h://u:secret@1.2.3.4:6026",mrun.call_args.kwargs["input"])

    def test_public_items_accepts_hidden_count_gap_on_last_page(self):
        # 实盘 Steam 公开接口常出现 total_inventory_count > len(assets)（含对方保护期不可见件）且 more_items=None
        partial=page(2,"901",count=5)
        items=shield.public_items(SID,lambda url,params:partial)
        self.assertEqual(len(items),1)
        # 本人 ctx=16 仍严格要求 len(items) == total
        with self.assertRaises(ValueError):
            shield.parse_pages([page(16,"901",count=5)],16)
