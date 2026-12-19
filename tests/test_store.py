import pytest

from purchasing import importer, store


def test_migrations_are_idempotent(conn):
    from purchasing import db
    db.migrate(conn)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == len(db.MIGRATIONS)


def test_variants_share_lines(conn):
    pid = store.create_project(conn, "Tentacle")
    small = store.create_variant(conn, pid, "Small USB-C")
    big = store.create_variant(conn, pid, "Big 12 V")
    mcu = store.create_line(conn, pid, {"function": "MCU", "mpn": "RP2354A"}, [small, big])
    usbc = store.create_line(conn, pid, {"function": "USB-C jack"}, [small])
    acdc = store.create_line(conn, pid, {"function": "AC/DC module"}, [big])
    detail = store.project_detail(conn, pid)
    by_id = {l["id"]: l for l in detail["lines"]}
    assert by_id[mcu]["variant_ids"] == [small, big]
    assert by_id[usbc]["variant_ids"] == [small]
    assert by_id[acdc]["variant_ids"] == [big]


def test_variant_cannot_use_other_projects_line(conn):
    a = store.create_project(conn, "A")
    b = store.create_project(conn, "B")
    va = store.create_variant(conn, a, "v")
    lb = store.create_line(conn, b, {"function": "x"})
    with pytest.raises(ValueError):
        store.set_variant_line(conn, va, lb)


def test_bad_status_rejected(conn):
    pid = store.create_project(conn, "P")
    lid = store.create_line(conn, pid, {"function": "x"})
    with pytest.raises(ValueError):
        store.update_line(conn, lid, {"status": "maybe"})


def test_delete_project_cascades(conn):
    pid = store.create_project(conn, "P")
    v = store.create_variant(conn, pid, "v")
    store.create_line(conn, pid, {"function": "x"}, [v])
    store.delete_project(conn, pid)
    assert conn.execute("SELECT COUNT(*) FROM lines").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM variant_lines").fetchone()[0] == 0


def test_demand_merges_building_variants_and_subtracts_inventory(conn):
    pid = store.create_project(conn, "P")
    v1 = store.create_variant(conn, pid, "one", build_qty=2, building=True)
    v2 = store.create_variant(conn, pid, "two", build_qty=1, building=True)
    v3 = store.create_variant(conn, pid, "not built", build_qty=5, building=False)
    cap = store.create_line(conn, pid, {"function": "cap", "qty": 3, "mpn": "C1"}, [v1, v2, v3])
    have = store.create_line(conn, pid, {"function": "led", "status": "have"}, [v1])
    store.set_variant_line(conn, v2, cap, 10)  # override for variant two
    store.create_inventory(conn, {"description": "caps", "mpn": "c1", "qty": 4})
    d = store.demand(conn)
    assert [i["line_id"] for i in d["items"]] == [cap]
    item = d["items"][0]
    assert item["need"] == 3 * 2 + 10 * 1
    assert item["on_hand"] == 4
    assert item["to_buy"] == 12
    assert item["variants"] == ["one", "two"]
    assert have not in [i["line_id"] for i in d["items"]]


def test_import_alarm_clock(conn, alarm_clock):
    pid = importer.import_bom(conn, alarm_clock)
    p = store.project_detail(conn, pid)
    names = {v["name"]: v for v in p["variants"]}
    assert set(names) == {"VFD", "Big OLED"}
    lines = {l["function"]: l for l in p["lines"]}
    vfd_ids = {m["line_id"] for m in names["VFD"]["lines"]}
    oled_ids = {m["line_id"] for m in names["Big OLED"]["lines"]}
    assert lines["Display (VFD)"]["id"] in vfd_ids - oled_ids
    assert lines["Display (big OLED)"]["id"] in oled_ids - vfd_ids
    assert lines["Alarm-set encoder"]["id"] in vfd_ids & oled_ids
    # Re-import refuses unless replacing.
    with pytest.raises(importer.ImportError_):
        importer.import_bom(conn, alarm_clock)
    importer.import_bom(conn, alarm_clock, replace=True)
    assert len(store.list_projects(conn)) == 1
    # Only Order lines of the VFD build show up as demand.
    d = store.demand(conn)
    assert d["items"] and all(i["project"] == "Alarm clock" for i in d["items"])
    assert "Display (VFD)" not in {i["function"] for i in d["items"]}


def test_import_unknown_key(conn):
    with pytest.raises(importer.ImportError_):
        importer.import_bom(conn, {"project": {"name": "X"}, "lines": [],
                                   "variants": [{"name": "v", "lines": ["nope"]}]})
