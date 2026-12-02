def _affected_tasks(records):
    queries = []
    for record in records:
        queries.append(f"SELECT {record}.enterprise_id AS enterprise_id")
        queries.append(
            f"SELECT enterprise_id FROM tasks WHERE line={record}.line "
            f"AND {record}.line IN ('inspiration','video') AND user_phone={record}.user_phone"
        )
    return " UNION ".join(queries)


def _increment(affected):
    return f"""
        INSERT INTO profile_facts_revisions(enterprise_id, revision)
            SELECT affected.enterprise_id, 0 FROM ({affected}) AS affected
            WHERE NOT EXISTS (SELECT 1 FROM profile_facts_revisions AS existing
                WHERE existing.enterprise_id=affected.enterprise_id);
        UPDATE profile_facts_revisions SET revision=revision+1
            WHERE enterprise_id IN ({affected});
    """


def _coverage_sync(record):
    week = f"date(substr({record}.day, 1, 10), '-6 days', 'weekday 1')"
    complete = (
        f"(SELECT COUNT(*) FROM coverage WHERE line={record}.line "
        f"AND day>={week} AND day<date({week}, '+7 days'))=7"
    )
    stored = (
        f"EXISTS(SELECT 1 FROM profile_complete_coverage "
        f"WHERE line={record}.line AND week={week})"
    )
    return f"""
        UPDATE metadata SET value=CAST(value AS INTEGER)+1
            WHERE key='profile_coverage_revision'
              AND {record}.line IN ('inspiration','video') AND ({stored}) <> ({complete});
        INSERT OR IGNORE INTO profile_complete_coverage(line, week)
            SELECT {record}.line, {week}
            WHERE {record}.line IN ('inspiration','video') AND ({complete});
        DELETE FROM profile_complete_coverage
            WHERE line={record}.line AND week={week} AND NOT ({complete});
    """


def initialize(conn):
    conn.execute("CREATE INDEX IF NOT EXISTS tasks_line_member ON tasks(line, user_phone, enterprise_id)")
    conn.execute("""CREATE TABLE IF NOT EXISTS profile_facts_revisions (
        enterprise_id TEXT PRIMARY KEY, revision INTEGER NOT NULL
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS profile_complete_coverage (
        line TEXT NOT NULL, week TEXT NOT NULL, PRIMARY KEY(line, week)
    )""")
    conn.execute("""INSERT OR IGNORE INTO metadata(key, value)
        SELECT 'profile_facts_base_revision', CAST(value AS INTEGER)+1
        FROM metadata WHERE key='facts_revision'""")
    conn.execute("INSERT OR IGNORE INTO metadata VALUES ('profile_coverage_revision','0')")
    conn.execute("""INSERT OR IGNORE INTO profile_complete_coverage(line, week)
        SELECT line, date(substr(day, 1, 10), '-6 days', 'weekday 1') FROM coverage
        WHERE line IN ('inspiration','video') GROUP BY line, 2 HAVING COUNT(*)=7""")

    previous = """SELECT enterprise_id FROM tasks WHERE row_key=NEW.row_key
        UNION SELECT related.enterprise_id FROM tasks AS previous
        JOIN tasks AS related ON related.line=previous.line AND related.user_phone=previous.user_phone
        WHERE previous.row_key=NEW.row_key AND previous.line IN ('inspiration','video')"""
    # REPLACE 会先删除旧记录，需要在插入之前记录旧成员的关联企业。
    conn.execute(f"""CREATE TRIGGER IF NOT EXISTS profile_tasks_before_insert BEFORE INSERT ON tasks
        WHEN EXISTS (SELECT 1 FROM tasks WHERE row_key=NEW.row_key AND
            (enterprise_id IS NOT NEW.enterprise_id OR line IS NOT NEW.line
             OR user_phone IS NOT json_extract(NEW.payload, '$.user_phone')))
        BEGIN {_increment(previous)} END""")
    for action, records in (("INSERT", ("NEW",)), ("DELETE", ("OLD",)), ("UPDATE", ("OLD", "NEW"))):
        condition = ""
        if action == "UPDATE":
            fields = ("row_key", "enterprise_id", "line", "week", "created_at", "file_order", "row_no", "payload")
            condition = "WHEN " + " OR ".join(f"OLD.{field} IS NOT NEW.{field}" for field in fields)
        conn.execute(f"""CREATE TRIGGER IF NOT EXISTS profile_tasks_{action.lower()}
            AFTER {action} ON tasks {condition}
            BEGIN {_increment(_affected_tasks(records))} END""")

    for action, records in (("INSERT", ("NEW",)), ("DELETE", ("OLD",)), ("UPDATE", ("OLD", "NEW"))):
        statements = "".join(_coverage_sync(record) for record in records)
        conn.execute(f"""CREATE TRIGGER IF NOT EXISTS profile_coverage_{action.lower()}
            AFTER {action} ON coverage BEGIN {statements} END""")
