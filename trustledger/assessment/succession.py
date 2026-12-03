"""隔离运行的分叉影响核对、两侧接续确认与局部重测计划。

原运行被隔离后，先把分叉前已经完成、且目标口径仍支持的场景列成候选，
再由原运行所属实验室的审阅人按侧别确认采信范围。只有两侧都确认、
未被分叉证据指向的场景才带入新运行；新运行的自采序号从接续之后继续。
"""

from ..identity import need, peer
from ..intake import runs
from ..values import (
    Fault, canonical, digest, hash_of, ident, mac, option, parse, same, shape, stop, text, unavailable,
)
from . import evaluate, investigation, profiles

DECISIONS = {"carry", "rescind"}


def get(db, code):
    return db.execute("SELECT * FROM succession_plans WHERE code=?", (ident(code, "接续计划"),)).fetchone()


def for_original(db, code):
    return db.execute("SELECT * FROM succession_plans WHERE original=?", (code,)).fetchone()


def for_replacement(db, code):
    return db.execute("SELECT * FROM succession_plans WHERE replacement=?", (code,)).fetchone()


def report(row):
    saved = parse(row["report"])
    if (saved.get("format") != 1 or saved.get("plan") != row["code"]
            or hash_of(saved.get("basis")) != row["report_digest"]):
        stop("plan_integrity", "接续计划的签章内容无法核对")
    return saved


def reserve_rows(db, plan):
    return db.execute("SELECT * FROM reserve_decisions WHERE plan=? ORDER BY original,side", (plan,)).fetchall()


def holdback_rows(db, plan):
    return db.execute("SELECT * FROM scene_holdbacks WHERE plan=? ORDER BY specimen,side", (plan,)).fetchall()


def ported_rows(db, plan):
    return db.execute("SELECT * FROM ported_scenes WHERE plan=? ORDER BY specimen,side", (plan,)).fetchall()


def joined(db, plan, scene_item, side):
    """原运行中该场景该侧已采纳序段的正文与摘要。"""
    check = scene_item["evidence"].get(side)
    if not check:
        return None
    return db.execute(
        """SELECT s.sequence,s.digest,o.body FROM segments s JOIN observations o
           ON o.run=s.run AND o.side=s.side AND o.sequence=s.sequence
           WHERE s.run=? AND s.side=? AND s.sequence=? AND s.state='accepted' AND o.specimen=?""",
        (plan["original"], side, check["sequence"], scene_item["case"]),
    ).fetchone()


# ---------------------------------------------------------------- fork scope


def fork_evidence(db, original):
    """列出分叉现场：同序冲突、暂存或隔离的碎片以及另一份同序号正文。"""
    conflicts = db.execute(
        "SELECT * FROM incidents WHERE run=? AND kind='sequence_conflict' ORDER BY id", (original["code"],),
    ).fetchall()
    incidents = db.execute("SELECT * FROM incidents WHERE run=? ORDER BY id", (original["code"],)).fetchall()
    alternatives = db.execute(
        "SELECT * FROM alternate_segments WHERE run=? ORDER BY side,sequence,digest", (original["code"],),
    ).fetchall()
    unsettled = db.execute(
        "SELECT side,sequence,digest,state FROM segments WHERE run=? AND state!='accepted' ORDER BY side,sequence",
        (original["code"],),
    ).fetchall()
    return {"conflicts": [dict(row) for row in conflicts], "incidents": [dict(row) for row in incidents],
            "alternatives": [dict(row) for row in alternatives], "unsettled": [dict(row) for row in unsettled]}


def _observation(body):
    try:
        meta = parse(body)
    except Fault:
        return None
    return meta.get("observation") if isinstance(meta, dict) else None


def linked_cases(db, original):
    """分叉影响范围：同序冲突、隔离碎片和后续登记的同源证据。"""
    names = touched_cases(db, original)
    names |= {row["specimen"] for row in db.execute(
        "SELECT specimen FROM fork_links WHERE run=?", (original["code"],))}
    return names


def touched_cases(db, original):
    """分叉现场直接可见的场景。冲突两侧正文都属于该序号的现场证据。"""
    names = set()
    evidence = fork_evidence(db, original)
    for item in evidence["alternatives"]:
        found = _observation(item["body"])
        if found:
            names.add(found["specimen"])
    seen = set()
    for item in evidence["incidents"] + evidence["unsettled"]:
        position = (item["side"], item["sequence"])
        if position in seen:
            continue
        seen.add(position)
        row = db.execute("SELECT body FROM segments WHERE run=? AND side=? AND sequence=?",
                         (original["code"], *position)).fetchone()
        found = _observation(row["body"]) if row else None
        if found:
            names.add(found["specimen"])
    return names


# ---------------------------------------------------------------- scene basis


def _accepted(db, original, case, side):
    return db.execute(
        "SELECT sequence,digest,body FROM observations WHERE run=? AND side=? AND specimen=?",
        (original["code"], side, case),
    ).fetchone()


def side_facts(db, original, case, side):
    row = _accepted(db, original, case, side)
    return parse(row["body"]) if row else None


def sides_of(document, case):
    """任何场景都须有两侧同一会话的证据，客户侧专控项也一样。"""
    return {"client", "server"}


def scene(db, original, case, target_document, linked):
    source_document = runs.profile_document(db, original)
    source_cases = profiles.cases(source_document)
    target_cases = profiles.cases(target_document)
    reasons = []
    if case not in target_cases:
        reasons.append("target_missing_scene")
    else:
        source_controls = set(source_cases[case]["controls"])
        target_controls = set(target_cases[case]["controls"])
        if source_controls - target_controls:
            reasons.append("target_missing_control")
        source_rules, target_rules = profiles.rules(source_document), profiles.rules(target_document)
        changed = [code for code in source_controls
                   if code in target_rules and hash_of(source_rules[code]) != hash_of(target_rules[code])]
        if changed:
            reasons.append("target_rule_changed")
    facts = {side: side_facts(db, original, case, side) for side in ("client", "server")}
    alignment = evaluate.linked(facts["client"], facts["server"])
    judgements = []
    if case in source_cases:
        source_rules = profiles.rules(source_document)
        for code in source_cases[case]["controls"]:
            judgements.append(evaluate.evaluated(
                source_rules[code], alignment,
                (facts["client"] or {}).get("facts", {}),
                (facts["server"] or {}).get("facts", {}),
            ))
    if case in linked:
        reasons.append("fork_linked")
    if alignment != "paired":
        reasons.append(alignment)
    if any(item["state"] == "undetermined" for item in judgements):
        reasons.append("undetermined")
    sides = sides_of(source_document, case) if case in source_cases else {"client", "server"}
    evidence = {}
    for side in ("client", "server"):
        row = _accepted(db, original, case, side)
        if row:
            evidence[side] = {"sequence": row["sequence"], "digest": row["digest"]}
    missing = [side for side in sides if side not in evidence]
    if missing and "fork_linked" not in reasons:
        reasons.append("missing_side_evidence")
    portable = not reasons and not missing
    return {"case": case, "sides": sorted(sides),
            "status": "portable" if portable else "excluded",
            "reasons": reasons, "judgements": judgements, "evidence": evidence}


def basis(db, original, replacement, plan, reason):
    source_document = runs.profile_document(db, original)
    target_document = runs.profile_document(db, replacement)
    if source_document["family"] != target_document["family"]:
        stop("family", "接续只能在同系列口径之间进行")
    linked = linked_cases(db, original)
    scenes = [scene(db, original, case, target_document, linked)
              for case in sorted(profiles.cases(source_document))]
    inventory = investigation.inventory(db, original["code"])
    evidence = fork_evidence(db, original)
    first = evidence["conflicts"][0] if evidence["conflicts"] else None
    decision = investigation.get(db, original["code"])
    return {
        "format": 1, "plan": plan, "reason": reason,
        "original": {"run": original["code"], "lab": original["lab"], "profile": original["profile"],
                     "profile_digest": original["profile_digest"], "state": original["state"],
                     "hold_reason": original["hold_reason"], "frozen": original["frozen"]},
        "replacement": {"run": replacement["code"], "lab": replacement["lab"], "profile": replacement["profile"],
                        "profile_digest": replacement["profile_digest"], "opens": replacement["opens"],
                        "ends": replacement["ends"], "challenge": replacement["challenge"]},
        "incident": {"decision": decision["result"] if decision else None, "inventory": hash_of(inventory)},
        "fork": {"side": first["side"], "sequence": first["sequence"], "evidence": first["evidence"]} if first else None,
        "profile": {"source": original["profile_digest"], "target": replacement["profile_digest"],
                    "same_digest": original["profile_digest"] == replacement["profile_digest"],
                    "target_revision": target_document["revision"]},
        "scenes": scenes,
    }


# ---------------------------------------------------------------- operator plan


def make(db, person, at, raw, audit):
    need(person, "operator")
    shape(raw, ("plan", "original", "reason", "run"))
    code = ident(raw["plan"], "接续计划")
    if get(db, code):
        stop("plan_exists", "该接续计划编号已使用")
    origin = runs.scoped(db, person, raw["original"])
    if origin["operator"] != person.code:
        stop("operator", "只能衔接本人发起的原运行")
    if origin["state"] not in {"held", "cancelled", "frozen"}:
        stop("run_state", "原运行须已隔离、取消或完成")
    if origin["state"] == "held" and origin["hold_reason"] and origin["hold_reason"].startswith("evidence_"):
        if not investigation.get(db, origin["code"]):
            stop("incident_review", "证据隔离运行须先作出隔离结论")
    if for_original(db, origin["code"]):
        stop("plan_exists", "原运行已有接续计划")
    if db.execute("SELECT 1 FROM reruns WHERE original=?", (origin["code"],)).fetchone():
        stop("rerun_exists", "该原运行已按重测关系接续")
    replacement_body = shape(raw["run"], ("run", "profile", "title", "client", "server", "opens", "ends"))
    new_code = ident(replacement_body["run"], "运行")
    if for_replacement(db, new_code) or db.execute("SELECT 1 FROM reruns WHERE replacement=?", (new_code,)).fetchone():
        stop("plan_exists", "新运行已属于另一接续或重测计划")
    reason = text(raw["reason"], "接续原因")
    selected = profiles.by_code(db, replacement_body["profile"])
    if not selected or selected["retired"] is not None:
        stop("profile", "只能为尚未退役的口径创建新运行")
    if runs.profile_document(db, origin)["family"] != parse(selected["document"])["family"]:
        stop("family", "接续只能使用同系列口径")
    new = runs.start(db, person, at, replacement_body, audit)
    replacement = runs.get(db, new["code"])
    value = basis(db, origin, replacement, code, reason)
    proof = mac(audit.key, value, "succession-plan")
    document = canonical({"format": 1, "plan": code, "basis": value, "signature": proof})
    db.execute("INSERT INTO succession_plans VALUES(?,?,?,?,?,?,?,?)",
               (code, origin["code"], replacement["code"], person.code, at, document, hash_of(value), proof))
    audit.record(db, at, origin["lab"], person.code, "succession_planned", code,
                 {"original": origin["code"], "replacement": replacement["code"]})
    return describe(db, person, at, {"plan": code}, audit)


def scoped(db, person, raw):
    row = get(db, raw["plan"])
    if not row:
        unavailable()
    origin, replacement = runs.get(db, row["original"]), runs.get(db, row["replacement"])
    if person.lab not in {origin["lab"], replacement["lab"]}:
        unavailable()
    need(person, "operator", "auditor")
    return row, origin, replacement


def carry_ready(db, row, scene_item):
    if scene_item["status"] != "portable":
        return False
    if scene_item["case"] in linked_cases(db, runs.get(db, row["original"])):
        return False
    for side in scene_item["sides"]:
        decision = db.execute("SELECT * FROM reserve_decisions WHERE plan=? AND side=?", (row["code"], side)).fetchone()
        if not decision or not decision["carry"] or scene_item["case"] not in parse(decision["receipt"])["cases"]:
            return False
    if db.execute("SELECT 1 FROM scene_holdbacks WHERE plan=? AND specimen=?", (row["code"], scene_item["case"])).fetchone():
        return False
    return True


def describe(db, person, at, raw, audit):
    row, origin, replacement = scoped(db, person, raw)
    saved = report(row)["basis"]
    reserves = []
    for side in ("client", "server"):
        decision = db.execute("SELECT * FROM reserve_decisions WHERE plan=? AND side=?", (row["code"], side)).fetchone()
        state = "carry" if decision and decision["carry"] else "rescind" if decision else "pending"
        reserves.append({"side": side, "state": state, "actor": decision["auditor"] if decision else None,
                         "cases": parse(decision["receipt"])["cases"] if decision else []})
    holds = [{"case": item["specimen"], "side": item["side"], "reason": item["reason"]}
             for item in holdback_rows(db, row["code"])]
    portable = [item for item in saved["scenes"] if item["status"] == "portable"]
    carried = [item for item in portable if carry_ready(db, row, item)]
    target = runs.profile_document(db, replacement)
    held_cases = {item["specimen"] for item in holdback_rows(db, row["code"])}
    fresh = set(fresh_cases(db, replacement["code"])) - held_cases
    required = [case for case in sorted(profiles.cases(target))
                if case not in {item["case"] for item in carried} and case not in fresh]
    return {"plan": row["code"], "original": origin["code"], "replacement": replacement["code"],
            "replacement_status": runs.phase(replacement, at), "reason": saved["reason"],
            "report": saved, "report_digest": row["report_digest"], "signature": row["proof"],
            "reserve_decisions": reserves, "holdbacks": holds,
            "carrying": [item["case"] for item in carried], "required_new": required}


# ---------------------------------------------------------------- side confirmation


def reserve(db, person, at, raw, audit):
    need(person, "auditor")
    shape(raw, ("plan", "side", "basis", "decision", "cases"))
    row, origin, replacement = scoped(db, person, raw)
    side = option(raw["side"], {"client", "server"}, "采端侧别")
    if raw["basis"] != row["report_digest"]:
        stop("basis", "请核对当时显示的接续报告摘要")
    if replacement["state"] != "open" or runs.phase(replacement, at) != "open":
        stop("plan_state", "新运行已归档或截止，不能再调整接续范围")
    action = option(raw["decision"], DECISIONS, "接续决定")
    portable = {item["case"]: item for item in report(row)["basis"]["scenes"] if item["status"] == "portable"}
    available = [case for case, item in portable.items() if side in item["sides"]]
    if not isinstance(raw["cases"], list) or not all(isinstance(case, str) for case in raw["cases"]):
        stop("fields", "接续场景须为编号列表")
    chosen = sorted(raw["cases"])
    if len(set(chosen)) != len(chosen):
        stop("duplicate", "接续场景不可重复")
    if action == "carry":
        if not chosen:
            stop("reserve", "沿用原确证须明确列出场景")
        if set(chosen) - set(available):
            stop("reserve", "所选场景不在本侧可分叉前完成的范围内")
    elif chosen:
        stop("fields", "不接续时不列场景；如仅排除个别场景请用 scene-holdback")
    if db.execute("SELECT 1 FROM reserve_decisions WHERE plan=? AND side=?", (row["code"], side)).fetchone():
        stop("reserve", "本侧已作出接续决定，请用 holdback 排除个别场景")
    receipt = {"format": 1, "plan": row["code"], "original": origin["code"], "side": side,
               "lab": person.lab, "auditor": person.code, "decision": action,
               "cases": chosen, "at": at, "basis": row["report_digest"]}
    proof = mac(audit.key, receipt, "succession-reserve")
    db.execute("INSERT INTO reserve_decisions VALUES(?,?,?,?,?,?,?,?,?,?)",
               (row["code"], origin["code"], side, person.lab, person.code, at, int(action == "carry"),
                row["report_digest"], canonical(receipt), proof))
    audit.record(db, at, person.lab, person.code, "succession_confirmed", row["code"],
                 {"side": side, "decision": action, "cases": len(chosen)})
    return {"plan": row["code"], "side": side, "decision": action, "cases": chosen,
            "receipt": receipt, "signature": proof}


def holdback(db, person, at, raw, audit):
    need(person, "auditor")
    shape(raw, ("plan", "case", "side", "basis", "reason"))
    row, origin, replacement = scoped(db, person, raw)
    case = ident(raw["case"], "场景")
    side = option(raw["side"], {"client", "server"}, "采端侧别")
    if raw["basis"] != row["report_digest"]:
        stop("basis", "请核对当时显示的接续报告摘要")
    usable_scene = next((item for item in report(row)["basis"]["scenes"]
                         if item["case"] == case and side in item["sides"]), None)
    if not usable_scene:
        stop("reserve", "只能排除原可分叉前有该侧证据的场景")
    old = db.execute("SELECT * FROM scene_holdbacks WHERE plan=? AND specimen=? AND side=?",
                     (row["code"], case, side)).fetchone()
    if old:
        return {"plan": row["code"], "case": case, "side": side, "changed": False,
                "receipt": parse(old["receipt"]), "signature": old["proof"]}
    if replacement["state"] != "open" or runs.phase(replacement, at) != "open":
        stop("plan_state", "新运行已归档或截止，请以新的重测计划处理")
    attached = db.execute("SELECT 1 FROM ported_scenes WHERE plan=? AND specimen=? AND side=? AND carried=1",
                          (row["code"], case, side)).fetchone()
    if not attached:
        stop("reserve", "该侧尚未带入该场景的接续碎片，可直接重新采集")
    reason = text(raw["reason"], "排除原因")
    receipt = {"format": 1, "plan": row["code"], "original": origin["code"], "case": case, "side": side,
               "lab": person.lab, "auditor": person.code, "at": at, "reason": reason,
               "basis": row["report_digest"]}
    proof = mac(audit.key, receipt, "succession-holdback")
    db.execute("""INSERT INTO scene_holdbacks
               (plan,original,specimen,side,lab,auditor,at,reason,basis,receipt,proof)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
               (row["code"], origin["code"], case, side, person.lab, person.code, at, reason,
                row["report_digest"], canonical(receipt), proof))
    _unport(db, row["code"], case, side, reason)
    audit.record(db, at, person.lab, person.code, "scene_held_back", row["code"],
                 {"case": case, "side": side, "reason": reason})
    return {"plan": row["code"], "case": case, "side": side, "changed": True,
            "receipt": receipt, "signature": proof}


def _unport(db, plan, case, side, reason, target=None):
    """撤回某场景在该侧已经带入的接续碎片。

    只有在碎片之后尚无自采或已冻结片段时才能就地撤回；否则须另立
    局部重测计划。原确证正文与当时的接续签章仍保留在接续计划记录中，
    新运行中删除的只是重新采集前的临时副本，审计事件注明撤回原因。
    """
    plan_row = get(db, plan)
    replacement = plan_row["replacement"]
    found = [target] if target is not None else db.execute(
        "SELECT * FROM ported_scenes WHERE plan=? AND specimen=? AND side=? AND carried=1",
        (plan, case, side)).fetchall()
    if not found:
        return []
    gap = min(row["sequence"] for row in found)
    later = db.execute(
        "SELECT count(*) FROM segments WHERE run=? AND side=? AND sequence>? AND state='accepted'",
        (replacement, side, gap)).fetchone()[0]
    if later:
        # 之后已有片段（自采或接续）时不能截断序段。把该场景的接续碎片
        # 标为隔离并撤回其观察投影，保留签章正文与原始来源；采端按当前
        # 水位继续补采，缺口在覆盖图上可见。
        for row in found:
            db.execute("UPDATE ported_scenes SET carried=0 WHERE plan=? AND original=? AND specimen=? AND side=? AND sequence=?",
                       (plan, row["original"], case, side, row["sequence"]))
            db.execute("UPDATE segments SET state='quarantined' WHERE run=? AND side=? AND sequence=?",
                       (replacement, side, row["sequence"]))
            db.execute("DELETE FROM observations WHERE run=? AND side=? AND specimen=? AND sequence=?",
                       (replacement, side, case, row["sequence"]))
        return [row["sequence"] for row in found]
    for row in found:
        db.execute("UPDATE ported_scenes SET carried=0 WHERE plan=? AND original=? AND specimen=? AND side=?",
                   (plan, row["original"], case, side))
    for row in db.execute("SELECT sequence,body FROM segments WHERE run=? AND side=? AND sequence>=?",
                          (replacement, side, gap)).fetchall():
        item = _observation(row["body"])
        if item:
            db.execute("DELETE FROM observations WHERE run=? AND side=? AND specimen=?",
                       (replacement, side, item["specimen"]))
        db.execute("DELETE FROM segments WHERE run=? AND side=? AND sequence=?",
                   (replacement, side, row["sequence"]))
    _recheckpoint(db, replacement, side, gap)
    return [row["sequence"] for row in found]


def _recheckpoint(db, run, side, start):
    """按 start 之前的已采纳前缀重建该侧水位。"""
    continuous, head, closed, latest = 1, "0" * 64, False, None
    for row in db.execute("SELECT * FROM segments WHERE run=? AND side=? AND sequence<? ORDER BY sequence",
                          (run, side, start)):
        if row["state"] != "accepted" or row["sequence"] != continuous:
            break
        meta = parse(row["body"])
        closed = "final" in meta
        latest = meta["final"] if closed else meta["observation"]["at"]
        continuous, head = continuous + 1, row["digest"]
        if closed:
            break
    db.execute("UPDATE streams SET next=?,head=?,last_at=?,closed=? WHERE run=? AND side=?",
               (continuous, head, latest, int(closed), run, side))


# ---------------------------------------------------------------- port into new run


def port(db, person, at, raw, audit):
    need(person, "operator")
    shape(raw, ("plan",))
    row, origin, replacement = scoped(db, person, raw)
    if replacement["operator"] != person.code:
        stop("operator", "只能由新运行的经办人办理接续带入")
    if ported_rows(db, row["code"]):
        stop("ported", "接续场景已经带入新运行")
    if db.execute("SELECT count(*) FROM reserve_decisions WHERE plan=?", (row["code"],)).fetchone()[0] < 2:
        stop("reserve", "须先由两侧审阅人分别确认接续范围")
    if replacement["state"] != "open" or at >= replacement["submitted"]:
        stop("plan_state", "新运行已不再接收接续证据")
    if runs.stream_status(db, replacement["code"]) != {
            side: {"next": 1, "head": "0" * 64, "closed": False, "staged": 0} for side in ("client", "server")}:
        stop("ported", "新运行已有自采片段，接续只能在自采开始前带入")
    ready = [item for item in report(row)["basis"]["scenes"] if item["status"] == "portable"
             and carry_ready(db, row, item)]
    carried = []
    for item in ready:
        for side in item["sides"]:
            source = joined(db, row, item, side)
            found = parse(source["body"]) if source else None
            probe = _probe(db, origin, item["case"], "server" if side == "client" else "client")
            if (not source or found is None or found["specimen"] != item["case"]
                    or probe is None or evaluate.linked(found, probe) != "paired"):
                stop("port_source", "原确证碎片已不可用，请重新采集该侧")
            state = db.execute("SELECT * FROM streams WHERE run=? AND side=?",
                               (replacement["code"], side)).fetchone()
            body = {"format": 1, "run": replacement["code"], "sensor": replacement[side],
                    "side": side, "epoch": replacement[side + "_epoch"], "challenge": replacement["challenge"],
                    "sequence": state["next"], "previous": state["head"],
                    "ported": {"plan": row["code"], "original": origin["code"], "case": item["case"],
                               "side": side, "sequence": item["evidence"][side]["sequence"],
                               "digest": item["evidence"][side]["digest"]},
                    "observation": found}
            proof = mac(audit.key, body, "succession-port")
            segment_digest = hash_of({"body": body, "proof": proof})
            db.execute("INSERT INTO segments VALUES(?,?,?,'accepted',?,?,?,?)",
                       (replacement["code"], side, state["next"], canonical(body), proof, segment_digest, at))
            db.execute("INSERT INTO observations VALUES(?,?,?,?,?,?,?,?)",
                       (replacement["code"], side, item["case"], found["connection"], found["at"],
                        state["next"], canonical(found), hash_of(found)))
            db.execute("UPDATE streams SET next=?,head=?,last_at=?,closed=0 WHERE run=? AND side=?",
                       (state["next"] + 1, segment_digest,
                        found["at"] if state["last_at"] is None else max(state["last_at"], found["at"]),
                        replacement["code"], side))
            db.execute("INSERT INTO ported_scenes VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                       (row["code"], origin["code"], item["case"], side, origin["lab"],
                        item["evidence"][side]["sequence"], item["evidence"][side]["digest"],
                        canonical(body), proof, 1, segment_digest, state["next"]))
        carried.append(item["case"])
        audit.record(db, at, origin["lab"], replacement["operator"], "scene_carried", replacement["code"],
                     {"plan": row["code"], "case": item["case"], "sides": item["sides"]})
    return {"plan": row["code"], "replacement": replacement["code"], "carried": carried,
            "streams": runs.stream_status(db, replacement["code"])}


# ---------------------------------------------------------------- evaluation join


def _probe(db, original, case, side):
    row = _accepted(db, original, case, side)
    return parse(row["body"]) if row else None


def scene_of_plan(db, plan, case):
    return next(item for item in report(plan)["basis"]["scenes"] if item["case"] == case)


def usable(db, plan, case):
    """接续碎片是否仍可参与新结论：已确认、未收回、未指向分叉。"""
    origin = runs.get(db, plan["original"])
    if case in linked_cases(db, origin):
        return False
    scene_item = scene_of_plan(db, plan, case)
    return carry_ready(db, plan, scene_item)


def attachment(db, code):
    """新采集观察，加上当前仍获准沿用的原确证，供合规判断和缺口计算使用。"""
    plan = for_replacement(db, code)
    ported = {(row["specimen"], row["side"], row["sequence"]) for row in ported_rows(db, plan["code"])} if plan else set()
    found = {}
    for row in db.execute("SELECT * FROM observations WHERE run=? ORDER BY specimen,side", (code,)):
        if (row["specimen"], row["side"], row["sequence"]) in ported:
            continue
        found.setdefault(row["specimen"], {})[row["side"]] = {
            "sequence": row["sequence"], "digest": row["digest"], "body": row["body"], "origin": "collected"}
    if plan:
        for row in ported_rows(db, plan["code"]):
            if not row["carried"] or not usable(db, plan, row["specimen"]):
                continue
            if row["side"] in found.get(row["specimen"], {}):
                continue
            found.setdefault(row["specimen"], {})[row["side"]] = {
                "sequence": row["sequence"], "digest": row["segment_digest"],
                "body": canonical(_observation(row["body"])), "origin": "original:" + row["original"]}
    return found


def provenance(db, person, at, raw, audit):
    need(person, "operator", "auditor")
    shape(raw, ("run",))
    replacement = runs.scoped(db, person, raw["run"])
    plan = for_replacement(db, replacement["code"])
    if not plan:
        return {"run": replacement["code"], "plan": None, "original": None, "scenes": [], "portions": []}
    origin = runs.get(db, plan["original"])
    linked = linked_cases(db, origin)
    portions, scenes = [], {}
    for row in ported_rows(db, plan["code"]):
        current = row["carried"] and usable(db, plan, row["specimen"])
        portions.append({"case": row["specimen"], "side": row["side"], "source_run": row["original"],
                         "segment_sequence": row["sequence"],
                         "source_sequence": row["source_sequence"], "source_digest": row["source_digest"],
                         "carried": bool(row["carried"]), "usable": current,
                         "pending_reconfirmation": row["specimen"] in linked and not current})
        scenes.setdefault(row["specimen"], "original")
    for case in fresh_cases(db, replacement["code"]):
        scenes.setdefault(case, "collected")
    holds = [dict(item) for item in holdback_rows(db, plan["code"])]
    return {"run": replacement["code"], "plan": plan["code"], "original": origin["code"],
            "scenes": [{"case": case, "origin": scenes[case],
                        "source_run": plan["original"] if scenes[case] == "original" else replacement["code"]}
                       for case in sorted(scenes)],
            "portions": portions, "holdbacks": [{"case": item["specimen"], "side": item["side"],
                                                 "reason": item["reason"]} for item in holds],
            "pending_reconfirmation": reconfirm_cases(db, replacement["code"])}


# ---------------------------------------------------------------- later fork evidence


def flag(db, person, at, raw, audit):
    """分叉核查后新增的同源证据：把某个场景正式列入分叉影响范围。

    已带入新运行的该场景碎片不再作为结论依据，相关一侧须按当前水位
    重新采集；其他无关场景不受影响。归档与签发在补采完成前都会被拦下。
    """
    need(person, "auditor")
    shape(raw, ("plan", "case", "evidence"))
    row, origin, replacement = scoped(db, person, raw)
    case = ident(raw["case"], "场景")
    stamp = digest(raw["evidence"])
    known = db.execute(
        "SELECT 1 FROM incidents WHERE run=? AND evidence=?", (origin["code"], stamp)).fetchone()
    if not known:
        stop("evidence", "该摘要不在原运行的分叉记录中")
    if case not in {item["case"] for item in report(row)["basis"]["scenes"]}:
        stop("reserve", "接续报告没有该场景")
    old = db.execute("SELECT * FROM fork_links WHERE run=? AND specimen=?", (origin["code"], case)).fetchone()
    if old:
        return {"plan": row["code"], "case": case, "changed": False, "evidence": old["evidence"]}
    db.execute("INSERT INTO fork_links VALUES(?,?,?,?)", (origin["code"], case, at, stamp))
    if replacement["state"] == "open":
        # 已带入的该场景碎片不再作为结论依据；未采集的一侧在补采完成前
        # 冻结与签发都会被 reconfirm 拦下，其他场景照常办理。
        collected = fresh_cases(db, replacement["code"]).get(case, set())
        for side in ("client", "server"):
            if side in collected:
                continue
            if db.execute("SELECT 1 FROM ported_scenes WHERE plan=? AND specimen=? AND side=? AND carried=1",
                          (row["code"], case, side)).fetchone():
                _unport(db, row["code"], case, side, "fork_link")
    audit.record(db, at, person.lab, person.code, "fork_link_recorded", row["code"],
                 {"case": case, "evidence": stamp})
    return {"plan": row["code"], "case": case, "changed": True, "evidence": stamp}


def reconfirm_cases(db, code):
    """新运行中沿用过、现已被分叉证据指向且还没有两侧自采替证的场景。

    该场景两侧都已有新采集时，结论改由新证据支撑，不再要求重复核实；
    仍靠原确证的一侧则先拦下归档与签发，其余场景照常办理。
    """
    plan = for_replacement(db, code)
    if not plan:
        return []
    origin = runs.get(db, plan["original"])
    linked = linked_cases(db, origin)
    fresh = succession_fresh(db, code)
    carried = {item["specimen"] for item in ported_rows(db, plan["code"])}
    return sorted(case for case in linked & carried if case not in fresh)


def succession_fresh(db, code):
    """两侧都有自采（非接续）证据的场景。"""
    return {case for case, sides in fresh_cases(db, code).items() if len(sides) == 2}


def fresh_cases(db, code):
    """新运行中已有自采证据的场景，返回各侧集合。"""
    found = {}
    for row in db.execute(
            """SELECT o.specimen,o.side,s.body FROM observations o
               JOIN segments s ON s.run=o.run AND s.side=o.side AND s.sequence=o.sequence
               WHERE o.run=?""", (code,)):
        if "ported" in parse(row["body"]):
            continue
        found.setdefault(row["specimen"], set()).add(row["side"])
    return found


# ---------------------------------------------------------------- integrity


def checked(db, key):
    for row in db.execute("SELECT * FROM succession_plans ORDER BY code"):
        yield from _checked_plan(db, key, row)


def _checked_plan(db, key, row):
    code = row["code"]
    origin, replacement = runs.get(db, row["original"]), runs.get(db, row["replacement"])
    creator = peer(db, row["operator"])
    if (not origin or not replacement or not creator or creator["lab"] != origin["lab"]
            or creator["role"] != "operator" or origin["lab"] != replacement["lab"]
            or origin["operator"] != row["operator"] or replacement["operator"] != row["operator"]):
        yield {"category": "succession", "record": code, "cause": "authority"}
        return
    saved = parse(row["report"])
    if (not isinstance(saved, dict) or not same(mac(key, saved["basis"], "succession-plan"), row["proof"])
            or saved.get("plan") != code or saved["basis"]["replacement"]["run"] != replacement["code"]
            or hash_of(saved["basis"]) != row["report_digest"]):
        yield {"category": "succession", "record": code, "cause": "report"}
        return
    if db.execute("SELECT 1 FROM reruns WHERE original=? OR replacement=?", (origin["code"], replacement["code"])).fetchone():
        yield {"category": "succession", "record": code, "cause": "replacement_claimed"}
    if db.execute("SELECT 1 FROM succession_plans WHERE (original=? OR replacement=?) AND code!=?",
                  (origin["code"], replacement["code"], code)).fetchone():
        yield {"category": "succession", "record": code, "cause": "overlapping_plan"}
    scenes = {item["case"]: item for item in saved["basis"]["scenes"]}
    for decision in reserve_rows(db, code):
        receipt = parse(decision["receipt"])
        who = peer(db, decision["auditor"])
        if (not who or not same(mac(key, receipt, "succession-reserve"), decision["proof"])
                or receipt["basis"] != row["report_digest"] or receipt["plan"] != code
                or receipt["side"] != decision["side"] or receipt["at"] != decision["decided"]
                or receipt["decision"] != ("carry" if decision["carry"] else "rescind")
                or decision["lab"] != origin["lab"] or who["lab"] != origin["lab"] or who["role"] != "auditor"
                or any(case not in scenes for case in receipt["cases"])):
            yield {"category": "succession", "record": code, "cause": "reserve"}
    for held in holdback_rows(db, code):
        receipt = parse(held["receipt"])
        scene_item = scenes.get(held["specimen"])
        if (not same(mac(key, receipt, "succession-holdback"), held["proof"])
                or receipt["basis"] != row["report_digest"] or receipt["case"] != held["specimen"]
                or receipt["side"] != held["side"] or receipt["at"] != held["at"]
                or receipt["reason"] != held["reason"] or not scene_item
                or scene_item["status"] != "portable"):
            yield {"category": "succession", "record": code, "cause": "holdback"}
        if replacement["state"] == "frozen" and held["at"] >= (replacement["frozen"] or 0):
            yield {"category": "succession", "record": code, "cause": "holdback_after_freeze"}
    for ported in ported_rows(db, code):
        body = parse(ported["body"])
        if (body.get("run") != replacement["code"] or body.get("side") != ported["side"]
                or body.get("sensor") != replacement[ported["side"]]
                or body.get("epoch") != replacement[ported["side"] + "_epoch"]
                or body.get("challenge") != replacement["challenge"]
                or not same(mac(key, body, "succession-port"), ported["proof"])
                or hash_of({"body": body, "proof": ported["proof"]}) != ported["segment_digest"]
                or body.get("ported", {}).get("original") != origin["code"]
                or body.get("ported", {}).get("case") != ported["specimen"]
                or body.get("ported", {}).get("sequence") != ported["source_sequence"]
                or body.get("ported", {}).get("digest") != ported["source_digest"]):
            yield {"category": "succession", "record": code, "cause": "ported", "case": ported["specimen"]}
            continue
        source = db.execute("SELECT body,digest,state FROM segments WHERE run=? AND side=? AND sequence=?",
                            (origin["code"], ported["side"], ported["source_sequence"]))
        source = source.fetchone()
        if (not source or source["state"] != "accepted"
                or hash_of(parse(source["body"])["observation"]) != hash_of(body["observation"])):
            yield {"category": "succession", "record": code, "cause": "source", "case": ported["specimen"]}
        scene_item = scenes.get(ported["specimen"])
        if not scene_item or scene_item["status"] != "portable":
            yield {"category": "succession", "record": code, "cause": "unapproved", "case": ported["specimen"]}
        stored = db.execute("SELECT digest,state FROM segments WHERE run=? AND side=? AND sequence=?",
                            (replacement["code"], ported["side"], ported["sequence"])).fetchone()
        if not (stored is None and not ported["carried"]) and (
                not stored or stored["digest"] != ported["segment_digest"]
                or stored["state"] != ("accepted" if ported["carried"] else "quarantined")):
            yield {"category": "succession", "record": code, "cause": "ported_index", "case": ported["specimen"]}
    if replacement["state"] == "frozen":
        for case in reconfirm_cases(db, replacement["code"]):
            yield {"category": "succession", "record": code, "cause": "reconfirm", "case": case}


def verify(db, key, raw):
    """核对签出的接续报告，或直接核对 describe 返回的计划记录。"""
    if "report_digest" in raw and "plan" in raw:
        saved = {"format": 1, "plan": raw["plan"], "basis": raw["report"], "signature": raw["signature"]}
        if hash_of(saved["basis"]) != raw["report_digest"]:
            return {"valid": False, "reason": "digest"}
        raw = {"report": saved, "signature": raw["signature"]}
    shape(raw, ("report", "signature"))
    saved = raw["report"]
    if (not isinstance(saved, dict) or not isinstance(saved.get("basis"), dict)
            or not isinstance(saved.get("plan"), str)
            or not same(mac(key, saved["basis"], "succession-plan"), raw["signature"])):
        return {"valid": False, "reason": "signature"}
    row = get(db, saved["plan"])
    if not row or row["report"] != canonical(saved) or row["proof"] != raw["signature"]:
        return {"valid": False, "reason": "not_recorded"}
    return {"valid": True, "plan": row["code"], "original": row["original"], "replacement": row["replacement"]}
