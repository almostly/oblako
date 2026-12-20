from warehouse import connect, query


def query_as(user, sql):
    with connect().cursor() as cur:
        cur.execute(f"SET SESSION AUTHORIZATION '{user}'")
        cur.execute(sql)
        return cur.fetchall()


for sql in [
    "CREATE ROLE perf_team",
    "CREATE USER ana PASSWORD DISABLE",
    "GRANT ROLE perf_team TO ana",
    "GRANT SELECT ON page_views TO ROLE perf_team",
    # the team sees a pseudonym in place of each user id
    "CREATE MASKING POLICY pseudonym"
    " WITH (user_id varchar(16))"
    " USING (('user-' || left(md5(user_id), 6))"
    "::varchar(16))",
    "ATTACH MASKING POLICY pseudonym"
    " ON page_views(user_id) TO ROLE perf_team",
    # and only the slow page loads
    "CREATE RLS POLICY slow_loads"
    " WITH (load_ms integer) USING (load_ms > 1000)",
    "ATTACH RLS POLICY slow_loads"
    " ON page_views TO ROLE perf_team",
    "ALTER TABLE page_views ROW LEVEL SECURITY ON",
]:
    query(sql)

sql = "SELECT user_id, page, load_ms FROM page_views"
for row in query_as("ana", f"{sql} ORDER BY load_ms"):
    print(row)
print(len(query(sql)), "rows for oblako, a superuser")
