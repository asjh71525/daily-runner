"""遊戲情報解析的測試：python test_game_news.py（不連網路）"""
import json
import os
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

import game_news as g

at = lambda *a: datetime(*a, tzinfo=g.TZ).timestamp()
fmt = lambda t: datetime.fromtimestamp(t, g.TZ).strftime("%Y-%m-%d %H:%M") if t else None
events = lambda text, title="公告", pub=at(2026, 12, 21): [(e["kind"], e["title"], fmt(e["start"]), fmt(e["end"])) for e in g.extract_events(text.strip().split("\n"), title, pub, "u")]


class Parse(unittest.TestCase):
    def test_wuthering_waves(self):
        self.assertEqual(events("""[戰域交鋒]戰鬥活動
協同作戰，連結共鳴。
✦活動時間：2027年1月14日10:00 ~ 2027年2月1日03:59（伺服器時間）
[曠野贈禮]七日簽到活動
✦活動時間：4.0版本更新後 ~ 2027年2月1日03:59（伺服器時間）
[飛星自春天啟航]角色活動喚取
活動期間，5星角色「愛彌斯」，4星角色「熾霞」喚取機率限時提升！
✦活動時間✦
4.0版本更新後 ~ 2027年1月14日09:59（伺服器時間）"""), [
            ("event", "[戰域交鋒]戰鬥活動", "2027-01-14 10:00", "2027-02-01 03:59"),
            ("event", "[曠野贈禮]七日簽到活動", "2026-12-21 00:00", "2027-02-01 03:59"),
            ("gacha", "愛彌斯", "2026-12-21 00:00", "2027-01-14 09:59")])

    def test_nte_year_and_shop(self):
        self.assertEqual(events("""● 全新限定S級角色「妮夏」
開放時間：12月23日版本更新後-1月13日05:59(UTC+8)
● 妮夏全新時裝「靜水奇想」上架商城
折扣時間：12月23日版本更新後 - 2月3日05:59(UTC+8)
● 「零度同行」限時活動
活動時間：12月31日05:00-2月3日05:59(UTC+8)"""), [
            ("gacha", "妮夏", "2026-12-23 12:00", "2027-01-13 05:59"),
            ("event", "「零度同行」限時活動", "2026-12-31 05:00", "2027-02-03 05:59")])

    def test_version_number_is_not_a_date(self):
        self.assertEqual(events("""「全新放送」活動
活動時間：3.4版本更新後 - 2027/01/12 03:59:59"""), [("event", "「全新放送」活動", "2026-12-21 00:00", "2027-01-12 03:59")])

    def test_endfield_names_stay_in_their_own_section(self):
        self.assertEqual(events("""4. 「飄行申領」重構申領#1開放
· 開放時間：版本更新後 ~ 2026/12/16 11:59（伺服器時間）
· 申領說明: 「飄行申領」重構申領#1中，6星武器【使命必達】獲得機率提升。
6. 「赤獠申領」重構申領#1開放
· 開放時間：2026/12/16 12:00（伺服器時間） ~ 版本更新維護前
· 申領說明: 「赤獠申領」重構申領#1中，6星武器【狼之緋】獲得機率提升。
6. 「方興！競技大會！」挑戰活動
· 活動時間：2026/12/16 12:00（伺服器時間） ~ 版本更新維護前
· 活動內容更新時間：2026/12/18 04:00（伺服器時間）
5. 「理智補給」限時活動
· 活動時間：
Asia伺服器：
2026/12/31 04:00 ~ 2027/01/07 04:00（伺服器時間）
Americas / Europe伺服器：
2026/12/31 04:00 ~ 2027/01/06 17:00（伺服器時間）"""), [
            ("gacha", "使命必達", "2026-12-21 00:00", "2026-12-16 11:59"),
            ("gacha", "狼之緋", "2026-12-16 12:00", None),
            ("event", "「方興！競技大會！」挑戰活動", "2026-12-16 12:00", None),
            ("event", "「理智補給」限時活動", "2026-12-31 04:00", "2027-01-07 04:00")])

    def test_maintenance_is_not_the_compensation(self):
        lines = ["● 補償領取條件：2026年12月23日06:00(UTC+8)前", "● 更新維護時間：2026年12月23日06:00 - 11:00(UTC+8)"]
        self.assertEqual([fmt(t) for t in g._maintenance(lines, at(2026, 12, 21))], ["2026-12-23 06:00", "2026-12-23 11:00"])

    def test_live(self):
        text = "《絕區零》3.5版本前瞻特別節目，將於 12月30日 19:30（UTC+8） 正式開啟！"
        self.assertEqual(fmt(g._live_from("3.5版本前瞻特別節目預告", text, at(2026, 12, 25), "u")["start"]), "2026-12-30 19:30")
        self.assertIsNone(g._live_from("版本前瞻 | 4.0版本即將更新", "", at(2026, 12, 11), "u"))

    def test_codes(self):
        self.assertEqual(g._CODE.findall("兌換碼：ABC12345，兌換碼「NTE2026GIFT」 兌換碼可於"), ["ABC12345", "NTE2026GIFT"])


class Hoyo(unittest.TestCase):
    def ann(self, end, text="活動時間 2026/12/23 10:00 - 2027/02/01 03:59"):
        a = {"ann_id": 1, "title": "「遊夢記」活動說明", "start_time": "2026-12-22 12:00:00", "end_time": end}
        return {"getAnnList": {"data": {"list": [{"list": [a]}], "pic_list": []}}, "getAnnContent": {"data": {"list": [{"ann_id": 1, "content": f"<p>{text}</p>"}]}}}

    def run_with(self, ends):
        ends = iter(ends)

        def get(url):
            for key in ("getAnnList", "getAnnContent"):
                if key in url:
                    return json.dumps(self.ann(next(ends) if key == "getAnnList" else "2027-02-01 03:59:00")[key])
            raise OSError("offline")
        with mock.patch.object(g, "_get", get):
            return g.fetch_hoyo("hsr", at(2026, 12, 30))

    def test_a_shifted_answer_is_corrected(self):
        """伺服器偶爾用歐洲時區回傳（早 7 小時）"""
        for ends in (["2027-01-31 20:59:00", "2027-02-01 03:59:00", "2027-01-31 20:59:00"], ["2027-01-31 20:59:00"] * 3):
            out = self.run_with(ends)
            self.assertEqual(fmt(out["items"][0]["end"]), "2027-02-01 03:59")
            self.assertIn("offline", out["code_error"])


class Cache(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        d = Path(self.dir.name)
        for p in (mock.patch.object(g, "DATA_DIR", d), mock.patch.object(g, "CACHE_PATH", d / "c.json"),
                  mock.patch.object(g, "CLAIMED_PATH", d / "k.json"), mock.patch.object(g, "LOCK_PATH", d / "l")):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.dir.cleanup)

    def use(self, **f):
        p = mock.patch.object(g, "FETCHERS", f)
        p.start()
        self.addCleanup(p.stop)

    def test_one_failure_keeps_the_old_data(self):
        now = time.time()
        item = {"kind": "event", "title": "A", "start": now - 9, "end": now + 9999, "url": "u"}
        code = lambda *c: [{"code": x, "note": "", "order": i} for i, x in enumerate(c)]
        self.use(ww=lambda *_: {**g._blank(), "items": [item], "codes": code("OLD123")}, ef=lambda *_: g._blank())
        first = g.refresh()
        self.assertEqual(first["games"]["ww"]["codes"][0]["seen"], 0)
        self.assertFalse(g.is_stale(first))

        def broken(*_):
            raise ValueError("改版")
        self.use(ww=broken, ef=lambda *_: g._blank())
        again = g.refresh(force=True)["games"]["ww"]
        self.assertEqual((again["items"][0]["title"], again["error"]), ("A", "ValueError: 改版"))
        self.use(ww=lambda *_: {**g._blank(), "codes": code("OLD123", "NEW456")})
        codes = g.refresh(force=True)["games"]["ww"]["codes"]
        self.assertEqual([(c["code"], c["seen"] > 0) for c in codes], [("NEW456", True), ("OLD123", False)])

    def test_all_failed_retries_soon_and_lock_is_respected(self):
        def broken(*_):
            raise OSError("沒網路")
        self.use(ww=broken)
        updated = g.refresh()["updated"]
        left = g.MAX_AGE - (time.time() - updated)
        self.assertTrue(800 < left <= 900)
        g.LOCK_PATH.write_text("")
        with mock.patch.object(g, "FETCHERS", {}):
            self.assertIn("ww", g.refresh(force=True)["games"])
        os.utime(g.LOCK_PATH, (1, 1))   # 上次讀到一半當掉留下的
        self.use(ww=lambda *_: g._blank())
        self.assertIsNone(g.refresh(force=True)["games"]["ww"]["error"])

    def test_claimed(self):
        g.set_claimed("zzz", "AAAA", True)
        game = {"codes": [{"code": "AAAA"}, {"code": "BBBB"}]}
        self.assertEqual([c["code"] for c in g.new_codes("zzz", game, g.load_claimed())], ["BBBB"])
        g.set_claimed("zzz", "AAAA", False)
        self.assertEqual(g.load_claimed(), set())


if __name__ == "__main__":
    unittest.main()
