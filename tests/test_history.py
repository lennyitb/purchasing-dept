import pytest

from purchasing import db, designs, history, importer, offers, orders, pricing, questions, store


@pytest.fixture
def bom(conn):
    history.act(conn, "Clock", "claude")
    pid = store.create_project(conn, "Clock")
    vid = store.create_variant(conn, pid, "A", building=True)
    lid = store.create_line(conn, pid, {"function": "Rectifier", "qty": 4, "key": "rect", "mpn": "1N4004"}, [vid])
    return pid, vid, lid


def act(conn, kind="claude"):
    history.act(conn, "Test", kind, "because")


def test_undo_restores_a_deleted_project_with_everything(conn, alarm_clock):
    pid = importer.import_bom(conn, alarm_clock)
    before = store.project_detail(conn, pid)
    act(conn, "web")
    store.delete_project(conn, pid)
    cid = history.current_id(conn)
    history.undo(conn, cid, "Test", "web")
    assert store.project_detail(conn, pid) == before
    # Undoing the undo deletes it again.
    history.undo(conn, history.current_id(conn), "Test", "web")
    assert store.list_projects(conn) == []
    assert history.get(conn, cid)["undone_by"] is None


def test_undo_refuses_to_lose_later_work(conn, bom):
    _, _, lid = bom
    act(conn)
    store.update_line(conn, lid, {"qty": 5})
    first = history.current_id(conn)
    act(conn)
    store.update_line(conn, lid, {"notes": "other field"})
    act(conn)
    store.update_line(conn, lid, {"qty": 6})
    second = history.current_id(conn)
    with pytest.raises(history.Conflict):
        history.undo(conn, first, "Test", "web")
    history.undo(conn, second, "Test", "web")
    history.undo(conn, first, "Test", "web")
    line = store.get_line(conn, lid)
    assert (line["qty"], line["notes"]) == (4, "other field")


def test_undoing_an_addition_keeps_what_was_added_to_it(conn, bom):
    pid, _, _ = bom
    act(conn)
    lid = store.create_line(conn, pid, {"function": "New"})
    cid = history.current_id(conn)
    act(conn)
    store.create_candidate(conn, lid, {"mpn": "X1"})
    with pytest.raises(history.Conflict):
        history.undo(conn, cid, "Test", "web")


def test_no_change_leaves_no_history_and_worker_is_left_out(conn, bom):
    _, _, lid = bom
    act(conn)
    store.update_line(conn, lid, {"qty": 4})
    assert history.current_id(conn) is None
    act(conn, "worker")
    store.create_candidate(conn, lid, {"mpn": "FOUND", "suggested": True})
    assert history.current_id(conn) is None


def test_nested_transactions_are_all_or_nothing(conn, bom):
    pid, _, _ = bom
    with pytest.raises(ValueError), conn:
        store.create_line(conn, pid, {"function": "One"})
        store.create_line(conn, pid, {"function": ""})
    assert len(store.project_detail(conn, pid)["lines"]) == 1


def test_who_set_it(conn, bom):
    _, _, lid = bom
    cand = store.create_candidate(conn, lid, {"mpn": "1N4007"})
    line = store.get_line(conn, lid)
    act(conn)
    store.update_line(conn, lid, {"picked_candidate_id": cand, "picked_by": "Test"})
    designs.check_pick(conn, store.get_line(conn, lid))  # a Claude's own pick
    act(conn, "web")
    store.update_line(conn, lid, {"picked_candidate_id": line["picked_candidate_id"], "picked_by": "you"})
    with pytest.raises(designs.NeedsApproval):
        designs.check_pick(conn, store.get_line(conn, lid))


def test_archived_lines_leave_the_bom(conn, bom):
    pid, _, lid = bom
    assert store.demand(conn)["items"]
    store.archive_line(conn, lid)
    assert store.demand(conn)["items"] == [] and store.project_detail(conn, pid)["lines"] == []
    assert [l["id"] for l in store.archived_lines(conn)] == [lid]


# ---------------------------------------------------------------- designs


def priced(conn, cand, price, supplier):
    offers.create_offer(conn, cand, supplier, {"price_breaks": [[1, price]], "match": "exact", "source": "manual"})


@pytest.fixture
def bridge(conn, bom):
    """A bridge rectifier that is cheaper than four diodes, but needs a new board."""
    pid, vid, lid = bom
    sup = offers.create_supplier(conn, {"name": "Shop", "shipping_flat": 0})
    priced(conn, store.get_line(conn, lid)["picked_candidate_id"], 1.0, sup)
    cand = store.create_candidate(conn, lid, {"mpn": "MB4S"})
    store.update_candidate(conn, cand, {"interchange": "board"})
    priced(conn, cand, 0.5, sup)
    did = designs.create_design(conn, pid, {"name": "Bridge", "effort": "board"})
    designs.set_changes(conn, did, [{"line_id": lid, "action": "swap", "candidate_id": cand, "qty": 1}])
    return did, cand


def test_savings_then_ready_design_is_used_and_adopted(conn, bom, bridge):
    _, vid, lid = bom
    did, cand = bridge
    assert pricing.propose(conn).total == pytest.approx(4)
    [s] = pricing.savings(conn)
    assert s["candidate"]["id"] == cand and s["saving"] == pytest.approx(2)
    designs.update_design(conn, did, {"status": "ready", "link": "https://example.com"}, by_lenny=True)
    p = pricing.propose(conn)
    assert p.total == pytest.approx(0.5) and p.design_saving == pytest.approx(3.5)
    assert [d["name"] for d in p.designs] == ["Bridge"]
    designs.update_design(conn, did, {"status": "adopted"})
    line = store.get_line(conn, lid)
    assert (line["picked_candidate_id"], line["qty"]) == (cand, 1)
    assert pricing.propose(conn).total == pytest.approx(0.5)


def test_design_can_add_and_remove_lines(conn, bom, bridge):
    pid, vid, lid = bom
    did, _ = bridge
    new = store.create_line(conn, pid, {"function": "Bridge", "mpn": "MB4S"}, [])
    priced(conn, store.get_line(conn, new)["picked_candidate_id"], 0.4, offers.supplier_by_name(conn, "Shop")["id"])
    designs.set_changes(conn, did, [{"line_id": lid, "action": "remove"}, {"line_id": new, "action": "add"}])
    assert pricing.propose(conn).total == pytest.approx(4)
    designs.update_design(conn, did, {"status": "ready", "link": "x"}, by_lenny=True)
    assert pricing.propose(conn).total == pytest.approx(0.4)
    history.act(conn, "Test", "claude")
    designs.update_design(conn, did, {"status": "adopted"})
    d = store.project_detail(conn, pid)
    assert [l["id"] for l in d["lines"]] == [new] and d["lines"][0]["variant_ids"] == [vid]
    history.undo(conn, history.current_id(conn), "Test", "web")
    assert store.get_line(conn, lid)["archived"] == 0


def test_unpriced_design_never_looks_cheaper(conn, bom, bridge):
    did, cand = bridge
    with conn:
        conn.execute("DELETE FROM offers WHERE candidate_id = ?", (cand,))
    designs.update_design(conn, did, {"status": "ready", "link": "x"}, by_lenny=True)
    assert pricing.propose(conn).designs == []


def test_switch_decides_what_may_start(conn, bom, bridge):
    pid, did = bom[0], bridge[0]
    with pytest.raises(designs.NeedsApproval):
        designs.update_design(conn, did, {"status": "in progress"})
    with pytest.raises(designs.NeedsApproval):  # no way around it by renaming the effort
        designs.update_design(conn, did, {"effort": "small", "status": "in progress"})
    store.update_project(conn, pid, {"design_ok": True})
    designs.update_design(conn, did, {"status": "in progress"})
    store.update_project(conn, pid, {"design_ok": False})
    with pytest.raises(designs.NeedsApproval):
        designs.update_design(conn, did, {"status": "ready", "link": "x"})
    designs.update_design(conn, did, {"approved": True})
    designs.update_design(conn, did, {"status": "ready", "link": "x"})


# ---------------------------------------------------------------- orders, questions


def test_order_is_subtracted_then_arrives(conn, bom):
    _, _, lid = bom
    cand = store.get_line(conn, lid)["picked_candidate_id"]
    oid = orders.create_order(conn, {"supplier": "Shop", "shipping": 2}, [
        {"line_id": lid, "candidate_id": cand, "qty": 3, "unit_price": 1}])
    assert orders.get_order(conn, oid)["total"] == 5
    [item] = store.demand(conn)["items"]
    assert (item["on_order"], item["to_buy"]) == (3, 1)
    orders.update_order(conn, oid, {"status": "arrived"})
    [item] = store.demand(conn)["items"]
    assert (item["on_order"], item["on_hand"], item["to_buy"]) == (0, 3, 1)
    with pytest.raises(ValueError):
        orders.update_order(conn, oid, {"status": "placed"})


def test_only_lenny_answers_lennys_questions(conn, bom):
    q = questions.ask(conn, bom[0], "Red or blue?", "lenny", asked_by="Clock")
    with pytest.raises(ValueError):
        questions.answer(conn, q, "Red", "Clock")
    questions.answer(conn, q, "Red", "Lenny", by_lenny=True)
    assert questions.list_questions(conn) == []


def test_upgrade_from_the_previous_version(tmp_path, monkeypatch, alarm_clock):
    path = tmp_path / "old.db"
    monkeypatch.setattr(db, "MIGRATIONS", db.MIGRATIONS[:5])
    monkeypatch.setattr(history, "attach", lambda conn: None)
    old = db.connect(path)
    with old:
        old.execute("INSERT INTO projects (name) VALUES ('Old')")
        old.execute("INSERT INTO lines (project_id, function, position, picked_by) VALUES (1, 'Part', 1, 'you')")
    old.close()
    monkeypatch.undo()
    conn = db.connect(path)
    d = store.project_detail(conn, 1)
    assert d["design_ok"] == 0 and d["lines"][0]["archived"] == 0
    assert history.recent(conn) == []
    assert (tmp_path / "old.db.v5.bak").exists()
