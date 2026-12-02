from gpuwaitingroom.db import DB


def test_full_history_list_never_spills_a_temp_sort(tmp_path):
    # an unfiltered list ORDER BY submitted_at wrote a 36 MB /var/tmp sort file per call
    db = DB(tmp_path / "jobs.db")
    assert db.conn.execute("PRAGMA temp_store").fetchone()[0] == 2  # MEMORY
    plan = " ".join(r[3] for r in db.conn.execute(
        "EXPLAIN QUERY PLAN SELECT * FROM jobs ORDER BY submitted_at"))
    assert "TEMP B-TREE" not in plan, plan
