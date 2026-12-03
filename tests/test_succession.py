from fixture import Bench
from trustledger.values import ZERO, hash_of


class SuccessionTests(Bench):
    def present(self, run, side, specimen):
        with self.db.transaction() as db:
            return db.execute("SELECT 1 FROM observations WHERE run=? AND side=? AND specimen=?",
                              (run, side, specimen)).fetchone() is not None

    def head(self, run, side):
        with self.db.transaction() as db:
            return db.execute("SELECT head FROM streams WHERE run=? AND side=?", (run, side)).fetchone()[0]

    def plan_for(self, plan, original, replacement, profile):
        row = self.run_row(original)
        return self.ask("east-operator", "succession-plan", {
            "plan": plan, "original": original, "reason": "只重采分叉后的场景",
            "run": {"run": replacement, "profile": profile, "title": "接续采集",
                    "client": "east-client", "server": "east-server",
                    "opens": row["opens"], "ends": row["ends"]}})

    def carry(self, plan, digest, cases, sides=("client", "server")):
        for side in sides:
            self.ask("east-auditor", "succession-reserve", {
                "plan": plan, "side": side, "basis": digest, "decision": "carry", "cases": cases})

    def conclude(self, run):
        self.ask("east-auditor", "open-incident", {"run": run})
        basis = self.ask("east-auditor", "review-incident", {"run": run})
        self.assertEqual(len(basis["basis"]["incidents"]), 1)
        return self.ask("east-auditor", "conclude-incident", {
            "run": run, "basis": basis["digest"], "resolve": "recommend_rerun",
            "explanation": "同一序号出现两个签章不同的片段"})

    def test_continuation_carries_closed_scenes_and_recollects_the_rest(self):
        self.profile("east", "east-v1", scenarios=("s01", "s02", "s03", "s04"))
        self.start_run("east", "east-v1", "run-one")
        shared = {"connection": hash_of("east-shared"), "transcript": hash_of("east-shared-transcript")}
        # s02 两侧闭合且公开摘要一致；s01 只有客户侧；s03 两侧闭合但公开摘要不同；
        # s04 两侧闭合后，同一序号又收到签章正文不同的片段，整次运行被隔离。
        client = self.submit("east", "client", "run-one", specimen="s02", **shared)
        self.submit("east", "server", "run-one", specimen="s02", **shared)
        self.submit("east", "client", "run-one", specimen="s01", sequence=2, previous=client["head"])
        self.submit("east", "client", "run-one", specimen="s03", sequence=3,
                    previous=self.head("run-one", "client"))
        self.submit("east", "server", "run-one", specimen="s03", sequence=2,
                    previous=self.head("run-one", "server"), transcript=hash_of("east-other-transcript"))
        head = self.head("run-one", "client")
        self.submit("east", "client", "run-one", specimen="s04", sequence=4, previous=head, **shared)
        conflict = self.submit("east", "client", "run-one", specimen="s04", sequence=4, previous=head,
                               trust="unverified")
        self.assertEqual(conflict["result"], "quarantined")
        self.assertEqual(self.ask("east-operator", "view-run", {"run": "run-one"})["status"], "held")
        self.conclude("run-one")
        preview = self.plan_for("cont-one", "run-one", "run-two", "east-v1")
        scenes = {item["case"]: item for item in preview["report"]["scenes"]}
        self.assertEqual(scenes["s02"]["status"], "portable")
        self.assertEqual(scenes["s01"]["reasons"], ["missing_side", "undetermined", "missing_side_evidence"])
        self.assertEqual(sorted(scenes["s03"]["reasons"]), ["different_connection", "undetermined"])
        self.assertEqual(scenes["s04"]["reasons"], ["fork_linked", "missing_side", "undetermined"])
        self.assertEqual(preview["required_new"], ["s01", "s02", "s03", "s04"])
        self.expect_error("reserve", self.ask, "east-auditor", "succession-reserve", {
            "plan": "cont-one", "side": "client", "basis": preview["report_digest"],
            "decision": "carry", "cases": ["s01"]})
        self.carry("cont-one", preview["report_digest"], ["s02"])
        ported = self.ask("east-operator", "port-scenes", {"plan": "cont-one"})
        self.assertEqual(ported["carried"], ["s02"])
        self.assertEqual({side: value["next"] for side, value in ported["streams"].items()},
                         {"client": 2, "server": 2})
        view = self.ask("east-auditor", "succession-view", {"plan": "cont-one"})
        self.assertEqual(view["required_new"], ["s01", "s03", "s04"])
        self.assertEqual(view["carrying"], ["s02"])
        # 新采集只补分叉之后的场景，两侧都从接续后的新序号继续。
        self.submit("east", "client", "run-two", specimen="s01", sequence=2,
                    previous=self.head("run-two", "client"))
        self.submit("east", "client", "run-two", specimen="s03", sequence=3,
                    previous=self.head("run-two", "client"))
        self.submit("east", "client", "run-two", specimen="s04", sequence=4,
                    previous=self.head("run-two", "client"), **shared)
        self.submit("east", "server", "run-two", specimen="s01", sequence=2,
                    previous=self.head("run-two", "server"))
        self.submit("east", "server", "run-two", specimen="s03", sequence=3,
                    previous=self.head("run-two", "server"))
        self.submit("east", "server", "run-two", specimen="s04", sequence=4,
                    previous=self.head("run-two", "server"), **shared)
        self.final("east", "client", "run-two", 5, self.head("run-two", "client"))
        self.final("east", "server", "run-two", 5, self.head("run-two", "server"))
        result = self.ask("east-operator", "freeze-run", {"run": "run-two"})
        self.assertEqual(result["summary"]["result"], "conforming")
        origins = self.ask("east-auditor", "scene-origins", {"run": "run-two"})
        labels = {item["case"]: item["origin"] for item in origins["scenes"]}
        self.assertEqual(labels, {"s01": "collected", "s02": "original", "s03": "collected", "s04": "collected"})
        s02 = next(item for item in result["findings"] if item["specimen"] == "s02")
        self.assertEqual({side: value["origin"] for side, value in s02["evidence"].items()},
                         {"client": "original:run-one", "server": "original:run-one"})
        self.assertTrue(self.desk.verify(preview, "succession")["valid"])
        self.assertTrue(self.desk.check()["ok"])

    def test_later_fork_evidence_rechecks_only_the_named_scene(self):
        self.profile("east", "east-v1", scenarios=("s01", "s02", "s03"))
        self.start_run("east", "east-v1", "run-one")
        self.submit("east", "client", "run-one", specimen="s01")
        self.submit("east", "server", "run-one", specimen="s01")
        self.submit("east", "client", "run-one", specimen="s02", sequence=2,
                    previous=self.head("run-one", "client"))
        self.submit("east", "server", "run-one", specimen="s02", sequence=2,
                    previous=self.head("run-one", "server"))
        head = self.head("run-one", "client")
        self.submit("east", "client", "run-one", specimen="s03", sequence=3, previous=head)
        self.submit("east", "server", "run-one", specimen="s03", sequence=3,
                    previous=self.head("run-one", "server"))
        self.submit("east", "client", "run-one", specimen="s03", sequence=3, previous=head,
                    trust="unverified")
        self.conclude("run-one")
        basis = self.ask("east-auditor", "review-incident", {"run": "run-one"})
        conflict = basis["basis"]["alternatives"][0]["digest"]
        preview = self.plan_for("cont-two", "run-one", "run-two", "east-v1")
        scenes = {item["case"]: item["status"] for item in preview["report"]["scenes"]}
        self.assertEqual(scenes, {"s01": "portable", "s02": "portable", "s03": "excluded"})
        self.carry("cont-two", preview["report_digest"], ["s01", "s02"])
        self.ask("east-operator", "port-scenes", {"plan": "cont-two"})
        # 后来查清 s01 实际与分叉有关：只把 s01 退回重采，s02 不受影响。
        self.ask("east-auditor", "fork-link", {
            "plan": "cont-two", "case": "s01", "evidence": conflict})
        self.now = self.run_row("run-two")["ends"] - 1
        view = self.ask("east-auditor", "succession-view", {"plan": "cont-two"})
        self.assertEqual(view["required_new"], ["s01", "s03"])
        self.assertEqual(view["carrying"], ["s02"])
        self.submit("east", "client", "run-two", specimen="s01", sequence=3,
                    previous=self.head("run-two", "client"))
        self.now = self.run_row("run-two")["ends"] - 1
        self.submit("east", "server", "run-two", specimen="s01", sequence=3,
                    previous=self.head("run-two", "server"))
        self.final("east", "client", "run-two", 4, self.head("run-two", "client"))
        self.final("east", "server", "run-two", 4, self.head("run-two", "server"))
        result = self.ask("east-operator", "freeze-run", {"run": "run-two"})
        self.assertEqual(result["summary"]["result"], "inconclusive")
        scene = next(item for item in result["findings"] if item["specimen"] == "s01")
        self.assertEqual({side: value["origin"] for side, value in scene["evidence"].items()},
                         {"client": "collected", "server": "collected"})
        statement = self.ask("east-auditor", "issue-statement", {
            "run": "run-two", "findings_digest": hash_of(result["findings"])})
        self.assertTrue(self.desk.verify(statement)["valid"])
        self.assertTrue(self.desk.check()["ok"])

    def test_holdback_excludes_one_side_and_keeps_audit_trail(self):
        self.profile("east", "east-v1", scenarios=("s01", "s02", "s03"))
        self.start_run("east", "east-v1", "run-one")
        self.submit("east", "client", "run-one", specimen="s01")
        self.submit("east", "server", "run-one", specimen="s01")
        self.submit("east", "client", "run-one", specimen="s02", sequence=2,
                    previous=self.head("run-one", "client"))
        self.submit("east", "server", "run-one", specimen="s02", sequence=2,
                    previous=self.head("run-one", "server"))
        head = self.head("run-one", "client")
        self.submit("east", "client", "run-one", specimen="s03", sequence=3, previous=head)
        self.submit("east", "server", "run-one", specimen="s03", sequence=3,
                    previous=self.head("run-one", "server"))
        self.submit("east", "client", "run-one", specimen="s03", sequence=3, previous=head,
                    trust="unverified")
        self.conclude("run-one")
        preview = self.plan_for("cont-three", "run-one", "run-two", "east-v1")
        self.carry("cont-three", preview["report_digest"], ["s01", "s02"])
        self.ask("east-operator", "port-scenes", {"plan": "cont-three"})
        held = self.ask("east-auditor", "scene-holdback", {
            "plan": "cont-three", "case": "s02", "side": "server",
            "basis": preview["report_digest"], "reason": "服务器侧需要重新采集"})
        self.assertTrue(held["changed"])
        self.assertEqual(self.present("run-two", "server", "s02"), False)
        self.assertEqual(self.present("run-two", "client", "s02"), True)
        again = self.ask("east-auditor", "scene-holdback", {
            "plan": "cont-three", "case": "s02", "side": "server",
            "basis": preview["report_digest"], "reason": "服务器侧需要重新采集"})
        self.assertFalse(again["changed"])
        view = self.ask("east-auditor", "succession-view", {"plan": "cont-three"})
        self.assertEqual(view["required_new"], ["s02", "s03"])
        origins = self.ask("east-auditor", "scene-origins", {"run": "run-two"})
        self.assertEqual(origins["holdbacks"][0]["case"], "s02")
        self.assertTrue(self.desk.verify(preview, "succession")["valid"])
        self.assertTrue(self.desk.check()["ok"])

    def test_plan_requires_incident_conclusion_and_new_challenge(self):
        self.profile("east", "east-v1")
        self.start_run("east", "east-v1", "run-one")
        head = self.submit("east", "client", "run-one", specimen="s01")
        self.submit("east", "client", "run-one", specimen="s01", previous=head["head"], trust="unverified")
        self.expect_error("incident_review", self.plan_for, "cont-four", "run-one", "run-two", "east-v1")
        self.ask("east-auditor", "open-incident", {"run": "run-one"})
        basis = self.ask("east-auditor", "review-incident", {"run": "run-one"})
        self.ask("east-auditor", "conclude-incident", {
            "run": "run-one", "basis": basis["digest"], "resolve": "retain_isolation",
            "explanation": "先保留隔离，按局部重测计划补测"})
        made = self.plan_for("cont-four", "run-one", "run-two", "east-v1")
        self.assertNotEqual(made["report"]["replacement"]["challenge"], self.run_row("run-one")["challenge"])
        self.assertEqual(made["report"]["replacement"]["profile_digest"], self.run_row("run-one")["profile_digest"])
        self.expect_error("plan_exists", self.plan_for, "cont-four", "run-one", "run-three", "east-v1")
        self.expect_error("not_visible", self.ask, "west-auditor", "succession-view", {"plan": "cont-four"})
        self.assertTrue(self.desk.check()["ok"])
